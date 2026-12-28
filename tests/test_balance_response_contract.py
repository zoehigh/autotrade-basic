"""FC-2a/b: 어댑터 get_balance() 응답 계약 (6개 브로커 공통, 네트워크 없음).

반환 계약: Optional[Balance].
  - None            = 응답 구조가 정상이고 이 종목 행이 없음(또는 수량 0)  → "확인된 무보유"
  - Balance(qty>0)  = 수량·평단이 엄격히 파싱된 보유
  - BalanceResponseError / BrokerError = 확인 불가·조회 실패 (절대 None 이 아님)
"""
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from broker.base import (  # noqa: E402
    AccountFaultError, Balance, BalanceResponseError, BrokerError,
)


_BASE_HEADERS = {"Content-Type": "application/json"}  # 실제 응답은 항상 헤더를 가짐(비어 있으면 확인 불가)


# 브로커별 연속조회 **명시적 종료** 헤더. 정상 응답 mock 은 이 값을 기본으로 가진다.
_LAST_PAGE = {"kis": {"tr_cont": "E"}, "kiwoom": {"cont-yn": "N"}, "ls": {"tr_cont": "N"},
              "nhplug": {"cts_flag": "N"}}


def _resp(payload, headers=None):
    return SimpleNamespace(
        json=lambda: payload, headers={**_BASE_HEADERS, **(headers or {})}, status_code=200,
        raise_for_status=lambda: None, text="",
    )


class _Case:
    """브로커별 응답 조립기. respond() 로 다음 get_balance 응답을 지정한다."""
    name = ""
    near_is_error = True      # 부분 포함 행(QQQ vs TQQQ)을 확인 불가로 보는가
    zero_row_is_none = False  # 수량 0 행을 None 으로 돌려주는가
    has_continuation = True

    def __init__(self, monkeypatch):
        self.mp = monkeypatch
        self.payload = None
        self.headers = {}
        self.exc = None
        self.broker = self.build()

    # 하위 클래스가 구현
    def build(self): raise NotImplementedError
    def row(self, symbol, qty, avg): raise NotImplementedError
    def wrap(self, rows): raise NotImplementedError
    def drop_block(self, payload): raise NotImplementedError
    def malform_block(self, payload): raise NotImplementedError
    def continuation(self): raise NotImplementedError
    def qty_key(self): raise NotImplementedError
    def avg_key(self): raise NotImplementedError
    def symbol_key(self): raise NotImplementedError

    def respond(self, payload, headers=None, exc=None):
        self.payload, self.headers, self.exc = payload, headers or {}, exc

    def call(self, symbol="TQQQ"):
        return self.broker.get_balance(symbol, "NAS")


def _bare(cls):
    return object.__new__(cls)


class KisCase(_Case):
    name = "kis"

    def build(self):
        from broker.kis.adapter import KISBroker
        b = _bare(KISBroker)
        b._account_no, b._acnt_prdt_cd, b._mode = "12345678", "01", "real"
        b._check_account = lambda: None
        b._get_token = lambda: "t"

        def req(method, path, **kw):
            if self.exc:
                raise self.exc
            return _resp(self.payload, {**_LAST_PAGE["kis"], **self.headers})
        b._request_with_rate_retry = req
        return b

    def row(self, s, q, a): return {"ovrs_pdno": s, "ovrs_cblc_qty": q, "pchs_avg_pric": a}
    def wrap(self, rows): return {"rt_cd": "0", "output1": rows, "output2": []}
    def drop_block(self, p): p = dict(p); p.pop("output1"); return p
    def malform_block(self, p): return dict(p, output1="oops")
    def continuation(self): return {"tr_cont": "M"}
    def qty_key(self): return "ovrs_cblc_qty"
    def avg_key(self): return "pchs_avg_pric"
    def symbol_key(self): return "ovrs_pdno"


