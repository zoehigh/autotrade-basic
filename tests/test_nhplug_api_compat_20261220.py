"""NHPlug 12/20 I/O 변경(잔고관련 API) 호환성 회귀 테스트 — 외부 호출·state 파일 접근 없음.

fixture 출처는 tests/fixtures/nhplug/SOURCES.md 참고. **실측 NH 응답이 아닙니다**:
- official-doc-derived: 필드 이름·요청 키·자료형만 공식 문서 기준, 값은 합성
- synthetic: 문서에 없는 시나리오(소수 체결·형식 오류·JSON 숫자 표기)

검증 범위 (실제 사용하는 필드만):
- GSB10030 요청 매매구분 키 oss_sby_dit_cd → sby_dit_cd (모든 조회 변형)
- GSB10030 응답 주문수량·누적체결·체결가·잔량·주문번호·방향·일자/상태 매핑과 정밀도
- 소수 체결은 정수 state 계약상 반올림·절삭 없이 Fail-Closed (정산 보류)
- GSB10010 잔고 수량 exact-integral 허용 / 소수·형식 오류·음수·누락 거부
- GSB10020 orr_pbl_amt 회귀, orr_amt 미전송, oss_orr_knd_cd 현행 유지
"""
import copy
import json
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import broker.nhplug.adapter as adapter_mod
from broker.base import BalanceResponseError, BrokerError
from broker.nhplug.adapter import NHPlugBroker, NHPlugPagingError

_FIXTURES = Path(__file__).parent / "fixtures" / "nhplug"


def _load(name):
    data = json.loads((_FIXTURES / name).read_text(encoding="utf-8"))
    assert data["_provenance"]["actual_nh_response"] is False      # 실측 응답으로 오인하지 않도록 고정
    return data


class _Resp:
    """body_text 를 주면 실제 requests.Response.json(**kwargs) 처럼 원문을 json.loads(**kwargs) 로 디코드합니다."""

    def __init__(self, data=None, headers=None, body_text=None):
        self._data, self.headers, self.status_code, self.text = data, headers or {}, 200, ""
        self._body_text = body_text
        self.json_kwargs = []

    def raise_for_status(self):
        pass

    def json(self, **kwargs):
        self.json_kwargs.append(kwargs)
        if self._body_text is not None:
            return json.loads(self._body_text, **kwargs)
        return self._data


class _OneResponseSession:
    """모든 요청에 같은 응답을 돌려주는 세션 (합성)."""

    def __init__(self, resp):
        self.resp, self.calls = resp, 0

    def request(self, method, path, token, json_body=None, extra_headers=None, domain=None):
        self.calls += 1
        return self.resp


class _Server:
    """GSB10030 흉내 (합성): 15건 상한·정렬·방향 필터. 변경 후 요청 키(sby_dit_cd)만 이해합니다."""

    def __init__(self, rows, cap=15):
        self.rows, self.cap, self.inputs = rows, cap, []

    def request(self, method, path, token, json_body=None, extra_headers=None, domain=None):
        inp = json_body["Input_0"]
        self.inputs.append(dict(inp))
        rows = [r for r in self.rows if r["orr_dt"] == inp["orr_dt"]]
        if inp["sby_dit_cd"] in ("1", "2"):
            rows = [r for r in rows if r["sby_dit_cd"] == inp["sby_dit_cd"]]
        rows.sort(key=lambda r: int(r["orr_no"]), reverse=inp["sot_dit"] == "1")
        page = rows[: self.cap]
        if len(rows) > self.cap:
            return _Resp({"Output_0": page}, {"cts": "K", "cts_flag": "Y"})
        return _Resp({"Output_0": page})


def _broker(session=None):
    broker = NHPlugBroker.__new__(NHPlugBroker)
    broker._rate_limit_wait = 0
    broker._acct_type = "03"
    broker._account_no = "12345678901"
    broker._get_token = lambda: "token"
    from broker.nhplug.shared_token import TokenSnapshot
    broker._get_token_snapshot = lambda: TokenSnapshot("token", "1" * 32, 1.0)
    broker._session = session
    return broker


def _history(rows, monkeypatch, days=0):
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: datetime(2026, 12, 21, 10, 0, tzinfo=ZoneInfo("Asia/Seoul")))
    server = _Server(rows)
    return _broker(server).get_order_history("TQQQ", "NAS", days=days), server


