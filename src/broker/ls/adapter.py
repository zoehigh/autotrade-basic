"""
LSBroker — LS증권 Broker 구현체.

LS증권 OPEN API (REST)를 통해 미국 주식 자동매매를 실행합니다.
- 실전/모의투자 동일 URL (AppKey로 환경 구분)
- POST 기반 API (KIS와 달리 거의 모든 TR이 POST)
- 조회 Rate-Limit: 초당 1회 (매우 제한적)
- 주문 Rate-Limit: 초당 10회

사용법:
    broker = LSBroker()
    price = broker.get_stock_price("TQQQ", "NAS")

DRY 모드는 DryBroker 래퍼로 처리 — LSBroker 자체는 항상 LIVE로 동작.
"""
import math
import random
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Optional

import certifi
import requests

from broker.base import (
    Broker,
    StockPrice,
    StockQuotation,
    Balance,
    PurchaseAmount,
    OrderResult,
    BrokerError,
    BalanceResponseError,
    OrderError,
    OrderNotAcceptedError,
)
from broker.balance_guard import (
    require_rows, find_holding_row, build_balance, header_signal,
)
from broker.market_utils import (
    select_recent_history,
    get_kst_now,
    is_us_trading_day,
    normalize_order_price,
    resolve_real_kst_from_ord,
    normalize_daily_candle_date,
)
# 공개 로그용 주문번호 마스킹 (표시 전용 — 주문번호 값 자체는 절대 바꾸지 않습니다)
from log_mask import mask_odno
from broker.ls.auth import get_access_token
from broker.ls.exchange import (
    convert_exchange_code,
    get_api_exchange_code,
    build_symbol,
)
from broker.ls.order_types import (
    get_ord_dvsn,
    DEMO_UNSUPPORTED_ORDER_TYPES,
    TR_ID_PRICE,
    TR_ID_BALANCE,
    TR_ID_ORDER_HISTORY,
    TR_ID_ORDER,
    TR_ID_DAILY_CLOSE,
    LS_SUCCESS_RSP_CDS,
    TR_ID_CASH_BALANCE,
)
from config import BROKER_MODE, BROKER_CONFIG, HTTP_TIMEOUT, FINNHUB_API_KEY


_BASE_URL = BROKER_CONFIG.get("domain", "https://openapi.ls-sec.co.kr:8080")