class KiwoomCase(_Case):
    name = "kiwoom"

    def build(self):
        from broker.kiwoom.adapter import KiwoomBroker
        b = _bare(KiwoomBroker)
        b._get_token = lambda: "t"

        def req(tr, body, token, **kw):
            if self.exc:
                raise self.exc
            if kw.get("return_headers"):
                return self.payload, {**_BASE_HEADERS, **_LAST_PAGE["kiwoom"], **self.headers}
            return self.payload
        b._request_with_rate_retry = req
        return b

    def row(self, s, q, a): return {"stk_cd": s, "poss_qty": q, "frgn_stk_book_uv": a}
    def wrap(self, rows): return {"return_code": 0, "result_list": rows}
    def drop_block(self, p): p = dict(p); p.pop("result_list"); return p
    def malform_block(self, p): return dict(p, result_list="oops")
    def continuation(self): return {"cont-yn": "Y", "next-key": "K"}
    def qty_key(self): return "poss_qty"
    def avg_key(self): return "frgn_stk_book_uv"
    def symbol_key(self): return "stk_cd"


class LSCase(_Case):
    name = "ls"

    def build(self):
        from broker.ls.adapter import LSBroker
        b = _bare(LSBroker)

        def post(path, tr_id=None, body=None, **kw):
            if self.exc:
                raise self.exc
            return _resp(self.payload, {**_LAST_PAGE["ls"], **self.headers})
        b._post = post
        return b

    def row(self, s, q, a): return {"ShtnIsuNo": s, "AstkBalQty": q, "FcstckUprc": a}
    def wrap(self, rows): return {"rsp_cd": "00000", "rsp_msg": "ok", "COSOQ00201OutBlock4": rows}
    def drop_block(self, p): p = dict(p); p.pop("COSOQ00201OutBlock4"); return p
    def malform_block(self, p): return dict(p, COSOQ00201OutBlock4="oops")
    def continuation(self): return {"tr_cont": "Y", "tr_cont_key": "K"}
    def qty_key(self): return "AstkBalQty"
    def avg_key(self): return "FcstckUprc"
    def symbol_key(self): return "ShtnIsuNo"


class TossCase(_Case):
    name = "toss"
    near_is_error = False
    zero_row_is_none = True
    has_continuation = False

    def build(self):
        from broker.toss.adapter import TossBroker
        b = _bare(TossBroker)
        b._get_token = lambda: "t"

        def req(method, path, token, **kw):
            if self.exc:
                raise self.exc
            return self.payload
        b._request_with_rate_retry = req
        return b

    def row(self, s, q, a): return {"symbol": s, "quantity": q, "averagePurchasePrice": a}
    def wrap(self, rows): return {"result": {"items": rows}}
    def drop_block(self, p): return {"result": {}}
    def malform_block(self, p): return {"result": {"items": "oops"}}
    def continuation(self): return {}
    def qty_key(self): return "quantity"
    def avg_key(self): return "averagePurchasePrice"
    def symbol_key(self): return "symbol"


class NHCase(_Case):
    name = "nhplug"

    def build(self):
        from broker.nhplug.adapter import NHPlugBroker
        b = _bare(NHPlugBroker)
        from broker.nhplug.shared_token import TokenSnapshot
        b._acct_type = "1"
        b._get_token = lambda: "t"
        b._get_token_snapshot = lambda: TokenSnapshot("t", "1" * 32, 1.0)
        b._get_account_no = lambda: "12345678901"

        def req(path, body, token, **kw):
            if self.exc:
                raise self.exc
            meta = kw.get("meta")
            if meta is not None:
                meta["headers"] = {k.lower(): v for k, v in
                                   {**_BASE_HEADERS, **_LAST_PAGE["nhplug"], **self.headers}.items()}
                meta["continue_code"] = self.headers.get("_continue_code", "")
            return self.payload
        b._request_with_rate_retry = req
        return b

    def row(self, s, q, a): return {"iem_cd": s, "cns_bse_bnc_qty": q, "fc_phs_uit_pr": a}
    def wrap(self, rows): return {"Output_1": rows, "message": {"msg_code": "00000"}}
    def drop_block(self, p): p = dict(p); p.pop("Output_1"); return p
    def malform_block(self, p): return dict(p, Output_1="oops")
    def continuation(self): return {"cts_flag": "Y"}
    def qty_key(self): return "cns_bse_bnc_qty"
    def avg_key(self): return "fc_phs_uit_pr"
    def symbol_key(self): return "iem_cd"