def _post_row(n, side="2", qty="1.000000", cns="0.000000", open_qty="1.000000", price="50.000000"):
    return {"orr_no": str(1000000 + n), "orr_dt": "20261221", "iem_cd": "TQQQ", "sby_dit_cd": side,
            "sby_dit_nm": "매수" if side == "2" else "매도", "orr_qty": qty, "cns_qty": cns, "cns_pr": price,
            "ny_cns_orr_qty": open_qty}


# ── GSB10030 요청 키 ─────────────────────────────────────────────────────────────

def test_request_uses_sby_dit_cd_in_every_query_variant(monkeypatch):
    """전체(오름·내림)·매수·매도 분할 조회 모두 sby_dit_cd 만 보내고 구 키(oss_sby_dit_cd)는 보내지 않습니다."""
    rows = [_post_row(i, side="2") for i in range(20)] + [_post_row(100 + i, side="1") for i in range(15)]   # 35건 → 분할까지
    history, server = _history(rows, monkeypatch)
    assert len(history) == 35
    variants = {(i["sby_dit_cd"], i["sot_dit"]) for i in server.inputs}
    assert variants == {("0", "0"), ("0", "1"), ("2", "0"), ("2", "1"), ("1", "0"), ("1", "1")}
    assert all("oss_sby_dit_cd" not in i for i in server.inputs)
    assert all(i["ost_cns_dit"] == "0" for i in server.inputs)


def test_history_input_default_block_uses_new_key():
    block = _broker()._history_input("tqqq", "20261221")
    assert block["sby_dit_cd"] == "0" and "oss_sby_dit_cd" not in block
    assert (block["orr_dt"], block["sot_dit"], block["ost_cns_dit"], block["iem_cd"]) == ("20261221", "0", "0", "TQQQ")


# ── GSB10030 응답 매핑·정밀도 (official-doc-derived pre/post) ──────────────────────────

_EXPECTED = {   # odno → (방향, 주문수량, 누적체결, 잔량, 체결가, 체결금액, 상태)
    "0000071001": ("매수", "3", "2", "1", Decimal("52.123456"), Decimal("104.246912"), "부분체결"),
    "0000071002": ("매도", "4", "0", "4", Decimal("0"), Decimal("0"), "미체결"),
    "0000071003": ("매수", "5", "5", "0", Decimal("51.1"), Decimal("255.5"), "체결"),
}


@pytest.mark.parametrize("fixture", ["gsb10030_pre_2026-12-20.json", "gsb10030_post_2026-12-20.json"])
def test_used_response_fields_map_losslessly(fixture):
    broker = _broker()
    for raw in _load(fixture)["Output_0"]:
        norm = broker._normalize_unexecuted_item(raw)
        side, qty, filled, remaining, price, amount, status = _EXPECTED[norm["odno"]]
        assert norm["odno"] == raw["orr_no"]                                   # 주문번호 원문 보존 (선행 0 포함)
        assert norm["sll_buy_dvsn_cd_name"] == side
        assert (norm["ft_ord_qty"], norm["ft_ccld_qty"], norm["nccs_qty"]) == (qty, filled, remaining)
        assert Decimal(norm["ft_ccld_unpr3"]) == price and norm["ft_ccld_unpr3"] == raw["cns_pr"]   # 표기·정밀도 그대로
        assert Decimal(norm["ft_ccld_amt3"]) == amount                          # Decimal 계산 — float 오차 없음
        assert norm["ord_dt"] == "20261221" and norm["ord_tmd"] == raw["orr_tm"]
        assert norm["prcs_stat_name"] == status and norm["prdt_name"] == "TQQQ"


def test_pre_and_post_normalize_to_the_same_settlement_inputs():
    """정산이 읽는 필드는 전/후 표기와 무관하게 같습니다 (가격·금액은 값으로 비교)."""
    broker = _broker()
    pre = [broker._normalize_unexecuted_item(r) for r in _load("gsb10030_pre_2026-12-20.json")["Output_0"]]
    post = [broker._normalize_unexecuted_item(r) for r in _load("gsb10030_post_2026-12-20.json")["Output_0"]]
    for a, b in zip(pre, post):
        for key in ("odno", "ord_dt", "ord_tmd", "ord_datetime_kst", "ord_datetime_utc", "sll_buy_dvsn_cd_name",
                    "ft_ord_qty", "ft_ccld_qty", "nccs_qty", "prcs_stat_name", "prdt_name"):
            assert a[key] == b[key], key
        assert Decimal(a["ft_ccld_unpr3"]) == Decimal(b["ft_ccld_unpr3"])
        assert Decimal(a["ft_ccld_amt3"]) == Decimal(b["ft_ccld_amt3"])


