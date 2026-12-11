"""
KISBroker — 한국투자증권 Broker 구현체.

기존 src/trader.py의 모든 API 호출을 Broker 인터페이스로 통합.
- session, trade_mode, ReservationOrderRequired를 내부화
- 조회 API는 dataclass 반환 (StockPrice, StockQuotation, Balance, PurchaseAmount)
- 주문 API는 예약주문을 내부 처리하고 OrderResult 반환
- 주문 이력은 기존 dict 형식 유지 (state.py 호환)
"""
import random
import requests
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Optional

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
from broker.kis.session import KISSession
from broker.kis.auth import get_access_token
from broker.kis.exchange import convert_exchange_code, get_api_exchange_code
from broker.kis.order_types import (
    get_ord_dvsn,
    select_tr_id,
    get_reservation_tr_id,
    TR_ID_PRICE_DETAIL,
    TR_ID_QUOTATION,
    TR_ID_DAILY_CLOSE,
    TR_ID_BALANCE,
    TR_ID_PURCHASE_AMOUNT,
    TR_ID_ORDER_HISTORY,
    TR_ID_BUY_ORDER,
    TR_ID_SELL_ORDER,
    DEMO_UNSUPPORTED_ORDER_TYPES,
)
from broker.kis.market_hours import (
    is_kst_regular_market,
    is_kst_reserve_window,
    mask_account_no,
)
from config import KIS_MODE, KIS_ACCOUNT_NO, ACNT_PRDT_CD