class MeritzCase(_Case):
    name = "meritz"
    near_is_error = False
    zero_row_is_none = True

    def build(self):
        from broker.meritz.adapter import MeritzBroker
        b = _bare(MeritzBroker)

        def request(method, path, **kw):
            if self.exc:
                raise self.exc
            return self.payload
        b._request = request
        return b

    def row(self, s, q, a): return {"ovrs_stck_symb_iscd": s, "rmnd_dqty": q, "avrg_unpr": a}
    def wrap(self, rows): return {"rsp_cd": "5766", "data": rows}
    def drop_block(self, p): p = dict(p); p.pop("data"); return p
    def malform_block(self, p): return dict(p, data="oops")
    def continuation(self): return {}
    def qty_key(self): return "rmnd_dqty"
    def avg_key(self): return "avrg_unpr"
    def symbol_key(self): return "ovrs_stck_symb_iscd"

    def respond(self, payload, headers=None, exc=None):
        if headers and headers.get("_tr_cont_key"):
            payload = dict(payload, tr_cont_key=headers["_tr_cont_key"])
        super().respond(payload, headers, exc)

    def continuation(self):  # noqa: F811
        return {"_tr_cont_key": "K"}


CASES = [KisCase, KiwoomCase, LSCase, TossCase, NHCase, MeritzCase]


@pytest.fixture(params=CASES, ids=lambda c: c.name)
def case(request, monkeypatch):
    return request.param(monkeypatch)


# ── 정상 보유 / 정상 무보유 ─────────────────────────────────────────
def test_normal_holding(case):
    case.respond(case.wrap([case.row("TQQQ", "10", "48.50")]))
    bal = case.call()
    assert isinstance(bal, Balance) and bal.quantity == 10 and bal.avg_price == 48.5


def test_normal_empty_list_is_no_holding(case):
    case.respond(case.wrap([]))
    assert case.call() is None


def test_other_symbol_only_is_no_holding(case):
    case.respond(case.wrap([case.row("SOXL", "7", "30")]))
    assert case.call("TQQQ") is None


def test_zero_quantity_row_is_zero_or_none(case):
    case.respond(case.wrap([case.row("TQQQ", "0", "0")]))
    bal = case.call()
    assert bal is None or bal.quantity == 0
    if case.zero_row_is_none:
        assert bal is None


@pytest.mark.parametrize("qty", ["10.0", "10.00", "000010", " 10 ", 10])
def test_integer_equivalent_quantity_is_accepted(case, qty):
    case.respond(case.wrap([case.row("TQQQ", qty, "48.5")]))
    assert case.call().quantity == 10


# ── 구조 오류 ─────────────────────────────────────────────────────
def test_missing_block_is_error_not_none(case):
    case.respond(case.drop_block(case.wrap([])))
    with pytest.raises(BalanceResponseError):
        case.call()


def test_malformed_block_is_error(case):
    case.respond(case.malform_block(case.wrap([])))
    with pytest.raises(BalanceResponseError):
        case.call()


def test_non_dict_row_is_error(case):
    case.respond(case.wrap(["TQQQ"]))
    with pytest.raises(BalanceResponseError):
        case.call()


def test_non_object_body_is_error(case):
    case.respond(["not", "an", "object"])
    with pytest.raises((BalanceResponseError, BrokerError)):
        case.call()


# ── 수량 오류 ─────────────────────────────────────────────────────
BAD_QTY = [None, "", "  ", "abc", "NaN", "Infinity", "-1", "-0.5", "1.5", "1e2", "1,000", "1_0", "１０", "1 0", "+-1",
           True, False, 1.5, 10.0, float("nan"), float("inf"), [], {}]


@pytest.mark.parametrize("qty", BAD_QTY, ids=lambda v: repr(v))
def test_bad_quantity_is_error(case, qty):
    row = case.row("TQQQ", qty, "48.5")
    if qty is None:
        row.pop(case.qty_key())
    case.respond(case.wrap([row]))
    with pytest.raises(BalanceResponseError):
        case.call()


def test_fractional_quantity_is_not_rounded(case):
    case.respond(case.wrap([case.row("TQQQ", "10.5", "48.5")]))
    with pytest.raises(BalanceResponseError):
        case.call()