def test_high_precision_price_amount_is_exact():
    """double(24,6) 가격 × 수량을 float 로 곱하면 꼬리 오차가 생깁니다 — Decimal 로 정확히 계산합니다."""
    raw = _post_row(1, qty="3.000000", cns="3.000000", open_qty="0.000000", price="123456789012345.123457")
    norm = _broker()._normalize_unexecuted_item(raw)
    assert Decimal(norm["ft_ccld_amt3"]) == Decimal("370370367037035.370371")
    assert norm["ft_ccld_unpr3"] == "123456789012345.123457"


# ── 소수·형식 오류 수량: 반올림·절삭 없이 Fail-Closed (synthetic) ─────────────────────────

_CASES = _load("synthetic_quantity_cases.json")


@pytest.mark.parametrize("text,expected", _CASES["exact_integral"])
@pytest.mark.parametrize("field,out", [("orr_qty", "ft_ord_qty"), ("cns_qty", "ft_ccld_qty"), ("ny_cns_orr_qty", "nccs_qty")])
def test_exact_integral_quantities_become_integer_text(field, out, text, expected):
    raw = {**_post_row(1, qty="20", cns="10", open_qty="10"), field: text}
    assert _broker()._normalize_unexecuted_item(raw)[out] == expected


@pytest.mark.parametrize("value,expected", [(12, "12"), (12.0, "12"), (0, "0")])
def test_exact_integral_json_numbers_are_accepted(value, expected):
    """(synthetic) 실제 응답이 JSON 숫자로 올지는 UNKNOWN — 정확히 정수인 숫자는 받아들입니다."""
    raw = {**_post_row(1), "cns_qty": value, "ny_cns_orr_qty": "0"}
    assert _broker()._normalize_unexecuted_item(raw)["ft_ccld_qty"] == expected


@pytest.mark.parametrize("text", _CASES["rejected_text"] + [True, 2.5, float("nan"), float("inf"), -1.0, -3, [1], {"v": 1}])
@pytest.mark.parametrize("field", ["orr_qty", "cns_qty", "ny_cns_orr_qty"])
def test_fractional_or_malformed_quantity_fails_closed(field, text):
    raw = {**_post_row(1), field: text}
    with pytest.raises(NHPlugPagingError):
        _broker()._normalize_unexecuted_item(raw)


@pytest.mark.parametrize("price", ["-1", "abc", "1e3", "NaN", "1,000.00", True, float("nan"), -0.5])
def test_malformed_fill_price_fails_closed(price):
    raw = {**_post_row(1, cns="1.000000", open_qty="0.000000"), "cns_pr": price}
    with pytest.raises(NHPlugPagingError):
        _broker()._normalize_unexecuted_item(raw)


def test_fractional_fill_fails_whole_history_instead_of_truncating(monkeypatch):
    """소수 체결(2.5주)이 이력에 섞이면 이력 전체가 실패합니다 — int(float()) 로 2주가 되어 T·원장에 반영되지 않게."""
    rows = [_post_row(1, qty="3.000000", cns="2.500000", open_qty="0.500000")] + [_post_row(i) for i in range(2, 5)]
    with pytest.raises(NHPlugPagingError, match="소수 수량"):
        _history(rows, monkeypatch)


def test_fractional_fill_in_partition_path_fails_closed(monkeypatch):
    """분할 조회(30건 이상) 경로에서 나타난 소수 체결도 같은 Fail-Closed 입니다."""
    rows = [_post_row(i, side="2") for i in range(20)] + [_post_row(100 + i, side="1") for i in range(15)]
    rows[-1] = {**rows[-1], "cns_qty": "0.500000", "ny_cns_orr_qty": "0.500000"}
    with pytest.raises(NHPlugPagingError):
        _history(rows, monkeypatch)