class KISBroker(Broker):
    """
    한국투자증권 API Broker 구현체.

    사용법:
        broker = KISBroker()
        price = broker.get_stock_price("TQQQ", "NAS")
        result = broker.place_order("TQQQ", "NASD", "BUY", 10, 50.0, "LOC")

    DRY 모드는 DryBroker 래퍼로 처리 — KISBroker 자체는 항상 LIVE로 동작.
    """

    provides_daily_candle_dates = True   # 일봉 응답의 xymd(YYYYMMDD)를 세션 날짜로 제공

    def __init__(self):
        self._session = KISSession()
        self._mode = KIS_MODE
        self._account_no = KIS_ACCOUNT_NO
        self._acnt_prdt_cd = ACNT_PRDT_CD

    @property
    def name(self) -> str:
        return "kis"

    # ═══════════════════════════════════════════════════════════════════════
    # 내부 유틸리티
    # ═══════════════════════════════════════════════════════════════════════

    def _get_token(self) -> str:
        """접근 토큰을 획득합니다 (캐싱 포함)."""
        try:
            token_data = get_access_token(session=self._session)
            return token_data["access_token"]
        except Exception as e:
            raise BrokerError(f"토큰 획득 실패: {str(e)}")

    def _request_with_rate_retry(
        self, method, path, headers=None, params=None, json=None,
        retry_network: bool = True,
    ) -> requests.Response:
        """
        requests 래퍼 — rate-limit/타임아웃 재시도 포함.

        - rate-limit(EGW00201/EGW00215, 초당 거래건수 초과): fixed-wait 후 재시도 (최대 3회)
        - 타임아웃(ConnectTimeout, ReadTimeout): 지수 백오프 + jitter 후 재시도 (최대 3회)

        항상 Response를 반환하거나 예외를 발생시킵니다.
        """
        rate_limit_wait = 0.05 if self._mode == "real" else 1.0
        MAX_RETRIES = 3
        network_retry_count = 0

        while network_retry_count <= MAX_RETRIES:
            try:
                for _ in range(MAX_RETRIES + 1):
                    resp = self._session.request(
                        method, path, headers=headers, params=params, json=json
                    )
                    try:
                        resp.raise_for_status()
                    except requests.exceptions.HTTPError:
                        try:
                            data = resp.json()
                            msg_cd = data.get("msg_cd") or data.get("message") or ""
                            msg1 = data.get("msg1", "")
                        except Exception:
                            msg_cd = ""
                            msg1 = ""

                        is_rate_limit = (
                            msg_cd in ("EGW00201", "EGW00215")
                            or "초당 거래건수" in msg1
                            or "초당 거래건수" in resp.text
                        )

                        if is_rate_limit:
                            time.sleep(rate_limit_wait)
                            continue
                        raise

                    return resp

                raise BrokerError("API 호출 실패: 초당 호출 제한 재시도 초과")

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if not retry_network:
                    raise
                network_retry_count += 1
                if network_retry_count <= MAX_RETRIES:
                    wait = min(30, 2 ** network_retry_count) * random.uniform(0.75, 1.25)
                    print(f"⏳ 타임아웃 오류 발생: {str(e)[:60]}...")
                    print(f"   {wait:.1f}초 후 재시도합니다... ({network_retry_count}/{MAX_RETRIES})")
                    time.sleep(wait)
                    continue
                raise

        # 도달 불가능 — 루프는 항상 return 또는 raise로 종료
        raise BrokerError("API 호출 실패: 재시도 한도 초과")

    def _check_account(self):
        """계좌번호 설정 여부를 검증합니다."""
        if not self._account_no:
            raise BrokerError(
                "KIS_ACCOUNT_NO가 설정되어 있지 않습니다. "
                "환경변수 또는 .env 파일에 KIS_ACCOUNT_NO를 추가하세요."
            )

    # ═══════════════════════════════════════════════════════════════════════
    # 시장 정보
    # ═══════════════════════════════════════════════════════════════════════

    def is_trading_day(self) -> bool:
        """오늘이 미국 증시 영업일인지 확인합니다 (NYSE 기준)."""
        return is_us_trading_day()

    # ═══════════════════════════════════════════════════════════════════════
    # 조회 API
    # ═══════════════════════════════════════════════════════════════════════

    def get_stock_price(self, symbol: str, exchange: str) -> StockPrice:
        """해외주식 현재가를 조회합니다 → StockPrice(open, last)."""
        access_token = self._get_token()

        path = "/uapi/overseas-price/v1/quotations/price-detail"
        headers = {
            "authorization": f"Bearer {access_token}",
            "tr_id": TR_ID_PRICE_DETAIL,
        }
        params = {
            "AUTH": "",
            "EXCD": exchange,
            "SYMB": symbol,
        }

        try:
            response = self._request_with_rate_retry(
                "GET", path, headers=headers, params=params
            )
            response.raise_for_status()
            response_data = response.json()

            if response_data.get("rt_cd") != "0":
                msg = response_data.get("msg1", "알 수 없는 에러")
                raise BrokerError(f"API 호출 실패: {msg}")

            output = response_data.get("output", {})
            return StockPrice(
                open=float(output.get("open", "0")),
                last=float(output.get("last", "0")),
            )

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"현재가 조회 실패: {str(e)}")

    def get_stock_quotation(self, symbol: str, exchange: str) -> StockQuotation:
        """해외주식 현재체결가를 조회합니다 → StockQuotation(tradable, last)."""
        access_token = self._get_token()

        path = "/uapi/overseas-price/v1/quotations/price"
        headers = {
            "authorization": f"Bearer {access_token}",
            "tr_id": TR_ID_QUOTATION,
        }
        params = {
            "AUTH": "",
            "EXCD": exchange,
            "SYMB": symbol,
        }

        try:
            response = self._request_with_rate_retry(
                "GET", path, headers=headers, params=params
            )
            response.raise_for_status()
            response_data = response.json()

            if response_data.get("rt_cd") != "0":
                msg = response_data.get("msg1", "알 수 없는 에러")
                raise BrokerError(f"API 호출 실패: {msg}")

            output = response_data.get("output", {})
            return StockQuotation(
                tradable=output.get("ordy", "N") == "Y",
                last=float(output.get("last", "0")),
            )

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"현재체결가 조회 실패: {str(e)}")

    def get_balance(self, symbol: str, exchange: str) -> Optional[Balance]:
        """
        해외주식 보유 잔고를 조회합니다 → Balance(quantity, avg_price).

        해당 종목의 잔고가 없으면 None을 반환합니다.
        """
        self._check_account()
        access_token = self._get_token()

        api_exchange_code, currency_code = convert_exchange_code(exchange)

        path = "/uapi/overseas-stock/v1/trading/inquire-balance"
        tr_id = select_tr_id(TR_ID_BALANCE, self._mode)
        headers = {
            "authorization": f"Bearer {access_token}",
            "tr_id": tr_id,
        }
        params = {
            "CANO": self._account_no,
            "ACNT_PRDT_CD": self._acnt_prdt_cd,
            "OVRS_EXCG_CD": api_exchange_code,
            "TR_CRCY_CD": currency_code,
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }

        try:
            response = self._request_with_rate_retry(
                "GET", path, headers=headers, params=params
            )
            response.raise_for_status()
            response_data = response.json()
            if not isinstance(response_data, dict):
                raise BalanceResponseError("KIS 잔고 응답 본문이 객체가 아닙니다")

            if response_data.get("rt_cd") != "0":
                msg = response_data.get("msg1", "알 수 없는 에러")
                raise BrokerError(f"API 호출 실패: {msg}")

            # 연속조회 미완료(tr_cont M/F)는 확인된 무보유/보유가 아닙니다 (페이지 추적은 후속 범위).
            if header_signal(response.headers, "tr_cont", "KIS") in ("M", "F"):
                raise BalanceResponseError(
                    "KIS 잔고 응답이 연속조회 미완료(tr_cont)입니다 — 무보유로 인정하지 않습니다"
                )
            rows = require_rows(response_data, ("output1",), "KIS")
            if not rows:
                return None
            row = find_holding_row(rows, symbol, ("ovrs_pdno",), "KIS")
            if row is None:
                return None
            return build_balance(
                row, ("ovrs_cblc_qty",), ("pchs_avg_pric",), "KIS"
            )

        except requests.exceptions.RequestException as e:
            resp_info = ""
            try:
                if hasattr(e, "response") and e.response is not None:
                    resp = e.response
                    resp_info = f" (status={resp.status_code}) response_body={resp.text}"
            except Exception:
                resp_info = ""
            raise BrokerError(f"잔고 조회 실패: {str(e)}{resp_info}")

    def get_purchase_amount(self, symbol: str, exchange: str) -> PurchaseAmount:
        """
        해외주식 매수가능금액을 조회합니다 → PurchaseAmount(orderable_cash).

        현재가를 내부적으로 조회하여 주문단가로 사용합니다.
        """
        self._check_account()
        access_token = self._get_token()

        # 현재가 조회 (단가 정보 필요)
        quotation = self.get_stock_quotation(symbol, exchange)
        current_price = quotation.last
        if current_price <= 0:
            raise BrokerError("현재가 조회 실패: 유효한 가격을 얻을 수 없습니다")

        api_exchange_code, _ = convert_exchange_code(exchange)

        path = "/uapi/overseas-stock/v1/trading/inquire-psamount"
        tr_id = select_tr_id(TR_ID_PURCHASE_AMOUNT, self._mode)
        headers = {
            "authorization": f"Bearer {access_token}",
            "tr_id": tr_id,
        }
        params = {
            "CANO": self._account_no,
            "ACNT_PRDT_CD": self._acnt_prdt_cd,
            "OVRS_EXCG_CD": api_exchange_code,
            "OVRS_ORD_UNPR": str(current_price),
            "ITEM_CD": symbol.upper(),
        }

        try:
            response = self._request_with_rate_retry(
                "GET", path, headers=headers, params=params
            )
            response.raise_for_status()
            response_data = response.json()

            if response_data.get("rt_cd") != "0":
                msg = response_data.get("msg1", "알 수 없는 에러")
                raise BrokerError(f"API 호출 실패: {msg}")

            output = response_data.get("output", {})
            if not output:
                raise BrokerError("매수가능금액 정보를 조회할 수 없습니다")

            return PurchaseAmount(
                orderable_cash=float(output.get("ord_psbl_frcr_amt", "0")),
            )

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"매수가능금액 조회 실패: {str(e)}")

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

        연속조회(tr_cont)를 통해 전체 체결 이력을 수집합니다.
        각 dict는 state.py가 기대하는 표준 필드를 포함합니다.
        """
        self._check_account()
        access_token = self._get_token()

        # 날짜 계산 (KST 기준)
        now_kst = get_kst_now()
        start_date = now_kst - timedelta(days=days)
        ord_end_dt = now_kst.strftime("%Y%m%d")
        ord_strt_dt = start_date.strftime("%Y%m%d")

        api_exchange_code, _ = convert_exchange_code(exchange)

        path = "/uapi/overseas-stock/v1/trading/inquire-ccnl"
        tr_id = select_tr_id(TR_ID_ORDER_HISTORY, self._mode)
        base_headers = {
            "authorization": f"Bearer {access_token}",
            "tr_id": tr_id,
        }
        base_params = {
            "CANO": self._account_no,
            "ACNT_PRDT_CD": self._acnt_prdt_cd,
            "PDNO": symbol.upper(),
            "ORD_STRT_DT": ord_strt_dt,
            "ORD_END_DT": ord_end_dt,
            "SLL_BUY_DVSN": "00",
            # 모의: "00"(전체). 공식 모의 허용값이며, "01"(체결만)은 체결 안 된 리버스 주문이 이력에서
            # 통째로 빠져 "이력 누락 → 신규 주문 보류"가 반복됐습니다(2026-11-20 TQQQ). 미체결 행은
            # ft_ccld_qty=0 이라 체결 정산에 반영되지 않습니다. 실전은 기존 "01" 동작을 유지합니다.
            "CCLD_NCCS_DVSN": "00" if self._mode == "demo" else "01",
            "OVRS_EXCG_CD": api_exchange_code,
            "SORT_SQN": "AS",
            "ORD_DT": "",
            "ORD_GNO_BRNO": "",
            "ODNO": "",
            "CTX_AREA_NK200": "",
            "CTX_AREA_FK200": "",
        }

        print(f"[주문이력] {symbol} 체결내역 조회 시작: ord_strt_dt={ord_strt_dt}, ord_end_dt={ord_end_dt}")

        order_history = []
        ctx_area_nk200 = ""
        ctx_area_fk200 = ""
        is_first_call = True

        try:
            while True:
                headers = dict(base_headers)
                params = dict(base_params)

                if not is_first_call:
                    headers["tr_cont"] = "N"
                    params["CTX_AREA_NK200"] = ctx_area_nk200
                    params["CTX_AREA_FK200"] = ctx_area_fk200

                print(f"[주문이력] {symbol} 체결내역 페이지 조회 시도: tr_cont={headers.get('tr_cont', '첫페이지')}")
                response = self._request_with_rate_retry(
                    "GET", path, headers=headers, params=params
                )
                response.raise_for_status()

                response_data = response.json()
                print(f"[주문이력] {symbol} 체결내역 페이지 조회 성공: {len(response_data.get('output', []))}건, tr_cont={response.headers.get('tr_cont', '')}")

                if response_data.get("rt_cd") != "0":
                    msg = response_data.get("msg1", "알 수 없는 에러")
                    print(f"[주문이력] {symbol} API 오류 상세:")
                    print(f"  rt_cd={response_data.get('rt_cd')}")
                    print(f"  msg1={msg}")
                    print(f"  tr_id={headers.get('tr_id', '')}")
                    print(f"  KIS_MODE={self._mode}")
                    print(f"  CANO={params.get('CANO', '')}")
                    print(f"  OVRS_EXCG_CD={params.get('OVRS_EXCG_CD', '')}")
                    print(f"  ORD_STRT_DT={params.get('ORD_STRT_DT', '')}~{params.get('ORD_END_DT', '')}")
                    raise BrokerError(f"API 호출 실패: {msg}")

                # 이번 페이지 체결내역 추출
                output = response_data.get("output", [])

                for item in output:
                    ord_dt = item.get("ord_dt", "")
                    ord_tmd_raw = item.get("ord_tmd", "")
                    ord_tmd = ord_tmd_raw.zfill(6) if ord_tmd_raw else ""

                    ord_datetime_kst_iso = None
                    ord_datetime_utc_iso = None
                    if ord_dt and ord_tmd:
                        try:
                            # KIS quirk: 해외주식 inquire-ccnl은 ord_dt=미국(ET) 영업일, ord_tmd=KST 시각.
                            # 상태 체인(last_updated)은 이 규칙을 그대로 유지해야 하므로 변환 방식을 바꾸지 않습니다.
                            kst_dt = datetime.strptime(ord_dt + ord_tmd, "%Y%m%d%H%M%S")
                            kst_dt = kst_dt.replace(tzinfo=ZoneInfo("Asia/Seoul"))
                            ord_datetime_kst_iso = kst_dt.isoformat()
                            ord_datetime_utc_iso = kst_dt.astimezone(ZoneInfo("UTC")).isoformat()
                        except Exception as e:
                            print(f"[주문이력] {symbol} ord_dt/ord_tmd 파싱 실패: ord_dt={ord_dt}, ord_tmd={ord_tmd_raw} ({e})")

                    row = {
                        "ord_dt": ord_dt,
                        "ord_tmd": ord_tmd_raw,
                        "ord_datetime_kst": ord_datetime_kst_iso,
                        "ord_datetime_utc": ord_datetime_utc_iso,
                        "prdt_name": item.get("prdt_name", ""),
                        "sll_buy_dvsn_cd_name": item.get("sll_buy_dvsn_cd_name", ""),
                        "ft_ccld_qty": item.get("ft_ccld_qty", "0"),
                        "ft_ccld_unpr3": item.get("ft_ccld_unpr3", "0"),
                        "ft_ccld_amt3": item.get("ft_ccld_amt3", "0"),
                        "nccs_qty": item.get("nccs_qty", "0"),
                        "prcs_stat_name": item.get("prcs_stat_name", ""),
                        "tr_mket_name": item.get("tr_mket_name", ""),
                        "tr_crcy_cd": item.get("tr_crcy_cd", ""),
                        "odno": str(int(item.get("odno", "0"))) if item.get("odno", "").isdigit() else item.get("odno", ""),
                        "ovrs_excg_cd": item.get("ovrs_excg_cd", ""),
                    }
                    # 원주문 수량은 응답에 있을 때만 보존합니다. 없으면 "0"을
                    # 합성하지 않고 키를 생략해 VERIFY가 lenient(필드 없음)로
                    # 판정하도록 합니다. (0을 합성하면 "읽을 수 없음" 실패가 됨)
                    if "ft_ord_qty" in item:
                        row["ft_ord_qty"] = item["ft_ord_qty"]
                    order_history.append(row)

                # 다음 페이지 여부 확인
                tr_cont = response.headers.get("tr_cont", "")
                if tr_cont != "M" and tr_cont != "F":
                    break

                ctx_area_nk200 = response_data.get("ctx_area_nk200", "")
                ctx_area_fk200 = response_data.get("ctx_area_fk200", "")
                is_first_call = False

            print(f"[주문이력] {symbol} 체결내역 총 {len(order_history)}건 조회 완료")

            # Human-friendly summary (optional)
            if verbose and order_history:
                try:
                    n = int(limit) if limit and int(limit) > 0 else 100
                except Exception:
                    n = 100
                n = min(n, len(order_history))

                print(f"[주문이력 요약] {symbol} 최근 {n}건(전체 {len(order_history)}건 중, 시간순) (간단 요약)")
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

                    print(f"미국영업일 {us_dt_str} | 한국시각 {kst_str} | odno={mask_odno(odno)} | {side} | qty={qty} | price={price_s} | amt={amt_s}")

            return order_history

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"주문체결내역 조회 실패: {str(e)}")

    # ═══════════════════════════════════════════════════════════════════════
    # 일봉 종가
    # ═══════════════════════════════════════════════════════════════════════

    def _fetch_daily_rows(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """일봉 원본 행을 {"date", "close"}로 정규화해 조회합니다 (응답 순서 = 최신순)."""
        access_token = self._get_token()

        path = "/uapi/overseas-price/v1/quotations/dailyprice"
        headers = {
            "authorization": f"Bearer {access_token}",
            "tr_id": TR_ID_DAILY_CLOSE,
        }
        params = {
            "AUTH": "",
            "EXCD": exchange,
            "SYMB": symbol,
            "GUBN": "0",   # 일봉
            "BYMD": "",    # 조회 기준일자 — 필수 입력(없으면 'INPUT FIELD NOT FOUND [BYMD]'), 공란이면 오늘 기준
            "MODP": "0",   # 수정주가 미반영 (필수 입력)
        }

        try:
            response = self._request_with_rate_retry(
                "GET", path, headers=headers, params=params
            )
            response.raise_for_status()
            response_data = response.json()

            if response_data.get("rt_cd") != "0":
                msg = response_data.get("msg1", "알 수 없는 에러")
                raise BrokerError(f"일자별종가 조회 실패: {msg}")

            # 일봉 목록은 output2(최신순)에 담깁니다 (output1 은 요약). 예전 형태(output)도 함께 읽습니다.
            output = response_data.get("output2") or response_data.get("output") or []
            rows = []
            for item in output:
                try:
                    close = float(item.get("clos", "0"))
                except (ValueError, TypeError):
                    continue
                if close <= 0:
                    continue
                rows.append({
                    "date": normalize_daily_candle_date(item.get("xymd")),
                    "close": close,
                })
            return rows

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"일자별종가 조회 실패: {str(e)}")

    def get_daily_closes(self, symbol: str, exchange: str, days: int = 5) -> list[float]:
        """해외주식 일자별종가를 조회합니다 → list[float] (오래된 순). TR: HHDFS76240000."""
        rows = self._fetch_daily_rows(symbol, exchange, days)
        return [row["close"] for row in reversed(rows)][-days:]

    def get_daily_candles(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """일봉을 날짜 포함으로 조회합니다 → [{"date", "close"}] (오래된 순).

        xymd(미국 영업일, YYYYMMDD)를 'YYYY-MM-DD'로 정규화합니다. 날짜를 못 읽은 행은
        date=None 으로 남겨 날짜 미제공 브로커의 기존 폴백 동작을 보존합니다.
        """
        rows = self._fetch_daily_rows(symbol, exchange, days)
        return [
            {"date": row["date"], "close": row["close"]}
            for row in reversed(rows)
        ][-days:]

    # ═══════════════════════════════════════════════════════════════════════
    # 주문 API
    # ═══════════════════════════════════════════════════════════════════════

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

        - 모의투자에서 정규장 외 시간이면 예약주문으로 자동 전환합니다.
        - 모의투자 미지원 주문 유형(LOC 등)은 LIMIT으로 자동 변환합니다.
        - DRY 모드는 DryBroker가 처리하므로, 이 메서드는 항상 LIVE로 동작합니다.

        Returns:
            OrderResult: 주문 성공 시 (주문번호, 시각, 예약여부)
        """
        self._check_account()
        access_token = self._get_token()

        # 모의투자 미지원 주문 유형 자동 변환
        if self._mode != "real" and order_type in DEMO_UNSUPPORTED_ORDER_TYPES:
            print(f"⚠️  모의투자 미지원 주문 유형: {order_type} → LIMIT(지정가)으로 자동 변환합니다.")
            order_type = "LIMIT"

        # 브로커 호가 단위 규칙에 맞춰 주문가를 정규화 ($1+ → 소수점 2자리 등)
        price = normalize_order_price(price)

        ord_dvsn = get_ord_dvsn(order_type)

        # 모의투자: 정규장 외 시간이면 예약주문으로 전환
        if self._mode != "real":
            now_kst = get_kst_now()
            if not is_kst_regular_market(now_kst):
                if not is_kst_reserve_window(now_kst):
                    raise OrderNotAcceptedError(
                        "모의투자: 예약주문 가능시간이 아닙니다 (KST 기준). "
                        "정규장 시간 또는 예약주문 가능시간에 다시 시도하세요."
                    )
                # 정규장 외이지만 예약주문 가능시간 → 예약주문으로 전환
                return self._place_reservation_order(
                    symbol, exchange, side, quantity, price
                )

        # 정규 주문 실행
        return self._place_regular_order(
            symbol, exchange, side, quantity, price, ord_dvsn, access_token
        )

    def _place_regular_order(
        self,
        symbol: str,
        exchange: str,
        side: str,
        quantity: int,
        price: float,
        ord_dvsn: str,
        access_token: str,
    ) -> OrderResult:
        """일반 주문을 실행합니다."""
        # TR_ID 결정 (실전/모의 및 매수/매도에 따라 다름)
        if side == "SELL":
            tr_id = select_tr_id(TR_ID_SELL_ORDER, self._mode)
        else:
            tr_id = select_tr_id(TR_ID_BUY_ORDER, self._mode)

        path = "/uapi/overseas-stock/v1/trading/order"
        headers = {
            "authorization": f"Bearer {access_token}",
            "tr_id": tr_id,
        }
        body = {
            "CANO": self._account_no,
            "ACNT_PRDT_CD": self._acnt_prdt_cd,
            "OVRS_EXCG_CD": exchange,
            "PDNO": symbol,
            "ORD_QTY": str(quantity),
            "OVRS_ORD_UNPR": str(price),
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": ord_dvsn,
        }

        try:
            response = self._request_with_rate_retry(
                "POST", path, headers=headers, json=body, retry_network=False
            )
            response.raise_for_status()
            response_data = response.json()

            if response_data.get("rt_cd") != "0":
                msg_cd = response_data.get("msg_cd", "")
                msg1 = response_data.get("msg1", "알 수 없는 에러")
                if msg_cd:
                    raise OrderNotAcceptedError(f"주문 실패 (응답코드: {msg_cd}): {msg1}")
                else:
                    raise OrderNotAcceptedError(f"주문 실패: {msg1}")

            output = response_data.get("output", {})
            order_id = output.get("ODNO", "")
            if order_id.isdigit():
                order_id = str(int(order_id))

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

    def _place_reservation_order(
        self,
        symbol: str,
        exchange: str,
        side: str,
        quantity: int,
        price: float,
    ) -> OrderResult:
        """예약주문을 실행합니다 (모의투자 정규장 외 시간)."""
        access_token = self._get_token()

        # ord_dv 결정: 매수→usBuy, 매도→usSell
        ord_dv = "usSell" if side == "SELL" else "usBuy"
        tr_id = get_reservation_tr_id(ord_dv, self._mode)

        path = "/uapi/overseas-stock/v1/trading/order-resv"
        headers = {
            "authorization": f"Bearer {access_token}",
            "tr_id": tr_id,
        }
        body = {
            "CANO": self._account_no,
            "ACNT_PRDT_CD": self._acnt_prdt_cd,
            "PDNO": symbol,
            "OVRS_EXCG_CD": exchange,
            "FT_ORD_QTY": str(quantity),
            "FT_ORD_UNPR3": str(price),
        }

        try:
            response = self._request_with_rate_retry(
                "POST", path, headers=headers, json=body, retry_network=False
            )
            response.raise_for_status()
            response_data = response.json()

            if response_data.get("rt_cd") != "0":
                msg_cd = response_data.get("msg_cd", "")
                msg1 = response_data.get("msg1", "알 수 없는 에러")
                if msg_cd:
                    raise OrderNotAcceptedError(f"예약주문 실패 (응답코드: {msg_cd}): {msg1}")
                else:
                    raise OrderNotAcceptedError(f"예약주문 실패: {msg1}")

            output = response_data.get("output", {})

            print("\n========== [예약주문] 접수 성공 ==========")
            print(f"종목: {symbol}  수량: {quantity}  가격: {price}")
            print(f"예약주문번호(ODNO): {mask_odno(output.get('ODNO', ''))}")
            print("========================================\n")

            # RSVN_ORD_RCIT_DT가 비어있으면 KST 오늘 날짜로 대체
            rsvn_dt = output.get("RSVN_ORD_RCIT_DT") or get_kst_now().strftime("%Y%m%d")

            return OrderResult(
                order_id=(
                    str(int(output.get("ODNO", "0")))
                    if str(output.get("ODNO", "")).isdigit()
                    else output.get("ODNO", "")
                ),
                order_time=rsvn_dt,
                is_reservation=True,
            )

        except requests.exceptions.RequestException as e:
            raise OrderError(f"예약주문 호출 실패: {str(e)}")

    # ═══════════════════════════════════════════════════════════════════════
    # 유틸리티
    # ═══════════════════════════════════════════════════════════════════════

    def exchange_code(self, user_code: str) -> str:
        """사용자 거래소 코드 → API 거래소 코드 변환 (예: 'NAS' → 'NASD')."""
        return get_api_exchange_code(user_code)

    def close(self):
        """HTTP 세션을 종료합니다."""
        self._session.close()