# ── 평단 오류 (수량 > 0 일 때만 필수) ──────────────────────────────
BAD_AVG = [None, "", "abc", "NaN", "Infinity", "-1.0", "+-48.50", "4,8.50", "0", 0, "0.0", "1_0.5", "４８.５", True]


@pytest.mark.parametrize("avg", BAD_AVG, ids=lambda v: repr(v))
def test_bad_avg_price_with_holding_is_error(case, avg):
    row = case.row("TQQQ", "10", avg)
    if avg is None:
        row.pop(case.avg_key())
    case.respond(case.wrap([row]))
    with pytest.raises(BalanceResponseError):
        case.call()


def test_avg_price_not_required_when_flat(case):
    row = case.row("TQQQ", "0", "")
    row.pop(case.avg_key())
    case.respond(case.wrap([row]))
    bal = case.call()
    assert bal is None or bal.quantity == 0


# ── 연속조회 미완료 ───────────────────────────────────────────────
def test_continuation_is_not_confirmed_no_holding(case):
    if not case.has_continuation:
        pytest.skip("토스 보유 조회는 페이지 파라미터가 없음(공식 명세)")
    case.respond(case.wrap([]), headers=case.continuation())
    with pytest.raises(BalanceResponseError):
        case.call()
    # 보유 행이 있어도 미완료면 확정하지 않는다
    case.respond(case.wrap([case.row("TQQQ", "10", "48.5")]), headers=case.continuation())
    with pytest.raises(BalanceResponseError):
        case.call()


def test_kis_last_page_markers_are_complete():
    c = KisCase(None)
    for marker in ("D", "E"):
        c.respond(c.wrap([c.row("TQQQ", "10", "48.5")]), headers={"tr_cont": marker})
        assert c.call().quantity == 10


_HEADER_CASES = ("kis", "kiwoom", "ls", "nhplug")


@pytest.mark.parametrize("name", _HEADER_CASES)
@pytest.mark.parametrize("value", [None, "", "  ", "?", "X", "NN"],
                         ids=["missing", "empty", "blank", "question", "unknown", "doubled"])
@pytest.mark.parametrize("rows", ["flat", "holding"])
def test_unconfirmed_continuation_value_is_error(name, value, rows):
    """헤더 키 누락·빈 값·미확정 값은 무보유로도 보유로도 확정하지 않는다."""
    c = next(cls for cls in CASES if cls.name == name)(None)
    key = next(iter(_LAST_PAGE[name]))
    payload = c.wrap([] if rows == "flat" else [c.row("TQQQ", "10", "48.5")])
    headers = {"Content-Type": "x"} if value is None else {"Content-Type": "x", key: value}
    c_payload = _with_headers(c, headers)
    c_payload.clear()
    c_payload.update(payload)
    with pytest.raises(BalanceResponseError):
        c.call()


@pytest.mark.parametrize("name,value", [("kis", "N"), ("kiwoom", "E"), ("ls", "E"), ("nhplug", "D")])
def test_other_brokers_terminal_value_is_not_accepted(name, value):
    c = next(cls for cls in CASES if cls.name == name)(None)
    c.respond(c.wrap([]), headers={next(iter(_LAST_PAGE[name])): value})
    with pytest.raises(BalanceResponseError):
        c.call()


@pytest.mark.parametrize("name", _HEADER_CASES)
def test_explicit_last_page_is_no_holding(name):
    c = next(cls for cls in CASES if cls.name == name)(None)
    _with_headers(c, dict(_LAST_PAGE[name]))
    assert c.call() is None


def test_nhplug_continue_code_is_incomplete():
    c = NHCase(None)
    c.respond(c.wrap([]), headers={"_continue_code": "XA109"})
    with pytest.raises(BalanceResponseError):
        c.call()


# ── 종목 매칭 (정확 일치) ─────────────────────────────────────────
def test_exact_match_is_case_and_space_insensitive(case):
    case.respond(case.wrap([case.row(" tqqq ", "10", "48.5")]))
    assert case.call("TQQQ").quantity == 10


def test_picks_exact_row_among_many(case):
    case.respond(case.wrap([case.row("SOXL", "7", "30"), case.row("TQQQ", "10", "48.5")]))
    assert case.call("TQQQ").quantity == 10
    assert case.call("SOXL").quantity == 7