def test_pipeline_history_failure_is_history_unavailable_not_truncation():
    """정산 파이프라인은 이력 조회 예외를 history_unavailable(저장·주문 없음)로 보류합니다 — 계약 고정 (소스 확인)."""
    source = (Path(__file__).parent.parent / "src" / "pipeline.py").read_text(encoding="utf-8")
    block = source[source.index("order_history = broker.get_order_history("):]
    block = block[: block.index("# ── 진행 중(정규장) 세션 체결 차단")]
    assert "except Exception as e:" in block and 'return _settled("history_unavailable")' in block
    assert issubclass(NHPlugPagingError, BrokerError)


# ── 페이지 완전성·중복 방지 가드 보존 (post 표기, synthetic 서버) ─────────────────────────────

def test_cap_overlap_and_dedup_preserved_with_post_format(monkeypatch):
    rows = [_post_row(i) for i in range(21)]                                     # 오름15·내림15 가 9건 겹침
    history, _server = _history(rows, monkeypatch)
    assert sorted(h["odno"] for h in history) == sorted(r["orr_no"] for r in rows)   # 누락·중복 없음


def test_same_order_with_different_quantity_text_across_responses_fails_closed():
    """같은 주문이 응답마다 다른 표기(1 vs 1.000000)로 오면 일관성을 증명할 수 없으므로 기존대로 실패합니다."""
    a, b = _post_row(1, qty="1"), _post_row(1, qty="1.000000")
    with pytest.raises(NHPlugPagingError, match="수량·상태가 다릅니다"):
        NHPlugBroker._merge_rows_by_id([[a], [b]])


# ── 정산·T 불변: 전/후 표기에서 같은 결과, 재조회로 중복 반영 없음 ─────────────────────────────

def _reverse_state():
    meta = {"side": "BUY", "total_qty": 3, "processed_filled_qty": 0, "processed_filled_amount": 0.0,
            "fill_marker_version": 1, "reverse_action": "buy", "reverse_day": 2, "cycle_id": "C1",
            "submitted_at": "20261222041012", "submitted_session": "2026-12-21"}
    return {"T": 19.0, "seed": 10000.0, "net_invested": 5000.0, "net_invested_status": "valid",
            "reverse_mode": {"active": True, "cycle_id": "C1", "day_count": 2},
            "orders_meta": {"0000071001": meta}}


def test_reverse_fill_delta_is_identical_for_pre_and_post_and_idempotent(monkeypatch):
    monkeypatch.setenv("TQQQ_SEED", "10000")                                    # config import 용 합성 값 (실행 설정 아님)
    monkeypatch.setenv("SOXL_SEED", "10000")
    import config
    from state import reconcile_reverse_fills
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    broker = _broker()
    results = []
    for fixture in ("gsb10030_pre_2026-12-20.json", "gsb10030_post_2026-12-20.json"):
        history = [broker._normalize_unexecuted_item(r) for r in _load(fixture)["Output_0"]][:1]
        state = _reverse_state()
        reconcile_reverse_fills(state, history)
        once = copy.deepcopy(state)
        reconcile_reverse_fills(state, history)                                 # 같은 이력 재조회
        assert state["orders_meta"] == once["orders_meta"] and state["T"] == once["T"]
        assert state["net_invested"] == once["net_invested"]
        results.append(once)
    pre, post = results
    assert pre["orders_meta"]["0000071001"]["processed_filled_qty"] == 2
    assert post["orders_meta"]["0000071001"]["processed_filled_qty"] == 2
    assert pre["T"] == post["T"]
    assert pre["net_invested"] == pytest.approx(post["net_invested"]) and pre["net_invested"] > 5000.0


# ── GSB10010 잔고 (기존 엄격 파서 그대로) ───────────────────────────────────────────────

def _balance_broker(payload):
    broker = _broker()
    broker._get_account_no = lambda: "12345678901"

    def req(path, body, token, **kw):
        kw["meta"]["headers"] = {"cts_flag": "N"}
        kw["meta"]["continue_code"] = ""
        return payload
    broker._request_with_rate_retry = req
    return broker


def test_balance_post_fixture_exact_integral_quantity():
    bal = _balance_broker(_load("gsb10010_post_2026-12-20.json")).get_balance("TQQQ", "NAS")
    assert bal.quantity == 12 and isinstance(bal.quantity, int) and bal.avg_price == pytest.approx(51.234567)


