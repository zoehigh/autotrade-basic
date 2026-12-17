"""
KiwoomBroker — 키움증권 Broker 구현체.

키움증권 미국주식 REST API를 Broker 인터페이스로 구현합니다.
- 모든 TR은 POST 방식 (tr_registry.py 참고)
- 인증: Authorization Bearer 헤더 + api-id 헤더
- 응답 검증: return_code == 0 (정수)
- 숫자 필드는 문자열로 반환되므로 float()/int() 변환 필요
- 모의투자(demo)도 지원 (2026.07.02부터 미국주식 모의 지원)

사용법:
    broker = KiwoomBroker()
    price = broker.get_stock_price("TQQQ", "NAS")
    result = broker.place_order("TQQQ", broker.exchange_code("NAS"), "BUY", 10, 50.0, "LOC")

DRY 모드는 DryBroker 래퍼로 처리 — KiwoomBroker 자체는 항상 LIVE로 동작.
"""
import random
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Optional

import requests

from broker.base import (
    FenceEvidence,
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
    require_rows, find_holding_row, build_balance, require_last_page,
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
from broker.kiwoom.session import KiwoomSession
from broker.kiwoom.auth import get_access_token
from broker.kiwoom.exchange import get_api_exchange_code
from broker.kiwoom.tr_registry import (
    TR_PRICE,
    TR_ORDERBOOK,
    TR_BALANCE,
    TR_HISTORY,
    TR_HISTORY_DEMO,
    TR_DEPOSIT,
    TR_BUY,
    TR_SELL,
    TR_CHART_DAILY,
)


# ── 키움증권 주문 유형 코드 매핑 ─────────────────────────────────────
# TODO: 실전 응답 확인 후 코드값 보정 필요
_KIWOOM_ORDER_TYPE_MAP = {
    "LIMIT": "00",  # 지정가
    "LOC":   "30",  # 장마감지정가
    "LOO":   "32",  # 장개시지정가
    "MOO":   "31",  # 장개시시장가
    "MOC":   "33",  # 장마감시장가
}

# 모의투자에서 지원하지 않는 주문 유형 — LIMIT으로 자동 변환
_DEMO_UNSUPPORTED_ORDER_TYPES = {"LOC", "LOO", "MOO", "MOC"}


def _parse_price(value, default: float = 0.0) -> float:
    """
    키움 가격 문자열을 float로 안전 변환합니다.

    키움 API는 가격 필드를 '부호 포함 문자열'로 반환합니다:
      - "-73.78" → 실제 가격 73.78 (앞 부호는 전일대비 등락 방향, 실제값은 절대값)
      - "+90800" → 90800
      - "" / None → 장외 시간 등 미가용 → default
    레거시 OpenAPI+의 2중 부호("--4500")도 lstrip으로 방어합니다.
    """
    if value is None:
        return default
    s = str(value).strip().replace(",", "")
    if s == "":
        return default
    s = s.lstrip("+-")
    if s == "":
        return default
    try:
        return abs(float(s))
    except ValueError:
        return default


def _is_transient_delay_error(body) -> bool:
    """
    키움 일시적 서비스 지연 오류(RC9002) 여부를 판별합니다.

    예: return_code=20 + "[2000](RC9002:모의투자 서비스가 지연되고 있습니다. 잠시후 재시도 바랍니다.)"

    판별은 return_msg 문자열 기준입니다 — return_code=20만으로는
    501724(관련자료가 없습니다) 빈 결과와 구분할 수 없습니다.
    """
    if not isinstance(body, dict):
        return False
    return_code = body.get("return_code")
    if return_code is None or return_code == 0:
        return False
    return_msg = str(body.get("return_msg") or "")
    return "RC9002" in return_msg or "지연되고" in return_msg


class KiwoomBroker(Broker):
    """
    키움증권 미국주식 REST API Broker 구현체.

    config.py의 BROKER_CONFIG["kiwoom"]에서 설정을 읽습니다.
    BROKER_MODE에 따라 실전(real) / 모의(demo) 도메인이 결정됩니다.
    """

    provides_daily_candle_dates = True   # 일봉 응답의 dt(YYYYMMDD)를 세션 날짜로 제공

    def __init__(self):
        from config import BROKER_CONFIG, BROKER_MODE, HTTP_TIMEOUT

        self._mode = BROKER_MODE  # "real" or "demo"
        self._domain = BROKER_CONFIG["domain"]
        self._app_key = BROKER_CONFIG["app_key"]
        self._app_secret = BROKER_CONFIG["app_secret"]
        self._session = KiwoomSession(self._domain, timeout=HTTP_TIMEOUT)

        # rate limit: 실전 10회/초, 모의 1회/초
        self._rate_limit_wait = 0.1 if self._mode == "real" else 1.0

    # ═══════════════════════════════════════════════════════════════════
    # 속성
    # ═══════════════════════════════════════════════════════════════════

    @property
    def name(self) -> str:
        """증권사 식별자"""
        return "kiwoom"

    # ═══════════════════════════════════════════════════════════════════
    # 내부 유틸리티
    # ═══════════════════════════════════════════════════════════════════

    def _get_token(self) -> str:
        """접근 토큰을 획득합니다 (auth.get_access_token 캐싱 포함)."""
        try:
            return get_access_token(
                domain=self._domain,
                app_key=self._app_key,
                app_secret=self._app_secret,
                timeout=self._session.timeout,
            )
        except Exception as e:
            raise BrokerError(f"키움 토큰 획득 실패: {str(e)}")

    def _check_response(self, resp: requests.Response) -> dict:
        """
        키움 공통 응답 검증: return_code == 0.

        Raises:
            BrokerError: return_code가 0이 아니거나 HTTP 오류인 경우
        """
        resp.raise_for_status()
        body = resp.json()

        return_code = body.get("return_code")
        if return_code is None or return_code != 0:
            msg = body.get("return_msg", "알 수 없는 오류")
            raise BrokerError(f"키움 API 오류 (return_code={return_code}): {msg}")

        return body

    def _request_with_rate_retry(
        self,
        tr_id: str,
        body: dict,
        token: str,
        extra_headers: dict | None = None,
        return_headers: bool = False,
        retry_network: bool = True,
        retry_transient: bool = True,
    ) -> dict | tuple[dict, requests.structures.CaseInsensitiveDict]:
        """
        키움 API 요청 래퍼 — rate-limit/타임아웃 재시도 포함.

        - rate-limit(HTTP 429 또는 return_code != 0): fixed-wait 후 재시도 (최대 3회)
        - 타임아웃(ConnectTimeout, ReadTimeout): 지수 백오프 + jitter 후 재시도 (최대 3회)
        - 일시적 서비스 지연 오류(RC9002, HTTP 200 + return_code != 0):
          rate-limit wait 후 재시도 (최대 3회). 멱등한 조회경로 전용 —
          주문 경로(place_order)는 retry_transient=False로 재시도하지 않습니다.

        기본은 dict(파싱된 JSON)를 반환합니다. return_headers=True면
        (dict, response.headers)를 반환합니다.
        """
        MAX_RETRIES = 3
        network_retry_count = 0
        transient_retry_count = 0

        while network_retry_count <= MAX_RETRIES:
            try:
                for _ in range(MAX_RETRIES + 1):
                    resp = self._session.request_with_tr(
                        tr_id, body, token, extra_headers=extra_headers
                    )
                    try:
                        resp.raise_for_status()
                    except requests.exceptions.HTTPError:
                        # rate-limit 감지 (HTTP 429 또는 응답 내 오류코드)
                        try:
                            data = resp.json()
                            return_code = data.get("return_code")
                            return_msg = data.get("return_msg", "")
                        except Exception:
                            return_code = None
                            return_msg = ""

                        is_rate_limit = (
                            resp.status_code == 429
                            or (return_code is not None and return_code != 0
                                and "초당" in return_msg)
                        )

                        if is_rate_limit:
                            time.sleep(self._rate_limit_wait)
                            continue
                        raise

                    # 일시적 서비스 지연 오류(RC9002) 재시도 — 조회경로 전용.
                    # HTTP 200 + return_code != 0은 _check_response가 즉시
                    # BrokerError를 올리므로, 검사 전에 응답을 선파싱합니다.
                    if retry_transient:
                        transient_body = None
                        try:
                            transient_body = resp.json()
                        except ValueError:
                            transient_body = None
                        if _is_transient_delay_error(transient_body):
                            transient_retry_count += 1
                            if transient_retry_count <= MAX_RETRIES:
                                print(
                                    f"⏳ 키움 일시적 지연 오류(RC9002) — "
                                    f"{self._rate_limit_wait}초 후 재시도 "
                                    f"({transient_retry_count}/{MAX_RETRIES})"
                                )
                                time.sleep(self._rate_limit_wait)
                                continue
                            # 재시도 초과 → 아래 _check_response가 기존대로 BrokerError 발생

                    data = self._check_response(resp)
                    if return_headers:
                        return data, resp.headers
                    return data

                raise BrokerError("API 호출 실패: 초당 호출 제한 재시도 초과")

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if not retry_network:
                    raise
                network_retry_count += 1
                if network_retry_count <= MAX_RETRIES:
                    wait = min(30, 2 ** network_retry_count) * random.uniform(0.75, 1.25)
                    print(f"⏳ 타임아웃/연결 오류 발생: {str(e)[:60]}...")
                    print(f"   {wait:.1f}초 후 재시도합니다... ({network_retry_count}/{MAX_RETRIES})")
                    time.sleep(wait)
                    continue
                raise

        # 도달 불가능 — 루프는 항상 return 또는 raise로 종료
        raise BrokerError("API 호출 실패: 재시도 한도 초과")

    def _normalize_order_item(self, raw: dict) -> dict:
        """
        키움 응답 필드를 state.py가 기대하는 표준 필드명으로 변환.

        TODO: 실전 응답 확인 후 키움의 실제 응답 필드명으로 매핑 보정 필요.
        현재는 KIS와 동일한 필드명을 가정 (한국 증권사 API는 유사한 필드명 사용).
        """
        ord_dt = raw.get("ord_dt", "")
        ord_tmd_raw = raw.get("ord_tmd", "")
        ord_tmd = ord_tmd_raw.zfill(6) if ord_tmd_raw else ""

        ord_datetime_kst_iso = None
        ord_datetime_utc_iso = None
        if ord_dt and ord_tmd:
            try:
                kst_dt = datetime.strptime(ord_dt + ord_tmd, "%Y%m%d%H%M%S")
                kst_dt = kst_dt.replace(tzinfo=ZoneInfo("Asia/Seoul"))
                ord_datetime_kst_iso = kst_dt.isoformat()
                ord_datetime_utc_iso = kst_dt.astimezone(ZoneInfo("UTC")).isoformat()
            except Exception:
                pass

        # 키움 실전(ust21100)의 ord_dt는 미국(ET) 영업일 → 표시용 보정.
        # (ord_dt가 실제 미국영업일이 아닌 경우, resolve_real_kst_from_ord가
        # 1970-01-01 기반 round-trip을 하지 않으므로 의미 없는 날짜가 아니면
        # ord_datetime_kst_iso(미리 보정값)와 동일값을 그대로 씁니다.)
        resolved_kst_iso = None
        if ord_dt and ord_tmd:
            try:
                resolved_kst = resolve_real_kst_from_ord(ord_dt, ord_tmd)
                if resolved_kst is not None:
                    resolved_kst_iso = resolved_kst.isoformat()
            except Exception:
                pass

        row = {
            "ord_dt": ord_dt,
            "ord_tmd": ord_tmd_raw,
            "ord_datetime_kst": ord_datetime_kst_iso,
            "ord_datetime_utc": ord_datetime_utc_iso,
            "_ord_dt_is_us_trading_date": True,
            "_resolved_kst_iso": resolved_kst_iso,
            "prdt_name": raw.get("prdt_name", ""),
            "sll_buy_dvsn_cd_name": raw.get("sll_buy_dvsn_cd_name", ""),
            "ft_ccld_qty": raw.get("ft_ccld_qty", "0"),
            # 키움 가격/금액 필드는 부호 포함 문자열 → 절대값 문자열로 정규화
            "ft_ccld_unpr3": str(_parse_price(raw.get("ft_ccld_unpr3"))),
            "ft_ccld_amt3": str(_parse_price(raw.get("ft_ccld_amt3"))),
            "nccs_qty": raw.get("nccs_qty", "0"),
            "prcs_stat_name": raw.get("prcs_stat_name", ""),
            "tr_mket_name": raw.get("tr_mket_name", ""),
            "tr_crcy_cd": raw.get("tr_crcy_cd", "USD"),
            "odno": raw.get("odno", ""),
            "ovrs_excg_cd": raw.get("ovrs_excg_cd", ""),
        }
        # 원주문 수량 필드가 없으면 "0"을 합성하지 않고 키를 생략합니다.
        if "ft_ord_qty" in raw:
            row["ft_ord_qty"] = raw["ft_ord_qty"]
        return row

    def _normalize_ust21150_item(self, raw: dict, ord_dt: str = "") -> dict:
        """
        ust21150(일별 주문체결내역) 응답을 state.py 표준 필드로 변환.

        ust21150은 모의투자(mockapi)에서 ust21100(거래내역) 미지원을 대체하기 위한 TR.
        ust21150 응답에는 ord_dt가 없으므로 요청 파라미터에서 주입받아 사용.

        참고: state.py는 ft_ccld_qty > 0으로 체결 여부 판단 (prcs_stat_name 사용 안 함).
        """
        # ord_dt는 요청에서 주입 (응답에 없음)
        ord_dt = ord_dt or raw.get("ord_dt", "")
        ord_time_raw = raw.get("ord_time", "")  # HH:mm:ss
        # HHMMSS로 변환 (콜론 제거)
        ord_tmd = ord_time_raw.replace(":", "") if ord_time_raw else ""

        ord_datetime_kst_iso = None
        ord_datetime_utc_iso = None
        if ord_dt and ord_tmd:
            try:
                kst_dt = datetime.strptime(ord_dt + ord_tmd, "%Y%m%d%H%M%S")
                kst_dt = kst_dt.replace(tzinfo=ZoneInfo("Asia/Seoul"))
                ord_datetime_kst_iso = kst_dt.isoformat()
                ord_datetime_utc_iso = kst_dt.astimezone(ZoneInfo("UTC")).isoformat()
            except Exception:
                pass

        # 정산 수량은 누락/비정상 값을 0으로 대체하면 안 됩니다.
        raw_qty = raw.get("cntr_qty")
        qty_text = str(raw_qty).strip() if raw_qty is not None else ""
        if not re.fullmatch(r"[+-]?\d+(?:\.0+)?", qty_text):
            raise BrokerError("키움 주문이력 응답 구조 오류: cntr_qty_missing_or_invalid")
        cntr_qty = abs(int(qty_text.split(".", 1)[0]))

        # 체결금액 계산 (cntr_amt가 응답에 없으므로 cntr_qty × cntr_uv로 계산)
        # 실제 체결이 있으면 단가도 반드시 유효해야 정산 입력으로 인정합니다.
        raw_price = raw.get("cntr_uv")
        price_text = str(raw_price).strip() if raw_price is not None else ""
        if cntr_qty > 0 and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", price_text):
            raise BrokerError("키움 주문이력 응답 구조 오류: cntr_uv_missing_or_invalid")
        cntr_uv = _parse_price(raw_price) if price_text else 0.0
        ft_ccld_amt3 = str(cntr_qty * cntr_uv)

        # 실측 확인(2026-08-20 04:17 KST 제출 주문 → ord_dt=20260819 기록):
        # 모의(ust21150)도 ord_dt는 미국(ET) 영업일 컨벤션 → 실전(ust21100)과
        # 동일하게 resolve_real_kst_from_ord로 표시용 실제 KST를 복원합니다.
        resolved_kst_iso = None
        if ord_dt and ord_tmd:
            try:
                resolved_kst = resolve_real_kst_from_ord(ord_dt, ord_tmd)
                if resolved_kst is not None:
                    resolved_kst_iso = resolved_kst.isoformat()
            except Exception:
                pass

        row = {
            "ord_dt": ord_dt,
            "ord_tmd": ord_tmd,
            "ord_datetime_kst": ord_datetime_kst_iso,
            "ord_datetime_utc": ord_datetime_utc_iso,
            "_ord_dt_is_us_trading_date": True,
            "_resolved_kst_iso": resolved_kst_iso,
            "prdt_name": raw.get("frgn_stk_nm", ""),
            "sll_buy_dvsn_cd_name": raw.get("slby_tp_nm", ""),
            "ft_ccld_qty": str(cntr_qty),
            "ft_ccld_unpr3": str(cntr_uv),
            "ft_ccld_amt3": ft_ccld_amt3,
            "nccs_qty": raw.get("ord_remnq", "0"),
            "prcs_stat_name": raw.get("ord_stat_nm", ""),
            "ord_cntr_tp": raw.get("ord_cntr_tp", ""),
            "cncl_qty": raw.get("cncl_qty", "0"),
            "text1": raw.get("text1", ""),
            "cntr_time": raw.get("cntr_time", ""),
            "tr_mket_name": raw.get("stex_nm", ""),
            "tr_crcy_cd": raw.get("crnc_code", "USD"),
            "odno": raw.get("ord_no", ""),
            "ovrs_excg_cd": "",  # ust21150에 없음
        }
        # 원주문 수량 필드가 없으면 "0"을 합성하지 않고 키를 생략합니다.
        if "ord_qty" in raw or "ft_ord_qty" in raw:
            row["ft_ord_qty"] = raw.get("ord_qty", raw.get("ft_ord_qty"))
        return row

    # ═══════════════════════════════════════════════════════════════════
    # 시장 정보
    # ═══════════════════════════════════════════════════════════════════

    def is_trading_day(self) -> bool:
        """오늘이 미국 증시 영업일인지 확인합니다 (NYSE 기준)."""
        return is_us_trading_day()

    # ═══════════════════════════════════════════════════════════════════
    # 조회 API
    # ═══════════════════════════════════════════════════════════════════

    def get_stock_price(self, symbol: str, exchange: str) -> StockPrice:
        """
        해외주식 현재가를 조회합니다 → StockPrice(open, last).

        TR: usa20100 (현재가)
        키움은 가격을 '부호 포함 문자열'로 반환하므로 _parse_price()로 변환합니다.
        장외 시간에는 open_pric이 빈 문자열로 올 수 있습니다.
        """
        token = self._get_token()
        api_exch = get_api_exchange_code(exchange)

        body = {
            "stk_cd": symbol.upper(),
            "stex_tp": api_exch,
        }

        try:
            data = self._request_with_rate_retry(TR_PRICE, body, token)
            # 키움 응답은 flat 구조(output 중첩 없이 최상위에 필드)이므로,
            # output 키가 있으면 그 값을, 없으면 data 자체를 사용.
            output = data.get("output", data)
            return StockPrice(
                open=_parse_price(output.get("open_pric")),
                last=_parse_price(output.get("cur_prc")),
            )
        except requests.exceptions.RequestException as e:
            raise BrokerError(f"현재가 조회 실패: {str(e)}")

    def get_stock_quotation(self, symbol: str, exchange: str) -> StockQuotation:
        """
        현재가 조회 + 주문 가능 여부 → StockQuotation(tradable, last).

        TR: usa20101 (10호가)
        - cur_prc: 현재가 (부호 포함 문자열 → _parse_price()로 절대값 변환)

        참고: usa20101 응답에는 주문가능여부 전용 필드가 없음 (trd_susp_tp는 usa20100에만 존재).
        tradable은 현재 주문 결정을 제어하지 않으므로 안전 기본값 True 사용.
        주문 시도 시 API가 거부하면 그때 처리.
        """
        token = self._get_token()
        api_exch = get_api_exchange_code(exchange)

        body = {
            "stk_cd": symbol.upper(),
            "stex_tp": api_exch,
        }

        try:
            data = self._request_with_rate_retry(TR_ORDERBOOK, body, token)
            # 키움 응답은 flat 구조(output 중첩 없이 최상위에 필드)이므로,
            # output 키가 있으면 그 값을, 없으면 data 자체를 사용.
            output = data.get("output", data)
            return StockQuotation(
                tradable=True,
                last=_parse_price(output.get("cur_prc")),
            )
        except requests.exceptions.RequestException as e:
            raise BrokerError(f"호가 조회 실패: {str(e)}")

    def _fetch_daily_rows(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """일봉 원본 행을 {"date", "close"}로 정규화해 조회합니다 (응답 순서 = 최신순)."""
        token = self._get_token()
        api_exch = get_api_exchange_code(exchange)

        body = {
            "stk_cd": symbol.upper(),
            "stex_tp": api_exch,
            "strt_dt": "",
        }

        try:
            data = self._request_with_rate_retry(TR_CHART_DAILY, body, token)
            items = data.get("result_list", data.get("output", []))

            rows = []
            for item in items:
                price = _parse_price(item.get("cur_prc"))
                if price <= 0:
                    continue
                rows.append({
                    "date": normalize_daily_candle_date(item.get("dt")),
                    "close": price,
                })
            return rows

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"일봉 종가 조회 실패: {str(e)}")

    def get_daily_closes(self, symbol: str, exchange: str, days: int = 5) -> list[float]:
        """해외주식 일봉 종가를 조회합니다 → list[float] (오래된 순). TR: usa06012."""
        rows = self._fetch_daily_rows(symbol, exchange, days)
        return [row["close"] for row in reversed(rows)][-days:]

    def get_daily_candles(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """일봉을 날짜 포함으로 조회합니다 → [{"date", "close"}] (오래된 순).

        dt(YYYYMMDD)를 'YYYY-MM-DD'로 정규화합니다. 날짜를 못 읽은 행은 date=None 으로 남깁니다.
        """
        rows = self._fetch_daily_rows(symbol, exchange, days)
        return [
            {"date": row["date"], "close": row["close"]}
            for row in reversed(rows)
        ][-days:]

    def get_balance(self, symbol: str, exchange: str) -> Optional[Balance]:
        """
        해외주식 보유 잔고를 조회합니다 → Balance(quantity, avg_price).

        TR: ust21070 (잔고)
        해당 종목의 잔고가 없으면 None을 반환합니다.
        """
        token = self._get_token()
        api_exch = get_api_exchange_code(exchange)

        body = {
            "stex_tp": api_exch,
            "stk_cd": symbol.upper(),
        }

        try:
            result = self._request_with_rate_retry(
                TR_BALANCE, body, token, return_headers=True
            )
            data, headers = result if isinstance(result, tuple) else (result, None)
            # cont-yn=N 명시만 종료입니다 (Y·누락·빈 값·미확정 값은 확인 불가. 페이지 추적은 후속 범위).
            require_last_page(headers, "cont-yn", ("N",), "키움")
            # 키움 응답은 result_list 사용 (output 은 구버전 fallback). 둘 다 없으면 확인 불가.
            rows = require_rows(data, ("result_list", "output"), "키움")
            if not rows:
                return None
            row = find_holding_row(rows, symbol, ("stk_cd",), "키움")
            if row is None:
                return None
            # 매입단가 음수 표기는 거부합니다(잔고 필드에 부호가 표기용이라는 근거 없음). 선행 '+' 만 허용.
            return build_balance(
                row, ("poss_qty",), ("frgn_stk_book_uv",), "키움"
            )

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"잔고 조회 실패: {str(e)}")

    def get_purchase_amount(self, symbol: str, exchange: str) -> PurchaseAmount:
        """
        주문 가능 금액을 조회합니다 → PurchaseAmount(orderable_cash).

        TR: ust21110 (예수금)
        계좌의 외화(USD) 주문가능금액을 반환합니다.
        응답 result_list[].fc_ord_alowa 필드 사용.

        주의: 모의투자 응답에 여러 통화(CNY, USD 등)가 포함될 수 있으므로,
        crnc_code="USD"인 항목을 반드시 찾아야 합니다.
        USD 항목이 없으면(미국주식 미거래 계좌 등) 0.0 반환.
        """
        token = self._get_token()

        body = {}

        try:
            data = self._request_with_rate_retry(TR_DEPOSIT, body, token)
            # 키움 예수금 TR 응답: result_list (output이 아님).
            # 모의투자에서는 result_list가 빈 리스트일 수 있음 (해당조회내역 없음).
            result_list = data.get("result_list", [])
            if not result_list:
                # 모의투자 등에서 외화 예수금 데이터가 없는 경우 0 반환
                return PurchaseAmount(orderable_cash=0.0)

            # result_list에서 USD 통화 항목을 찾습니다.
            # 모의투자에서는 CNY(중국위안화), USD(미국달러) 등 여러 통화가 반환될 수 있으며,
            # 첫 번째 항목이 항상 USD인 것은 아닙니다.
            usd_item = None
            if isinstance(result_list, list):
                for item in result_list:
                    if isinstance(item, dict) and item.get("crnc_code") == "USD":
                        usd_item = item
                        break
            else:
                # result_list가 단일 dict인 경우 (방어적 처리)
                usd_item = result_list if isinstance(result_list, dict) else None

            if usd_item is None:
                # USD 항목이 없으면 0 반환 (미국주식 거래 불가)
                return PurchaseAmount(orderable_cash=0.0)

            return PurchaseAmount(
                orderable_cash=_parse_price(usd_item.get("fc_ord_alowa")),
            )

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"매수가능금액 조회 실패: {str(e)}")

    @staticmethod
    def _is_confirmed_no_history_error(error: Exception) -> bool:
        """Return true only for Kiwoom's documented no-records response."""
        message = str(error)
        return bool(
            re.search(r"\[501724\]\s*관련자료가 없습니다(?:$|[\s.!])", message)
        )

    @staticmethod
    def _order_history_error_kind(error: Exception) -> str:
        """Summarize an API failure without logging its free-form response text."""
        message = str(error)
        details = [type(error).__name__]
        for safe_kind in (
            "cntr_qty_missing_or_invalid",
            "cntr_uv_missing_or_invalid",
            "result_list_missing_or_malformed",
            "result_row_not_object",
            "body_not_object",
        ):
            if safe_kind in message:
                details.append(safe_kind)
                break
        if "연속조회 실패" in message:
            details.append("continuation_incomplete")
        return_code = re.search(r"return_code=(\d+)", message)
        response_code = re.search(r"\[(\d{4,6})\]", message)
        if return_code:
            details.append(f"return_code={return_code.group(1)}")
        if response_code:
            details.append(f"response_code={response_code.group(1)}")
        return ",".join(details)

    @staticmethod
    def _require_history_rows(data, *, list_keys: tuple[str, ...]) -> list[dict]:
        """Reject malformed successful payloads instead of interpreting them as empty."""
        if not isinstance(data, dict):
            raise BrokerError("키움 주문이력 응답 구조 오류: body_not_object")
        key = next((candidate for candidate in list_keys if candidate in data), None)
        if key is None or not isinstance(data[key], list):
            raise BrokerError("키움 주문이력 응답 구조 오류: result_list_missing_or_malformed")
        rows = data[key]
        if any(not isinstance(row, dict) for row in rows):
            raise BrokerError("키움 주문이력 응답 구조 오류: result_row_not_object")
        return rows

    def get_fence_evidence(self, symbol, exchange, days=30, since="", verbose=False):
        """원장 미체결(ust21050) → 이력(ust21150, 불완전하면 예외). 모의에서만 확인한 경로입니다.

        미체결을 **먼저** 읽습니다. 조회 사이에 체결된 주문이 양쪽 모두에서 빠지지 않게 합니다.
        """
        if self._mode != "demo" or not since:
            rows = self.get_order_history(symbol, exchange, days=days, verbose=verbose)
            return FenceEvidence(rows=rows, reason="키움 fence 근거는 모의투자만 확인됨")
        open_rows, open_error = [], ""
        try:
            open_rows = self._fetch_unfilled_rows(since)
        except (BrokerError, requests.exceptions.RequestException) as error:
            open_error = f"미체결 조회 실패: {self._order_history_error_kind(error)}"
        rows = self.get_order_history(symbol, exchange, days=days, verbose=verbose)
        return FenceEvidence(
            rows=rows, open_rows=open_rows, history_complete=True,
            open_verified=not open_error, reason=open_error,
        )

    def _fetch_unfilled_rows(self, since: str) -> list[dict]:
        """`since`(YYYY-MM-DD)부터 오늘까지 ust21050 의 잔량 있는 주문. 하나라도 불완전하면 예외.

        종목 필터를 서버에 맡기지 않습니다 (형식이 다르면 빈 결과가 되어 미체결을 놓칩니다).
        다른 종목의 미체결도 보류 사유가 됩니다.
        """
        token = self._get_token()
        day = datetime.strptime(since, "%Y-%m-%d").date()
        end = get_kst_now().date()
        open_rows = []
        while day <= end:
            ymd = day.strftime("%Y%m%d")
            body = {"ord_dt": ymd, "slby_tp": "0", "stex_tp": "", "stk_cd": ""}
            cont_yn, next_key, seen = "N", "", set()
            for _ in range(50):
                # "행 없음"은 return_code=0 + 빈 result_list 로만 인정합니다. 이력 TR 의
                # 501724 예외는 ust21050 에서 확인한 적이 없어 오류로 둡니다.
                data, headers = self._request_with_rate_retry(
                    "ust21050", body, token,
                    extra_headers={"cont-yn": cont_yn, "next-key": next_key},
                    return_headers=True,
                )
                for row in self._require_history_rows(data, list_keys=("result_list",)):
                    remaining = str(row.get("ord_remnq", "")).strip()
                    if not re.fullmatch(r"\d+(?:\.0+)?", remaining):
                        raise BrokerError("키움 미체결 응답 구조 오류: ord_remnq")
                    if float(remaining) > 0:
                        open_rows.append({
                            "ord_dt": ymd,
                            "ord_tmd": "",
                            "nccs_qty": remaining,
                            "odno": row.get("ord_no", ""),
                        })
                cont_yn = str(headers.get("cont-yn") or "").strip().upper()
                next_key = str(headers.get("next-key") or "").strip()
                if cont_yn == "N":
                    break
                if cont_yn != "Y" or not next_key or next_key in seen:
                    raise BrokerError("키움 미체결 연속조회 실패")
                seen.add(next_key)
                time.sleep(self._rate_limit_wait)
            else:
                raise BrokerError("키움 미체결 연속조회 실패: 페이지 상한 초과")
            # 날짜 사이와 뒤따르는 이력 조회 사이에도 간격을 둡니다.
            time.sleep(self._rate_limit_wait)
            day += timedelta(days=1)
        return open_rows

    def get_order_history(
        self,
        symbol: str,
        exchange: str,
        days: int = 30,
        verbose: bool = False,
        limit: int = 100,
    ) -> list[dict]:
        """
        해외주식 주문 체결 내역을 조회합니다 → list[dict].

        TR:
        - 실전: ust21100 (거래내역)
        - 모의: ust21150 (일별 주문체결내역 — ust21100/ust21180 미지원 대안)

        각 dict는 state.py가 기대하는 표준 필드를 포함합니다:
            ord_dt, ord_tmd, ord_datetime_kst, ord_datetime_utc,
            prdt_name, sll_buy_dvsn_cd_name, ft_ord_qty, ft_ccld_qty,
            ft_ccld_unpr3, ft_ccld_amt3, nccs_qty, prcs_stat_name,
            tr_mket_name, tr_crcy_cd, odno, ovrs_excg_cd

        실전 ust21100은 응답 Header의 cont-yn/next-key로 연속조회합니다.
        # 참고: 모의투자(mockapi.kiwoom.com)에서는 거래내역 TR(ust21100)과
        # 기간별 주문내역 TR(ust21180)이 "해당업무가 제공되지 않습니다" 오류로 지원되지 않음.
        # 실전(api.kiwoom.com)에서만 동작.
        # 모의투자에서는 ust21150(일별 주문체결내역)을 사용.
        """
        token = self._get_token()

        # 날짜 계산 (KST 기준)
        now_kst = get_kst_now()
        start_date = now_kst - timedelta(days=days)
        ord_end_dt = now_kst.strftime("%Y%m%d")
        ord_strt_dt = start_date.strftime("%Y%m%d")

        api_exch = get_api_exchange_code(exchange)

        is_demo = (self._mode == "demo")

        order_history = []

        if is_demo:
            # 모의투자: ust21150(일별 주문체결내역) — ust21100/ust21180 미지원 대안
            # ust21150는 일별 조회이므로 days 범위를 순회하며 각 날짜별로 조회 후 합침
            tr_id = TR_HISTORY_DEMO
            from datetime import timedelta as _td
            date_list = []
            cur = start_date
            while cur <= now_kst:
                date_list.append(cur.strftime("%Y%m%d"))
                cur = cur + _td(days=1)

            print(f"[주문이력] {symbol} 체결내역 조회(ust21150, 모의투자): {ord_strt_dt}~{ord_end_dt} ({len(date_list)}일)")

            for dt in date_list:
                body = {
                    "ord_dt": dt,
                    "query_tp": "1",   # 주문순
                    "slby_tp": "0",    # 전체 (매도+매수)
                    "stk_cd": symbol.upper(),
                    "stex_tp": api_exch,
                }
                cont_yn = "N"
                next_key = ""
                seen_next_keys = set()
                page_no = 1
                try:
                    while True:
                        data, response_headers = self._request_with_rate_retry(
                            tr_id, body, token,
                            extra_headers={"cont-yn": cont_yn, "next-key": next_key},
                            return_headers=True,
                        )
                        raw_items = self._require_history_rows(data, list_keys=("result_list",))
                        for item in raw_items:
                            normalized = self._normalize_ust21150_item(item, ord_dt=dt)
                            order_history.append(normalized)

                        response_cont_yn = str(response_headers.get("cont-yn") or "").strip().upper()
                        response_next_key = str(response_headers.get("next-key") or "").strip()
                        if response_cont_yn not in {"Y", "N"}:
                            raise BrokerError("키움 주문체결내역 연속조회 실패: cont-yn 누락 또는 형식 오류")
                        if response_cont_yn == "N":
                            if not raw_items and page_no == 1:
                                print(f"  [정보] {dt} 체결내역 없음 (빈 결과)")
                            break
                        if not response_next_key or response_next_key in seen_next_keys:
                            raise BrokerError("키움 주문체결내역 연속조회 실패: next-key 누락 또는 반복")
                        seen_next_keys.add(response_next_key)
                        cont_yn, next_key = response_cont_yn, response_next_key
                        page_no += 1
                        if page_no > 50:
                            raise BrokerError("키움 주문체결내역 연속조회 실패: 페이지 상한 초과")
                        time.sleep(self._rate_limit_wait)
                except BrokerError as e:
                    if self._is_confirmed_no_history_error(e) and page_no == 1:
                        print(f"  [정보] {dt} 체결내역 없음 (API: 501724 관련자료 없음)")
                    else:
                        error_kind = self._order_history_error_kind(e)
                        print(
                            f"[주문이력] {symbol} 조회일 {dt} 페이지 {page_no} 실패 "
                            f"(failure_type={error_kind}) — 부분 이력을 반환하지 않습니다"
                        )
                        raise BrokerError(
                            f"{symbol} 주문이력 조회 실패 (date={dt}, page={page_no}, failure_type={error_kind})"
                        ) from None
                except requests.exceptions.RequestException as e:
                    error_kind = self._order_history_error_kind(e)
                    print(
                        f"[주문이력] {symbol} 조회일 {dt} 페이지 {page_no} 실패 "
                        f"(failure_type={error_kind}) — 부분 이력을 반환하지 않습니다"
                    )
                    raise BrokerError(
                        f"{symbol} 주문이력 조회 실패 (date={dt}, page={page_no}, failure_type={error_kind})"
                    ) from None
                except Exception as e:
                    error_kind = self._order_history_error_kind(e)
                    print(
                        f"[주문이력] {symbol} 조회일 {dt} 페이지 {page_no} 실패 "
                        f"(failure_type={error_kind}) — 부분 이력을 반환하지 않습니다"
                    )
                    raise BrokerError(
                        f"{symbol} 주문이력 조회 실패 (date={dt}, page={page_no}, failure_type={error_kind})"
                    ) from None
                time.sleep(self._rate_limit_wait)  # 모의투자 1회/초 rate-limit

            print(f"[주문이력] {symbol} 체결내역 총 {len(order_history)}건 조회 완료")
        else:
            # 실전: ust21100(거래내역)
            tr_id = TR_HISTORY
            body = {
                "tp": "3",                   # 구분: 매매 (ust21100 필수 — 공식 문서는 선택이나 실서버 강제)
                "krw_repl_skip_yn": "Y",  # 원화대용입출금제외여부: KRW 대체거래 제외 (미국주식은 KRW 대체거래 없음, ust21100 필수 — 공식 문서는 선택이나 실서버 강제)
                "stk_cd": symbol.upper(),
                "stex_tp": api_exch,
                "strt_dt": ord_strt_dt,
                "end_dt": ord_end_dt,
            }
            print(f"[주문이력] {symbol} 체결내역 조회(ust21100, 실전): {ord_strt_dt}~{ord_end_dt}")

            try:
                cont_yn = "N"
                next_key = ""
                seen_next_keys = set()
                page_no = 1

                while True:
                    data, response_headers = self._request_with_rate_retry(
                        tr_id,
                        body,
                        token,
                        extra_headers={
                            "cont-yn": cont_yn,
                            "next-key": next_key,
                        },
                        return_headers=True,
                    )
                    raw_items = self._require_history_rows(
                        data, list_keys=("result_list", "output")
                    )
                    print(f"[주문이력] {symbol} 체결내역 페이지 {page_no} 조회 성공: {len(raw_items)}건")

                    for item in raw_items:
                        normalized = self._normalize_order_item(item)
                        order_history.append(normalized)

                    response_cont_yn = str(response_headers.get("cont-yn") or "").strip().upper()
                    response_next_key = str(response_headers.get("next-key") or "").strip()
                    if response_cont_yn not in {"Y", "N"}:
                        raise BrokerError("키움 주문체결내역 연속조회 실패: cont-yn 누락 또는 형식 오류")
                    if response_cont_yn == "N":
                        break
                    if not response_next_key:
                        raise BrokerError("키움 주문체결내역 연속조회 실패: next-key가 비어 있습니다")
                    if response_next_key in seen_next_keys:
                        raise BrokerError("키움 주문체결내역 연속조회 실패: next-key 반복 감지")

                    seen_next_keys.add(response_next_key)
                    cont_yn = response_cont_yn
                    next_key = response_next_key
                    page_no += 1
                    time.sleep(self._rate_limit_wait)

            except BrokerError as e:
                # 501724는 첫 페이지의 명시적 무자료 응답만 빈 이력으로 인정합니다.
                # 이후 페이지 오류는 앞 페이지를 받았더라도 불완전하므로 전파합니다.
                if self._is_confirmed_no_history_error(e) and page_no == 1:
                    print(f"[주문이력] {symbol} 체결내역 없음 (빈 결과: 501724)")
                    order_history = []
                else:
                    raise
            except requests.exceptions.RequestException as e:
                error_kind = self._order_history_error_kind(e)
                raise BrokerError(
                    f"{symbol} 주문이력 조회 실패 (기간조회, failure_type={error_kind})"
                ) from None

            print(f"[주문이력] {symbol} 체결내역 총 {len(order_history)}건 조회 완료")

        # Human-friendly summary (optional) — 공통 처리 (모의/실전 모두)
        if verbose and order_history:
            try:
                n = int(limit) if limit and int(limit) > 0 else 100
            except Exception:
                n = 100
            n = min(n, len(order_history))

            print(f"[주문이력 요약] {symbol} 최근 {n}건(전체 {len(order_history)}건 중, 시간순) (간단 요약)")
            for item in select_recent_history(order_history, n):
                ord_dt = item.get("ord_dt", "")
                ord_tmd = (item.get("ord_tmd") or "")

                # ord_dt 의미: 키움 실전/모의 모두 미국(ET) 영업일 (모의 실측 확인)
                is_us = item.get("_ord_dt_is_us_trading_date", False)
                if ord_dt and len(ord_dt) == 8:
                    date_header = (
                        "미국영업일" if is_us else "한국영업일"
                    )
                    date_str = f"{ord_dt[:4]}-{ord_dt[4:6]}-{ord_dt[6:8]}"
                else:
                    date_header = "거래일"
                    date_str = "(날짜없음)"

                # 실제 한국 시각
                resolved = item.get("_resolved_kst_iso")
                if resolved:
                    try:
                        kst_dt = datetime.fromisoformat(resolved)
                        kst_str = kst_dt.strftime("%Y-%m-%d %H:%M:%S") + " KST"
                    except Exception:
                        kst_str = resolved
                else:
                    kst_str = "(시간없음)"

                odno = item.get("odno", "")
                side = item.get("sll_buy_dvsn_cd_name", "")
                qty = item.get("ft_ccld_qty", "0")
                price = item.get("ft_ccld_unpr3", "0")
                amt = item.get("ft_ccld_amt3", "0")

                try:
                    price_s = f"{_parse_price(price):.2f}"
                except Exception:
                    price_s = price
                try:
                    amt_s = f"{_parse_price(amt):.2f}"
                except Exception:
                    amt_s = amt

                print(
                    f"{date_header} {date_str} | 한국시각 {kst_str} | odno={mask_odno(odno)}"
                    f" | {side} | qty={qty} | price={price_s} | amt={amt_s}"
                )

        return order_history

    # ═══════════════════════════════════════════════════════════════════
    # 주문 API
    # ═══════════════════════════════════════════════════════════════════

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
        해외주식 주문을 실행합니다 → Optional[OrderResult].

        TR: ust20000 (매수) / ust20001 (매도)

        - 모의투자 미지원 주문 유형(LOC 등)은 LIMIT으로 자동 변환합니다.
        - DRY 모드는 DryBroker가 처리하므로, 이 메서드는 항상 LIVE로 동작합니다.
        - 키움 REST API는 예약 주문을 지원하지 않습니다 (ust20000/ust20001 body에
          예약 주문 파라미터가 없고, 예약 주문 전용 TR도 없음).
          따라서 OrderResult.is_reservation은 항상 False입니다.
          예약 주문은 영웅문 HTS/모바일앱에서만 가능합니다.
        - 장 마감 후(미국 장 시간 외, ET 09:30~16:00 외) 주문 시 RC4058 오류 발생.

        exchange 규약 (KIS place_order와 동일):
          - place_order는 호출 측에서 broker.exchange_code()로 변환된 API 거래소
            코드(ND/NY/NA)를 받습니다. 여기서는 추가 변환 없이 그대로 사용합니다.
          - get_stock_price/get_balance 등 조회 API는 원본 사용자 코드(NAS/NYS/AMS)를
            받아 내부에서 변환하지만, place_order는 trading_bot/test에서 변환된 코드를
            넘기므로 중복 변환하면 "지원하지 않는 거래소 코드: ND" 에러가 발생합니다.

        Returns:
            OrderResult: 주문 성공 시 (주문번호, 시각, 예약여부=False)
        """
        token = self._get_token()

        # 모의투자 미지원 주문 유형 자동 변환
        if self._mode != "real" and order_type in _DEMO_UNSUPPORTED_ORDER_TYPES:
            print(f"⚠️  모의투자 미지원 주문 유형: {order_type} → LIMIT(지정가)으로 자동 변환합니다.")
            order_type = "LIMIT"

        # 브로커 호가 단위 규칙에 맞춰 주문가를 정규화 ($1+ → 소수점 2자리 등)
        price = normalize_order_price(price)

        ord_dvsn_cd = _KIWOOM_ORDER_TYPE_MAP.get(order_type)
        if ord_dvsn_cd is None:
            raise OrderNotAcceptedError(f"지원하지 않는 주문 유형입니다: {order_type}")

        tr_id = TR_BUY if side == "BUY" else TR_SELL
        # exchange는 이미 broker.exchange_code()로 변환된 API 코드(ND/NY/NA)이므로
        # 그대로 사용합니다. 여기서 get_api_exchange_code()를 다시 호출하면 이중 변환으로
        # ValueError가 발생합니다.
        api_exch = exchange

        body = {
            "stk_cd": symbol.upper(),
            "stex_tp": api_exch,
            "ord_qty": str(quantity),
            "ord_uv": str(price),
            "trde_tp": ord_dvsn_cd,
        }

        try:
            # retry_network=False: 주문 POST 중복접수 방지를 위해 네트워크 재시도 금지.
            # retry_transient=False: RC9002 일시지연 재시도도 주문경로에는 적용하지 않음.
            data = self._request_with_rate_retry(
                tr_id, body, token, retry_network=False, retry_transient=False
            )
            # KIWOOM API는 flat 구조 (output 래퍼 없음) + ord_no (소문자)
            # 주문시각은 KIWOOM API에서 미제공
            order_id = data.get("ord_no", "")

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

        except BrokerError as e:
            # return_code != 0 거부 응답 또는 rate-limit 재시도 초과 → 주문 미접수가 확정
            raise OrderNotAcceptedError(str(e)) from e
        except requests.exceptions.RequestException as e:
            # 네트워크 타임아웃/연결 오류 → 접수 여부 불확실
            raise OrderError(f"주문 실행 실패: {str(e)}")

    # ═══════════════════════════════════════════════════════════════════
    # 유틸리티
    # ═══════════════════════════════════════════════════════════════════

    def exchange_code(self, user_code: str) -> str:
        """사용자 거래소 코드 → API 거래소 코드 변환 (예: 'NAS' → 'ND')."""
        return get_api_exchange_code(user_code)

    def close(self):
        """HTTP 세션을 종료합니다."""
        self._session.close()