def test_substring_is_not_a_match(case):
    """QQQ 를 조회했는데 TQQQ 행만 있으면 TQQQ 수량을 돌려주면 안 된다."""
    case.respond(case.wrap([case.row("TQQQ", "10", "48.5")]))
    if case.near_is_error:
        with pytest.raises(BalanceResponseError):
            case.call("QQQ")
    else:
        assert case.call("QQQ") is None


def test_duplicate_exact_rows_are_error(case):
    case.respond(case.wrap([case.row("TQQQ", "10", "48.5"), case.row("TQQQ", "3", "50")]))
    with pytest.raises(BalanceResponseError):
        case.call()


def test_row_without_symbol_is_error(case):
    row = case.row("TQQQ", "10", "48.5")
    row.pop(case.symbol_key())
    case.respond(case.wrap([row]))
    with pytest.raises(BalanceResponseError):
        case.call()


def test_meritz_suffix_is_ignored_but_prefix_is_not():
    c = MeritzCase(None)
    c.respond(c.wrap([c.row("TQQQ.OQ", "10", "48.5")]))
    assert c.call("TQQQ").quantity == 10
    assert c.call("QQQ") is None


# ── API 실패 / 계좌 오류 ──────────────────────────────────────────
def test_request_failure_propagates(case):
    case.respond(None, exc=BrokerError("boom"))
    with pytest.raises(BrokerError):
        case.call()


def test_account_fault_propagates_unchanged(case):
    fault = AccountFaultError("계좌 오류", code="X", reason="expired")
    case.respond(None, exc=fault)
    with pytest.raises(AccountFaultError) as info:
        case.call()
    assert info.value is fault


def test_balance_error_is_broker_error_but_not_account_fault():
    assert issubclass(BalanceResponseError, BrokerError)
    assert not issubclass(BalanceResponseError, AccountFaultError)
    assert not issubclass(AccountFaultError, BalanceResponseError)


# ── 브로커별 응답 코드 ────────────────────────────────────────────
def test_kis_nonzero_rt_cd_is_broker_error():
    c = KisCase(None)
    c.respond({"rt_cd": "1", "msg1": "fail", "output1": []})
    with pytest.raises(BrokerError):
        c.call()


@pytest.mark.parametrize("code", ["00200", "00707", "02679"])
def test_ls_unconfirmed_codes_are_unconfirmed_not_no_holding(code):
    c = LSCase(None)
    c.respond({"rsp_cd": code, "rsp_msg": "조회내역이 없습니다."})
    with pytest.raises(BalanceResponseError):
        c.call()


@pytest.mark.parametrize("bypass", [True, False])
def test_ls_failure_codes_raise_regardless_of_demo_bypass(bypass, monkeypatch):
    import config
    monkeypatch.setattr(config, "LS_DEMO_BYPASS_BUGS", bypass)
    c = LSCase(monkeypatch)
    c.respond({"rsp_cd": "IGW40014", "rsp_msg": "고정폭 변환 오류"})
    with pytest.raises(BrokerError) as info:
        c.call()
    assert not isinstance(info.value, AccountFaultError)


def test_meritz_5820_empty_is_no_holding_but_unknown_structure_is_not():
    c = MeritzCase(None)
    c.respond({"rsp_cd": "5820", "rsp_msg": "조회결과 없음"})
    assert c.call() is None
    c.respond({"rsp_cd": "5766"})  # 성공 코드인데 data 없음
    with pytest.raises(BalanceResponseError):
        c.call()
    c.respond({"rsp_cd": "5766", "data": {"unknown": []}})
    with pytest.raises(BalanceResponseError):
        c.call()


def test_meritz_unknown_rsp_cd_is_broker_error():
    c = MeritzCase(None)
    c.respond({"rsp_cd": "9999", "data": []})
    with pytest.raises(BrokerError):
        c.call()


def test_toss_single_object_items_block_is_error_when_missing_result():
    c = TossCase(None)
    c.respond({"items": []})  # result 래퍼 없음
    with pytest.raises(BalanceResponseError):
        c.call()