@pytest.mark.parametrize("qty", ["12", "12.0", "12.000000", 12])
def test_balance_exact_integral_quantities_accepted(qty):
    payload = {"Output_1": [{"iem_cd": "TQQQ", "cns_bse_bnc_qty": qty, "fc_phs_uit_pr": "50.0"}]}
    assert _balance_broker(payload).get_balance("TQQQ", "NAS").quantity == 12


@pytest.mark.parametrize("qty", ["12.5", "12.000001", "-12", "abc", "", "1e1", None,
                                 Decimal("12.5"), Decimal("-12"), Decimal("NaN"), Decimal("Infinity"), 12.5])
def test_balance_fractional_malformed_negative_missing_rejected(qty):
    """반올림·절삭 없이 거부합니다 (텍스트·Decimal·float 모두)."""
    row = {"iem_cd": "TQQQ", "fc_phs_uit_pr": "50.0"}
    if qty is not None:
        row["cns_bse_bnc_qty"] = qty
    with pytest.raises(BalanceResponseError):
        _balance_broker({"Output_1": [row]}).get_balance("TQQQ", "NAS")


# ── GSB10020 매수가능금액 회귀 ──────────────────────────────────────────────────────────

def _purchase_broker(payload, sent):
    broker = _broker()
    broker._get_account_no = lambda: "12345678901"

    def req(path, body, token, **kw):
        sent.append(body)
        return payload
    broker._request_with_rate_retry = req
    return broker


@pytest.mark.parametrize("phase,expected", [("pre", 5000.123), ("post", 5000.123456)])
def test_orderable_cash_pre_post(phase, expected):
    sent = []
    payload = _load("gsb10020_pre_post_2026-12-20.json")[phase]
    result = _purchase_broker(payload, sent).get_purchase_amount("TQQQ", "NAS")
    assert result.orderable_cash == expected
    inp = sent[0]["Input_0"]
    assert "orr_amt" not in inp                                                  # 선택 필드는 보내지 않음
    assert inp["oss_orr_knd_cd"] == "1"                                          # 근거 없이 바꾸지 않음 (현행 고정)
    assert (inp["pcs_dit"], inp["wtm_cur_knd_cd"], inp["ahi_nmn_pr_tp_cd"], inp["iem_cd"]) == ("1", "1", "00", "TQQQ")


def test_orderable_cash_unaffected_by_extra_output_fields():
    payload = {"Output_0": {"orr_pbl_amt": "5000.123456", "orr_pbl_qty": "97.000000", "max_pbl_amt": "1.0"}}
    assert _purchase_broker(payload, []).get_purchase_amount("TQQQ", "NAS").orderable_cash == 5000.123456


def test_orderable_cash_missing_output_still_raises():
    with pytest.raises(BrokerError, match="매수가능금액"):
        _purchase_broker({"Output_0": {}}, []).get_purchase_amount("TQQQ", "NAS")


@pytest.mark.parametrize("payload", [{"Output_0": {"fc_dca": "1"}}, {"Output_0": {"orr_pbl_amt": "abc"}}])
def test_orderable_cash_missing_or_malformed_amount_keeps_existing_zero(payload):
    """현행 동작 고정: 금액 누락·형식 오류는 0.0 (매수 불가 쪽). 동작 변경은 이 PR 범위 밖."""
    assert _purchase_broker(payload, []).get_purchase_amount("TQQQ", "NAS").orderable_cash == 0.0


# ── JSON 숫자 토큰 정밀도 (synthetic — NH 가 숫자 토큰을 보낸다는 관측 없음) ─────────────────────────

def _raw_body(name):
    text = (_FIXTURES / name).read_text(encoding="utf-8")
    meta = json.loads(text)["_provenance"]
    assert meta["actual_nh_response"] is False and meta["observed_nh_serialization"] is False
    return text


def _history_from_body(text, monkeypatch):
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: datetime(2026, 12, 21, 10, 0, tzinfo=ZoneInfo("Asia/Seoul")))
    resp = _Resp(body_text=text)
    history = _broker(_OneResponseSession(resp)).get_order_history("TQQQ", "NAS", days=0)
    return history, resp


