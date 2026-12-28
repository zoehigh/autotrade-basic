"""
Broker 계약 테스트 — 모든 Broker 구현체가 인터페이스 계약을 준수하는지 검증.

각 브로커(KIS, Kiwoom)는 Mock HTTP 응답을 주입받아:
- 9개 메서드 반환 타입 (dataclass) 검증
- get_order_history 표준 필드 존재 검증
- 예외 처리 검증
"""
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone

import requests

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pytest
from broker.base import (
    StockPrice,
    StockQuotation,
    Balance,
    PurchaseAmount,
    OrderResult,
    BrokerError,
    OrderError,
    OrderNotAcceptedError,
)

# NHPLUG 자격증명이 없어도 mock 기반 계약 테스트가 실행되도록,
# 실제 키가 없을 때만 모의 자격증명을 주입합니다.
# (conftest의 자격증명 skip 로직은 collection 시점에 env를 읽으므로
#  모듈 import 시점에 주입해야 nhplug 마커 테스트가 skip되지 않습니다.)
if not os.getenv("NHPLUG_APP_KEY") and not os.getenv("NHPLUG_APP_SECRET"):
    os.environ.setdefault("NHPLUG_APP_KEY", "test_nhplug_app_key")
    os.environ.setdefault("NHPLUG_APP_SECRET", "test_nhplug_app_secret")
if not os.getenv("NHPLUG_ACCT_NO"):
    os.environ.setdefault("NHPLUG_ACCT_NO", "test_nhplug_acct_no")


# ═══════════════════════════════════════════════════════════════════════
# 공통 Mock 응답 팩토리
# ═══════════════════════════════════════════════════════════════════════

def _make_response(json_data, status_code=200, headers=None):
    """requests.Response를 흉내내는 MagicMock을 생성합니다."""
    resp = MagicMock()
    resp.json.return_value = json_data
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 400
    resp.raise_for_status = MagicMock() if resp.ok else MagicMock(
        side_effect=ConnectionError(f"HTTP {status_code}")
    )
    resp.headers = headers or _default_headers(json_data)
    return resp


def _default_headers(json_data):
    """잔고 응답 mock 은 브로커별 연속조회 **명시적 종료** 헤더를 가진다 (KIS E, LS N, 키움 cont-yn=N)."""
    if isinstance(json_data, dict):
        if "output1" in json_data:
            return {"tr_cont": "E"}
        if "COSOQ00201OutBlock4" in json_data:
            return {"tr_cont": "N"}
        if "return_code" in json_data:
            return {"cont-yn": "N"}
    return {"tr_cont": ""}


# ═══════════════════════════════════════════════════════════════════════
# BrokerContractTest — 추상 베이스
# ═══════════════════════════════════════════════════════════════════════

class BrokerContractTest:
    """
    브로커 계약 테스트 베이스 클래스.
    서브클래스는 _create_broker()를 구현하고 필요한 mock을 fixture로 설정합니다.

    계약 검증 항목:
    - 속성: name (str, non-empty)
    - 시장 정보: is_trading_day (→ bool)
    - 조회 API: get_stock_price, get_stock_quotation, get_balance,
                get_purchase_amount, get_order_history (→ dataclass / list[dict])
    - 주문 API: place_order (→ OrderResult | None)
    - 유틸리티: exchange_code (→ str)
    - 라이프사이클: close (→ no-op)
    """

    def _create_broker(self):
        """테스트할 Broker 인스턴스를 반환."""
        raise NotImplementedError

    # ── 속성 계약 ───────────────────────────────────────────────────────

    def test_name_returns_nonempty_string(self):
        broker = self._create_broker()
        assert isinstance(broker.name, str)
        assert len(broker.name) > 0

    def test_name_is_lowercase(self):
        broker = self._create_broker()
        assert broker.name == broker.name.lower()

    # ── 시장 정보 계약 ──────────────────────────────────────────────────

    def test_is_trading_day_returns_bool(self):
        broker = self._create_broker()
        result = broker.is_trading_day()
        assert isinstance(result, bool)

    # ── 조회 API 계약 ──────────────────────────────────────────────────

    def test_get_stock_price_returns_stockprice(self):
        broker = self._create_broker()
        result = broker.get_stock_price("TQQQ", "NAS")
        assert isinstance(result, StockPrice)
        assert isinstance(result.open, float)
        assert isinstance(result.last, float)

    def test_get_stock_quotation_returns_quotation(self):
        broker = self._create_broker()
        result = broker.get_stock_quotation("TQQQ", "NAS")
        assert isinstance(result, StockQuotation)
        assert isinstance(result.tradable, bool)
        assert isinstance(result.last, float)

    def test_get_balance_returns_balance_or_none(self):
        broker = self._create_broker()
        result = broker.get_balance("TQQQ", "NAS")
        if result is not None:
            assert isinstance(result, Balance)
            assert isinstance(result.quantity, int)
            assert isinstance(result.avg_price, float)

    def test_get_purchase_amount_returns_purchaseamount(self):
        broker = self._create_broker()
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert isinstance(result, PurchaseAmount)
        assert isinstance(result.orderable_cash, float)

    def test_get_order_history_returns_list_of_dicts(self):
        broker = self._create_broker()
        result = broker.get_order_history("TQQQ", "NAS")
        assert isinstance(result, list)
        if result:
            for item in result:
                assert isinstance(item, dict)

    def test_get_order_history_contains_standard_fields(self):
        """get_order_history의 각 항목은 state.py가 기대하는 표준 필드를 포함해야 합니다."""
        broker = self._create_broker()
        result = broker.get_order_history("TQQQ", "NAS")
        if not result:
            pytest.skip("Skip standard field validation: no order history.")

        standard_fields = {
            "ord_dt", "ord_tmd", "ord_datetime_kst", "ord_datetime_utc",
            "prdt_name", "sll_buy_dvsn_cd_name", "ft_ord_qty", "ft_ccld_qty",
            "ft_ccld_unpr3", "ft_ccld_amt3", "nccs_qty", "prcs_stat_name",
            "tr_mket_name", "tr_crcy_cd", "odno", "ovrs_excg_cd",
        }

        for item in result:
            missing = standard_fields - set(item.keys())
            assert not missing, (
                f"표준 필드 누락: {missing}\n"
                f"  item keys: {sorted(item.keys())}"
            )

    # ── 주문 API 계약 ──────────────────────────────────────────────────

    def test_place_order_returns_orderresult_or_none(self):
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "NASD", "BUY", 1, 50.0, "LIMIT")
        if result is not None:
            assert isinstance(result, OrderResult)
            assert isinstance(result.order_id, str)
            assert isinstance(result.order_time, str)
            assert isinstance(result.is_reservation, bool)

    # ── 유틸리티 계약 ───────────────────────────────────────────────────

    def test_exchange_code_returns_string(self):
        broker = self._create_broker()
        result = broker.exchange_code("NAS")
        assert isinstance(result, str)
        assert len(result) > 0

    # ── 라이프사이클 계약 ──────────────────────────────────────────────

    def test_close_does_not_raise(self):
        broker = self._create_broker()
        try:
            broker.close()
        except Exception as e:
            pytest.fail(f"close()가 예외를 발생시켰습니다: {e}")