# ── 연속조회 헤더: 읽을 수 없으면 '조회 완료'가 아니라 확인 불가 ───────────────
def _with_headers(case, headers):
    """get_balance 가 읽는 헤더 객체를 직접 지정한다(브로커별 주입 지점)."""
    payload = case.wrap([])
    if case.name == "kis":
        case.broker._request_with_rate_retry = lambda *a, **k: SimpleNamespace(
            json=lambda: payload, headers=headers, status_code=200, raise_for_status=lambda: None)
    elif case.name == "kiwoom":
        case.broker._request_with_rate_retry = lambda *a, **k: (payload, headers)
    elif case.name == "ls":
        case.broker._post = lambda *a, **k: SimpleNamespace(
            json=lambda: payload, headers=headers, status_code=200, raise_for_status=lambda: None)
    elif case.name == "nhplug":
        def req(path, body, token, **kw):
            kw["meta"]["headers"] = headers
            kw["meta"]["continue_code"] = ""
            return payload
        case.broker._request_with_rate_retry = req
    return payload


@pytest.mark.parametrize("headers", [None, {}, object(), 123], ids=["none", "empty", "object", "int"])
def test_unreadable_or_empty_headers_are_unconfirmed(case, headers):
    if case.name in ("toss", "meritz"):
        pytest.skip("헤더 신호를 쓰지 않는 브로커")
    _with_headers(case, headers)
    with pytest.raises(BalanceResponseError):
        case.call()


def test_header_mapping_that_raises_is_unconfirmed(case):
    if case.name in ("toss", "meritz"):
        pytest.skip("헤더 신호를 쓰지 않는 브로커")

    class Broken(dict):
        def items(self):
            raise RuntimeError("boom")
    _with_headers(case, Broken(a="b"))
    with pytest.raises(BalanceResponseError):
        case.call()


@pytest.mark.parametrize("variant", ["lower", "upper", "bytes_value", "padded"])
def test_continuation_header_is_case_and_type_insensitive(case, variant):
    if case.name in ("toss", "meritz"):
        pytest.skip("헤더 신호를 쓰지 않는 브로커")
    name, value = {"kis": ("tr_cont", "M"), "kiwoom": ("cont-yn", "Y"), "ls": ("tr_cont", "Y"),
                   "nhplug": ("cts_flag", "Y")}[case.name]
    key = {"lower": name.lower(), "upper": name.upper(), "bytes_value": name, "padded": name}[variant]
    val = {"bytes_value": value.encode(), "padded": f" {value.lower()} "}.get(variant, value)
    _with_headers(case, {"Content-Type": "x", key: val})
    with pytest.raises(BalanceResponseError):
        case.call()


@pytest.mark.parametrize("name", _HEADER_CASES)
@pytest.mark.parametrize("order", ["terminal_first", "terminal_last", "same_value"])
def test_duplicate_header_differing_only_in_case_is_error(name, order):
    c = next(cls for cls in CASES if cls.name == name)(None)
    key, terminal = next(iter(_LAST_PAGE[name].items()))
    first, second = {"terminal_first": (terminal, "Y"), "terminal_last": ("Y", terminal),
                     "same_value": (terminal, terminal)}[order]
    headers = {key: first, key.upper(): second}
    if name == "nhplug":
        # 실제 wrapper 의 소문자 정규화를 거쳐도 충돌이 사라지지 않아야 한다.
        headers = c.broker._response_headers(SimpleNamespace(headers=headers))
    _with_headers(c, headers)
    with pytest.raises(BalanceResponseError):
        c.call()


@pytest.mark.parametrize("name", _HEADER_CASES)
@pytest.mark.parametrize("where", ["value", "key", "other_key", "str_value"])
def test_non_ascii_header_is_not_stripped_or_replaced(name, where):
    c = next(cls for cls in CASES if cls.name == name)(None)
    key, terminal = next(iter(_LAST_PAGE[name].items()))
    headers = {"value": {key: terminal.encode() + b"\xff"},
               "key": {key.encode() + b"\xff": terminal},
               "other_key": {key: terminal, b"x\xff": "1"},
               "str_value": {key: terminal + "\xa0"}}[where]
    _with_headers(c, headers)
    with pytest.raises(BalanceResponseError):
        c.call()