def test_numeric_history_price_keeps_all_digits_and_exact_amount(monkeypatch):
    text = _raw_body("synthetic_numeric_gsb10030_body.json")
    # float 디코드였다면 cns_pr 21자리 중 일부가 사라집니다 (이 테스트가 막는 손실)
    assert Decimal(repr(json.loads(text)["Output_0"][0]["cns_pr"])) != Decimal("123456789012345.123457")
    history, resp = _history_from_body(text, monkeypatch)
    assert resp.json_kwargs == [{"parse_float": Decimal}]                       # GSB10030 은 Decimal 디코드
    (row,) = history
    assert row["ft_ccld_unpr3"] == "123456789012345.123457"
    assert Decimal(row["ft_ccld_amt3"]) == Decimal("370370367037035.370371")
    assert (row["ft_ord_qty"], row["ft_ccld_qty"], row["nccs_qty"]) == ("3", "3", "0")
    assert (row["odno"], row["sll_buy_dvsn_cd_name"], row["prcs_stat_name"]) == ("0000072001", "매수", "체결")


@pytest.mark.parametrize("field,token", [
    ("cns_qty", "2.5"), ("orr_qty", "3.000001"), ("ny_cns_orr_qty", "-1.0"),
    ("cns_pr", "-50.25"), ("cns_pr", "NaN"), ("cns_qty", "Infinity"), ("cns_pr", "true"),
])
def test_numeric_history_fraction_negative_nonfinite_fail_closed(monkeypatch, field, token):
    row = ('{"orr_no": "1", "orr_dt": "20261221", "iem_cd": "TQQQ", "sby_dit_nm": "매수", "orr_qty": 3.0, '
           '"cns_qty": 3.0, "cns_pr": 50.25, "ny_cns_orr_qty": 0.0}')
    row = json.dumps({**json.loads(row), field: "__T__"}).replace('"__T__"', token)
    with pytest.raises(NHPlugPagingError):
        _history_from_body('{"Output_0": [' + row + ']}', monkeypatch)


def test_decimal_values_in_history_parser():
    broker = _broker()
    raw = {**_post_row(1), "orr_qty": Decimal("2.000000"), "cns_qty": Decimal("2.000000"),
           "ny_cns_orr_qty": Decimal("0E-6"), "cns_pr": Decimal("52.123456789012345678")}
    norm = broker._normalize_unexecuted_item(raw)
    assert (norm["ft_ord_qty"], norm["ft_ccld_qty"], norm["nccs_qty"]) == ("2", "2", "0")
    assert norm["ft_ccld_unpr3"] == "52.123456789012345678"
    assert Decimal(norm["ft_ccld_amt3"]) == Decimal("104.246913578024691356")
    for bad in (Decimal("2.5"), Decimal("-0"), Decimal("NaN"), Decimal("-Infinity")):
        with pytest.raises(NHPlugPagingError):
            broker._normalize_unexecuted_item({**raw, "cns_qty": bad})


def _balance_from_body(text):
    resp = _Resp(body_text=text, headers={"cts_flag": "N"})
    broker = _broker(_OneResponseSession(resp))
    return broker.get_balance("TQQQ", "NAS"), resp


def test_numeric_balance_exact_integral_quantity_accepted():
    bal, resp = _balance_from_body(_raw_body("synthetic_numeric_gsb10010_body.json"))
    assert resp.json_kwargs == [{"parse_float": Decimal}]                       # GSB10010 은 Decimal 디코드
    assert bal.quantity == 12 and isinstance(bal.quantity, int)
    assert bal.avg_price == float(Decimal("51.234567890123456789"))


@pytest.mark.parametrize("token", ["12.5", "12.000001", "-12.0", "-12", "NaN", "Infinity", "true", "null"])
def test_numeric_balance_fraction_negative_nonfinite_rejected(token):
    body = '{"Output_1": [{"iem_cd": "TQQQ", "cns_bse_bnc_qty": ' + token + ', "fc_phs_uit_pr": 50.5}]}'
    with pytest.raises(BalanceResponseError):
        _balance_from_body(body)


@pytest.mark.parametrize("token", ["-50.5", "0.0", "NaN"])
def test_numeric_balance_bad_average_price_rejected(token):
    body = '{"Output_1": [{"iem_cd": "TQQQ", "cns_bse_bnc_qty": 12.0, "fc_phs_uit_pr": ' + token + '}]}'
    with pytest.raises(BalanceResponseError):
        _balance_from_body(body)