# ═══════════════════════════════════════════════════════════════════════
# KISBroker 계약 테스트
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.usefixtures("_patch_kis_dependencies")
class TestKISBrokerContract(BrokerContractTest):
    """
    KISBroker 인터페이스 계약 테스트.

    KISSession.request를 mock하여 실제 API 호출 없이
    모든 Broker 계약을 검증합니다.
    """

    @pytest.fixture(autouse=True)
    def _patch_kis_dependencies(self, request):
        """
        KISBroker가 의존하는 모듈들을 patch합니다.

        - KISSession.request → mock 응답 반환
        - get_access_token → 가짜 토큰 반환
        - is_us_trading_day → True
        - KIS_MODE → "real" (예약주문 경로 회피)
        - KIS_ACCOUNT_NO, ACNT_PRDT_CD → 가짜 값
        - is_kst_regular_market → True
        - get_kst_now → 고정 시각
        """
        fixed_kst = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)

        target = "broker.kis.adapter"
        patches = [
            patch(f"{target}.KISSession"),
            patch(f"{target}.get_access_token", return_value={
                "access_token": "mock_token",
                "token_type": "Bearer",
                "expires_in": 86400,
                "access_token_token_expired": "2026-07-07 00:00:00",
            }),
            patch(f"{target}.is_us_trading_day", return_value=True),
            patch(f"{target}.KIS_MODE", "real"),
            patch(f"{target}.KIS_ACCOUNT_NO", "12345678"),
            patch(f"{target}.ACNT_PRDT_CD", "01"),
            patch(f"{target}.is_kst_regular_market", return_value=True),
            patch(f"{target}.get_kst_now", return_value=fixed_kst),
        ]

        for p in patches:
            p.start()
            request.addfinalizer(p.stop)

        # KISSession mock: 인스턴스 설정
        mock_session_cls = sys.modules[f"{target}"].KISSession
        mock_session_instance = MagicMock()
        mock_session_cls.return_value = mock_session_instance
        self._mock_session = mock_session_instance

        # 기본 응답: 모든 API가 기본적으로 성공하는 응답
        self._setup_default_responses(mock_session_instance)

    def _setup_default_responses(self, mock_session):
        """
        mock KISSession.request에 경로 기반 기본 성공 응답을 설정합니다.

        각 API 메서드는 다른 output 구조가 필요하므로 side_effect를 사용합니다:
        - price-detail(/quotations/price-detail): output=dict
        - quotation(/quotations/price): output=dict
        - balance(/inquire-balance): output1=list
        - purchase-amount(/inquire-psamount): output=dict
        - order-history(/inquire-ccnl): output=list
        - order(/trading/order): output=dict
        """
        def _side_effect(method, path, *args, **kwargs):
            if "price-detail" in path:
                return _make_response({
                    "rt_cd": "0", "output": {"open": "50.00", "last": "52.00"},
                })
            elif "quotations/price" in path:
                return _make_response({
                    "rt_cd": "0", "output": {"ordy": "Y", "last": "52.00"},
                })
            elif "inquire-balance" in path:
                return _make_response({
                    "rt_cd": "0", "output1": [], "output2": [],
                })
            elif "inquire-psamount" in path:
                return _make_response({
                    "rt_cd": "0", "output": {"ord_psbl_frcr_amt": "5000.00"},
                })
            elif "inquire-ccnl" in path:
                return _make_response({
                    "rt_cd": "0", "output": [],
                })
            elif "trading/order" in path or "order-resv" in path:
                return _make_response({
                    "rt_cd": "0", "output": {"ODNO": "202606150001", "ORD_TMD": "103000"},
                })
            else:
                return _make_response({
                    "rt_cd": "0", "output": {},
                })

        mock_session.request.side_effect = _side_effect

    def _create_broker(self):
        """mock이 주입된 KISBroker 인스턴스를 반환."""
        from broker.kis.adapter import KISBroker
        return KISBroker()

    def _set_mock_response(self, json_data, status_code=200, headers=None):
        """side_effect를 제거하고 return_value로 단일 응답을 설정합니다."""
        self._mock_session.request.side_effect = None
        self._mock_session.request.return_value = _make_response(
            json_data, status_code, headers
        )

    def test_get_stock_price_values(self):
        """반환된 StockPrice의 open/last 값이 응답과 일치해야 합니다."""
        self._set_mock_response({
            "rt_cd": "0",
            "output": {"open": "50.00", "last": "52.50"},
        })
        broker = self._create_broker()
        result = broker.get_stock_price("TQQQ", "NAS")
        assert result.open == 50.0
        assert result.last == 52.50

    def test_get_stock_price_raises_brokererror_on_api_error(self):
        """rt_cd != 0 응답에서 BrokerError가 발생해야 합니다."""
        self._set_mock_response({
            "rt_cd": "1",
            "msg_cd": "EGW00123",
            "msg1": "API 호출 실패",
        })
        broker = self._create_broker()
        with pytest.raises(BrokerError, match="API 호출 실패"):
            broker.get_stock_price("TQQQ", "NAS")

    def test_get_stock_quotation_returns_tradable(self):
        """ordy=Y 응답에서 tradable=True가 반환되어야 합니다."""
        self._set_mock_response({
            "rt_cd": "0",
            "output": {"ordy": "Y", "last": "52.00"},
        })
        broker = self._create_broker()
        result = broker.get_stock_quotation("TQQQ", "NAS")
        assert result.tradable is True
        assert result.last == 52.0

    def test_get_stock_quotation_not_tradable(self):
        """ordy=N 응답에서 tradable=False가 반환되어야 합니다."""
        self._set_mock_response({
            "rt_cd": "0",
            "output": {"ordy": "N", "last": "0"},
        })
        broker = self._create_broker()
        result = broker.get_stock_quotation("TQQQ", "NAS")
        assert result.tradable is False

    def test_get_balance_returns_none_when_no_position(self):
        """잔고가 없으면 None을 반환해야 합니다."""
        self._set_mock_response({
            "rt_cd": "0",
            "output1": [],
            "output2": [],
        })
        broker = self._create_broker()
        result = broker.get_balance("TQQQ", "NAS")
        assert result is None

    def test_get_balance_with_position(self):
        """잔고가 있으면 Balance dataclass를 반환해야 합니다."""
        self._set_mock_response({
            "rt_cd": "0",
            "output1": [
                {
                    "ovrs_pdno": "TQQQ",
                    "ovrs_cblc_qty": "10",
                    "pchs_avg_pric": "48.50",
                }
            ],
            "output2": [],
        })
        broker = self._create_broker()
        result = broker.get_balance("TQQQ", "NAS")
        assert result is not None
        assert result.quantity == 10
        assert result.avg_price == 48.50

    def test_get_balance_raises_brokererror_on_api_error(self):
        """API 오류(rt_cd != 0)는 BrokerError로 래핑되어야 합니다."""
        self._set_mock_response({
            "rt_cd": "1",
            "msg_cd": "EGW00999",
            "msg1": "잔고 조회 실패",
        })
        broker = self._create_broker()
        with pytest.raises(BrokerError, match="잔고 조회 실패"):
            broker.get_balance("TQQQ", "NAS")

    def test_get_purchase_amount_returns_amount(self):
        """매수가능금액이 PurchaseAmount로 반환되어야 합니다."""
        # get_stock_quotation 호출 먼저 -> 성공
        quotation_resp = _make_response({
            "rt_cd": "0",
            "output": {"ordy": "Y", "last": "52.00"},
        })
        purchase_resp = _make_response({
            "rt_cd": "0",
            "output": {"ord_psbl_frcr_amt": "5000.00"},
        })
        # side_effect를 초기화하고 순차 응답 설정
        self._mock_session.request.side_effect = None
        self._mock_session.request.side_effect = [quotation_resp, purchase_resp]

        broker = self._create_broker()
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert isinstance(result, PurchaseAmount)
        assert result.orderable_cash == 5000.0

    def test_get_order_history_with_data(self):
        """get_order_history가 각 항목에 표준 필드를 포함해야 합니다."""
        self._set_mock_response({
            "rt_cd": "0",
            "output": [
                {
                    "ord_dt": "20260615",
                    "ord_tmd": "093000",
                    "prdt_name": "TQQQ",
                    "sll_buy_dvsn_cd_name": "매수",
                    "ft_ord_qty": "5",
                    "ft_ccld_qty": "5",
                    "ft_ccld_unpr3": "54.00",
                    "ft_ccld_amt3": "270.00",
                    "nccs_qty": "0",
                    "prcs_stat_name": "체결완료",
                    "tr_mket_name": "NASDAQ",
                    "tr_crcy_cd": "USD",
                    "odno": "36267",
                    "ovrs_excg_cd": "NASD",
                }
            ],
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")

        assert len(history) == 1
        item = history[0]

        standard_fields = {
            "ord_dt", "ord_tmd", "ord_datetime_kst", "ord_datetime_utc",
            "prdt_name", "sll_buy_dvsn_cd_name", "ft_ord_qty", "ft_ccld_qty",
            "ft_ccld_unpr3", "ft_ccld_amt3", "nccs_qty", "prcs_stat_name",
            "tr_mket_name", "tr_crcy_cd", "odno", "ovrs_excg_cd",
        }
        missing = standard_fields - set(item.keys())
        assert not missing, f"표준 필드 누락: {missing}"

        assert item["ord_dt"] == "20260615"
        assert item["sll_buy_dvsn_cd_name"] == "매수"
        assert item["ft_ccld_qty"] == "5"
        assert item["odno"] == "36267"

    def test_get_order_history_missing_qty_field_omits_ft_ord_qty(self):
        """원주문 수량이 응답에 없으면 "0"을 합성하지 않고 키를 생략합니다."""
        self._set_mock_response({
            "rt_cd": "0",
            "output": [
                {
                    "ord_dt": "20260615",
                    "ord_tmd": "093000",
                    "prdt_name": "TQQQ",
                    "sll_buy_dvsn_cd_name": "매수",
                    "ft_ccld_qty": "1",
                    "ft_ccld_unpr3": "54.00",
                    "ft_ccld_amt3": "54.00",
                    "nccs_qty": "0",
                    "prcs_stat_name": "체결완료",
                    "tr_mket_name": "NASDAQ",
                    "tr_crcy_cd": "USD",
                    "odno": "36267",
                    "ovrs_excg_cd": "NASD",
                }
            ],
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")

        assert len(history) == 1
        assert "ft_ord_qty" not in history[0]
        assert history[0]["ft_ccld_qty"] == "1"

    def test_get_order_history_empty(self):
        """체결 내역이 없으면 빈 리스트를 반환해야 합니다."""
        self._set_mock_response({
            "rt_cd": "0",
            "output": [],
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")
        assert history == []

    def test_place_order_returns_orderresult(self):
        """성공적인 주문은 OrderResult(order_id, order_time, is_reservation=False)를 반환."""
        self._set_mock_response({
            "rt_cd": "0",
            "output": {"ODNO": "202606150001", "ORD_TMD": "103000"},
        })
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "NASD", "BUY", 1, 50.0, "LIMIT")

        assert result is not None
        assert isinstance(result, OrderResult)
        assert result.order_id == "202606150001"
        # 주문 시각은 API 응답이 아니라 로컬 KST(YYYYMMDDHHMMSS)를 사용합니다
        assert len(result.order_time) == 14 and result.order_time.isdigit()
        assert result.is_reservation is False

    def test_place_order_raises_ordererror(self):
        """주문 실패 시 OrderError가 발생해야 합니다."""
        self._set_mock_response({
            "rt_cd": "1",
            "msg_cd": "EGW00201",
            "msg1": "초당 거래건수를 초과하였습니다.",
        })
        broker = self._create_broker()
        with pytest.raises(OrderError, match="초당 거래건수"):
            broker.place_order("TQQQ", "NASD", "BUY", 1, 50.0, "LIMIT")

    # ── KIS 거래소 코드 매핑 (KIS 전용) ───────────────────────────────

    def test_exchange_code_nas_to_nasd(self):
        broker = self._create_broker()
        assert broker.exchange_code("NAS") == "NASD"

    def test_exchange_code_nys_to_nyse(self):
        broker = self._create_broker()
        assert broker.exchange_code("NYS") == "NYSE"

    def test_exchange_code_ams_to_amex(self):
        broker = self._create_broker()
        assert broker.exchange_code("AMS") == "AMEX"

    # ── 일자별종가 (HHDFS76240000) — BYMD 누락 회귀 ────────────────────
    # 2026-11-16 KIS 데모 DRY: "ERROR INPUT FIELD NOT FOUND [BYMD]" 로 조회가 항상 실패했고,
    # 리버스 종료 판정 보류(신규 주문 0건)로 이어졌습니다.

    def test_daily_closes_request_has_required_params(self):
        """일자별종가 요청에 필수 입력 BYMD·MODP 가 들어가야 합니다 (누락 시 API 가 거부)."""
        self._set_mock_response({"rt_cd": "0", "output1": {}, "output2": [{"xymd": "20261113", "clos": "52.70"}]})
        broker = self._create_broker()
        broker.get_daily_closes("SOXL", "AMS", days=5)
        params = self._mock_session.request.call_args.kwargs["params"]
        assert "BYMD" in params and "MODP" in params
        assert params["BYMD"] == "" and params["MODP"] == "0"
        assert params["EXCD"] == "AMS" and params["SYMB"] == "SOXL" and params["GUBN"] == "0"   # 시세 API 는 3글자 거래소 코드

    def test_daily_closes_reads_output2_oldest_first(self):
        """실제 응답 형태(output2, 최신순)를 읽어 오래된 순 종가를 반환합니다."""
        self._set_mock_response({
            "rt_cd": "0", "output1": {"rsym": "DAMXSOXL"},
            "output2": [{"xymd": "20261113", "clos": "55.00"}, {"xymd": "20261112", "clos": "54.00"},
                        {"xymd": "20261111", "clos": "53.00"}],
        })
        broker = self._create_broker()
        assert broker.get_daily_closes("SOXL", "AMS", days=2) == [54.0, 55.0]

    def test_daily_closes_legacy_output_still_read(self):
        """예전 형태(output)도 계속 읽습니다 (output2 가 없을 때만)."""
        self._set_mock_response({"rt_cd": "0", "output": [{"clos": "52.00"}, {"clos": "51.00"}]})
        broker = self._create_broker()
        assert broker.get_daily_closes("SOXL", "AMS", days=5) == [51.0, 52.0]

    def test_daily_closes_skips_invalid_rows(self):
        self._set_mock_response({"rt_cd": "0", "output2": [{"clos": "0"}, {"clos": "x"}, {}, {"clos": "50.00"}]})
        broker = self._create_broker()
        assert broker.get_daily_closes("SOXL", "AMS", days=5) == [50.0]

    def test_daily_closes_api_error_raises(self):
        """API 오류(rt_cd != 0)는 조용히 빈 목록이 아니라 BrokerError 입니다."""
        self._set_mock_response({"rt_cd": "1", "msg1": "ERROR INPUT FIELD NOT FOUND [BYMD]"})
        broker = self._create_broker()
        with pytest.raises(BrokerError):
            broker.get_daily_closes("SOXL", "AMS", days=5)

    def test_daily_candles_include_xymd_dates(self):
        """KIS 일봉은 xymd(YYYYMMDD)를 'YYYY-MM-DD' 세션 날짜로 제공합니다 (오래된 순)."""
        self._set_mock_response({"rt_cd": "0", "output2": [
            {"xymd": "20261113", "clos": "55.00"},
            {"xymd": "20261112", "clos": "54.00"},
        ]})
        broker = self._create_broker()
        candles = broker.get_daily_candles("SOXL", "AMS", days=5)
        assert candles == [
            {"date": "2026-11-12", "close": 54.0},
            {"date": "2026-11-13", "close": 55.0},
        ]

    def test_daily_candles_keep_none_when_xymd_missing(self):
        """xymd 가 없는 레거시 행은 date=None 으로 남겨 날짜 미제공 폴백을 보존합니다."""
        self._set_mock_response({"rt_cd": "0", "output": [{"clos": "52.00"}, {"clos": "51.00"}]})
        broker = self._create_broker()
        candles = broker.get_daily_candles("SOXL", "AMS", days=5)
        assert candles == [{"date": None, "close": 51.0}, {"date": None, "close": 52.0}]


# ═══════════════════════════════════════════════════════════════════════
# KiwoomBroker 계약 테스트
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.usefixtures("_patch_kiwoom_dependencies")
class TestKiwoomBrokerContract(BrokerContractTest):
    """
    KiwoomBroker 인터페이스 계약 테스트.

    KiwoomSession.request_with_tr를 mock하여 실제 API 호출 없이
    모든 Broker 계약을 검증합니다.
    """

    @pytest.fixture(autouse=True)
    def _patch_kiwoom_dependencies(self, request):
        """
        KiwoomBroker가 의존하는 모듈들을 patch합니다.

        - KiwoomSession → mock 인스턴스 반환
        - get_access_token → 가짜 토큰 반환 ("mock_token")
        - is_us_trading_day → True
        - get_kst_now → 고정 시각
        - config.BROKER_CONFIG, config.BROKER_MODE, config.HTTP_TIMEOUT → 가짜 값
        """
        fixed_kst = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)

        target = "broker.kiwoom.adapter"
        patches = [
            patch(f"{target}.KiwoomSession"),
            patch(f"{target}.get_access_token", return_value="mock_token"),
            patch(f"{target}.is_us_trading_day", return_value=True),
            patch(f"{target}.get_kst_now", return_value=fixed_kst),
            patch("config.BROKER_CONFIG", {
                "app_key": "test",
                "app_secret": "test",
                "account_no": "12345678",
                "domain": "https://mockapi.kiwoom.com",
                "acnt_prdt_cd": "",
            }),
            patch("config.BROKER_MODE", "real"),
            patch("config.HTTP_TIMEOUT", (10, 30)),
        ]

        for p in patches:
            p.start()
            request.addfinalizer(p.stop)

        # KiwoomSession mock: 인스턴스 설정
        mock_session_cls = sys.modules[f"{target}"].KiwoomSession
        mock_session_instance = MagicMock()
        mock_session_cls.return_value = mock_session_instance
        self._mock_session = mock_session_instance

        # 기본 응답: 모든 API가 기본적으로 성공하는 응답
        self._setup_default_responses(mock_session_instance)

    def _setup_default_responses(self, mock_session):
        """
        mock KiwoomSession.request_with_tr에 TR ID 기반 기본 성공 응답을 설정합니다.

        키움은 TR ID로 API를 구분하므로 side_effect에서 tr_id를 기준으로 라우팅합니다.
        """
        from broker.kiwoom.tr_registry import (
            TR_PRICE, TR_ORDERBOOK, TR_BALANCE, TR_DEPOSIT,
            TR_HISTORY, TR_BUY, TR_SELL,
        )

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id == TR_PRICE:  # usa20100 — 현재가
                return _make_response({
                    "return_code": 0, "output": {"open_pric": "50.00", "cur_prc": "52.00"},
                })
            elif tr_id == TR_ORDERBOOK:  # usa20101 — 10호가
                return _make_response({
                    "return_code": 0, "output": {"cur_prc": "52.00"},
                })
            elif tr_id == TR_BALANCE:  # ust21070 — 잔고
                return _make_response({
                    "return_code": 0, "output": [],
                })
            elif tr_id == TR_DEPOSIT:  # ust21110 — 예수금
                return _make_response({
                    "return_code": 0, "output": {"ord_psbl_cash": "5000.00"},
                })
            elif tr_id == TR_HISTORY:  # ust21100 — 거래내역
                return _make_response({
                    "return_code": 0, "output": [],
                })
            elif tr_id in (TR_BUY, TR_SELL):  # ust20000 / ust20001 — 주문
                return _make_response({
                    "return_code": 0, "output": {"ODNO": "202606150001", "ORD_TMD": "103000"},
                })
            else:
                return _make_response({
                    "return_code": 0, "output": {},
                })

        mock_session.request_with_tr.side_effect = _side_effect

    def _create_broker(self):
        """mock이 주입된 KiwoomBroker 인스턴스를 반환."""
        from broker.kiwoom.adapter import KiwoomBroker
        return KiwoomBroker()

    def _set_mock_response(self, json_data, status_code=200, headers=None):
        """side_effect를 제거하고 return_value로 단일 응답을 설정합니다."""
        self._mock_session.request_with_tr.side_effect = None
        self._mock_session.request_with_tr.return_value = _make_response(
            json_data, status_code, headers
        )

    def test_get_stock_price_values(self):
        """반환된 StockPrice의 open/last 값이 응답과 일치해야 합니다."""
        self._set_mock_response({
            "return_code": 0,
            "output": {"open_pric": "50.00", "cur_prc": "52.50"},
        })
        broker = self._create_broker()
        result = broker.get_stock_price("TQQQ", "NAS")
        assert result.open == 50.0
        assert result.last == 52.50

    def test_get_stock_price_raises_brokererror_on_api_error(self):
        """return_code != 0 응답에서 BrokerError가 발생해야 합니다."""
        self._set_mock_response({
            "return_code": -1,
            "return_msg": "API 호출 실패",
        })
        broker = self._create_broker()
        with pytest.raises(BrokerError, match="API 호출 실패"):
            broker.get_stock_price("TQQQ", "NAS")

    def test_get_stock_quotation_returns_tradable(self):
        """tradable은 항상 True(안전 기본값)가 반환되어야 합니다."""
        self._set_mock_response({
            "return_code": 0,
            "output": {"cur_prc": "52.00"},
        })
        broker = self._create_broker()
        result = broker.get_stock_quotation("TQQQ", "NAS")
        assert result.tradable is True
        assert result.last == 52.0

    def test_get_balance_returns_none_when_no_position(self):
        """잔고가 없으면 None을 반환해야 합니다."""
        self._set_mock_response({
            "return_code": 0,
            "output": [],
        })
        broker = self._create_broker()
        result = broker.get_balance("TQQQ", "NAS")
        assert result is None

    def test_get_balance_with_position(self):
        """잔고가 있으면 Balance dataclass를 반환해야 합니다."""
        self._set_mock_response({
            "return_code": 0,
            "output": [
                {
                    "stk_cd": "TQQQ",
                    "poss_qty": "10",
                    "frgn_stk_book_uv": "48.50",
                }
            ],
        })
        broker = self._create_broker()
        result = broker.get_balance("TQQQ", "NAS")
        assert result is not None
        assert result.quantity == 10
        assert result.avg_price == 48.50

    def test_get_purchase_amount_returns_amount(self):
        """매수가능금액이 PurchaseAmount로 반환되어야 합니다."""
        self._set_mock_response({
            "return_code": 0,
            # 어댑터는 여러 통화 중 crnc_code=="USD" 항목을 찾으므로 USD 지정이 필수다.
            "result_list": [{"crnc_code": "USD", "fc_ord_alowa": "5000.00"}],
        })
        broker = self._create_broker()
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert isinstance(result, PurchaseAmount)
        assert result.orderable_cash == 5000.0

    def test_get_order_history_with_data(self):
        """get_order_history가 각 항목에 표준 필드를 포함해야 합니다."""
        self._set_mock_response({
            "return_code": 0,
            "output": [
                {
                    "ord_dt": "20260615",
                    "ord_tmd": "093000",
                    "prdt_name": "TQQQ",
                    "sll_buy_dvsn_cd_name": "매수",
                    "ft_ord_qty": "5",
                    "ft_ccld_qty": "5",
                    "ft_ccld_unpr3": "54.00",
                    "ft_ccld_amt3": "270.00",
                    "nccs_qty": "0",
                    "prcs_stat_name": "체결완료",
                    "tr_mket_name": "NASDAQ",
                    "tr_crcy_cd": "USD",
                    "odno": "36267",
                    "ovrs_excg_cd": "ND",
                }
            ],
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")

        assert len(history) == 1
        item = history[0]

        standard_fields = {
            "ord_dt", "ord_tmd", "ord_datetime_kst", "ord_datetime_utc",
            "prdt_name", "sll_buy_dvsn_cd_name", "ft_ord_qty", "ft_ccld_qty",
            "ft_ccld_unpr3", "ft_ccld_amt3", "nccs_qty", "prcs_stat_name",
            "tr_mket_name", "tr_crcy_cd", "odno", "ovrs_excg_cd",
        }
        missing = standard_fields - set(item.keys())
        assert not missing, f"표준 필드 누락: {missing}"

        assert item["ord_dt"] == "20260615"
        assert item["sll_buy_dvsn_cd_name"] == "매수"
        assert item["ft_ccld_qty"] == "5"
        assert item["odno"] == "36267"

    def test_get_order_history_paginates_with_cont_headers(self):
        """실전 주문이력은 응답 Header의 cont-yn/next-key로 다음 페이지를 조회해야 합니다."""
        from broker.kiwoom.tr_registry import TR_HISTORY

        calls = []
        responses = [
            _make_response(
                {
                    "return_code": 0,
                    "output": [
                        {
                            "ord_dt": "20260615",
                            "ord_tmd": "093000",
                            "prdt_name": "TQQQ",
                            "sll_buy_dvsn_cd_name": "매수",
                            "ft_ord_qty": "5",
                            "ft_ccld_qty": "5",
                            "ft_ccld_unpr3": "54.00",
                            "ft_ccld_amt3": "270.00",
                            "nccs_qty": "0",
                            "prcs_stat_name": "체결완료",
                            "tr_mket_name": "NASDAQ",
                            "tr_crcy_cd": "USD",
                            "odno": "36267",
                            "ovrs_excg_cd": "ND",
                        }
                    ],
                },
                headers={"cont-yn": "Y", "next-key": "NEXT-1", "api-id": TR_HISTORY},
            ),
            _make_response(
                {
                    "return_code": 0,
                    "output": [
                        {
                            "ord_dt": "20260616",
                            "ord_tmd": "094500",
                            "prdt_name": "TQQQ",
                            "sll_buy_dvsn_cd_name": "매도",
                            "ft_ord_qty": "5",
                            "ft_ccld_qty": "5",
                            "ft_ccld_unpr3": "55.00",
                            "ft_ccld_amt3": "275.00",
                            "nccs_qty": "0",
                            "prcs_stat_name": "체결완료",
                            "tr_mket_name": "NASDAQ",
                            "tr_crcy_cd": "USD",
                            "odno": "36268",
                            "ovrs_excg_cd": "ND",
                        }
                    ],
                },
                headers={"cont-yn": "N", "next-key": "", "api-id": TR_HISTORY},
            ),
        ]

        def _side_effect(tr_id, body, token, extra_headers=None):
            assert tr_id == TR_HISTORY
            calls.append({
                "body": dict(body),
                "extra_headers": dict(extra_headers or {}),
            })
            return responses.pop(0)

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")

        assert len(history) == 2
        assert len(calls) == 2
        assert calls[0]["extra_headers"] == {"cont-yn": "N", "next-key": ""}
        assert calls[1]["extra_headers"] == {"cont-yn": "Y", "next-key": "NEXT-1"}

    def test_get_order_history_rejects_partial_result_after_page_failure(self):
        """두 번째 페이지 오류면 첫 페이지 결과도 불완전 이력으로 반환하지 않습니다."""
        from broker.kiwoom.tr_registry import TR_HISTORY

        page = _make_response(
            {"return_code": 0, "output": [{"ord_dt": "20260615", "ord_tmd": "093000",
             "prdt_name": "TQQQ", "sll_buy_dvsn_cd_name": "매수", "ft_ord_qty": "1",
             "ft_ccld_qty": "1", "ft_ccld_unpr3": "54", "ft_ccld_amt3": "54",
             "nccs_qty": "0", "prcs_stat_name": "체결완료", "tr_mket_name": "NASDAQ",
             "tr_crcy_cd": "USD", "odno": "36267", "ovrs_excg_cd": "ND"}]},
            headers={"cont-yn": "Y", "next-key": "NEXT-1", "api-id": TR_HISTORY},
        )
        calls = iter([page, BrokerError("키움 API 오류 (return_code=20): [2000](1:Timeover response)")])

        def _side_effect(*args, **kwargs):
            result = next(calls)
            if isinstance(result, Exception):
                raise result
            return result

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        with pytest.raises(BrokerError, match="return_code=20"):
            broker.get_order_history("TQQQ", "NAS")

    @pytest.mark.parametrize(
        "headers, message",
        [
            ({"cont-yn": "?", "next-key": ""}, "cont-yn 누락 또는 형식 오류"),
            ({"cont-yn": "Y", "next-key": ""}, "next-key가 비어 있습니다"),
        ],
        ids=["unknown-continuation", "continuation-without-key"],
    )
    def test_get_order_history_rejects_invalid_continuation_signal(self, headers, message):
        """완료 신호가 아니거나 다음 키가 없으면 마지막 페이지로 간주하지 않습니다."""
        self._set_mock_response(
            {"return_code": 0, "output": []},
            headers=headers,
        )
        broker = self._create_broker()
        with pytest.raises(BrokerError, match=message):
            broker.get_order_history("TQQQ", "NAS")

    def test_get_order_history_no_data_after_first_page_is_incomplete(self):
        """정상 무자료 응답도 이미 연속조회가 시작된 뒤면 부분 결과로 반환하지 않습니다."""
        from broker.kiwoom.tr_registry import TR_HISTORY

        first_page = _make_response(
            {"return_code": 0, "output": []},
            headers={"cont-yn": "Y", "next-key": "NEXT-1", "api-id": TR_HISTORY},
        )
        responses = iter([
            first_page,
            BrokerError("키움 API 오류 (return_code=20): [501724] 관련자료가 없습니다"),
        ])

        def _side_effect(*args, **kwargs):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        with pytest.raises(BrokerError, match="501724"):
            broker.get_order_history("TQQQ", "NAS")

    def test_get_order_history_missing_qty_field_omits_ft_ord_qty(self):
        """원주문 수량이 응답에 없으면 "0"을 합성하지 않고 키를 생략합니다."""
        self._set_mock_response({
            "return_code": 0,
            "output": [
                {
                    "ord_dt": "20260615",
                    "ord_tmd": "093000",
                    "prdt_name": "TQQQ",
                    "sll_buy_dvsn_cd_name": "매수",
                    "ft_ccld_qty": "1",
                    "ft_ccld_unpr3": "54.00",
                    "ft_ccld_amt3": "54.00",
                    "nccs_qty": "0",
                    "prcs_stat_name": "체결완료",
                    "tr_mket_name": "NASDAQ",
                    "tr_crcy_cd": "USD",
                    "odno": "36267",
                    "ovrs_excg_cd": "ND",
                }
            ],
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")

        assert len(history) == 1
        assert "ft_ord_qty" not in history[0]
        assert history[0]["ft_ccld_qty"] == "1"

    def test_get_order_history_empty(self):
        """체결 내역이 없으면 빈 리스트를 반환해야 합니다."""
        self._set_mock_response({
            "return_code": 0,
            "output": [],
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")
        assert history == []

    def test_place_order_returns_orderresult(self):
        """성공적인 주문은 OrderResult(order_id, order_time, is_reservation=False)를 반환."""
        # 키움 주문 API는 flat 구조 + 소문자 ord_no 를 반환하고 주문시각은 미제공하므로,
        # 어댑터는 get_kst_now() 로컬 시각(YYYYMMDDHHMMSS)을 사용한다.
        self._set_mock_response({
            "return_code": 0,
            "ord_no": "202606150001",  # KIWOOM 은 flat 구조 + 소문자 ord_no
        })
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "ND", "BUY", 1, 50.0, "LIMIT")

        assert result is not None
        assert isinstance(result, OrderResult)
        assert result.order_id == "202606150001"
        assert len(result.order_time) == 14 and result.order_time.isdigit()
        assert result.is_reservation is False

    # ── Base 계약 테스트 오버라이드 ────────────────────────────────────
    # KiwoomBroker.place_order는 KIS place_order와 동일하게 변환된 API 거래소 코드를
    # 받습니다 (호출 측에서 broker.exchange_code()로 변환). 따라서 "NASD"가 아닌
    # 키움 API 코드 "ND"를 사용합니다.

    def test_place_order_returns_orderresult_or_none(self):
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "ND", "BUY", 1, 50.0, "LIMIT")
        if result is not None:
            assert isinstance(result, OrderResult)
            assert isinstance(result.order_id, str)
            assert isinstance(result.order_time, str)
            assert isinstance(result.is_reservation, bool)

    # ── 키움 거래소 코드 매핑 (키움 전용) ─────────────────────────────
    # 키움은 KIS와 다른 거래소 코드 체계 사용: NA=AMEX, ND=NASDAQ, NY=NYSE

    def test_exchange_code_nas_to_nd(self):
        broker = self._create_broker()
        assert broker.exchange_code("NAS") == "ND"

    def test_exchange_code_nys_to_ny(self):
        broker = self._create_broker()
        assert broker.exchange_code("NYS") == "NY"

    def test_exchange_code_ams_to_na(self):
        broker = self._create_broker()
        assert broker.exchange_code("AMS") == "NA"

    def test_daily_candles_include_dt_dates(self):
        """키움 일봉은 dt(YYYYMMDD)를 세션 날짜로, cur_prc(부호 포함)를 종가로 제공합니다."""
        self._set_mock_response({"return_code": 0, "result_list": [
            {"dt": "20261113", "cur_prc": "+55.00"},
            {"dt": "20261112", "cur_prc": "-54.00"},
        ]})
        broker = self._create_broker()
        assert broker.get_daily_candles("TQQQ", "NAS", days=5) == [
            {"date": "2026-11-12", "close": 54.0},
            {"date": "2026-11-13", "close": 55.0},
        ]
        # 기존 get_daily_closes 반환 형식·값은 그대로입니다.
        assert broker.get_daily_closes("TQQQ", "NAS", days=5) == [54.0, 55.0]


# ═══════════════════════════════════════════════════════════════════════
# KiwoomBroker 모의투자(demo) 계약 테스트 — ust21150
# ═══════════════════════════════════════════════════════════════════════

class TestKiwoomDemoBrokerContract:
    """
    KiwoomBroker 모의투자(demo) 계약 테스트.

    KiwoomSession.request_with_tr를 mock하여 ust21150(일별 주문체결내역)의
    응답 처리와 빈 결과 로깅을 검증합니다.
    """

    @pytest.fixture(autouse=True)
    def _patch_kiwoom_demo_dependencies(self, request):
        fixed_kst = datetime(2026, 7, 28, 4, 15, 0, tzinfo=timezone.utc)
        target = "broker.kiwoom.adapter"
        patches = [
            patch(f"{target}.KiwoomSession"),
            patch(f"{target}.get_access_token", return_value="mock_token"),
            patch(f"{target}.is_us_trading_day", return_value=True),
            patch(f"{target}.get_kst_now", return_value=fixed_kst),
            patch("config.BROKER_CONFIG", {
                "app_key": "test", "app_secret": "test",
                "account_no": "12345678",
                "domain": "https://mockapi.kiwoom.com",
                "acnt_prdt_cd": "",
            }),
            patch("config.BROKER_MODE", "demo"),
            patch("config.HTTP_TIMEOUT", (10, 30)),
        ]
        for p in patches:
            p.start()
            request.addfinalizer(p.stop)
        mock_session_cls = sys.modules[f"{target}"].KiwoomSession
        mock_session_instance = MagicMock()
        mock_session_cls.return_value = mock_session_instance
        self._mock_session = mock_session_instance

    def _create_broker(self):
        from broker.kiwoom.adapter import KiwoomBroker
        return KiwoomBroker()

    def _make_demo_item(self, **overrides):
        item = {
            "ord_no": "1001",
            "ord_time": "09:30:00",
            "frgn_stk_nm": "TQQQ",
            "slby_tp_nm": "매수",
            "ord_qty": "10",
            "cntr_qty": "10",
            "cntr_uv": "50.00",
            "ord_remnq": "0",
            "ord_stat_nm": "체결완료",
            "stex_nm": "NASDAQ",
            "crnc_code": "USD",
        }
        item.update(overrides)
        return item

    def test_get_order_history_demo_returns_items(self):
        """ust21150 정상 응답: result_list 항목들이 order_history에 포함되어야 함."""
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            ord_dt = body.get("ord_dt", "")
            if ord_dt == "20260728":
                return _make_response({
                    "return_code": 0,
                    "result_list": [
                        self._make_demo_item(ord_no="2001"),
                        self._make_demo_item(ord_no="2002", cntr_qty="5", cntr_uv="55.00"),
                    ],
                })
            return _make_response({"return_code": 0, "result_list": []})

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS", days=1)

        assert len(history) == 2
        assert history[0]["odno"] == "2001"
        assert history[1]["odno"] == "2002"

    def test_get_order_history_demo_empty_result(self):
        """ust21150 빈 결과: 모든 날짜 result_list=[] → 빈 리스트 반환."""
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            return _make_response({"return_code": 0, "result_list": []})

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS", days=1)

        assert len(history) == 0

    def test_get_order_history_demo_follows_continuation_pages(self):
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        calls = []
        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            calls.append((body["ord_dt"], extra_headers))
            if body["ord_dt"] != "20260728":
                return _make_response({"return_code": 0, "result_list": []})
            if extra_headers["cont-yn"] == "N":
                return _make_response(
                    {"return_code": 0, "result_list": [self._make_demo_item(ord_no="first")]},
                    headers={"cont-yn": "Y", "next-key": "PAGE-2"},
                )
            return _make_response(
                {"return_code": 0, "result_list": [self._make_demo_item(ord_no="second")]},
                headers={"cont-yn": "N", "next-key": ""},
            )

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        with patch("broker.kiwoom.adapter.time.sleep"):
            history = broker.get_order_history("TQQQ", "NAS", days=1)
        assert [row["odno"] for row in history] == ["first", "second"]
        assert calls[-1][1] == {"cont-yn": "Y", "next-key": "PAGE-2"}

    def test_get_order_history_demo_discards_rows_if_later_page_is_incomplete(self):
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            if body["ord_dt"] != "20260728":
                return _make_response({"return_code": 0, "result_list": []})
            if extra_headers["cont-yn"] == "N":
                return _make_response(
                    {"return_code": 0, "result_list": [self._make_demo_item()]},
                    headers={"cont-yn": "Y", "next-key": "PAGE-2"},
                )
            return _make_response(
                {"return_code": 0, "result_list": [self._make_demo_item(ord_no="partial")]},
                headers={"cont-yn": "?", "next-key": "PAGE-3"},
            )

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        with patch("broker.kiwoom.adapter.time.sleep"), pytest.raises(BrokerError, match="date=20260728, page=2"):
            broker.get_order_history("TQQQ", "NAS", days=1)

    @pytest.mark.parametrize("bad_qty", [None, "", "abc", "1.5"])
    def test_get_order_history_demo_invalid_fill_qty_fails_closed(self, bad_qty):
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            rows = [self._make_demo_item(cntr_qty=bad_qty)] if body["ord_dt"] == "20260728" else []
            return _make_response({"return_code": 0, "result_list": rows})

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        with patch("broker.kiwoom.adapter.time.sleep"), pytest.raises(BrokerError, match="cntr_qty_missing_or_invalid"):
            broker.get_order_history("TQQQ", "NAS", days=1)

    def test_get_order_history_demo_missing_fill_price_fails_closed(self):
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            rows = [self._make_demo_item(cntr_uv=None)] if body["ord_dt"] == "20260728" else []
            return _make_response({"return_code": 0, "result_list": rows})

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        with patch("broker.kiwoom.adapter.time.sleep"), pytest.raises(BrokerError, match="cntr_uv_missing_or_invalid"):
            broker.get_order_history("TQQQ", "NAS", days=1)

    def test_get_order_history_demo_rejects_missing_continuation_signal(self):
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            headers = {"unrelated": "header"} if body["ord_dt"] == "20260728" else {"cont-yn": "N"}
            return _make_response({"return_code": 0, "result_list": []}, headers=headers)

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        with patch("broker.kiwoom.adapter.time.sleep"), pytest.raises(BrokerError, match="continuation_incomplete"):
            broker.get_order_history("TQQQ", "NAS", days=1)

    @pytest.mark.parametrize(
        "error, expected",
        [
            ("키움 API 오류 (return_code=20): [501724] 관련자료가 없습니다", True),
            ("키움 API 오류 (return_code=20): [1501724] 관련자료가 없습니다", False),
            ("키움 API 오류 (return_code=20): 임의 메시지 501724 관련자료가 없습니다", False),
            ("키움 API 오류 (return_code=501724): 다른 오류", False),
        ],
    )
    def test_no_history_code_requires_exact_documented_code(self, error, expected):
        from broker.kiwoom.adapter import KiwoomBroker
        assert KiwoomBroker._is_confirmed_no_history_error(BrokerError(error)) is expected

    def test_get_order_history_demo_501724_error(self):
        """ust21150 501724 에러: BrokerError가 날짜 루프에서 처리되어 빈 리스트 반환."""
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        call_count = 0
        def _side_effect(tr_id, body, token, extra_headers=None):
            nonlocal call_count
            if tr_id == TR_HISTORY_DEMO:
                call_count += 1
                if call_count == 1:
                    raise BrokerError("키움 API 오류 (return_code=20): [501724] 관련자료가 없습니다")
                return _make_response({"return_code": 0, "result_list": []})
            return _make_response({"return_code": 0})

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS", days=1)

        assert len(history) == 0

    def test_get_order_history_demo_later_date_failure_never_returns_partial_rows(self, capsys):
        """앞 날짜가 성공했어도 뒤 날짜 실패는 부분 이력을 버리고 전파합니다."""
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        dates = []

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            dates.append(body["ord_dt"])
            if len(dates) == 1:
                return _make_response({"return_code": 0, "result_list": [self._make_demo_item()]})
            raise BrokerError(
                "키움 API 오류 (return_code=20): [2000](1:Timeover response) SECRET_SENTINEL"
            )

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        with patch("broker.kiwoom.adapter.time.sleep"):
            with pytest.raises(BrokerError, match=r"date=20260728.*return_code=20"):
                broker.get_order_history("TQQQ", "NAS", days=1)

        output = capsys.readouterr().out
        assert dates == ["20260727", "20260728"]
        assert "TQQQ 조회일 20260728 페이지 1 실패" in output
        assert "response_code=2000" in output
        assert "SECRET_SENTINEL" not in output
        assert "Timeover response" not in output

    @pytest.mark.parametrize(
        "malformed",
        [None, {}, {"result_list": "not-a-list"}, {"result_list": [None]}],
        ids=["body-not-object", "list-missing", "list-not-list", "row-not-object"],
    )
    def test_get_order_history_demo_malformed_success_response_fails_closed(self, malformed):
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id == TR_HISTORY_DEMO:
                return malformed
            return _make_response({"return_code": 0})

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        with patch("broker.kiwoom.adapter.time.sleep"):
            with pytest.raises(BrokerError, match="응답 구조 오류|주문이력 조회 실패"):
                broker.get_order_history("TQQQ", "NAS", days=1)

    def test_get_order_history_demo_field_normalization(self):
        """ust21150 응답 필드가 표준 필드로 정확히 변환되어야 함."""
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            ord_dt = body.get("ord_dt", "")
            if ord_dt == "20260728":
                return _make_response({
                    "return_code": 0,
                    "result_list": [self._make_demo_item(
                        ord_no="12345",
                        ord_time="14:30:00",
                        cntr_qty="3",
                        cntr_uv="52.50",
                    )],
                })
            return _make_response({"return_code": 0, "result_list": []})

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS", days=1)

        assert len(history) == 1
        item = history[0]
        standard_fields = {
            "ord_dt", "ord_tmd", "ord_datetime_kst", "ord_datetime_utc",
            "prdt_name", "sll_buy_dvsn_cd_name", "ft_ord_qty", "ft_ccld_qty",
            "ft_ccld_unpr3", "ft_ccld_amt3", "nccs_qty", "prcs_stat_name",
            "tr_mket_name", "tr_crcy_cd", "odno", "ovrs_excg_cd",
        }
        missing = standard_fields - set(item.keys())
        assert not missing, f"표준 필드 누락: {missing}"

        assert item["odno"] == "12345"
        assert item["sll_buy_dvsn_cd_name"] == "매수"
        assert item["ft_ccld_qty"] == "3"
        assert item["ft_ccld_unpr3"] == "52.5"
        assert item["ft_ccld_amt3"] == "157.5"
        assert item["ord_dt"] == "20260728"
        assert item["prdt_name"] == "TQQQ"
        assert item["tr_mket_name"] == "NASDAQ"
        assert item["ovrs_excg_cd"] == ""

        # 모의(ust21150)도 ord_dt=미국영업일 컨벤션 (2026-08-20 실측) → 보정 플래그/복원 시각
        assert item["_ord_dt_is_us_trading_date"] is True
        # ord_dt=20260728 + 14:30 KST → ET round-trip(offset 0) 성공 → 동일 시각 복원
        assert item["_resolved_kst_iso"] == "2026-07-28T14:30:00+09:00"

    def test_get_order_history_demo_missing_qty_field_omits_ft_ord_qty(self):
        """ust21150 원주문 수량(ord_qty)이 없으면 "0"을 합성하지 않습니다."""
        from broker.kiwoom.tr_registry import TR_HISTORY_DEMO

        def _side_effect(tr_id, body, token, extra_headers=None):
            if tr_id != TR_HISTORY_DEMO:
                return _make_response({"return_code": 0})
            ord_dt = body.get("ord_dt", "")
            if ord_dt == "20260728":
                return _make_response({
                    "return_code": 0,
                    "result_list": [self._make_demo_item(
                        ord_no="12345",
                        ord_time="14:30:00",
                        cntr_qty="1",
                        cntr_uv="52.50",
                    )],
                })
            return _make_response({"return_code": 0, "result_list": []})

        self._mock_session.request_with_tr.side_effect = _side_effect
        broker = self._create_broker()
        # ord_qty만 제거해 "필드 없음"을 재현합니다.
        original_make_demo_item = self._make_demo_item

        def _make_demo_item_without_qty(**overrides):
            item = original_make_demo_item(**overrides)
            item.pop("ord_qty", None)
            return item

        self._make_demo_item = _make_demo_item_without_qty
        try:
            history = broker.get_order_history("TQQQ", "NAS", days=1)
        finally:
            self._make_demo_item = original_make_demo_item

        assert len(history) == 1
        assert "ft_ord_qty" not in history[0]
        assert history[0]["ft_ccld_qty"] == "1"


# ═══════════════════════════════════════════════════════════════════════
# TossBroker 계약 테스트
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.usefixtures("_patch_toss_dependencies")
class TestTossBrokerContract(BrokerContractTest):
    """
    TossBroker 인터페이스 계약 테스트.

    TossSession.get/post를 mock하여 실제 API 호출 없이
    모든 Broker 계약을 검증합니다.
    """

    @pytest.fixture(autouse=True)
    def _patch_toss_dependencies(self, request):
        """
        TossBroker가 의존하는 모듈들을 patch합니다.

        - TossSession → mock 인스턴스 반환
        - get_access_token → 가짜 토큰 반환
        - is_us_trading_day → True
        - get_kst_now → 고정 시각
        - config.BROKER_CONFIG, config.HTTP_TIMEOUT → 가짜 값
        """
        fixed_kst = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)

        target = "broker.toss.adapter"
        patches = [
            patch(f"{target}.TossSession"),
            patch(f"{target}.get_access_token", return_value="mock_token"),
            patch(f"{target}.is_us_trading_day", return_value=True),
            patch(f"{target}.get_kst_now", return_value=fixed_kst),
            patch("config.BROKER_CONFIG", {
                "client_id": "test_client_id",
                "client_secret": "test_client_secret",
                "account_seq": "1",
                "domain": "https://openapi.tossinvest.com",
            }),
            patch("config.BROKER_MODE", "real"),
            patch("config.HTTP_TIMEOUT", (10, 30)),
        ]

        for p in patches:
            p.start()
            request.addfinalizer(p.stop)

        # TossSession mock: 인스턴스 설정
        mock_session_cls = sys.modules[f"{target}"].TossSession
        mock_session_instance = MagicMock()
        mock_session_cls.return_value = mock_session_instance
        self._mock_session = mock_session_instance

        # 기본 응답 설정
        self._setup_default_responses(mock_session_instance)

    def _setup_default_responses(self, mock_session):
        """
        mock TossSession에 경로 기반 기본 성공 응답을 설정합니다.
        """

        def _get_side_effect(path, token, params=None, extra_headers=None):
            if "/api/v1/prices" in path:
                return _make_response({
                    "result": [{"symbol": "TQQQ", "lastPrice": "52.00"}],
                })
            elif "/api/v1/holdings" in path:
                return _make_response({
                    "result": {"items": [], "overview": {}},
                })
            elif "/api/v1/buying-power" in path:
                return _make_response({
                    "result": {"cashBuyingPower": "5000.00"},
                })
            elif "/api/v1/orders" in path:
                return _make_response(
                    {"result": {"orders": [], "nextCursor": None}},
                    headers={"X-RateLimit-Limit": "6"},
                )
            else:
                return _make_response({"result": {}})

        def _post_side_effect(path, token, json_body=None, extra_headers=None):
            if "/api/v1/orders" in path:
                return _make_response({
                    "result": {"orderId": "mock_order_123"},
                })
            return _make_response({"result": {}})

        mock_session.get.side_effect = _get_side_effect
        mock_session.post.side_effect = _post_side_effect

    def _create_broker(self):
        """mock이 주입된 TossBroker 인스턴스를 반환."""
        from broker.toss.adapter import TossBroker
        return TossBroker()

    def _set_mock_response(self, json_data, status_code=200, headers=None):
        """side_effect를 제거하고 return_value로 단일 응답을 설정합니다."""
        self._mock_session.get.side_effect = None
        self._mock_session.post.side_effect = None
        self._mock_session.get.return_value = _make_response(
            json_data, status_code, headers
        )
        self._mock_session.post.return_value = _make_response(
            json_data, status_code, headers
        )

    # ── 토스 전용 테스트 ──────────────────────────────────────────────

    def test_get_stock_price_values(self):
        """반환된 StockPrice의 last 값이 응답과 일치해야 합니다 (open=0)."""
        self._set_mock_response({
            "result": [{"symbol": "TQQQ", "lastPrice": "52.50"}],
        })
        broker = self._create_broker()
        result = broker.get_stock_price("TQQQ", "NAS")
        assert result.open == 0.0
        assert result.last == 52.50

    def test_get_stock_price_empty_result_raises(self):
        """결과가 비어있으면 BrokerError가 발생해야 합니다."""
        self._set_mock_response({"result": []})
        broker = self._create_broker()
        with pytest.raises(BrokerError, match="심볼을 찾을 수 없습니다"):
            broker.get_stock_price("INVALID", "NAS")

    def test_get_stock_quotation_returns_tradable(self):
        """토스는 tradable=True를 기본값으로 반환해야 합니다."""
        self._set_mock_response({
            "result": [{"symbol": "TQQQ", "lastPrice": "52.00"}],
        })
        broker = self._create_broker()
        result = broker.get_stock_quotation("TQQQ", "NAS")
        assert result.tradable is True
        assert result.last == 52.0

    def test_get_balance_with_position(self):
        """잔고가 있으면 Balance dataclass를 반환해야 합니다."""
        self._set_mock_response({
            "result": {
                "items": [
                    {
                        "symbol": "TQQQ",
                        "name": "ProShares UltraPro QQQ",
                        "quantity": 10,
                        "averagePurchasePrice": "48.50",
                    }
                ],
                "overview": {},
            },
        })
        broker = self._create_broker()
        result = broker.get_balance("TQQQ", "NAS")
        assert result is not None
        assert result.quantity == 10
        assert result.avg_price == 48.5

    def test_get_balance_no_position_returns_none(self):
        """잔고가 없으면 None을 반환해야 합니다."""
        self._set_mock_response({
            "result": {"items": [], "overview": {}},
        })
        broker = self._create_broker()
        result = broker.get_balance("TQQQ", "NAS")
        assert result is None

    def test_get_purchase_amount_returns_value(self):
        """매수가능금액을 올바르게 반환해야 합니다."""
        self._set_mock_response({
            "result": {"cashBuyingPower": "5000.00"},
        })
        broker = self._create_broker()
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert result.orderable_cash == 5000.0

    def test_get_order_history_normalizes_side(self):
        """side 필드가 "매수"/"매도"로 올바르게 정규화되어야 합니다."""
        self._set_mock_response({
            "result": {
                "orders": [
                    {
                        "orderId": "ord_001",
                        "symbol": "TQQQ",
                        "side": "BUY",
                        "orderType": "LIMIT",
                        "timeInForce": "DAY",
                        "status": "FILLED",
                        "quantity": 10,
                        "price": "50.00",
                        "orderedAt": "2026-06-15T10:30:00+09:00",
                        "execution": {
                            "filledQuantity": 10,
                            "averagePrice": "50.00",
                            "filledAmount": "500.00",
                        },
                    },
                    {
                        "orderId": "ord_002",
                        "symbol": "TQQQ",
                        "side": "SELL",
                        "orderType": "LIMIT",
                        "timeInForce": "DAY",
                        "status": "FILLED",
                        "quantity": 5,
                        "price": "55.00",
                        "orderedAt": "2026-06-16T14:00:00+09:00",
                        "execution": {
                            "filledQuantity": 5,
                            "averagePrice": "55.00",
                            "filledAmount": "275.00",
                        },
                    },
                ],
                "nextCursor": None,
            },
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")

        assert len(history) == 2
        assert history[0]["sll_buy_dvsn_cd_name"] == "매수"
        assert history[1]["sll_buy_dvsn_cd_name"] == "매도"
        assert history[0]["ft_ccld_qty"] == "10"
        assert history[0]["ft_ccld_unpr3"] == "50.0"
        assert history[0]["odno"] == "ord_001"
        assert history[0]["ord_dt"] == "20260615"
        assert history[0]["ord_tmd"] == "103000"
        assert history[0]["ft_ccld_amt3"] == "500.0"

    def test_get_order_history_empty(self):
        """체결 내역이 없으면 빈 리스트를 반환해야 합니다."""
        self._set_mock_response({
            "result": {"orders": [], "nextCursor": None},
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")
        assert history == []

    def test_place_order_returns_orderresult(self):
        """성공적인 주문은 OrderResult를 반환해야 합니다."""
        self._set_mock_response({
            "result": {"orderId": "mock_order_123"},
        })
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "NASDAQ", "BUY", 10, 50.0, "LIMIT")

        assert result is not None
        assert isinstance(result, OrderResult)
        assert result.order_id == "mock_order_123"
        assert result.is_reservation is False

    def test_place_order_loc_uses_cls_time_in_force(self):
        """LOC 주문은 timeInForce=CLS로 변환되어야 합니다."""
        calls = {}

        def _capture_post(path, token, json_body=None, extra_headers=None):
            calls["body"] = json_body
            return _make_response({"result": {"orderId": "mock_loc_001"}})

        self._mock_session.post.side_effect = _capture_post
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "NASDAQ", "BUY", 10, 50.0, "LOC")

        assert result is not None
        assert calls["body"]["orderType"] == "LIMIT"
        assert calls["body"]["timeInForce"] == "CLS"

    def test_place_order_sell_moc_converts_to_loc_0_01(self):
        """SELL MOC는 토스 미지원 → LOC($0.01)로 변환되어 종가 체결되어야 합니다."""
        calls = {}

        def _capture_post(path, token, json_body=None, extra_headers=None):
            calls["body"] = json_body
            return _make_response({"result": {"orderId": "mock_moc_001"}})

        self._mock_session.post.side_effect = _capture_post
        broker = self._create_broker()
        result = broker.place_order("SOXL", "NYSE", "SELL", 10, 52.0, "MOC")

        assert result is not None
        assert calls["body"]["side"] == "SELL"
        assert calls["body"]["orderType"] == "LIMIT"
        assert calls["body"]["timeInForce"] == "CLS"
        assert calls["body"]["price"] == 0.01

    def test_place_order_buy_moc_raises(self):
        """BUY MOC는 변환하지 않고 지원하지 않는 유형으로 거부해야 합니다."""
        broker = self._create_broker()
        with pytest.raises(OrderError, match="지원하지 않는 주문 유형"):
            broker.place_order("TQQQ", "NASDAQ", "BUY", 10, 52.0, "MOC")

    def test_place_order_invalid_type_raises(self):
        """지원하지 않는 주문 유형은 OrderError가 발생해야 합니다."""
        broker = self._create_broker()
        with pytest.raises(OrderError, match="지원하지 않는 주문 유형"):
            broker.place_order("TQQQ", "NASDAQ", "BUY", 10, 50.0, "INVALID")

    # ── 토스 거래소 코드 매핑 ────────────────────────────────────────
    # 토스는 미국 주식 거래소 이름을 그대로 사용

    def test_exchange_code_nas_to_nasdaq(self):
        broker = self._create_broker()
        assert broker.exchange_code("NAS") == "NASDAQ"

    def test_exchange_code_nys_to_nyse(self):
        broker = self._create_broker()
        assert broker.exchange_code("NYS") == "NYSE"

    def test_exchange_code_ams_to_amex(self):
        broker = self._create_broker()
        assert broker.exchange_code("AMS") == "AMEX"

    # ── Base 계약 테스트 오버라이드 ────────────────────────────────────

    def test_place_order_returns_orderresult_or_none(self):
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "NASDAQ", "BUY", 1, 50.0, "LIMIT")
        if result is not None:
            assert isinstance(result, OrderResult)
            assert isinstance(result.order_id, str)
            assert isinstance(result.order_time, str)
            assert isinstance(result.is_reservation, bool)


# ═══════════════════════════════════════════════════════════════════════
# NHPlugBroker 계약 테스트
# ═══════════════════════════════════════════════════════════════════════

@pytest.mark.nhplug
@pytest.mark.usefixtures("_patch_nhplug_dependencies")
class TestNHPlugBrokerContract(BrokerContractTest):
    """
    NHPlugBroker 인터페이스 계약 테스트.

    NHPlugSession.request를 mock하여 실제 API 호출 없이
    모든 Broker 계약을 검증합니다.
    """

    @pytest.fixture(autouse=True)
    def _patch_nhplug_dependencies(self, request):
        """
        NHPlugBroker가 의존하는 모듈들을 patch합니다.

        - NHPlugSession → mock 인스턴스 반환
        - get_access_token → 가짜 토큰 반환
        - is_us_trading_day → True
        - get_kst_now → 고정 시각
        - config.BROKER_CONFIG, config.BROKER_MODE, config.HTTP_TIMEOUT → 가짜 값
        """
        fixed_kst = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)

        target = "broker.nhplug.adapter"
        patches = [
            patch(f"{target}.NHPlugSession"),
            patch(f"{target}.get_access_token", return_value="mock_token"),
            patch(f"{target}.is_us_trading_day", return_value=True),
            patch(f"{target}.get_kst_now", return_value=fixed_kst),
            patch("config.BROKER_CONFIG", {
                "app_key": "test",
                "app_secret": "test",
                "account_no": "12345678",
                "acct_type": "01",
                "domain": "https://api.nhplug.com:8443",
                "live_domain": "https://api.nhplug.com:8443",
            }),
            patch("config.BROKER_MODE", "real"),
            patch("config.HTTP_TIMEOUT", (10, 30)),
        ]

        for p in patches:
            p.start()
            request.addfinalizer(p.stop)

        # NHPlugSession mock: 인스턴스 설정
        mock_session_cls = sys.modules[f"{target}"].NHPlugSession
        mock_session_instance = MagicMock()
        mock_session_cls.return_value = mock_session_instance
        self._mock_session = mock_session_instance

        # 기본 응답: 모든 API가 기본적으로 성공하는 응답
        self._setup_default_responses(mock_session_instance)

    def _setup_default_responses(self, mock_session):
        """
        mock NHPlugSession.request에 경로 기반 기본 성공 응답을 설정합니다.

        NHPLUG는 모든 TR이 POST이며 경로로 API를 구분하므로
        side_effect에서 path를 기준으로 라우팅합니다.
        """
        def _side_effect(method, path, token, json_body=None, extra_headers=None, domain=None):
            if "quote/v1/current" in path:
                return _make_response({
                    "Output_0": {"trdprc": "52.00", "open_prc": "50.00"},
                    "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
                })
            elif "inquiry/v1/balance" in path:
                return _make_response({
                    "Output_1": [],
                    "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
                })
            elif "inquiry/v1/buyableAmount" in path:
                return _make_response({
                    "Output_0": {"orr_pbl_amt": "5000.00"},
                    "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
                })
            elif "inquiry/v1/dailyTransaction" in path:
                return _make_response({
                    "Output_0": [],
                    "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
                })
            elif "quote/v1/period" in path:
                return _make_response({
                    "Output_1": [],
                    "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
                })
            elif "order/v1/buy" in path or "order/v1/sell" in path:
                return _make_response({
                    "Output_0": {"orr_no": "202606150001"},
                    "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
                })
            else:
                return _make_response({
                    "Output_0": {},
                    "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
                })

        mock_session.request.side_effect = _side_effect

    def _create_broker(self):
        """mock이 주입된 NHPlugBroker 인스턴스를 반환."""
        from broker.nhplug.adapter import NHPlugBroker
        broker = NHPlugBroker()
        # rate-limit 대기 시간을 0으로 설정해 테스트 속도를 보장합니다.
        broker._rate_limit_wait = 0
        return broker

    def _set_mock_response(self, json_data, status_code=200, headers=None):
        """side_effect를 제거하고 return_value로 단일 응답을 설정합니다."""
        self._mock_session.request.side_effect = None
        self._mock_session.request.return_value = _make_response(
            json_data, status_code, headers
        )

    # ── NHPLUG 전용 테스트 ────────────────────────────────────────────

    def test_get_stock_price_values(self):
        """반환된 StockPrice의 open/last 값이 Output_0 응답과 일치해야 합니다."""
        self._set_mock_response({
            "Output_0": {"open_prc": "50.00", "trdprc": "52.50"},
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        result = broker.get_stock_price("TQQQ", "NAS")
        assert result.open == 50.0
        assert result.last == 52.50

    def test_get_stock_price_lowercase_output(self):
        """소문자 output 키도 방어적으로 처리되어야 합니다."""
        self._set_mock_response({
            "output": {"open_prc": "50.00", "trdprc": "52.50"},
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        result = broker.get_stock_price("TQQQ", "NAS")
        assert result.open == 50.0
        assert result.last == 52.50

    def test_get_stock_price_raises_brokererror_on_message_envelope(self):
        """message 봉투(msg_code != 00000) 응답에서 BrokerError가 발생해야 합니다."""
        self._set_mock_response({
            "message": {"msg_code": "E0001", "usr_msg": "현재가 조회 실패"},
        })
        broker = self._create_broker()
        with pytest.raises(BrokerError, match="현재가 조회 실패"):
            broker.get_stock_price("TQQQ", "NAS")

    def test_get_stock_quotation_returns_tradable(self):
        """NHPLUG 현재가 응답에서 tradable=True(기본값)와 last가 반환되어야 합니다."""
        self._set_mock_response({
            "Output_0": {"trdprc": "52.00"},
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        result = broker.get_stock_quotation("TQQQ", "NAS")
        assert result.tradable is True
        assert result.last == 52.0

    def test_get_balance_returns_none_when_no_position(self):
        """잔고가 없으면 None을 반환해야 합니다."""
        self._set_mock_response({
            "Output_1": [],
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        result = broker.get_balance("TQQQ", "NAS")
        assert result is None

    def test_get_balance_with_position(self):
        """잔고가 있으면 Balance dataclass를 반환해야 합니다."""
        self._set_mock_response({
            "Output_1": [
                {"iem_cd": "TQQQ", "cns_bse_bnc_qty": "10", "fc_phs_uit_pr": "48.50"},
            ],
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        result = broker.get_balance("TQQQ", "NAS")
        assert result is not None
        assert result.quantity == 10
        assert result.avg_price == 48.50

    def test_get_purchase_amount_returns_amount(self):
        """매수가능금액이 PurchaseAmount로 반환되어야 합니다."""
        self._set_mock_response({
            "Output_0": {"orr_pbl_amt": "5000.00"},
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert isinstance(result, PurchaseAmount)
        assert result.orderable_cash == 5000.0

    def test_get_order_history_with_data(self):
        """get_order_history가 각 항목에 표준 필드를 포함해야 합니다."""
        self._set_mock_response({
            "Output_0": [
                {
                    "ord_dt": "20260615",
                    "ord_tmd": "093000",
                    "prdt_name": "TQQQ",
                    "sll_buy_dvsn_cd_name": "매수",
                    "ft_ord_qty": "5",
                    "ft_ccld_qty": "5",
                    "ft_ccld_unpr3": "54.00",
                    "ft_ccld_amt3": "270.00",
                    "nccs_qty": "0",
                    "prcs_stat_name": "체결완료",
                    "tr_mket_name": "NASDAQ",
                    "tr_crcy_cd": "USD",
                    "odno": "36267",
                    "ovrs_excg_cd": "NASD",
                }
            ],
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")

        assert len(history) == 1
        item = history[0]

        standard_fields = {
            "ord_dt", "ord_tmd", "ord_datetime_kst", "ord_datetime_utc",
            "prdt_name", "sll_buy_dvsn_cd_name", "ft_ord_qty", "ft_ccld_qty",
            "ft_ccld_unpr3", "ft_ccld_amt3", "nccs_qty", "prcs_stat_name",
            "tr_mket_name", "tr_crcy_cd", "odno", "ovrs_excg_cd",
        }
        missing = standard_fields - set(item.keys())
        assert not missing, f"표준 필드 누락: {missing}"

        assert item["ord_dt"] == "20260615"
        assert item["sll_buy_dvsn_cd_name"] == "매수"
        assert item["ft_ccld_qty"] == "5"
        assert item["odno"] == "36267"

    def test_get_order_history_missing_qty_field_omits_ft_ord_qty(self):
        """GSB10030 원주문 수량(orr_qty)이 없으면 "0"을 합성하지 않습니다."""
        self._set_mock_response({
            "Output_0": [
                {
                    "orr_dt": "20260615",
                    "orr_no": "36267",
                    "iem_cd": "TQQQ",
                    "sby_dit_nm": "2",
                    "cns_qty": "1",
                    "cns_pr": "54.00",
                    "ny_cns_orr_qty": "0",
                    "tr_mket_name": "NASDAQ",
                }
            ],
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")

        assert len(history) == 1
        assert "ft_ord_qty" not in history[0]
        assert history[0]["ft_ccld_qty"] == "1"

    def test_normalize_order_item_missing_qty_field_omits_ft_ord_qty(self):
        """KIS 호환 필드 경로에서도 수량 필드가 없으면 키를 생략합니다."""
        broker = self._create_broker()
        row = broker._normalize_order_item({
            "ord_dt": "20260615",
            "ord_tmd": "093000",
            "prdt_name": "TQQQ",
            "sll_buy_dvsn_cd_name": "매수",
            "ft_ccld_qty": "1",
        })

        assert "ft_ord_qty" not in row
        assert row["ft_ccld_qty"] == "1"

    def test_get_order_history_empty(self):
        """체결 내역이 없으면 빈 리스트를 반환해야 합니다."""
        self._set_mock_response({
            "Output_0": [],
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        history = broker.get_order_history("TQQQ", "NAS")
        assert history == []

    def test_place_order_returns_orderresult(self):
        """성공적인 주문은 OrderResult(order_id, order_time, is_reservation=False)를 반환."""
        self._set_mock_response({
            "Output_0": {"orr_no": "202606150001"},
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

        assert result is not None
        assert isinstance(result, OrderResult)
        assert result.order_id == "202606150001"
        assert result.is_reservation is False

    def test_place_order_message_envelope_raises_order_not_accepted(self):
        """message 봉투 거부 응답은 OrderNotAcceptedError로 래핑되어야 합니다."""
        self._set_mock_response({
            "message": {"msg_code": "E0001", "usr_msg": "주문 거부"},
        })
        broker = self._create_broker()
        with pytest.raises(OrderNotAcceptedError, match="주문 거부"):
            broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

    def test_place_order_rsp_cd_error_raises_order_not_accepted(self):
        """rsp_cd 비성공 코드(예: 14580 모의투자 장종료)는 OrderNotAcceptedError로 처리되어야 합니다."""
        self._set_mock_response({
            "rsp_cd": "14580",
            "rsp_msg": "모의투자 장종료 입니다.",
        })
        broker = self._create_broker()
        with pytest.raises(OrderNotAcceptedError, match="모의투자 장종료"):
            broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

    def test_get_stock_price_rsp_cd_error_raises_brokererror(self):
        """조회 API에서 rsp_cd 비성공 코드 응답은 BrokerError로 처리되어야 합니다."""
        self._set_mock_response({
            "rsp_cd": "14580",
            "rsp_msg": "모의투자 장종료 입니다.",
        })
        broker = self._create_broker()
        with pytest.raises(BrokerError, match="모의투자 장종료"):
            broker.get_stock_price("TQQQ", "NAS")

    def test_get_purchase_amount_rsp_cd_xa102_is_success(self):
        """rsp_cd=XA102(모의투자 조회 완료)는 성공으로 처리되어야 합니다."""
        self._set_mock_response({
            "rsp_cd": "XA102",
            "rsp_msg": "모의투자 조회가 완료되었습니다",
            "Output_0": {"orr_pbl_amt": "5000.00"},
        })
        broker = self._create_broker()
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert isinstance(result, PurchaseAmount)
        assert result.orderable_cash == 5000.0

    def test_place_order_loc_converts_to_limit_in_demo(self):
        """데모 모드에서 LOC 주문은 LIMIT(00)으로 변환되어 전송되어야 합니다."""
        calls = {}

        def _capture(method, path, token, json_body=None, extra_headers=None, domain=None):
            calls["body"] = json_body
            return _make_response({
                "Output_0": {"orr_no": "demo_loc_001"},
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _capture

        from broker.nhplug.adapter import NHPlugBroker
        with patch("config.BROKER_MODE", "demo"):
            broker = NHPlugBroker()
            broker._rate_limit_wait = 0
            result = broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LOC")

        assert result is not None
        assert calls["body"]["tr_cd"] == "GSO10010"
        assert calls["body"]["Input_0"]["ahi_nmn_pr_tp_cd"] == "00"
        assert calls["body"]["Input_0"]["fc_sec_trd_nat_cd"] == "200"
        assert calls["body"]["Input_0"]["iem_cd"] == "TQQQ"
        # orr_qty는 integer(int64), fc_orr_uit_pr는 number(double) — 문자열 금지
        assert calls["body"]["Input_0"]["orr_qty"] == 1
        assert isinstance(calls["body"]["Input_0"]["orr_qty"], int)
        assert calls["body"]["Input_0"]["fc_orr_uit_pr"] == 50.0
        assert isinstance(calls["body"]["Input_0"]["fc_orr_uit_pr"], float)
        assert calls["body"]["Input_0"]["wtm_cur_knd_cd"] == "1"

    def test_place_order_moc_keeps_14_in_real(self):
        """실전 모드에서 MOC 주문은 MOC(14)로 유지되어 전송되어야 합니다."""
        calls = {}

        def _capture(method, path, token, json_body=None, extra_headers=None, domain=None):
            calls["body"] = json_body
            return _make_response({
                "Output_0": {"orr_no": "real_moc_001"},
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _capture
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "MOC")

        assert result is not None
        assert calls["body"]["tr_cd"] == "GSO10010"
        assert calls["body"]["Input_0"]["ahi_nmn_pr_tp_cd"] == "14"
        assert calls["body"]["Input_0"]["wtm_cur_knd_cd"] == "1"

    def test_place_order_sell_has_no_wtm_cur_knd_cd(self):
        """매도 주문에는 wtm_cur_knd_cd가 포함되지 않아야 합니다 (매수 전용)."""
        calls = {}

        def _capture(method, path, token, json_body=None, extra_headers=None, domain=None):
            calls["body"] = json_body
            return _make_response({
                "Output_0": {"orr_no": "real_sell_001"},
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _capture
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "200", "SELL", 1, 50.0, "LIMIT")

        assert result is not None
        assert calls["body"]["tr_cd"] == "GSO10020"
        assert calls["body"]["Input_0"]["ahi_nmn_pr_tp_cd"] == "00"
        assert "wtm_cur_knd_cd" not in calls["body"]["Input_0"]

    # ── 계좌번호 자동 조회 (acct_no) ──────────────────────────────────

    def test_get_account_no_uses_configured_value(self):
        """NHPLUG_ACCT_NO 설정 시 설정값을 사용하고 acctinfo를 호출하지 않아야 합니다."""
        calls = []

        def _capture(method, path, token, json_body=None, extra_headers=None, domain=None):
            calls.append({"path": path, "body": json_body})
            if "order/v1/buy" in path:
                return _make_response({
                    "Output_0": {"orr_no": "cfg_acct_001"},
                    "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
                })
            return _make_response({
                "Output_0": {},
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _capture
        broker = self._create_broker()  # fixture가 account_no="12345678" 설정
        result = broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

        assert result is not None
        # acctinfo를 호출하지 않고 설정값을 그대로 사용해야 합니다.
        assert "/n2/acctinfo" not in [c["path"] for c in calls]
        assert calls[-1]["body"]["Input_0"]["act_no"] == "12345678"

    def test_get_account_no_auto_selects_from_acctinfo(self):
        """NHPLUG_ACCT_NO 미설정 시 BrokerError가 발생하고 acctinfo를 호출하지 않아야 합니다."""
        calls = []

        def _capture(method, path, token, json_body=None, extra_headers=None, domain=None):
            calls.append({"path": path, "body": json_body})
            return _make_response({
                "Output_0": {"orr_no": "should_not_succeed"},
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _capture

        from broker.nhplug.adapter import NHPlugBroker
        with patch("config.BROKER_MODE", "demo"), patch("config.BROKER_CONFIG", {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "",
            "acct_type": "03",
            "domain": "https://moapi.nhplug.com:8443",
        }):
            broker = NHPlugBroker()
            broker._rate_limit_wait = 0
            with pytest.raises(BrokerError, match="NHPLUG_ACCT_NO"):
                broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

        # 자동 선택 제거 — acctinfo나 주문 API를 호출하지 않아야 합니다.
        assert "/n2/acctinfo" not in [c["path"] for c in calls]
        assert not any("order/v1/buy" in c["path"] for c in calls)

    def test_get_account_no_real_prefers_01(self):
        """실전 모드에서도 NHPLUG_ACCT_NO 미설정 시 BrokerError가 발생해야 합니다."""
        calls = []

        def _capture(method, path, token, json_body=None, extra_headers=None, domain=None):
            calls.append({"path": path, "body": json_body})
            return _make_response({
                "Output_0": {"orr_no": "should_not_succeed"},
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _capture

        from broker.nhplug.adapter import NHPlugBroker
        with patch("config.BROKER_MODE", "real"), patch("config.BROKER_CONFIG", {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "",
            "acct_type": "01",
            "domain": "https://api.nhplug.com:8443",
        }):
            broker = NHPlugBroker()
            broker._rate_limit_wait = 0
            with pytest.raises(BrokerError, match="NHPLUG_ACCT_NO"):
                broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

        assert "/n2/acctinfo" not in [c["path"] for c in calls]

    def test_get_account_no_raises_when_no_matching_account(self):
        """NHPLUG_ACCT_NO 미설정 시 BrokerError가 발생해야 합니다 (계좌 자동 조회 없음)."""
        calls = []

        def _capture(method, path, token, json_body=None, extra_headers=None, domain=None):
            calls.append({"path": path, "body": json_body})
            return _make_response({"Output_0": {}})

        self._mock_session.request.side_effect = _capture

        from broker.nhplug.adapter import NHPlugBroker
        with patch("config.BROKER_MODE", "demo"), patch("config.BROKER_CONFIG", {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "",
            "acct_type": "03",
            "domain": "https://moapi.nhplug.com:8443",
        }):
            broker = NHPlugBroker()
            broker._rate_limit_wait = 0
            with pytest.raises(BrokerError, match="NHPLUG_ACCT_NO"):
                broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

        assert "/n2/acctinfo" not in [c["path"] for c in calls]

    # ── 토큰 발급 도메인 (항상 운영 도메인) ────────────────────────────

    def test_get_token_uses_live_domain_in_demo(self):
        """데모 모드에서도 공유 토큰 범위는 운영 도메인 기준이어야 합니다."""
        captured = {}

        def _fake_get_token_snapshot(domain, app_key, app_secret, *, consumer=None):
            captured["domain"] = domain
            return MagicMock(token="mock_token", generation="1" * 32, issued_at=1.0)

        from broker.nhplug.adapter import NHPlugBroker
        with patch("config.BROKER_MODE", "demo"), patch("config.BROKER_CONFIG", {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "",
            "acct_type": "03",
            "domain": "https://moapi.nhplug.com:8443",
            "live_domain": "https://api.nhplug.com:8443",
        }), patch(
            "broker.nhplug.adapter.get_token_snapshot",
            side_effect=_fake_get_token_snapshot,
        ):
            broker = NHPlugBroker()
            broker._rate_limit_wait = 0
            broker.get_stock_price("TQQQ", "NAS")

        assert captured["domain"] == "https://api.nhplug.com:8443"

    def test_get_access_token_reads_shared_state_without_issuance(self):
        """get_access_token은 독립 발급 없이 운영 도메인 기준 scope의 공유 상태를 읽습니다."""
        import tempfile
        import time
        from broker.nhplug import auth as nhplug_auth
        from broker.nhplug.shared_token import credential_digest, scope_digest

        app_key, app_secret = "test", "test"
        scope = scope_digest(app_key)
        cred = credential_digest(app_key, app_secret)
        state = {
            "version": 3, "credential": cred, "token": "mock_token",
            "generation": "1" * 32, "exp": time.time() + 3600, "invalid": False,
            "issue_not_before": 0, "blocked_until": 0, "issuance_status": "ready",
            "issuance_attempted_at": 1.0,
        }

        class _Store:
            def read(self):
                return dict(state)

        consumer = nhplug_auth.SharedTokenConsumer(
            app_key, app_secret, store=_Store(), config_root="/nonexistent"
        )
        with tempfile.TemporaryDirectory() as d:
            consumer._config_root = d
            mock_session = MagicMock()
            token = nhplug_auth.get_access_token(
                domain="https://moapi.nhplug.com:8443",
                app_key=app_key,
                app_secret=app_secret,
                timeout=(10, 30),
                session=mock_session,
                consumer=consumer,
            )
        assert token == "mock_token"
        assert scope == scope_digest(app_key, "https://api.nhplug.com:8443")
        mock_session.post.assert_not_called()

    # ── 시세 API 운영 서버 라우팅 (모의 서버는 시세 미지원) ────────────

    def test_quote_current_uses_live_domain_in_demo(self):
        """데모 모드에서도 시세(current)는 운영 도메인으로 호출되어야 합니다."""
        captured = {}

        def _side_effect(method, path, token, json_body=None, extra_headers=None, domain=None):
            captured["path"] = path
            captured["domain"] = domain
            return _make_response({
                "Output_0": {"trdprc": "52.00", "open_prc": "50.00"},
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _side_effect

        from broker.nhplug.adapter import NHPlugBroker
        with patch("config.BROKER_MODE", "demo"), patch("config.BROKER_CONFIG", {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "12345678",
            "acct_type": "03",
            "domain": "https://moapi.nhplug.com:8443",
            "live_domain": "https://api.nhplug.com:8443",
        }):
            broker = NHPlugBroker()
            broker._rate_limit_wait = 0
            broker.get_stock_price("TQQQ", "NAS")

        assert captured["path"] == "/gbstock/quote/v1/current"
        assert captured["domain"] == "https://api.nhplug.com:8443"

    def test_quote_period_uses_live_domain_in_demo(self):
        """데모 모드에서도 기간별시세(period)는 운영 도메인으로 호출되어야 합니다."""
        captured = {}

        def _side_effect(method, path, token, json_body=None, extra_headers=None, domain=None):
            captured["path"] = path
            captured["domain"] = domain
            return _make_response({
                "Output_1": [{"close_prc": "52.00"}],
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _side_effect

        from broker.nhplug.adapter import NHPlugBroker
        with patch("config.BROKER_MODE", "demo"), patch("config.BROKER_CONFIG", {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "12345678",
            "acct_type": "03",
            "domain": "https://moapi.nhplug.com:8443",
            "live_domain": "https://api.nhplug.com:8443",
        }):
            broker = NHPlugBroker()
            broker._rate_limit_wait = 0
            broker.get_daily_closes("TQQQ", "NAS", days=5)

        assert captured["path"] == "/gbstock/quote/v1/period"
        assert captured["domain"] == "https://api.nhplug.com:8443"

    def test_inquiry_keeps_mode_domain_in_demo(self):
        """데모 모드에서 조회(balance)는 모의 도메인(domain 미지정)으로 호출되어야 합니다."""
        captured = {}

        def _side_effect(method, path, token, json_body=None, extra_headers=None, domain=None):
            captured["path"] = path
            captured["domain"] = domain
            return _make_response({
                "Output_1": [],
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _side_effect

        from broker.nhplug.adapter import NHPlugBroker
        with patch("config.BROKER_MODE", "demo"), patch("config.BROKER_CONFIG", {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "12345678",
            "acct_type": "03",
            "domain": "https://moapi.nhplug.com:8443",
            "live_domain": "https://api.nhplug.com:8443",
        }):
            broker = NHPlugBroker()
            broker._rate_limit_wait = 0
            broker.get_balance("TQQQ", "NAS")

        assert captured["path"] == "/gbstock/inquiry/v1/balance"
        # domain 미지정(None) → 세션이 모드별 도메인(moapi)을 사용합니다.
        assert captured["domain"] is None

    def test_order_keeps_mode_domain_in_demo(self):
        """데모 모드에서 주문(buy)은 모의 도메인(domain 미지정)으로 호출되어야 합니다."""
        captured = {}

        def _side_effect(method, path, token, json_body=None, extra_headers=None, domain=None):
            captured["path"] = path
            captured["domain"] = domain
            return _make_response({
                "Output_0": {"orr_no": "demo_order_001"},
                "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
            })

        self._mock_session.request.side_effect = _side_effect

        from broker.nhplug.adapter import NHPlugBroker
        with patch("config.BROKER_MODE", "demo"), patch("config.BROKER_CONFIG", {
            "app_key": "test",
            "app_secret": "test",
            "account_no": "12345678",
            "acct_type": "03",
            "domain": "https://moapi.nhplug.com:8443",
            "live_domain": "https://api.nhplug.com:8443",
        }):
            broker = NHPlugBroker()
            broker._rate_limit_wait = 0
            broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

        assert captured["path"] == "/gbstock/order/v1/buy"
        # domain 미지정(None) → 세션이 모드별 도메인(moapi)을 사용합니다.
        assert captured["domain"] is None

    def test_session_request_uses_domain_param(self):
        """NHPlugSession.request는 domain 파라미터로 URL 베이스를 결정해야 합니다."""
        from broker.nhplug.session import NHPlugSession

        session = NHPlugSession(
            "https://moapi.nhplug.com:8443",
            app_key="test",
            app_secret="test",
            timeout=(10, 30),
        )
        # 내부 requests.Session을 mock (실제 네트워크 호출 방지)
        session._session = MagicMock()
        session._session.request.return_value = _make_response({
            "Output_0": {},
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })

        # domain 지정 → 운영 도메인 URL
        session.request(
            "POST", "/gbstock/quote/v1/current", "mock_token",
            json_body={}, domain="https://api.nhplug.com:8443",
        )
        url = session._session.request.call_args[0][1]
        assert url == "https://api.nhplug.com:8443/gbstock/quote/v1/current"

        # domain 미지정 → 모드별 도메인(moapi) URL
        session.request(
            "POST", "/gbstock/inquiry/v1/balance", "mock_token", json_body={},
        )
        url = session._session.request.call_args[0][1]
        assert url == "https://moapi.nhplug.com:8443/gbstock/inquiry/v1/balance"

    def test_place_order_network_timeout_raises_ordererror(self):
        """네트워크 타임아웃은 OrderError(접수 불확실)로 래핑되어야 합니다."""
        self._mock_session.request.side_effect = requests.exceptions.Timeout(
            "connection timed out"
        )
        broker = self._create_broker()
        with pytest.raises(OrderError) as excinfo:
            broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
        # OrderNotAcceptedError(미접수 확정)가 아닌 일반 OrderError여야 합니다.
        assert not isinstance(excinfo.value, OrderNotAcceptedError)

    def test_get_daily_closes_returns_oldest_first(self):
        """get_daily_closes는 오래된 순으로 정렬된 종가 리스트를 반환해야 합니다."""
        self._set_mock_response({
            "Output_1": [
                {"close_prc": "55.00"},
                {"close_prc": "54.00"},
                {"close_prc": "53.00"},
                {"close_prc": "52.00"},
                {"close_prc": "51.00"},
            ],
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        closes = broker.get_daily_closes("TQQQ", "NAS", days=5)
        assert closes == [51.0, 52.0, 53.0, 54.0, 55.0]

    def test_daily_candles_include_trade_date(self):
        """NHPLUG 일봉은 trade_date(YYYYMMDD)를 세션 날짜로 제공합니다 (오래된 순)."""
        self._set_mock_response({
            "Output_1": [
                {"trade_date": "20261113", "close_prc": "55.00"},
                {"trade_date": "20261112", "close_prc": "54.00"},
            ],
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        })
        broker = self._create_broker()
        assert broker.get_daily_candles("TQQQ", "NAS", days=5) == [
            {"date": "2026-11-12", "close": 54.0},
            {"date": "2026-11-13", "close": 55.0},
        ]
        assert broker.get_daily_closes("TQQQ", "NAS", days=5) == [54.0, 55.0]

    # ── NHPLUG 거래소 코드 매핑 (NHPLUG 전용) ─────────────────────────
    # NHPLUG는 미국 주식 모두 fc_sec_trd_nat_cd="200"을 사용합니다 (NAS/NYS/AMS 구분 없음)

    def test_exchange_code_nas_to_200(self):
        broker = self._create_broker()
        assert broker.exchange_code("NAS") == "200"

    def test_exchange_code_nys_to_200(self):
        broker = self._create_broker()
        assert broker.exchange_code("NYS") == "200"

    def test_exchange_code_ams_to_200(self):
        broker = self._create_broker()
        assert broker.exchange_code("AMS") == "200"

    # ── Base 계약 테스트 오버라이드 ────────────────────────────────────
    # NHPLUG place_order는 broker.exchange_code()로 변환된 API 국가코드("200")를 받습니다.

    def test_place_order_returns_orderresult_or_none(self):
        broker = self._create_broker()
        result = broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
        if result is not None:
            assert isinstance(result, OrderResult)
            assert isinstance(result.order_id, str)
            assert isinstance(result.order_time, str)
            assert isinstance(result.is_reservation, bool)


# ═══════════════════════════════════════════════════════════════════════
# TestLSBrokerContract — LS 증권 예수금/매수가능금액 조회 계약 테스트
# ═══════════════════════════════════════════════════════════════════════


class TestLSBrokerContract:
    """
    LSBroker 인터페이스 계약 테스트 — 예수금·매수가능금액 조회 (COSOQ02701 / COSOQ00201).

    requests.Session.post를 mock하여 실제 API 호출 없이
    COSOQ02701(예수금 전용) → COSOQ00201(종합잔고평가) 폴백 체인을 검증합니다.
    """

    @pytest.fixture(autouse=True)
    def _patch_ls_dependencies(self, request):
        """
        LSBroker가 의존하는 모듈들을 patch합니다.

        - get_access_token → 가짜 토큰 반환
        - get_kst_now → 고정 시각 (BaseDt 고정)
        - config.BROKER_CONFIG / BROKER_MODE / HTTP_TIMEOUT → 가짜 값
        - requests.Session.post → mock (실제 HTTP 호출 차단)
        """
        fixed_kst = datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)

        target = "broker.ls.adapter"
        patches = [
            patch(f"{target}.get_access_token", return_value={"access_token": "mock_token"}),
            patch(f"{target}.get_kst_now", return_value=fixed_kst),
            patch("config.BROKER_CONFIG", {
                "app_key": "test_app_key",
                "app_secret": "test_app_secret",
                "domain": "https://openapi.ls-sec.co.kr:8080",
            }),
            patch("config.BROKER_MODE", "real"),
            patch("config.HTTP_TIMEOUT", (10, 30)),
            patch("requests.Session.post"),
        ]

        for p in patches:
            p.start()
            request.addfinalizer(p.stop)

        self._mock_post = sys.modules[f"{target}"].requests.Session.post
        self._setup_default_responses()

    def _setup_default_responses(self):
        """mock post에 경로/TR 기반 기본 성공 응답을 설정합니다."""

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            tr_id = (headers or {}).get("tr_cd", "")

            if tr_id == "COSOQ02701":
                return _make_response({
                    "rsp_cd": "00136",
                    "rsp_msg": "조회가 완료되었습니다.",
                    "COSOQ02701OutBlock3": [{
                        "CrcyCode": "USD",
                        "FcurrOrdAbleAmt": "126.35",
                    }]
                })
            if tr_id == "COSOQ00201":
                return _make_response({
                    "rsp_cd": "00000",
                    "rsp_msg": "정상",
                    "COSOQ00201OutBlock3": [{
                        "CrcyCode": "USD",
                        "FcurrOrdAbleAmt": "5000.00",
                    }],
                    "COSOQ00201OutBlock4": [],
                })
            return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})

        self._mock_post.side_effect = _post_side_effect

    def _create_broker(self):
        """mock이 주입된 LSBroker 인스턴스를 반환."""
        from broker.ls.adapter import LSBroker
        return LSBroker()

    def _set_mock_response(self, json_data, status_code=200, headers=None):
        """side_effect를 제거하고 return_value로 단일 응답을 설정합니다."""
        self._mock_post.side_effect = None
        self._mock_post.return_value = _make_response(json_data, status_code, headers)

    def test_daily_candles_include_g3204_date(self):
        """LS g3204 일봉은 date(YYYYMMDD)를 세션 날짜로 제공합니다 (응답은 오래된순)."""
        self._set_mock_response({"rsp_cd": "00000", "g3204OutBlock1": [
            {"date": "20261112", "close": "54.00"},
            {"date": "20261113", "close": "55.00"},
        ]})
        broker = self._create_broker()
        assert broker.get_daily_candles("TQQQ", "NAS", days=5) == [
            {"date": "2026-11-12", "close": 54.0},
            {"date": "2026-11-13", "close": 55.0},
        ]
        assert broker.get_daily_closes("TQQQ", "NAS", days=5) == [54.0, 55.0]

    def test_daily_candles_finnhub_fallback_uses_timestamps(self, monkeypatch):
        """g3204 실패 시 Finnhub fallback 도 t(Unix 초)를 세션 날짜로 변환합니다."""
        monkeypatch.setattr("broker.ls.adapter.FINNHUB_API_KEY", "fake-key")
        self._set_mock_response({"rsp_cd": "IGW00215", "rsp_msg": "거부"})
        broker = self._create_broker()
        t12 = int(datetime(2026, 11, 12, tzinfo=timezone.utc).timestamp())
        t13 = int(datetime(2026, 11, 13, tzinfo=timezone.utc).timestamp())
        fake_resp = MagicMock()
        fake_resp.json.return_value = {"s": "ok", "c": [54.0, 55.0], "t": [t12, t13]}
        broker._session.get = MagicMock(return_value=fake_resp)
        assert broker.get_daily_candles("TQQQ", "NAS", days=5) == [
            {"date": "2026-11-12", "close": 54.0},
            {"date": "2026-11-13", "close": 55.0},
        ]

    def test_finnhub_fallback_error_does_not_leak_token(self, monkeypatch, capsys):
        """g3204+Finnhub 이중 실패 시 HTTP 예외의 token= URL 이 로그에 노출되지 않습니다."""
        token = "synthetic-token-12345"
        monkeypatch.setattr("broker.ls.adapter.FINNHUB_API_KEY", token)
        self._set_mock_response({"rsp_cd": "IGW00215", "rsp_msg": "거부"})
        broker = self._create_broker()

        def _raise(url, **kwargs):
            raise requests.exceptions.RequestException(
                f"403 Client Error for url: {url}?token={token}"
            )

        broker._session.get = MagicMock(side_effect=_raise)
        with pytest.raises(BrokerError):
            broker.get_daily_candles("TQQQ", "NAS", days=5)

        out = capsys.readouterr().out
        assert token not in out, "Finnhub 토큰이 로그에 노출되면 안 됩니다"

    # ── COSOQ02701 1차 / COSOQ00201 폴백 ─────────────────────────────

    def test_get_purchase_amount_cosq02701_success(self):
        """COSOQ02701 1차 호출 성공 시 orderable_cash 를 반환해야 합니다."""
        broker = self._create_broker()
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert isinstance(result, PurchaseAmount)
        assert result.orderable_cash == 126.35

    def test_get_purchase_amount_cosq02701_fallback_to_cosq00201(self):
        """COSOQ02701 실패 시 COSOQ00201 로 폴백해야 합니다."""
        broker = self._create_broker()

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            tr_id = (headers or {}).get("tr_cd", "")
            if tr_id == "COSOQ02701":
                return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})
            if tr_id == "COSOQ00201":
                return _make_response({
                    "rsp_cd": "00000",
                    "rsp_msg": "정상",
                    "COSOQ00201OutBlock3": [{
                        "CrcyCode": "USD",
                        "FcurrOrdAbleAmt": "5000.00",
                    }],
                    "COSOQ00201OutBlock4": [],
                })
            return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})

        self._mock_post.side_effect = _post_side_effect
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert result.orderable_cash == 5000.0

    def test_get_purchase_amount_both_fail_brokererror(self):
        """두 TR 모두 실패 시 BrokerError 가 발생해야 합니다."""
        broker = self._create_broker()

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})

        self._mock_post.side_effect = _post_side_effect
        with pytest.raises(BrokerError, match="매수가능금액 조회 실패"):
            broker.get_purchase_amount("TQQQ", "NAS")

    def test_get_purchase_amount_amt_zero_normal(self):
        """FcurrOrdAbleAmt=0 도 정상 결과로 반환해야 합니다 (리버스 MOC 매도 차단 방지)."""
        broker = self._create_broker()

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            tr_id = (headers or {}).get("tr_cd", "")
            if tr_id == "COSOQ02701":
                return _make_response({
                    "rsp_cd": "00136",
                    "rsp_msg": "조회가 완료되었습니다.",
                    "COSOQ02701OutBlock3": [{
                        "CrcyCode": "USD",
                        "FcurrOrdAbleAmt": "0",
                    }]
                })
            return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})

        self._mock_post.side_effect = _post_side_effect
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert result.orderable_cash == 0.0

    # ── _parse_cash_outblock3 단위 테스트 ─────────────────────────────

    def test_parse_cash_outblock3_list(self):
        """리스트 형태의 OutBlock3 에서 통화 일치 항목을 반환해야 합니다."""
        broker = self._create_broker()
        out_block3 = [
            {"CrcyCode": "KRW", "FcurrOrdAbleAmt": "1000.00"},
            {"CrcyCode": "USD", "FcurrOrdAbleAmt": "5000.00"},
        ]
        amt = broker._parse_cash_outblock3(out_block3, "USD")
        assert amt == 5000.0

    def test_parse_cash_outblock3_single_dict(self):
        """단일 dict 형태의 OutBlock3 에서 금액을 반환해야 합니다."""
        broker = self._create_broker()
        out_block3 = {"CrcyCode": "USD", "FcurrOrdAbleAmt": "750.25"}
        amt = broker._parse_cash_outblock3(out_block3, "USD")
        assert amt == 750.25

    def test_parse_cash_outblock3_amt_zero(self):
        """FcurrOrdAbleAmt=0 도 정상 결과로 반환해야 합니다."""
        broker = self._create_broker()
        out_block3 = {"CrcyCode": "USD", "FcurrOrdAbleAmt": "0"}
        amt = broker._parse_cash_outblock3(out_block3, "USD")
        assert amt == 0.0

    def test_parse_cash_outblock3_missing_field(self):
        """FcurrOrdAbleAmt 필드 누락 시 None 을 반환해야 합니다."""
        broker = self._create_broker()
        out_block3 = [{"CrcyCode": "USD"}]
        amt = broker._parse_cash_outblock3(out_block3, "USD")
        assert amt is None

    def test_parse_cash_outblock3_single_no_currency(self):
        """COSOQ02701 단일 행에 CrcyCode 가 없어도 amt 가 있으면 반환해야 한다 (allow_currency_missing=True)."""
        broker = self._create_broker()
        out_block3 = {"FcurrOrdAbleAmt": "300.50"}
        amt = broker._parse_cash_outblock3(out_block3, "USD", allow_currency_missing=True)
        assert amt == 300.50

    def test_parse_cash_outblock3_empty(self):
        """빈 OutBlock3 시 None 을 반환해야 합니다."""
        broker = self._create_broker()
        assert broker._parse_cash_outblock3([], "USD") is None
        assert broker._parse_cash_outblock3(None, "USD") is None

    # ── get_balance COSOQ00201 ────────────────────────────────────────

    def test_get_balance_success(self):
        """COSOQ00201 성공 시 Balance 를 반환해야 합니다."""
        broker = self._create_broker()

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            tr_id = (headers or {}).get("tr_cd", "")
            if tr_id == "COSOQ00201":
                return _make_response({
                    "rsp_cd": "00000",
                    "rsp_msg": "정상",
                    "COSOQ00201OutBlock4": [{
                        "ShtnIsuNo": "TQQQ",
                        "AstkBalQty": "100",
                        "FcstckUprc": "50.00",
                    }],
                })
            return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})

        self._mock_post.side_effect = _post_side_effect
        result = broker.get_balance("TQQQ", "NAS")
        assert isinstance(result, Balance)
        assert result.quantity == 100
        assert result.avg_price == 50.00

    def test_get_balance_no_position_none(self):
        """보유 종목이 없으면 None 을 반환해야 합니다."""
        broker = self._create_broker()

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            tr_id = (headers or {}).get("tr_cd", "")
            if tr_id == "COSOQ00201":
                return _make_response({
                    "rsp_cd": "00000",
                    "rsp_msg": "정상",
                    "COSOQ00201OutBlock4": [],
                })
            return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})

        self._mock_post.side_effect = _post_side_effect
        assert broker.get_balance("TQQQ", "NAS") is None

    # ── R2/R3 후속 보완 검증 ──────────────────────────────────────────

    def test_parse_cash_outblock3_currency_mismatch_reject(self):
        """COSOQ00201 단일 행에서 통화 불일치면 None 을 반환해야 한다 (allow_currency_missing=False)."""
        broker = self._create_broker()
        out_block3 = [{"CrcyCode": "KRW", "FcurrOrdAbleAmt": "1000000"}]
        amt = broker._parse_cash_outblock3(out_block3, "USD")  # allow_currency_missing=False 기본값
        assert amt is None

    def test_parse_cash_outblock3_single_negative_amount(self):
        """단일 행 FcurrOrdAbleAmt 가 음수면 None 을 반환해야 한다 (allow_currency_missing=True)."""
        broker = self._create_broker()
        out_block3 = {"FcurrOrdAbleAmt": "-10"}
        amt = broker._parse_cash_outblock3(out_block3, "USD", allow_currency_missing=True)
        assert amt is None

    def test_parse_cash_outblock3_single_currency_mismatch_reject(self):
        """단일 행에 CrcyCode 가 다른 통화면 None 을 반환해야 한다 (allow_currency_missing=True)."""
        broker = self._create_broker()
        out_block3 = {"CrcyCode": "KRW", "FcurrOrdAbleAmt": "1000000"}
        amt = broker._parse_cash_outblock3(out_block3, "USD", allow_currency_missing=True)
        assert amt is None

    def test_get_purchase_amount_cosq02701_missing_currency_accepted(self):
        """COSOQ02701 단일 행에 CrcyCode 가 없어도 amt 가 있으면 채택한다 (allow_currency_missing=True)."""
        broker = self._create_broker()

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            tr_id = (headers or {}).get("tr_cd", "")
            if tr_id == "COSOQ02701":
                return _make_response({
                    "rsp_cd": "00136",
                    "rsp_msg": "조회가 완료되었습니다.",
                    "COSOQ02701OutBlock3": [{
                        "FcurrOrdAbleAmt": "300.50",  # CrcyCode 누락
                    }]
                })
            return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})

        self._mock_post.side_effect = _post_side_effect
        result = broker.get_purchase_amount("TQQQ", "NAS")
        assert result.orderable_cash == 300.50

    # ── get_balance COSOQ00201 추가 검증 (R3) ───────────────────────────

    def test_get_balance_00136_success(self):
        """COSOQ00201 rsp_cd=00136 도 정상 응답으로 처리 (LS_SUCCESS_RSP_CDS 포함)."""
        broker = self._create_broker()

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            tr_id = (headers or {}).get("tr_cd", "")
            if tr_id == "COSOQ00201":
                return _make_response({
                    "rsp_cd": "00136",
                    "rsp_msg": "조회가 완료되었습니다.",
                    "COSOQ00201OutBlock4": [{
                        "ShtnIsuNo": "TQQQ",
                        "AstkBalQty": "50",
                        "FcstckUprc": "60.00",
                    }],
                })
            return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})

        self._mock_post.side_effect = _post_side_effect
        result = broker.get_balance("TQQQ", "NAS")
        assert isinstance(result, Balance)
        assert result.quantity == 50
        assert result.avg_price == 60.00

    def test_get_balance_02679_none(self):
        """COSOQ00201 rsp_cd=02679 는 정상 무보유로 확정할 근거가 없어 '확인 불가' 예외 (FC-2a 반환 계약 변경).

        기존 계약(None=무보유)에서 변경: 이 코드가 보유 계좌에서도 날 수 있어(BaseDt 오입력 등) 0주로 오인하지 않는다.
        """
        broker = self._create_broker()

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            tr_id = (headers or {}).get("tr_cd", "")
            if tr_id == "COSOQ00201":
                return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})
            return _make_response({"rsp_cd": "00000", "rsp_msg": "정상"})

        self._mock_post.side_effect = _post_side_effect
        from broker.base import BalanceResponseError
        with pytest.raises(BalanceResponseError):
            broker.get_balance("TQQQ", "NAS")

    def test_get_balance_basedt_injection(self):
        """BaseDt 가 KST 오늘 날짜(YYYYMMDD)로 주입되는지 단언."""
        broker = self._create_broker()

        captured = {}

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            tr_id = (headers or {}).get("tr_cd", "")
            if tr_id == "COSOQ00201":
                captured["body"] = json
            return _make_response({"rsp_cd": "02679", "rsp_msg": "조회내역이 없습니다."})

        self._mock_post.side_effect = _post_side_effect
        from broker.base import BalanceResponseError
        with pytest.raises(BalanceResponseError):  # 02679 는 확인 불가 예외 (요청 body 만 검증)
            broker.get_balance("TQQQ", "NAS")
        body = captured.get("body", {})
        in_block = body.get("COSOQ00201InBlock1", {})
        assert in_block.get("BaseDt") == "20260615", f"예상 BaseDt=20260615, 실제={in_block.get('BaseDt')}"

    # ── cancel_order (COSAT00301 OrdPtnCode=08) ──────────────────────────
    # 실측 근거: 2026-11-03 실계좌 — 주문 1054/1055 → 취소 1152/1147 "취소완료",
    # 취소 성공 rsp_cd=00156, 원주문 ExecQty=0·UnercQty=0.

    def test_cancel_order_success_00156(self):
        """rsp_cd=00156(취소주문 완료) 시 None 반환 + 요청 body 검증."""
        broker = self._create_broker()
        captured = {}

        def _post_side_effect(url, headers=None, json=None, **kwargs):
            captured["tr_id"] = (headers or {}).get("tr_cd", "")
            captured["body"] = json
            return _make_response({"rsp_cd": "00156", "rsp_msg": "취소주문이 완료되었습니다."})

        self._mock_post.side_effect = _post_side_effect
        assert broker.cancel_order("1055", "TQQQ", "NAS") is None
        assert captured["tr_id"] == "COSAT00301"
        in_block = (captured.get("body") or {}).get("COSAT00301InBlock1", {})
        assert in_block.get("OrdPtnCode") == "08", f"취소 OrdPtnCode=08이어야 함: {in_block}"
        assert in_block.get("OrgOrdNo") == 1055, f"OrgOrdNo=원주문번호이어야 함: {in_block}"

    def test_cancel_order_success_00000(self):
        """rsp_cd=00000 시 None 반환."""
        broker = self._create_broker()
        self._mock_post.side_effect = lambda *a, **k: _make_response(
            {"rsp_cd": "00000", "rsp_msg": "정상"})
        assert broker.cancel_order("1054", "TQQQ", "NAS") is None

    def test_cancel_order_requires_symbol_exchange(self):
        """symbol·exchange 누락 시 TypeError (빈 IsuNo/OrdMktCode 전송 방지)."""
        broker = self._create_broker()
        with pytest.raises(TypeError):
            broker.cancel_order("1055")
        with pytest.raises(TypeError):
            broker.cancel_order("1055", "TQQQ", None)

    def test_cancel_order_rejects_non_numeric_odno(self):
        """비숫자 주문번호는 OrderNotAcceptedError."""
        broker = self._create_broker()
        with pytest.raises(OrderNotAcceptedError):
            broker.cancel_order("ABC", "TQQQ", "NAS")
        with pytest.raises(OrderNotAcceptedError):
            broker.cancel_order("", "TQQQ", "NAS")

    def test_cancel_order_rejection(self):
        """거부 rsp_cd 시 OrderNotAcceptedError (문자열 매칭 없음)."""
        broker = self._create_broker()
        self._mock_post.side_effect = lambda *a, **k: _make_response(
            {"rsp_cd": "02201", "rsp_msg": "이미 체결된 주문은 취소할 수 없습니다."})
        with pytest.raises(OrderNotAcceptedError, match="02201"):
            broker.cancel_order("1055", "TQQQ", "NAS")

    def test_cancel_order_network_error(self):
        """네트워크 오류 시 OrderError (취소 여부 불확실)."""
        broker = self._create_broker()
        self._mock_post.side_effect = requests.exceptions.ConnectionError("연결 실패")
        with pytest.raises(OrderError):
            broker.cancel_order("1055", "TQQQ", "NAS")

    def test_place_order_reads_ordno_from_outblock2_first(self):
        """성공 응답의 주문번호는 OutBlock2(결과) 우선, OutBlock1(에코) 폴백으로 읽는다."""
        broker = self._create_broker()
        self._mock_post.side_effect = lambda *a, **k: _make_response({
            "rsp_cd": "00000",
            "rsp_msg": "정상",
            "COSAT00301OutBlock1": {"OrdPtnCode": "02", "OrgOrdNo": 0},
            "COSAT00301OutBlock2": {"OrdNo": 1055},
        })
        result = broker.place_order("TQQQ", "82", "BUY", 1, 57.03, "LIMIT")
        assert result is not None
        assert str(result.order_id) == "1055"

    def test_place_order_falls_back_to_outblock1_ordno(self):
        """OutBlock2가 비어 있으면 OutBlock1에서 주문번호를 읽는다."""
        broker = self._create_broker()
        self._mock_post.side_effect = lambda *a, **k: _make_response({
            "rsp_cd": "00000",
            "rsp_msg": "정상",
            "COSAT00301OutBlock1": {"OrdNo": "0000001234"},
        })
        result = broker.place_order("TQQQ", "82", "BUY", 1, 57.03, "LIMIT")
        assert result is not None
        assert str(result.order_id) == "0000001234"