@pytest.mark.parametrize("headers,signal", [
    ({"cts_flag": "Y", "CTS_FLAG": "Y"}, True),
    ({"cts_flag": "Y", "CTS_FLAG": "N"}, True),
    ({"cts_flag": "N", "CTS_FLAG": "Y"}, True),
    ({"cts_flag": "N", "CTS_FLAG": "N"}, False),
    ({"cts_flag": "Y"}, True),
    ({"cts_flag": "N"}, False),
])
def test_nhplug_history_keeps_continuation_signal_with_duplicate_headers(headers, signal):
    """wrapper 의 중복 결합이 주문이력의 연속 신호를 지우면 불완전 이력이 완전으로 인정된다."""
    c = NHCase(None)

    def req(path, body, token, **kw):
        kw["meta"]["headers"] = c.broker._response_headers(SimpleNamespace(headers=headers))
        kw["meta"]["continue_code"] = ""
        return {"Output_0": []}
    c.broker._request_with_rate_retry = req
    c.broker._build_body = lambda *a, **k: {}
    c.broker._history_input = lambda *a, **k: {}
    assert c.broker._probe_page1("TQQQ", "20261211", "t", {})["signal"] is signal


def test_kiwoom_without_header_channel_is_unconfirmed():
    c = KiwoomCase(None)
    c.broker._request_with_rate_retry = lambda *a, **k: {"return_code": 0, "result_list": []}
    with pytest.raises(BalanceResponseError):
        c.call()


# ── Meritz 5820 / 수량 후보 필드 ──────────────────────────────────────
@pytest.mark.parametrize("data", [{"list": {"ovrs_stck_symb_iscd": "TQQQ", "rmnd_dqty": 3, "avrg_unpr": 70.1}},
                                  "oops", [{"ovrs_stck_symb_iscd": "TQQQ", "rmnd_dqty": 3, "avrg_unpr": 70.1}]])
def test_meritz_5820_with_content_is_not_blindly_no_holding(data):
    c = MeritzCase(None)
    c.respond({"rsp_cd": "5820", "data": data})
    if data == "oops":
        with pytest.raises(BalanceResponseError):
            c.call()
    else:
        assert c.call().quantity == 3


@pytest.mark.parametrize("data", [None, [], {}])
def test_meritz_5820_empty_data_is_no_holding(data):
    c = MeritzCase(None)
    body = {"rsp_cd": "5820"}
    if data is not None:
        body["data"] = data
    c.respond(body)
    assert c.call() is None


def test_meritz_sellable_quantity_is_not_total_holding():
    c = MeritzCase(None)
    row = {"ovrs_stck_symb_iscd": "TQQQ", "seln_able_dqty": 0, "hdng_qty": 10, "avrg_unpr": 50}
    c.respond(c.wrap([row]))
    assert c.call().quantity == 10  # 매도가능수량(0)을 총보유로 읽지 않는다
    only_sellable = {"ovrs_stck_symb_iscd": "TQQQ", "seln_able_dqty": 0, "avrg_unpr": 50}
    c.respond(c.wrap([only_sellable]))
    with pytest.raises(BalanceResponseError):
        c.call()


def test_meritz_conflicting_quantity_fields_are_error():
    c = MeritzCase(None)
    row = {"ovrs_stck_symb_iscd": "TQQQ", "rmnd_dqty": 10, "hdng_qty": 7, "avrg_unpr": 50}
    c.respond(c.wrap([row]))
    with pytest.raises(BalanceResponseError):
        c.call()


def test_kiwoom_plus_prefixed_values_are_accepted_and_negative_is_not():
    c = KiwoomCase(None)
    c.respond(c.wrap([c.row("TQQQ", "+10", "+48.50")]))
    bal = c.call()
    assert bal.quantity == 10 and bal.avg_price == 48.5
    c.respond(c.wrap([c.row("TQQQ", "10", "-48.50")]))
    with pytest.raises(BalanceResponseError):
        c.call()


def test_thousands_separator_only_in_valid_positions():
    c = TossCase(None)
    c.respond(c.wrap([c.row("TQQQ", "10", "1,234.50")]))
    assert c.call().avg_price == 1234.5
    c.respond(c.wrap([c.row("TQQQ", "10", "12,34.50")]))
    with pytest.raises(BalanceResponseError):
        c.call()
