"""
증권사 공통 인터페이스 — Broker 추상 클래스 + 공통 타입 + DryBroker

모든 증권사 어댑터는 Broker 클래스를 상속받아 구현합니다.
strategy.py와 trading_bot.py는 이 인터페이스만 의존하며,
구체적인 증권사 구현체(KISBroker, KiwoomBroker 등)를 직접 import하지 않습니다.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional

# 공개 로그용 주문번호 마스킹 (표시 전용 — 주문번호 값 자체는 바꾸지 않습니다)
from log_mask import mask_odno


# ═══════════════════════════════════════════════════════════════════════
# 반환 타입 (dataclass)
# ═══════════════════════════════════════════════════════════════════════

@dataclass
class StockPrice:
    """현재가 정보"""
    open: float
    last: float


@dataclass
class StockQuotation:
    """주문 가능 여부 + 현재가"""
    tradable: bool
    last: float


@dataclass
class Balance:
    """보유 잔고"""
    quantity: int
    avg_price: float


@dataclass
class PurchaseAmount:
    """주문 가능 금액"""
    orderable_cash: float


@dataclass
class OrderResult:
    """주문 실행 결과"""
    order_id: str            # 주문번호
    order_time: str          # 주문시각 또는 예약접수일자
    is_reservation: bool     # 예약주문 여부


# ═══════════════════════════════════════════════════════════════════════
# 예외 계층
# ═══════════════════════════════════════════════════════════════════════

class BrokerError(Exception):
    """브로커 API 오류 기본 클래스"""
    pass


class BalanceResponseError(BrokerError):
    """잔고 응답이 정상 무보유/정상 보유로 **확인되지 않을 때** 쓰는 예외.

    구조 누락·수량/평단 오류·연속조회 미완료·종목 식별 불가·의미 미확정 응답 코드가 해당합니다.
    `get_balance()` 가 이 예외 대신 None 을 반환하면 "확인된 무보유(0주)"로 오인됩니다.
    AccountFaultError 와는 별개(형제) 클래스이며, 어댑터는 AccountFaultError 를 감싸지 않습니다.
    """
    pass


class AuthError(BrokerError):
    """인증 오류"""
    pass


class AccountFaultError(BrokerError):
    """계좌 바인딩/자격 오류 — 재시도로 해결되지 않는 fail-closed 신호.

    `code`/`status`/`source` 는 비밀이 아닌 관측 정보이며, 어댑터가 공개 로그
    규칙(`_sanitize_error_text`)으로 정제해 넘깁니다. `reason` 은 계좌 오류의
    종류(예: `unavailable`, `expired`, `not_registered`, `type_mismatch`,
    `new_account_mismatch`, `transient_network`)를 담아 파이프라인이 보류 사유를
    구분할 수 있게 합니다. 계좌번호·토큰·원문 body/URL 은 담지 않습니다.
    """

    retryable = False

    def __init__(self, message, *, code: str = "", status=None, source: str = "", reason: str = "unavailable"):
        super().__init__(message)
        self.code = str(code or "")
        self.status = status
        self.source = str(source or "")
        self.reason = str(reason or "unavailable")
        self.retryable = False

    @property
    def expired(self) -> bool:
        """계좌 만료로 **문서화된** 오류일 때만 True (IGW40018 은 만료가 아님)."""
        return self.reason == "expired"


class OrderError(BrokerError):
    """주문 실행 오류"""
    pass


class OrderNotAcceptedError(OrderError):
    """
    주문이 확정적으로 접수되지 않았음이 보장되는 오류.

    adapter가 주문 요청 전에 검증 실패했거나, 브로커가 명시적 거부 응답을
    반환한 경우에만 사용합니다. 네트워크 타임아웃 등 접수 여부가 불확실한
    경우에는 이 예외를 사용하지 않습니다.
    """
    pass


# ═══════════════════════════════════════════════════════════════════════
# Broker 추상 클래스
# ═══════════════════════════════════════════════════════════════════════

@dataclass
class FenceEvidence:
    """주문 fence 해제 판정용 조회 결과.

    `history_complete` / `open_verified` 는 어댑터가 확인한 경우에만 True 입니다 (기본 False = HOLD).
    """
    rows: list = field(default_factory=list)        # 주문 이력 (get_order_history 형식)
    open_rows: list = field(default_factory=list)   # 미체결 잔량이 있는 주문
    history_complete: bool = False
    open_verified: bool = False
    reason: str = ""                                # 확인하지 못한 이유 (주문번호를 넣지 않습니다)


# 정규화 행 표식: 원본 응답의 수량 필드가 없거나 읽을 수 없어 0 으로 채웠습니다.
QTY_UNVERIFIED = "_qty_unverified"


def is_qty_text(value):
    """원본 수량 값이 0 이상의 유한한 숫자인지 (누락·빈 값을 0 으로 보지 않기 위한 확인)."""
    try:
        qty = float(str(value).replace(",", ""))
    except ValueError:
        return False
    return 0 <= qty < float("inf")


def history_open_rows(rows):
    """이력에서 미체결 잔량이 0 으로 확인되지 않는 행을 돌려줍니다 (읽을 수 없으면 포함)."""
    open_rows = []
    for row in rows:
        try:
            remaining = float(str(row.get("nccs_qty")).replace(",", ""))
        except ValueError:
            remaining = None
        if remaining != 0 or row.get(QTY_UNVERIFIED):
            open_rows.append(row)
    return open_rows


class Broker(ABC):
    """
    증권사 공통 인터페이스.

    새 증권사 추가 시 이 클래스를 상속받아 모든 추상 메서드를 구현하세요.
    구현 누락 방지를 위해 ABC를 사용합니다 — 상속 시점에 미구현 메서드가 있으면
    즉시 TypeError가 발생합니다.
    """

    # 일봉 날짜 제공 여부. True 인 브로커는 날짜를 못 얻으면 현재가 폴백 없이 종료 판정을 보류합니다.
    # 기본 구현(get_daily_closes 기반, date=None)을 쓰는 브로커는 False 로 두어 기존 동작을 유지합니다.
    provides_daily_candle_dates = False

    @property
    @abstractmethod
    def name(self) -> str:
        """증권사 식별자 (예: 'kis', 'kiwoom', 'ls')"""
        pass

    # ── 시장 정보 ──────────────────────────────────────────────────────

    @abstractmethod
    def is_trading_day(self) -> bool:
        """오늘이 미국 증시 영업일인지 확인 (NYSE 기준)."""
        pass

    # ── 조회 API (strategy.py가 호출) ──────────────────────────────────

    @abstractmethod
    def get_stock_price(self, symbol: str, exchange: str) -> StockPrice:
        """현재가 조회 → StockPrice(open, last)."""
        pass

    @abstractmethod
    def get_stock_quotation(self, symbol: str, exchange: str) -> StockQuotation:
        """주문 가능 여부 + 현재가 → StockQuotation(tradable, last)."""
        pass

    @abstractmethod
    def get_balance(self, symbol: str, exchange: str) -> Optional[Balance]:
        """보유 잔고 조회 → Balance(quantity, avg_price). 없으면 None."""
        pass

    @abstractmethod
    def get_purchase_amount(self, symbol: str, exchange: str) -> PurchaseAmount:
        """주문 가능 금액 → PurchaseAmount(orderable_cash)."""
        pass

    @abstractmethod
    def get_order_history(
        self,
        symbol: str,
        exchange: str,
        days: int = 30,
        verbose: bool = False,
        limit: int = 100,
    ) -> list[dict]:
        """
        주문 체결 내역 조회 → list[dict].

        각 dict는 다음 표준 필드를 포함해야 합니다 (state.py 호환):
            ord_dt, ord_tmd, ord_datetime_kst, ord_datetime_utc,
            prdt_name, sll_buy_dvsn_cd_name, ft_ord_qty, ft_ccld_qty,
            ft_ccld_unpr3, ft_ccld_amt3, nccs_qty, prcs_stat_name,
            tr_mket_name, tr_crcy_cd, odno, ovrs_excg_cd

        단, `ft_ord_qty`(원주문 수량)는 브로커 응답이 제공하지 않을 때 **키를
        생략**합니다. "0"을 합성하면 VERIFY 가 "필드 없음(관대)"과
        "필드 있으나 0(실패)"을 구분하지 못하기 때문입니다.
        필드가 있으면 값이 "0"이어도 그대로 전달합니다.
        """
        pass

    def get_fence_evidence(
        self,
        symbol: str,
        exchange: str,
        days: int = 30,
        since: str = "",
        verbose: bool = False,
    ) -> FenceEvidence:
        """주문 fence 해제 판정용 근거. `since` 는 fence 의 첫 세션 "YYYY-MM-DD" 입니다.

        기본 구현은 "확인 불가"입니다 — 완전성과 미체결 확인을 검증한 어댑터만 재정의합니다.
        `get_open_orders` 와 별개입니다 (그쪽을 재정의하면 잔여 주문 취소 동작이 켜집니다).
        """
        rows = self.get_order_history(symbol, exchange, days=days, verbose=verbose)
        return FenceEvidence(rows=rows, reason="이 브로커는 fence 근거 확인을 지원하지 않음")

    # 열린 주문 조회 지원 여부 — 기본 False. 지원 브로커(TOSS)만 True 로 재정의합니다.
    supports_open_orders_query = False

    def get_open_orders(
        self,
        symbol: str,
        exchange: str,
        days: int = 30,
        limit: int = 100,
    ) -> list[dict]:
        """미체결(열린) 주문만 조회합니다.

        기본 구현은 빈 리스트입니다 — CLOSED 이력만 제공하는 브로커는
        `_cancel_open_bot_orders` 가 기존 `get_order_history` 경로만 사용합니다.
        """
        print(
            f"[경고] {getattr(self, 'name', type(self).__name__)} 는 "
            f"get_open_orders 를 지원하지 않습니다 — 빈 목록을 반환합니다."
        )
        return []

    # ── 일봉 종가 ──────────────────────────────────────────────────────

    @abstractmethod
    def get_daily_closes(self, symbol: str, exchange: str, days: int = 5) -> list[float]:
        """
        최근 N거래일 일봉 종가를 조회합니다 → list[float] (오래된 순).

        Parameters:
            symbol (str): 종목 코드 (예: "TQQQ")
            exchange (str): 거래소 코드 (예: "NAS")
            days (int): 조회할 거래일 수 (기본 5)

        Returns:
            list[float]: 종가 리스트, 오래된 순. days보다 적을 수 있습니다.

        Raises:
            BrokerError: API 호출 실패 시
        """
        pass

    def get_daily_candles(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """
        최근 N거래일 일봉 캔들을 날짜 포함 조회합니다 → list[dict] (오래된 순).

        각 dict는 다음 필드를 포함합니다:
            - "date": "YYYY-MM-DD" 형식의 미국(XNYS) 세션 날짜.
              날짜를 제공하지 않는 브로커는 None을 반환합니다.
            - "close": 종가 (float)

        기본 구현은 get_daily_closes()를 사용하여 date=None으로 채웁니다.
        브로커가 세션 날짜를 제공할 수 있으면 get_daily_candles를 오버라이드하세요.

        Parameters:
            symbol (str): 종목 코드 (예: "TQQQ")
            exchange (str): 거래소 코드 (예: "NAS")
            days (int): 조회할 거래일 수 (기본 5)

        Returns:
            list[dict]: [{"date": "YYYY-MM-DD" | None, "close": float}, ...],
                        오래된 순.

        Raises:
            BrokerError: API 호출 실패 시
        """
        closes = self.get_daily_closes(symbol, exchange, days)
        return [{"date": None, "close": c} for c in closes]

    # ── 주문 API (trading_bot.py가 호출) ───────────────────────────────

    @abstractmethod
    def place_order(
        self,
        symbol: str,
        exchange: str,
        side: str,            # "BUY" | "SELL"
        quantity: int,
        price: float,
        order_type: str,      # "LOC" | "LIMIT" | "MOC" | "MOO" | "LOO"
    ) -> Optional[OrderResult]:
        """
        주문 실행. 예약주문 필요시 어댑터 내부에서 처리.

        Returns:
            OrderResult: 주문 성공 시 (주문번호, 시각, 예약여부)
            None: DRY 모드이거나 주문이 실행되지 않은 경우
        """
        pass

    # ── 유틸리티 ───────────────────────────────────────────────────────

    @abstractmethod
    def exchange_code(self, user_code: str) -> str:
        """사용자 거래소 코드 → API 거래소 코드 변환 (예: 'NAS' → 'NASD')."""
        pass

    # ── 라이프사이클 ───────────────────────────────────────────────────

    def close(self):
        """HTTP 세션 등 리소스를 정리합니다. 기본 구현은 no-op."""
        pass


# ═══════════════════════════════════════════════════════════════════════
# DryBroker (Decorator)
# ═══════════════════════════════════════════════════════════════════════

class DryBroker(Broker):
    """
    DRY 모드 데코레이터.

    조회 API는 실제 브로커에게 위임하고,
    주문 API(place_order)는 로그만 출력하고 None을 반환합니다.

    사용법:
        real_broker = KISBroker(...)
        broker = DryBroker(real_broker)   # TRADE_MODE == "DRY"일 때
    """

    def __init__(self, real: Broker):
        self._real = real

    @property
    def name(self) -> str:
        return self._real.name

    @property
    def provides_daily_candle_dates(self) -> bool:
        """일봉 날짜 제공 여부도 실제 브로커에 위임 (DRY/LIVE 종료 판정 일관성)."""
        return getattr(self._real, "provides_daily_candle_dates", False)

    # ── 시장 정보: 실제 브로커에 위임 ──
    def is_trading_day(self) -> bool:
        return self._real.is_trading_day()

    # ── 조회 API: 실제 브로커에 위임 ──
    def get_stock_price(self, symbol: str, exchange: str) -> StockPrice:
        return self._real.get_stock_price(symbol, exchange)

    def get_stock_quotation(self, symbol: str, exchange: str) -> StockQuotation:
        return self._real.get_stock_quotation(symbol, exchange)

    def get_balance(self, symbol: str, exchange: str) -> Optional[Balance]:
        return self._real.get_balance(symbol, exchange)

    def get_purchase_amount(self, symbol: str, exchange: str) -> PurchaseAmount:
        return self._real.get_purchase_amount(symbol, exchange)

    def get_order_history(
        self, symbol: str, exchange: str,
        days: int = 30, verbose: bool = False, limit: int = 100,
    ) -> list[dict]:
        return self._real.get_order_history(symbol, exchange, days, verbose, limit)

    def get_fence_evidence(
        self, symbol: str, exchange: str,
        days: int = 30, since: str = "", verbose: bool = False,
    ) -> FenceEvidence:
        return self._real.get_fence_evidence(
            symbol, exchange, days=days, since=since, verbose=verbose
        )

    def get_open_orders(
        self, symbol: str, exchange: str, days: int = 30, limit: int = 100,
    ) -> list[dict]:
        target = getattr(self._real, "get_open_orders", None)
        if callable(target):
            return target(symbol, exchange, days=days, limit=limit)
        return []

    # ── 일봉 종가: 실제 브로커에 위임 ──
    def get_daily_closes(
        self, symbol: str, exchange: str, days: int = 5,
    ) -> list[float]:
        return self._real.get_daily_closes(symbol, exchange, days)

    def get_daily_candles(
        self, symbol: str, exchange: str, days: int = 5,
    ) -> list[dict]:
        return self._real.get_daily_candles(symbol, exchange, days)

    # ── 주문 API: 로그만 출력 ──
    def place_order(
        self, symbol: str, exchange: str,
        side: str, quantity: int, price: float, order_type: str,
    ) -> Optional[OrderResult]:
        print("\n========== [DRY 모드] 주문 정보 ==========")
        print(f"종목 코드: {symbol}")
        print(f"거래소: {exchange}")
        print(f"매수/매도: {side}")
        print(f"주문 유형: {order_type}")
        print(f"주문 수량: {quantity}주")
        print(f"주문 가격: ${price}")
        print("실제 주문은 실행되지 않았습니다.")
        print("=========================================\n")
        return None

    # ── 주문 취소: DRY 모드는 로그만 출력 (실제 취소 없음) ──
    def cancel_order(
        self, odno: str, symbol: str | None = None, exchange: str | None = None,
    ) -> None:
        print(f"[DRY 모드] 주문 취소 무시: odno={mask_odno(odno)}")

    # ── 유틸리티: 실제 브로커에 위임 ──
    def exchange_code(self, user_code: str) -> str:
        return self._real.exchange_code(user_code)

    def close(self):
        self._real.close()


# ═══════════════════════════════════════════════════════════════════════
# ReadOnlyBroker (Decorator) — SETTLE / PREVIEW 단계 전용
# ═══════════════════════════════════════════════════════════════════════

class ReadOnlyBroker(Broker):
    """조회 전용 브로커 데코레이터.

    SETTLE / PREVIEW 단계는 시세·잔고·이력만 필요합니다. 이 래퍼는 모든 조회를
    실제 브로커에 위임하고, 주문 계열 API 는 **호출 즉시 예외**로 막습니다.
    실제 주문은 `pipeline_execute.execute_approved_plan()` 만 받습니다.
    """

    # 내부 브로커는 name-mangling 으로 숨깁니다 — 외부에서 `._real` 로 꺼내
    # 주문 API 를 우회하지 못하게 합니다 (기존 DryBroker 와 달리 조회 전용 보장).
    __slots__ = ("__real",)

    def __init__(self, real: Broker):
        self.__real = real

    @property
    def name(self) -> str:
        return self.__real.name

    @property
    def supports_open_orders_query(self) -> bool:
        return getattr(self.__real, "supports_open_orders_query", False)

    @property
    def provides_daily_candle_dates(self) -> bool:
        """일봉 날짜 제공 여부도 실제 브로커에 위임 (PREVIEW/EXECUTE 종료 판정 일관성)."""
        return getattr(self.__real, "provides_daily_candle_dates", False)

    def is_trading_day(self) -> bool:
        return self.__real.is_trading_day()

    def get_stock_price(self, symbol: str, exchange: str) -> StockPrice:
        return self.__real.get_stock_price(symbol, exchange)

    def get_stock_quotation(self, symbol: str, exchange: str) -> StockQuotation:
        return self.__real.get_stock_quotation(symbol, exchange)

    def get_balance(self, symbol: str, exchange: str) -> Optional[Balance]:
        return self.__real.get_balance(symbol, exchange)

    def get_purchase_amount(self, symbol: str, exchange: str) -> PurchaseAmount:
        return self.__real.get_purchase_amount(symbol, exchange)

    def get_order_history(
        self, symbol: str, exchange: str,
        days: int = 30, verbose: bool = False, limit: int = 100,
    ) -> list[dict]:
        return self.__real.get_order_history(symbol, exchange, days, verbose, limit)

    def get_fence_evidence(
        self, symbol: str, exchange: str,
        days: int = 30, since: str = "", verbose: bool = False,
    ) -> FenceEvidence:
        return self.__real.get_fence_evidence(
            symbol, exchange, days=days, since=since, verbose=verbose
        )

    def get_open_orders(
        self, symbol: str, exchange: str, days: int = 30, limit: int = 100,
    ) -> list[dict]:
        target = getattr(self.__real, "get_open_orders", None)
        if callable(target):
            return target(symbol, exchange, days=days, limit=limit)
        return []

    def get_daily_closes(
        self, symbol: str, exchange: str, days: int = 5,
    ) -> list[float]:
        return self.__real.get_daily_closes(symbol, exchange, days)

    def get_daily_candles(
        self, symbol: str, exchange: str, days: int = 5,
    ) -> list[dict]:
        return self.__real.get_daily_candles(symbol, exchange, days)

    # ── 주문 API: 전부 차단 ──
    def place_order(
        self, symbol: str, exchange: str,
        side: str, quantity: int, price: float, order_type: str,
    ) -> Optional[OrderResult]:
        raise RuntimeError(
            "ReadOnlyBroker: 이 단계에서는 주문을 실행할 수 없습니다 "
            f"(symbol={symbol}, side={side}, qty={quantity})."
        )

    def modify_order(self, *args, **kwargs):
        raise RuntimeError("ReadOnlyBroker: 이 단계에서는 주문 정정을 실행할 수 없습니다.")

    def cancel_order(self, *args, **kwargs):
        raise RuntimeError("ReadOnlyBroker: 이 단계에서는 주문 취소를 실행할 수 없습니다.")

    def exchange_code(self, user_code: str) -> str:
        return self.__real.exchange_code(user_code)

    def close(self):
        self.__real.close()