class LSBroker(Broker):
    """
    LS증권 API Broker 구현체.

    사용법:
        broker = LSBroker()
        price = broker.get_stock_price("TQQQ", "NAS")
        result = broker.place_order("TQQQ", "NASD", "BUY", 10, 50.0, "LOC")

    DRY 모드는 DryBroker 래퍼로 처리 — LSBroker 자체는 항상 LIVE로 동작.
    """

    provides_daily_candle_dates = True   # g3204 의 date / Finnhub 의 t 를 세션 날짜로 제공

    def __init__(self):
        self._session = requests.Session()
        self._session.verify = certifi.where()
        self._mode = BROKER_MODE
        self._finnhub_cache: dict[str, tuple[float, StockPrice]] = {}
        self._finnhub_ttl = 10  # seconds

    @property
    def name(self) -> str:
        return "ls"

    # ══════════════════════════════════════════════════════════════════
    # 내부 유틸리티
    # ══════════════════════════════════════════════════════════════════

    def _get_token(self) -> str:
        """접근 토큰을 획득합니다 (캐싱 포함)."""
        try:
            token_data = get_access_token(session=self._session)
            return token_data["access_token"]
        except Exception as e:
            raise BrokerError(f"토큰 획득 실패: {str(e)}")

    def _post(
        self,
        path: str,
        tr_id: str,
        body: dict,
        extra_headers: Optional[dict] = None,
        retry_network: bool = True,
    ) -> requests.Response:
        """
        LS API POST 요청을 실행합니다.

        모든 TR이 POST인 LS API의 특성상 POST 전용 래퍼.
        rate-limit 대기(1초) 및 타임아웃 재시도를 포함합니다.

        Rate-limit:
        - 조회 TR (g3101, COSOQ00201, COSAQ00102): 초당 1회
        - 주문 TR (COSAT00301): 초당 10회
        - 안전하게 모든 요청에 1.0s wait 적용
        """
        access_token = self._get_token()

        headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "authorization": f"Bearer {access_token}",
            "tr_cd": tr_id,
            "tr_cont": "N",
            "tr_cont_key": "",
        }
        if extra_headers:
            headers.update(extra_headers)

        url = f"{_BASE_URL}{path}"

        MAX_RETRIES = 3
        network_retry_count = 0

        while network_retry_count <= MAX_RETRIES:
            try:
                # Rate-limit 대기 (1초) — 조회 TR 기준
                time.sleep(1.0)

                resp = self._session.post(
                    url, headers=headers, json=body, timeout=HTTP_TIMEOUT
                )

                # LS API는 비즈니스 오류를 HTTP 500 + JSON rsp_cd로 반환
                # raise_for_status()를 사용하지 않고 caller가 rsp_cd를 직접 확인
                if resp.status_code == 429:
                    print("⏳ LS rate-limit 초과 (429), 1초 후 재시도...")
                    time.sleep(1.0)
                    continue

                return resp

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if not retry_network:
                    raise
                network_retry_count += 1
                if network_retry_count <= MAX_RETRIES:
                    wait = min(30, 2 ** network_retry_count) * random.uniform(0.75, 1.25)
                    print(f"⏳ LS API 타임아웃: {str(e)[:60]}...")
                    print(f"   {wait:.1f}초 후 재시도... ({network_retry_count}/{MAX_RETRIES})")
                    time.sleep(wait)
                    continue
                raise BrokerError(f"LS API 호출 실패 (네트워크): {str(e)}")

        raise BrokerError("LS API 호출 실패: 재시도 한도 초과")

    # ══════════════════════════════════════════════════════════════════
    # 시장 정보
    # ══════════════════════════════════════════════════════════════════

    def is_trading_day(self) -> bool:
        """오늘이 미국 증시 영업일인지 확인합니다 (NYSE 기준)."""
        return is_us_trading_day()

    # ══════════════════════════════════════════════════════════════════
    # 일봉 종가
    # ══════════════════════════════════════════════════════════════════

    def _fetch_daily_rows(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """일봉 원본 행을 {"date", "close"}로 정규화해 조회합니다 (응답 순서 = 최신순).

        1차: LS g3204 TR (차트 경로, 일봉 gubun=2) — date 필드(YYYYMMDD) 사용
        2차: Finnhub candle API fallback — t(Unix 초)를 미국 세션 날짜로 변환
        """
        try:
            return self._fetch_daily_rows_ls(symbol, exchange, days)
        except BrokerError:
            pass

        if FINNHUB_API_KEY:
            try:
                return self._fetch_daily_rows_finnhub(symbol, days)
            except BrokerError as e:
                # HTTP 예외 메시지에는 token= 이 포함된 URL 이 들어갈 수 있어 유형만 남깁니다.
                print(f"[Finnhub Fallback] 일별종가 조회 실패: {type(e).__name__}")

        raise BrokerError("일별종가 조회 실패: LS g3204 및 Finnhub 모두 실패")

    def _fetch_daily_rows_ls(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """LS g3204 TR로 일봉 행을 조회합니다 (응답은 오래된순 → 최신순으로 뒤집어 반환)."""
        ls_exch, _ = convert_exchange_code(exchange)
        keysymbol = build_symbol(symbol, ls_exch)

        body = {
            "g3204InBlock": {
                "delaygb": "R",
                "keysymbol": keysymbol,
                "exchcd": ls_exch,
                "symbol": symbol.upper(),
                "gubun": "2",
                "qrycnt": 100,
                "comp_yn": "N",
                "sdate": "",
                "edate": "",
                "cts_date": "",
                "cts_info": "",
                "sujung": "Y",
            }
        }

        try:
            resp = self._post("/overseas-stock/chart", tr_id=TR_ID_DAILY_CLOSE, body=body)
            data = resp.json()

            rsp_cd = data.get("rsp_cd", "")
            if rsp_cd != "00000":
                raise BrokerError(f"일별주가 조회 실패: {data.get('rsp_msg', '')}")

            output = data.get("g3204OutBlock1", [])
            rows = []
            for item in output:
                try:
                    close = float(item.get("close", "0"))
                except (ValueError, TypeError):
                    continue
                if close <= 0:
                    continue
                rows.append({
                    "date": normalize_daily_candle_date(item.get("date")),
                    "close": close,
                })

            # g3204은 오래된순(ascending) 반환 → 공통 규칙(최신순)에 맞게 뒤집습니다.
            rows.reverse()
            return rows

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"일별주가 조회 실패 (네트워크): {str(e)}")

    def _fetch_daily_rows_finnhub(self, symbol: str, days: int = 5) -> list[dict]:
        """Finnhub candle API로 일봉 행을 조회합니다 (응답은 오래된순 → 최신순으로 뒤집어 반환)."""
        now = int(time.time())
        from_ts = now - (days * 2 + 5) * 86400

        url = "https://finnhub.io/api/v1/stock/candle"
        params = {
            "symbol": symbol.upper(),
            "resolution": "D",
            "from": from_ts,
            "to": now,
            "token": FINNHUB_API_KEY,
        }

        try:
            resp = self._session.get(url, params=params, timeout=5)
            resp.raise_for_status()
            data = resp.json()

            if data.get("s") != "ok":
                raise BrokerError(f"Finnhub candle s!=ok: {symbol}")

            closes = data.get("c", [])
            timestamps = data.get("t", [])
            rows = []
            for index, close in enumerate(closes):
                if not isinstance(close, (int, float)) or isinstance(close, bool) or close <= 0:
                    continue
                date_str = None
                if index < len(timestamps):
                    try:
                        # Finnhub 일봉 t 는 해당 세션의 Unix 초 — UTC 기준 날짜가 미국 세션 날짜와 같습니다.
                        date_str = datetime.fromtimestamp(
                            float(timestamps[index]), tz=ZoneInfo("UTC")
                        ).strftime("%Y-%m-%d")
                    except (ValueError, TypeError, OSError, OverflowError):
                        date_str = None
                rows.append({"date": date_str, "close": float(close)})

            if not rows:
                raise BrokerError(f"Finnhub 유효한 종가 없음: {symbol}")

            rows.reverse()   # Finnhub 는 오래된순 → 최신순
            return rows

        except requests.exceptions.RequestException as e:
            # 예외 메시지의 URL 에 token= 이 노출될 수 있어 유형만 남깁니다.
            raise BrokerError(f"Finnhub API 호출 실패 ({symbol}): {type(e).__name__}")

    def get_daily_closes(self, symbol: str, exchange: str, days: int = 5) -> list[float]:
        """해외주식 일별주가 종가를 조회합니다 → list[float] (오래된 순)."""
        rows = self._fetch_daily_rows(symbol, exchange, days)
        return [row["close"] for row in reversed(rows)][-days:]

    def get_daily_candles(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """일봉을 날짜 포함으로 조회합니다 → [{"date", "close"}] (오래된 순).

        g3204 의 date(YYYYMMDD) 또는 Finnhub t 를 'YYYY-MM-DD'로 정규화합니다.
        """
        rows = self._fetch_daily_rows(symbol, exchange, days)
        return [
            {"date": row["date"], "close": row["close"]}
            for row in reversed(rows)
        ][-days:]

    # ══════════════════════════════════════════════════════════════════
    # 조회 API
    # ══════════════════════════════════════════════════════════════════

    def get_stock_price(self, symbol: str, exchange: str) -> StockPrice:
        """
        해외주식 현재가를 조회합니다 → StockPrice(open, last).

        1차: LS g3101 TR (실전/모의 모두 시도)
        2차: LS 실패 + 모의투자 환경 → Finnhub fallback (설정된 경우)

        LS 모의투자 환경에서는 g3101이 해외주식 현재가를 지원하지 않습니다
        (rsp_cd="" 반환). 이 경우 Finnhub 무료 API로 fallback합니다.
        Finnhub를 사용하려면 .env에 FINNHUB_API_KEY를 설정하세요.
        """
        # 1. LS API 조회
        try:
            price = self._get_stock_price_ls(symbol, exchange)
            if price.last > 0:
                return price
        except BrokerError:
            pass

        # 2. LS 실패 (rsp_cd="") → Finnhub fallback (실전/모의 공통)
        if FINNHUB_API_KEY:
            try:
                symbol_upper = symbol.upper()
                price = self._get_stock_price_finnhub(symbol_upper)
                if price.last > 0:
                    print(f"[Finnhub Fallback] {symbol}: LS API 실패, Finnhub 사용 → ${price.last:.2f}")
                    return price
            except BrokerError:
                pass

        # 3. 모두 실패 (with Finnhub)
        if self._mode != "real" and not FINNHUB_API_KEY:
            raise BrokerError(
                f"현재가 조회 실패: LS 모의투자에서 g3101 미지원 "
                f"(rsp_cd='')이고 FINNHUB_API_KEY가 설정되지 않았습니다. "
                f".env 파일에 FINNHUB_API_KEY를 추가하세요."
            )

        # 4. 실전/모의 모두 유효 가격 없음 → 진단 메시지 출력 후 0.0 반환
        mode_label = "실전" if self._mode == "real" else "모의"
        print(f"[경고] {symbol}({exchange}) 현재가 조회 실패: "
              f"LS {mode_label} g3101이 유효한 가격을 반환하지 않았습니다.")
        print(f"  원인: 장 마감, 휴장일, 심볼({symbol})/거래소({exchange}) 코드 오류, "
              f"또는 g3101 TR 자체 실패일 수 있습니다.")
        print(f"  조치: 미국 장 시간(한국 밤~다음날 오전)에 재실행하거나, "
              f"심볼/거래소 코드를 확인하세요.")
        return StockPrice(open=0.0, last=0.0)

    def _get_stock_price_ls(self, symbol: str, exchange: str) -> StockPrice:
        """LS g3101 TR로 현재가 조회 (내부 호출용)."""
        ls_exch, _ = convert_exchange_code(exchange)
        keysymbol = build_symbol(symbol, ls_exch)

        body = {
            "g3101InBlock": {
                "delaygb": "R",
                "keysymbol": keysymbol,
                "exchcd": ls_exch,
                "symbol": symbol.upper(),
            }
        }

        try:
            resp = self._post("/overseas-stock/market-data", tr_id=TR_ID_PRICE, body=body)
            data = resp.json()

            rsp_cd = data.get("rsp_cd", "")
            rsp_msg = data.get("rsp_msg", "")
            if rsp_cd != "00000":
                # LS 모의투자 환경에서 g3101은 해외주식 현재가를 지원하지 않음
                if rsp_cd == "":
                    raise BrokerError(f"현재가 조회 실패: rsp_cd='' (LS 모의투자 g3101 미지원)")
                raise BrokerError(f"현재가 조회 실패: {rsp_msg}")

            output = data.get("g3101OutBlock", {}).copy()
            if not output:
                raise BrokerError(f"현재가 조회 실패: 응답에 g3101OutBlock 없음 (msg: {rsp_msg})")

            return StockPrice(
                open=float(output.get("open", "0")),
                last=float(output.get("price", "0")),
            )

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"현재가 조회 실패 (네트워크): {str(e)}")

    def _get_stock_price_finnhub(self, symbol: str) -> StockPrice:
        """
        Finnhub 실시간 시세 조회 (10초 캐시).

        Finnhub는 US 종목에 대해 plain ticker를 사용합니다 (TQQQ, SOXL).
        Free tier: 60 calls/min, 실시간 시세, 개인용 무료.
        """
        now = time.time()

        if symbol in self._finnhub_cache:
            cached_time, cached_price = self._finnhub_cache[symbol]
            if now - cached_time < self._finnhub_ttl:
                age = now - cached_time
                print(f"[Finnhub Cache] {symbol}: 캐시 사용 (age={age:.1f}s) → ${cached_price.last:.2f}")
                return cached_price

        url = "https://finnhub.io/api/v1/quote"
        params = {"symbol": symbol, "token": FINNHUB_API_KEY}

        try:
            resp = self._session.get(url, params=params, timeout=5)
            resp.raise_for_status()
            data = resp.json()

            current = float(data.get("c", 0))
            open_price = float(data.get("o", 0))

            if current <= 0:
                raise BrokerError(f"Finnhub 유효하지 않은 가격: symbol={symbol} data={data}")

            price = StockPrice(open=open_price, last=current)
            self._finnhub_cache[symbol] = (now, price)
            return price

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"Finnhub API 호출 실패 ({symbol}): {e}")
        except (ValueError, TypeError) as e:
            raise BrokerError(f"Finnhub 응답 파싱 실패 ({symbol}): {e}")

    def get_stock_quotation(self, symbol: str, exchange: str) -> StockQuotation:
        """
        해외주식 현재체결가를 조회합니다 → StockQuotation(tradable, last).

        LS TR: g3101 (현재가 조회와 동일 TR)
        g3101은 주문가능 여부 플래그를 제공하지 않으므로 tradable은 항상 True입니다.

        1차: LS g3101 TR (실전/모의 모두 시도)
        2차: LS 실패 + 모의투자 환경 → Finnhub fallback (설정된 경우)
        """
        # 1. LS g3101 TR 조회
        try:
            ls_exch, _ = convert_exchange_code(exchange)
            keysymbol = build_symbol(symbol, ls_exch)
            body = {
                "g3101InBlock": {
                    "delaygb": "R",
                    "keysymbol": keysymbol,
                    "exchcd": ls_exch,
                    "symbol": symbol.upper(),
                }
            }
            resp = self._post("/overseas-stock/market-data", tr_id=TR_ID_PRICE, body=body)
            data = resp.json()

            rsp_cd = data.get("rsp_cd", "")
            rsp_msg = data.get("rsp_msg", "")
            if rsp_cd != "00000":
                if rsp_cd == "":
                    raise BrokerError(f"현재체결가 조회 실패: rsp_cd='' (LS 모의투자 g3101 미지원)")
                raise BrokerError(f"현재체결가 조회 실패: {rsp_msg}")

            output = data.get("g3101OutBlock", {})
            return StockQuotation(
                tradable=True,
                last=float(output.get("price", "0")),
            )

        except (BrokerError, requests.exceptions.RequestException):
            pass

        # 2. LS 실패 (rsp_cd="") → Finnhub fallback (실전/모의 공통)
        if FINNHUB_API_KEY:
            try:
                symbol_upper = symbol.upper()
                price = self._get_stock_price_finnhub(symbol_upper)
                if price.last > 0:
                    print(f"[Finnhub Fallback] {symbol}: LS g3101 실패, Finnhub 사용 → ${price.last:.2f}")
                    return StockQuotation(tradable=True, last=price.last)
            except BrokerError:
                pass

        # 3. 모두 실패 (with Finnhub)
        if self._mode != "real" and not FINNHUB_API_KEY:
            raise BrokerError(
                f"현재체결가 조회 실패: LS 모의투자에서 g3101 미지원 "
                f"(rsp_cd='')이고 FINNHUB_API_KEY가 설정되지 않았습니다. "
                f".env 파일에 FINNHUB_API_KEY를 추가하세요."
            )
        return StockQuotation(tradable=True, last=0.0)

    def get_balance(self, symbol: str, exchange: str) -> Optional[Balance]:
        """
        해외주식 보유 잔고를 조회합니다 -> Balance(quantity, avg_price).

        TR: COSOQ00201 (해외주식 종합잔고평가)
        OutBlock4: 개별 종목별 보유 수량/평단가
        조회할 데이터가 없으면 None을 반환합니다.

        [BaseDt 변경 근거]
        기존 BaseDt="" 는 LS 서버에서 rsp_cd="02679"(조회내역 없음)를 반환하는 원인 중 하나였습니다.
        KST 오늘 날짜(YYYYMMDD)를 주입하여 조회 대상을 특정하도록 변경했습니다.
        주의: 봇은 KST 새벽(ET 전일 오후~당일 새벽)에 실행되므로, KST 오늘 ≠ ET 영업일인 구간이
        있을 수 있습니다. 특히 KST 새벽(예: 화요일 04:10)에 실행할 때는 KST "오늘"이 ET 기준 월요일
        14:10(표준시)/15:10(서머타임)이 될 수 있어, LS가 ET 영업일을 기대하면 거부되거나 다른 의미로
        해석될 수 있습니다. 월요일(화요일 전날) 오후~화요일 새벽 실행 시 BaseDt 후보 2개(직전 ET
        영업일 vs KST 오늘)을 나란히 probe해 비교 검증할 것.
        """
        body = {
            "COSOQ00201InBlock1": {
                "RecCnt": 1,
                "BaseDt": get_kst_now().strftime("%Y%m%d"),
                "CrcyCode": "USD",
                "AstkBalTpCode": "00",
            }
        }

        try:
            resp = self._post(
                "/overseas-stock/accno", tr_id=TR_ID_BALANCE, body=body
            )
            data = resp.json()

            if not isinstance(data, dict):
                raise BalanceResponseError("LS 잔고 응답 본문이 객체가 아닙니다")
            rsp_cd = data.get("rsp_cd", "")
            rsp_msg = data.get("rsp_msg", "")
            if rsp_cd in LS_SUCCESS_RSP_CDS:
                pass  # 정상 응답
            elif rsp_cd in ("00200", "00707", "02679"):
                # 정상 무보유로 확정할 근거가 없는 코드(BaseDt 오입력도 02679 유발) → 확인 불가.
                # 실제 무보유 계좌가 이 코드를 내면 운영이 보류될 수 있으나, 보유를 0주로 오인하는 쪽이 더 위험합니다.
                raise BalanceResponseError(
                    f"LS 잔고 응답({rsp_cd})은 정상 무보유로 확인되지 않았습니다: {rsp_msg}"
                )
            else:
                # 모의투자 IGW40014 등 실패는 우회 없이 예외 (LS_DEMO_BYPASS_BUGS 는 어댑터에서 더 이상 쓰지 않음).
                raise BrokerError(f"잔고 조회 실패 (rsp_cd={rsp_cd}): {rsp_msg}")

            # 연속조회 미완료(tr_cont=Y)는 확인된 무보유/보유가 아닙니다 (페이지 추적은 후속 범위).
            if header_signal(getattr(resp, "headers", None), "tr_cont", "LS") == "Y":
                raise BalanceResponseError(
                    "LS 잔고 응답이 연속조회 미완료(tr_cont=Y)입니다 — 무보유로 인정하지 않습니다"
                )
            rows = require_rows(data, ("COSOQ00201OutBlock4",), "LS")
            if not rows:
                return None
            row = find_holding_row(rows, symbol, ("ShtnIsuNo",), "LS")
            if row is None:
                return None
            return build_balance(row, ("AstkBalQty",), ("FcstckUprc",), "LS")

        except requests.exceptions.RequestException as e:
            resp_info = ""
            try:
                if hasattr(e, "response") and e.response is not None:
                    resp = e.response
                    resp_info = f" (status={resp.status_code}) response_body={resp.text}"
            except Exception:
                resp_info = ""
            raise BrokerError(f"잔고 조회 실패: {str(e)}{resp_info}")

    def _parse_cash_outblock3(
        self, out_block3: object, currency: str,
        allow_currency_missing: bool = False,
    ) -> Optional[float]:
        """
        COSOQ00201OutBlock3 / COSOQ02701OutBlock3 에서 통화별 FcurrOrdAbleAmt 를 파싱합니다.

        out_block3 는 리스트(dict 배열) 또는 단일 dict 일 수 있습니다.
        - 통화 일치 항목의 FcurrOrdAbleAmt 가 실제 존재하면(0 포함) 해당 금액을 반환합니다.
        - 필드 자체가 누락되면 None 을 반환하여 폴백 대상으로 처리합니다.
        - allow_currency_missing=True 이고 단일 행이면 CrcyCode 가 빈 문자열("")인 경우만
          FcurrOrdAbleAmt 가 있으면 채택합니다. CrcyCode 가 다른 통화로 설정된 행은
          후보에서 제외합니다 (COSOQ02701 요청에서 통화를 고정하므로 응답에
          CrcyCode echo 가 없을 수 있으나, 존재하면 다른 통화로 간주).
        """
        if not out_block3:
            return None

        items = out_block3 if isinstance(out_block3, list) else [out_block3]
        single_item_amt: Optional[str] = None
        for item in items:
            if not isinstance(item, dict):
                continue
            amt_raw = item.get("FcurrOrdAbleAmt")
            if amt_raw is None or amt_raw == "":
                continue  # 필드 누락 -> 실패(폴백 대상)
            item_currency = item.get("CrcyCode", "")
            if item_currency is None:
                item_currency = ""  # null -> 누락("")으로 간주
            if not isinstance(item_currency, str):
                continue  # 잘못된 통화 타입 -> 거부
            if item_currency.upper() == currency.upper():
                amt = float(amt_raw or 0)
                if amt >= 0 and math.isfinite(amt):
                    return amt  # 0도 정상 결과로 반환
            # 단일 행이면 CrcyCode 가 진짜 누락("")인 경우만 후보로 보관 (COSOQ02701 대응)
            if (
                allow_currency_missing
                and single_item_amt is None
                and len(items) == 1
                and item_currency == ""
            ):
                single_item_amt = amt_raw
        if single_item_amt is not None:
            amt = float(single_item_amt or 0)
            if amt >= 0 and math.isfinite(amt):
                return amt  # 후보도 음수·무한대 검사 적용
        return None

    def _get_cash_from_cosq02701(
        self, symbol: str, currency: str
    ) -> Optional[PurchaseAmount]:
        """
        COSOQ02701 (해외주식 예수금 조회) 1차 호출 -> 외화주문가능금액 반환.

        예수금 전용 TR이므로 BaseDt 파라미터가 없어
        COSOQ00201 의 BaseDt 관련 실패("02679" 등)를 원천 회피합니다.
        성공 시 PurchaseAmount 반환, 실패 시 None.
        """
        body = {
            "COSOQ02701InBlock1": {
                "RecCnt": 1,
                "CrcyCode": currency,
            }
        }

        try:
            resp = self._post(
                "/overseas-stock/accno",
                tr_id=TR_ID_CASH_BALANCE,
                body=body,
            )
            data = resp.json()
            rsp_cd = data.get("rsp_cd", "")

            if rsp_cd in LS_SUCCESS_RSP_CDS:
                out_block3 = data.get("COSOQ02701OutBlock3", [])
                amt = self._parse_cash_outblock3(out_block3, currency, allow_currency_missing=True)
                if amt is not None:
                    print(
                        f"[매수가능] {symbol} COSOQ02701: 외화주문가능금액=${amt:,.2f}"
                    )
                    return PurchaseAmount(orderable_cash=amt)
                print(
                    f"[매수가능] {symbol} COSOQ02701: 통화={currency} "
                    f"FcurrOrdAbleAmt 미발견 (OutBlock3={out_block3})"
                )
            else:
                print(
                    f"[매수가능] {symbol} COSOQ02701: rsp_cd={rsp_cd} "
                    f"rsp_msg={data.get('rsp_msg','')} — COSOQ00201 시도"
                )
        except (BrokerError, requests.exceptions.RequestException, ValueError) as e:
            print(f"[매수가능] {symbol} COSOQ02701 호출 실패: {str(e)[:60]} — COSOQ00201 시도")

        return None

    def _get_cash_from_cosq00201(
        self, symbol: str, currency: str, today_kst: str
    ) -> Optional[PurchaseAmount]:
        """
        COSOQ00201 (해외주식 종합잔고평가) 2차 폴백 호출 -> 외화주문가능금액 반환.

        BaseDt 가 필요하므로 today_kst 를 인자로 받습니다.
        보유 종목이 없는 계좌 등에서 rsp_cd="02679"(조회내역 없음)가 나올 수 있음.
        성공 시 PurchaseAmount 반환, 실패 시 None.
        """
        body = {
            "COSOQ00201InBlock1": {
                "RecCnt": 1,
                "BaseDt": today_kst,
                "CrcyCode": currency,
                "AstkBalTpCode": "00",
            }
        }

        try:
            resp = self._post(
                "/overseas-stock/accno", tr_id=TR_ID_BALANCE, body=body
            )
            data = resp.json()
            rsp_cd = data.get("rsp_cd", "")

            if rsp_cd in LS_SUCCESS_RSP_CDS:
                out_block3 = data.get("COSOQ00201OutBlock3", [])
                amt = self._parse_cash_outblock3(out_block3, currency)
                if amt is not None:
                    print(
                        f"[매수가능] {symbol} COSOQ00201: 외화주문가능금액=${amt:,.2f}"
                    )
                    return PurchaseAmount(orderable_cash=amt)
                print(
                    f"[매수가능] {symbol} COSOQ00201: 정상 응답이나 "
                    f"FcurrOrdAbleAmt 미발견"
                )
            else:
                print(
                    f"[매수가능] {symbol} COSOQ00201: rsp_cd={rsp_cd} "
                    f"rsp_msg={data.get('rsp_msg','')}"
                )
        except (BrokerError, requests.exceptions.RequestException, ValueError) as e:
            print(f"[매수가능] {symbol} COSOQ00201 호출 실패: {str(e)[:60]}")

        return None

    def get_purchase_amount(self, symbol: str, exchange: str) -> PurchaseAmount:
        """
        해외주식 매수가능금액을 조회합니다 -> PurchaseAmount(orderable_cash).

        1차: COSOQ02701 (해외주식 예수금 조회) OutBlock3 -> FcurrOrdAbleAmt
        2차: COSOQ00201 (해외주식 종합잔고평가) OutBlock3 -> FcurrOrdAbleAmt
        모두 실패 시 BrokerError 발생 (fallback 없음).
        """

        _, currency = convert_exchange_code(exchange)
        today_kst = get_kst_now().strftime("%Y%m%d")

        # 1차: COSOQ02701 (예수금 전용) — BaseDt 불필요
        result = self._get_cash_from_cosq02701(symbol, currency)
        if result is not None:
            return result

        # 2차: COSOQ00201 (종합잔고평가) — BaseDt 필요, "02679" 가능성 있음
        result = self._get_cash_from_cosq00201(symbol, currency, today_kst)
        if result is not None:
            return result

        raise BrokerError(
            f"매수가능금액 조회 실패: {symbol}@{exchange} "
            f"(COSOQ02701+COSOQ00201 모두 실패)"
        )
    def get_order_history(
        self,
        symbol: str,
        exchange: str,
        days: int = 30,
        verbose: bool = False,
        limit: int = 100,
    ) -> list[dict]:
        """
        해외주식 주문체결내역을 조회합니다 → list[dict].

        LS TR: COSAQ00103 (해외주식 체결내역조회)
        연속조회(tr_cont/tr_cont_key 헤더)를 통해 전체 체결 이력을 수집합니다.

        각 dict는 state.py가 기대하는 표준 필드를 포함합니다:
            ord_dt, ord_tmd, ord_datetime_kst, ord_datetime_utc,
            prdt_name, sll_buy_dvsn_cd_name, ft_ord_qty, ft_ccld_qty,
            ft_ccld_unpr3, ft_ccld_amt3, nccs_qty, prcs_stat_name,
            tr_mket_name, tr_crcy_cd, odno, ovrs_excg_cd
        """
        # 날짜 계산 (KST 기준)
        now_kst = get_kst_now()
        start_date = now_kst - timedelta(days=days)
        ord_end_dt = now_kst.strftime("%Y%m%d")
        ord_strt_dt = start_date.strftime("%Y%m%d")

        ls_exch, currency = convert_exchange_code(exchange)

        body = {
            "COSAQ00102InBlock1": {
                "RecCnt": 1,
                "QryTpCode": "1",        # 1:계좌별
                "BkseqTpCode": "2",      # 2:정순
                "OrdMktCode": ls_exch,   # 거래소코드
                "BnsTpCode": "0",        # 0:전체
                "IsuNo": symbol.upper(),
                "SrtOrdNo": 0,
                "OrdDt": "",
                "ExecYn": "2",           # 2:미체결 (체결내역은 따로?)
                "CrcyCode": currency,
                "ThdayBnsAppYn": "0",
                "LoanBalHldYn": "0",
            }
        }

        print(f"[주문이력] {symbol} 체결내역 조회 시작: {ord_strt_dt} ~ {ord_end_dt}")

        order_history: list[dict] = []
        tr_cont_key = ""
        is_first = True
        MAX_PAGES = 20
        page_count = 0

        try:
            while page_count < MAX_PAGES:
                page_count += 1
                extra_headers = {}
                if tr_cont_key:
                    extra_headers["tr_cont_key"] = tr_cont_key

                print(
                    f"[주문이력] {symbol} 페이지 {page_count} 조회 시도"
                    f"{' (연속키: ' + tr_cont_key[:8] + '...)' if tr_cont_key else ''}"
                )

                resp = self._post(
                    "/overseas-stock/accno",
                    tr_id=TR_ID_ORDER_HISTORY,
                    body=body,
                    extra_headers=extra_headers,
                )
                data = resp.json()

                rsp_cd = data.get("rsp_cd")
                if rsp_cd != "00000":
                    msg = data.get("rsp_msg", "알 수 없는 에러")
                    print(f"[주문이력] {symbol} API 오류: rsp_cd={rsp_cd} rsp_msg={msg}")
                    # 정상 케이스 → 빈 목록 반환
                    # 01900: 모의투자 미지원 TR
                    # 02679: 체결내역 없음 (실전 정상 응답)
                    if rsp_cd in ("01900", "02679"):
                        reason = "모의투자 미지원" if rsp_cd == "01900" else "체결내역 없음"
                        print(f"[주문이력] {symbol} {reason}({rsp_cd}), 빈 목록 반환")
                        return []
                    raise BrokerError(f"체결내역 조회 실패: {msg}")

                output = data.get("COSAQ00102OutBlock1", [])

                for item in output:
                    # 시간 파싱 (ord_dt + ord_tmd)
                    ord_dt = item.get("ord_dt", "")
                    ord_tmd_raw = item.get("ord_tmd", "")
                    ord_tmd = ord_tmd_raw.zfill(6) if ord_tmd_raw else ""

                    ord_datetime_kst_iso = None
                    ord_datetime_utc_iso = None
                    if ord_dt and ord_tmd:
                        try:
                            # LS quirk: 해외주식 체결내역(ord_dt)은 미국(ET) 영업일.
                            # 상태 체인(last_updated)은 이 규칙을 유지해야 하므로
                            # 표시용 보정만 별도 수행 → ord_datetime_utc 미변경.
                            kst_dt = datetime.strptime(
                                ord_dt + ord_tmd, "%Y%m%d%H%M%S"
                            )
                            kst_dt = kst_dt.replace(tzinfo=ZoneInfo("Asia/Seoul"))
                            ord_datetime_kst_iso = kst_dt.isoformat()
                            ord_datetime_utc_iso = kst_dt.astimezone(
                                ZoneInfo("UTC")
                            ).isoformat()
                        except Exception as e:
                            print(
                                f"[주문이력] {symbol} 시간 파싱 실패: "
                                f"ord_dt={ord_dt} ord_tmd={ord_tmd_raw} ({e})"
                            )

                    # LS 응답 필드명 → 표준 필드명 매핑
                    row = {
                        "ord_dt": ord_dt,
                        "ord_tmd": ord_tmd_raw,
                        "ord_datetime_kst": ord_datetime_kst_iso,
                        "ord_datetime_utc": ord_datetime_utc_iso,
                        "prdt_name": item.get("prdt_name", ""),
                        "sll_buy_dvsn_cd_name": (
                            "매수" if item.get("sll_buy_dvsn_cd_name") == "02"
                            else "매도" if item.get("sll_buy_dvsn_cd_name") == "01"
                            else item.get("sll_buy_dvsn_cd_name", "")
                        ),
                        "ft_ccld_qty": item.get("ft_ccld_qty", "0"),
                        "ft_ccld_unpr3": item.get("ft_ccld_unpr3", "0"),
                        "ft_ccld_amt3": item.get("ft_ccld_amt3", "0"),
                        "nccs_qty": item.get("nccs_qty", "0"),
                        "prcs_stat_name": item.get("prcs_stat_name", ""),
                        "tr_mket_name": item.get("tr_mket_name", ""),
                        "tr_crcy_cd": item.get("tr_crcy_cd", ""),
                        "odno": item.get("odno", ""),
                        "ovrs_excg_cd": item.get("ovrs_excg_cd", ""),
                    }
                    # 원주문 수량 필드가 없으면 "0"을 합성하지 않고 키를 생략합니다.
                    if "ft_ord_qty" in item:
                        row["ft_ord_qty"] = item["ft_ord_qty"]
                    order_history.append(row)

                # 연속조회 여부 확인 (헤더)
                tr_cont = resp.headers.get("tr_cont", "N")
                tr_cont_key = resp.headers.get("tr_cont_key", "")

                if tr_cont != "Y" or not tr_cont_key:
                    break

            print(
                f"[주문이력] {symbol} 총 {len(order_history)}건 조회 완료"
                f" ({page_count}페이지)"
            )

            # Human-friendly 요약 (verbose 모드)
            if verbose and order_history:
                try:
                    n = int(limit) if limit and int(limit) > 0 else 100
                except Exception:
                    n = 100
                n = min(n, len(order_history))
                print(f"[주문이력 요약] {symbol} 최근 {n}건(전체 {len(order_history)}건 중, 시간순)")
                for item in select_recent_history(order_history, n):
                    ord_dt = item.get("ord_dt", "")
                    ord_tmd = (item.get("ord_tmd") or "").zfill(6)

                    # 미국 영업일 (KIS API 원본 ord_dt — 가공 없이 표시)
                    if ord_dt and len(ord_dt) == 8:
                        us_dt_str = f"{ord_dt[:4]}-{ord_dt[4:6]}-{ord_dt[6:8]}"
                    else:
                        us_dt_str = "(날짜없음)"

                    # 실제 한국 시각 (ord_dt=미국영업일 + ord_tmd=KST → 복원)
                    real_kst = None
                    if ord_dt and ord_tmd:
                        real_kst = resolve_real_kst_from_ord(ord_dt, ord_tmd)
                    if real_kst:
                        kst_str = real_kst.strftime("%Y-%m-%d %H:%M:%S") + " KST"
                    else:
                        kst_str = "(시간없음)"

                    odno = item.get("odno", "")
                    side = item.get("sll_buy_dvsn_cd_name", "")
                    qty = item.get("ft_ccld_qty", "0")
                    price = item.get("ft_ccld_unpr3", "0")
                    amt = item.get("ft_ccld_amt3", "0")

                    try:
                        price_s = f"{float(price):.2f}"
                    except Exception:
                        price_s = price
                    try:
                        amt_s = f"{float(amt):.2f}"
                    except Exception:
                        amt_s = amt

                    print(
                        f"미국영업일 {us_dt_str} | 한국시각 {kst_str} | odno={mask_odno(odno)}"
                        f" | {side} | qty={qty} | price={price_s} | amt={amt_s}"
                    )
            return order_history

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"체결내역 조회 실패: {str(e)}")

    # ══════════════════════════════════════════════════════════════════
    # 주문 API
    # ══════════════════════════════════════════════════════════════════

    def place_order(
        self,
        symbol: str,
        exchange: str,
        side: str,
        quantity: int,
        price: float,
        order_type: str,
    ) -> Optional[OrderResult]:
        """
        해외주식 주문을 실행합니다.

        LS TR: COSAT00301 (해외주식 신규주문)

        - 모의투자 미지원 주문 유형은 LIMIT으로 자동 변환합니다.
        - 모의투자 정규장 외 시간 예약주문은 보류 상태입니다.
        - DRY 모드는 DryBroker가 처리하므로, 이 메서드는 항상 LIVE로 동작합니다.

        Returns:
            OrderResult: 주문 성공 시 (주문번호, 시각, 예약여부)
        """
        # 모의투자 미지원 주문 유형 자동 변환
        if self._mode != "real" and order_type in DEMO_UNSUPPORTED_ORDER_TYPES:
            print(
                f"⚠️  모의투자 미지원 주문 유형: {order_type}"
                f" → LIMIT(지정가)으로 자동 변환합니다."
            )
            order_type = "LIMIT"

        ord_dvsn = get_ord_dvsn(order_type, side)
        # exchange는 이미 broker.exchange_code()로 변환된 API 코드("82"/"81")이므로
        # 그대로 사용합니다. convert_exchange_code()를 다시 호출하면 이중 변환됩니다.
        ls_exch = exchange

        # OrdPtnCode: 01=매도, 02=매수
        ord_ptn_code = "02" if side == "BUY" else "01"

        # 브로커 호가 단위 규칙에 맞춰 주문가를 정규화 ($1+ → 소수점 2자리 등)
        price = normalize_order_price(price)

        body = {
            "COSAT00301InBlock1": {
                "RecCnt": 1,
                "OrdPtnCode": ord_ptn_code,
                "OrgOrdNo": 0,                 # 신규주문: 0
                "OrdMktCode": ls_exch,
                "IsuNo": symbol.upper(),
                "OrdQty": int(quantity),
                "OvrsOrdPrc": float(price),
                "OrdprcPtnCode": ord_dvsn,
                "BrkTpCode": "",
            }
        }

        try:
            resp = self._post(
                "/overseas-stock/order", tr_id=TR_ID_ORDER, body=body,
                retry_network=False,
            )
            data = resp.json()

            rsp_cd = data.get("rsp_cd", "")
            rsp_msg = data.get("rsp_msg", "알 수 없는 에러")
            # LS 해외주식 주문 성공 코드 (실측):
            #   00000 = 정상, 00040 = 매수주문 완료, 00050 = 매도주문 완료(추정)
            #   (2026-11-03 preflight 실측: rsp_cd=00040 + "매수 주문이 완료되었습니다" + 실제 주문 접수됨)
            if rsp_cd not in ("00000", "00040", "00050"):
                raise OrderNotAcceptedError(f"주문 실패 (응답코드: {rsp_cd}): {rsp_msg}")

            # 성공 응답의 주문번호: OutBlock2(결과) 우선, OutBlock1(에코) 폴백
            output = data.get("COSAT00301OutBlock2", {}) or data.get("COSAT00301OutBlock1", {})
            order_id = output.get("OrdNo", "") or output.get("ODNO", "")

            print("\n========== [LIVE 모드] 주문 성공 ==========")
            print(f"종목 코드: {symbol}")
            print(f"주문번호: {mask_odno(order_id)}")
            print(f"주문수량: {quantity}주")
            print(f"주문가격: ${price}")
            print("==========================================\n")

            return OrderResult(
                order_id=order_id,
                order_time=get_kst_now().strftime("%Y%m%d%H%M%S"),
                is_reservation=False,
            )

        except requests.exceptions.RequestException as e:
            raise OrderError(f"주문 실행 실패: {str(e)}")

    def cancel_order(
        self,
        odno: str,
        symbol: str | None = None,
        exchange: str | None = None,
    ) -> None:
        """
        LS 해외주식 주문을 취소합니다.

        TR: COSAT00301 (미국시장주문) + OrdPtnCode="08" (취소주문).
        OrgOrdNo에 원주문번호를 지정합니다 (취소 시 필수).

        근거: ~/ls-openapi-tr-guides.json [해외주식] 주문 카탈로그
          - COSAT00301 OrdPtnCode: 01=매도 / 02=매수 / 08=취소
          - OrgOrdNo: "취소주문인 경우만 필수 입력"
          - COSMT00300은 "해외증권 매도상환주문"으로 취소와 무관 (사용 금지)
          - COSAT00311은 정정(07) 전용, COSAT00400은 예약주문 등록·취소 전용

        - 성공 rsp_cd → None 반환 (취소 접수)
        - 명시적 거부 rsp_cd → OrderNotAcceptedError (취소 미접수 확정)
        - 네트워크 오류 → OrderError (취소 여부 불확실)
        """
        odno = str(odno).strip() if odno else ""
        if not odno:
            raise OrderNotAcceptedError("취소할 주문번호가 비어있습니다")

        # 취소 요청에는 종목(IsuNo)·거래소(OrdMktCode)가 필요하므로 둘 다 요구합니다.
        # (P2-3: 빈 값 전송 방지) 1-arg 호출자와의 호환을 위해 TypeError로 알려주면
        # preflight의 except TypeError 폴백이 symbol·exchange과 함께 재시도합니다.
        if not symbol or not exchange:
            raise TypeError(
                "LS cancel_order에는 symbol과 exchange이 필요합니다 "
                f"(odno={mask_odno(odno)})"
            )

        ls_exch = self.exchange_code(exchange)

        try:
            org_ord_no = int(odno)
        except (ValueError, TypeError):
            raise OrderNotAcceptedError(
                f"취소할 주문번호가 숫자가 아닙니다: odno={mask_odno(odno)}"
            )

        body = {
            "COSAT00301InBlock1": {
                "RecCnt": 1,
                "OrdPtnCode": "08",       # 08 = 취소주문
                "OrgOrdNo": org_ord_no,    # 취소 대상 원주문번호 (필수)
                "OrdMktCode": ls_exch,
                "IsuNo": (symbol or "").upper(),
                "OrdQty": 0,
                "OvrsOrdPrc": 0.0,
                "OrdprcPtnCode": "00",
                "BrkTpCode": "",
            }
        }

        try:
            resp = self._post(
                "/overseas-stock/order",
                tr_id=TR_ID_ORDER,
                body=body,
                retry_network=False,
            )
            data = resp.json()

            rsp_cd = data.get("rsp_cd", "")
            rsp_msg = data.get("rsp_msg", "알 수 없는 에러")

            # LS 해외주식 취소 성공 코드 (실측):
            #   00156 = 취소주문 완료 (2026-11-03 실측: "취소주문이 완료되었습니다")
            #   00000 = 정상 (공통 성공 코드, 실측 미확인이나 관용적으로 포함)
            if rsp_cd in ("00000", "00156"):
                print(f"[LS] 주문 취소 성공: odno={mask_odno(odno)}")
                return None

            raise OrderNotAcceptedError(
                f"LS 주문 취소 실패 (응답코드: {rsp_cd}): {rsp_msg}"
            )

        except requests.exceptions.RequestException as e:
            raise OrderError(
                f"LS 주문 취소 실패 (취소 여부 불확실): {str(e)}"
            )

    # ══════════════════════════════════════════════════════════════════
    # 유틸리티
    # ══════════════════════════════════════════════════════════════════

    def exchange_code(self, user_code: str) -> str:
        """사용자 거래소 코드 → API 거래소 코드 변환 (예: 'NAS' → '82')."""
        return get_api_exchange_code(user_code)

    def close(self):
        """HTTP 세션을 종료합니다."""
        self._session.close()