def test_balance_text_values_are_not_rewritten():
    """문자열 값은 NHPLUG 변환을 거치지 않고 공용 파서가 그대로 판정합니다."""
    row = {"iem_cd": "TQQQ", "cns_bse_bnc_qty": "12.000000", "fc_phs_uit_pr": "50.5", "other": Decimal("1.5")}
    assert adapter_mod._balance_row_numbers_as_text(row) == row


def test_other_nhplug_calls_keep_default_json_decoding():
    """Decimal 디코드는 잔고·주문체결내역만 — 매수가능금액·현재가 응답 해석은 그대로입니다."""
    resp = _Resp(body_text='{"Output_0": {"orr_pbl_amt": 5000.123456, "trdprc": 51.5, "open_prc": 50.5}}')
    broker = _broker(_OneResponseSession(resp))
    broker._live_domain = "https://example.invalid"
    assert broker.get_purchase_amount("TQQQ", "NAS").orderable_cash == 5000.123456
    assert broker.get_stock_price("TQQQ", "NAS").last == 51.5
    assert resp.json_kwargs == [{}, {}]


# ── 끝단(end-to-end) 원문 경로: 실제 requests.Response 의 json() 으로 fixture 원문 바이트를 디코드 (네트워크 없음) ──────

def _real_response(raw: bytes, headers=None):
    """실제 requests.Response 객체에 fixture 원문 바이트를 담습니다 — 손으로 만든 float 가 끼어들 틈이 없습니다."""
    import requests
    resp = requests.Response()
    resp.status_code = 200
    resp._content = raw
    resp.encoding = "utf-8"
    resp.headers.update(headers or {})
    return resp


def test_e2e_real_response_history_numeric_fixture(monkeypatch):
    raw = _raw_body("synthetic_numeric_gsb10030_body.json").encode("utf-8")
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: datetime(2026, 12, 21, 10, 0, tzinfo=ZoneInfo("Asia/Seoul")))
    session = _OneResponseSession(_real_response(raw))
    (row,) = _broker(session).get_order_history("TQQQ", "NAS", days=0)
    assert session.calls == 1
    assert row["ft_ccld_unpr3"] == "123456789012345.123457"
    assert Decimal(row["ft_ccld_amt3"]) == Decimal("370370367037035.370371")
    assert (row["ft_ord_qty"], row["ft_ccld_qty"], row["nccs_qty"]) == ("3", "3", "0")


def test_e2e_real_response_balance_numeric_fixture():
    raw = _raw_body("synthetic_numeric_gsb10010_body.json").encode("utf-8")
    bal = _broker(_OneResponseSession(_real_response(raw, {"cts_flag": "N"}))).get_balance("TQQQ", "NAS")
    assert bal.quantity == 12 and isinstance(bal.quantity, int)
    assert bal.avg_price == float(Decimal("51.234567890123456789"))


@pytest.mark.parametrize("token", ["12.5", "-12.0", "NaN"])
def test_e2e_real_response_balance_numeric_rejects(token):
    raw = ('{"Output_1": [{"iem_cd": "TQQQ", "cns_bse_bnc_qty": ' + token + ', "fc_phs_uit_pr": 50.5}]}').encode()
    with pytest.raises(BalanceResponseError):
        _broker(_OneResponseSession(_real_response(raw, {"cts_flag": "N"}))).get_balance("TQQQ", "NAS")


def test_e2e_real_response_history_fractional_numeric_fails_closed(monkeypatch):
    raw = ('{"Output_0": [{"orr_no": "1", "orr_dt": "20261221", "iem_cd": "TQQQ", "sby_dit_nm": "매수", '
           '"orr_qty": 3.0, "cns_qty": 2.5, "cns_pr": 50.25, "ny_cns_orr_qty": 0.5}]}').encode("utf-8")
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: datetime(2026, 12, 21, 10, 0, tzinfo=ZoneInfo("Asia/Seoul")))
    with pytest.raises(NHPlugPagingError, match="소수 수량"):
        _broker(_OneResponseSession(_real_response(raw))).get_order_history("TQQQ", "NAS", days=0)
