"""Kiwoom Demo 읽기 전용 계좌 감사 — 오프라인 mock 테스트 (브로커 API·비밀값·state 미사용)."""
import ast
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "ops",):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import kiwoom_demo_account_audit as audit  # noqa: E402
from kiwoom_token_fakes import TokenAdapter, allow_guarded_session_request  # noqa: E402


@pytest.fixture(autouse=True)
def _guarded_session_request(monkeypatch):
    allow_guarded_session_request(monkeypatch, audit)


SCRIPT = ROOT / "ops" / "kiwoom_demo_account_audit.py"
WORKFLOW = ROOT / ".github" / "workflows" / "kiwoom_demo_account_audit.yml"

KEY, SECRET, TOKEN = "APPKEY-SENTINEL", "APPSECRET-SENTINEL", "TOKEN-SENTINEL"
ACCT = "5012345678"
# 고정 시각: KST 2026-12-07 21:00 / ET 2026-12-07 07:00 (두 날짜 동일)
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
# KST 2026-12-08 05:00 / ET 2026-12-07 15:00 (두 날짜 상이)
NOW_SPLIT = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)
HOLD = {"stk_cd": "SECRETSYM", "qty": "000000987654", "poss_qty": "000000987654"}
ORDER = {"stk_cd": "SECRETSYM", "ord_qty": "000000000013", "cntr_qty": "000000000005", "ord_remnq": "000000000008"}
FILLED = dict(ORDER, cntr_qty="000000000013", ord_remnq="000000000000")
DEPOSIT = [{"crnc_code": "USD", "fc_entra": "13579.5000", "fc_ord_alowa": "12345.0000"},
           {"crnc_code": "KRW", "fc_entra": "0", "fc_ord_alowa": "0"}]
ROWS = {"ust21070": [HOLD], "ust21110": DEPOSIT, "ust21150": [ORDER], "ust21050": [ORDER]}


class FakeKiwoom:
    """transport 대체: 요청을 기록하고 TR 별 응답을 돌려줍니다."""

    def __init__(self, overrides=None):
        self.calls = []
        self.overrides = overrides or {}

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, dict(headers), json.loads(body)))
        if url.endswith("/oauth2/token"):
            key = "token"
            default = (200, {}, {"return_code": 0, "token": TOKEN})
        else:
            key = headers["api-id"]
            default = self._default(key)
        resp = self.overrides.get(key, default)
        if callable(resp):
            resp = resp(headers, json.loads(body))
        status, hdrs, data = resp
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        return status, hdrs, raw

    @staticmethod
    def _default(tr):
        if tr == "ka00001":
            return 200, {}, {"return_code": 0, "acctNo": ACCT}
        return 200, {"cont-yn": "N"}, {"return_code": 0, "result_list": ROWS[tr]}

    def trs(self):
        return [h["api-id"] for _, h, _ in self.calls if "api-id" in h]


def ok(rows):
    return 200, {"cont-yn": "N"}, {"return_code": 0, "result_list": rows}


def run(fake, start="20261206", end="20261207", sleep=lambda s: None, expected=ACCT, now=NOW, clock=None):
    kw = {} if clock is None else {"clock": clock}
    return audit.run_audit(TokenAdapter(fake), KEY, SECRET, expected, start, end, sleep, now=now, **kw)


def fail_code(fake, **kw):
    with pytest.raises(audit.AuditError) as ei:
        run(fake, **kw)
    return ei.value.code


# ── 정상 경로 / 허용 목록 / 도메인 ──────────────────────────────────
def test_happy_path_report_and_allowlist():
    fake = FakeKiwoom()
    report = run(fake)
    assert set(fake.trs()) == {"ka00001", "ust21070", "ust21110", "ust21150", "ust21050"}
    assert set(audit.ALLOWED_TRS) == set(fake.trs())
    assert fake.trs()[0] == "ka00001"                      # 소유 확인이 첫 TR
    assert all(u.startswith("https://mockapi.kiwoom.com/") for u, _, _ in fake.calls)
    assert report["account_ownership"] == "MATCHED_EXPECTED_ACCOUNT"
    assert report["initialization_suitability"] == "NOT_EVALUATED_HOLD_REQUIRED"
    assert report["decision"] == "HOLD"
    assert report["holdings"]["nonzero_position_rows"] == 1
    assert report["deposit"]["usd_deposit_nonzero"] is True
    assert report["deposit"]["usd_orderable_nonzero"] is True
    assert report["coverage"] == {
        "start": "2026-12-06", "end": "2026-12-07", "range_days": 2,
        "kst_today": "2026-12-07", "et_today": "2026-12-07",
        "includes_kst_today": True, "includes_et_today": True,
        "all_account_completeness": "NOT_ASSERTED"}
    assert report["unfilled_orders"] == {"days_queried": 2, "days_with_rows": 2, "rows": 2, "pages": 2,
                                         "unfilled_rows": 2, "days_with_unfilled": 2}
    assert report["pagination_complete"] is True


def test_non_allowlisted_tr_never_sent():
    for tr in ("ust20000", "ust20001", "ust20003", "ust21100", "usa20100", ""):
        fake = FakeKiwoom()
        with pytest.raises(audit.AuditError) as ei:
            audit.call_tr(audit.QueryClient(TOKEN, TokenAdapter(fake)), tr, {})
        assert ei.value.code == "tr_not_allowed"
        assert fake.calls == []


def test_demo_domain_fixed_and_no_real_fallback():
    assert audit.DEMO_DOMAIN == "https://mockapi.kiwoom.com"
    assert "api.kiwoom.com" not in SCRIPT.read_text().replace("mockapi.kiwoom.com", "")


# ── 인증 ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("resp", [
    (200, {}, {"return_code": 3, "return_msg": "bad"}),
    (200, {}, {"return_code": 501724, "return_msg": "[501724] 관련자료가 없습니다"}),
    (200, {}, {"return_code": 0}),                       # 토큰 없음
    (401, {}, {}),
    (302, {"location": "https://api.kiwoom.com/"}, {}),  # 리다이렉트 거부
])
def test_auth_failures_fail_closed_without_further_calls(resp):
    fake = FakeKiwoom({"token": resp})
    with pytest.raises(audit.AuditError):
        run(fake)
    assert len(fake.calls) == 1  # 재시도 없음, 이후 TR 호출 없음


def test_missing_credentials_no_calls():
    fake = FakeKiwoom()
    with pytest.raises(audit.AuditError) as ei:
        audit.run_audit(TokenAdapter(fake), "", SECRET, ACCT, "20261207", "20261207", lambda s: None, now=NOW)
    assert ei.value.code == "credentials_missing" and fake.calls == []


# ── 계좌 소유 ──────────────────────────────────────────────────────
@pytest.mark.parametrize("acct", [
    "5099999999",              # 불일치
    ACCT + "," + "5099999999",  # 복수
    "5012345678,",             # 모호
    " 5012345678",
    "501234567",               # 형식 오류
    "",
    None,
])
def test_ownership_mismatch_or_ambiguous_stops_all_further_tr(acct):
    fake = FakeKiwoom({"ka00001": (200, {}, {"return_code": 0, "acctNo": acct})})
    assert fail_code(fake) in {"account_ownership_mismatch", "account_ambiguous_or_malformed",
                               "account_list_missing"}
    assert fake.trs() == ["ka00001"]      # 이후 TR 호출 없음


@pytest.mark.parametrize("expected", ["", "5012345679", ACCT + " ", ACCT[:-1]])
def test_expected_account_must_match_exactly(expected):
    fake = FakeKiwoom()
    with pytest.raises(audit.AuditError):
        run(fake, expected=expected)
    assert fake.trs() in ([], ["ka00001"])
    assert "ust21070" not in fake.trs()


def test_ownership_uses_constant_time_compare():
    assert "hmac.compare_digest" in SCRIPT.read_text()


# ── 응답 누락/오류/형식 ─────────────────────────────────────────────
@pytest.mark.parametrize("tr,resp,code", [
    ("ust21070", (200, {"cont-yn": "N"}, {"return_code": 0}), "result_list_missing_or_malformed"),
    ("ust21110", (200, {"cont-yn": "N"}, {"return_code": 0, "result_list": "x"}), "result_list_missing_or_malformed"),
    ("ust21110", (200, {"cont-yn": "N"}, {"return_code": 0, "result_list": [1]}), "result_list_missing_or_malformed"),
    ("ust21070", (200, {"cont-yn": "N"}, {"result_list": []}), "return_code_missing_or_malformed"),
    ("ust21070", (200, {"cont-yn": "N"}, {"return_code": "0", "result_list": []}), "return_code_missing_or_malformed"),
    ("ust21070", (200, {"cont-yn": "N"}, {"return_code": True, "result_list": []}), "return_code_missing_or_malformed"),
    ("ust21070", (200, {"cont-yn": "N"}, {"return_code": 20, "return_msg": "boom"}), "api_error"),
    ("ust21070", (200, {"cont-yn": "N"}, b"not json"), "response_not_json"),
    ("ust21070", (200, {"cont-yn": "N"}, [1]), "response_not_object"),
    ("ust21070", (500, {}, {}), "http_status_500"),
    ("ust21070", (200, {}, {"return_code": 0, "result_list": []}), "pagination_cont_yn_invalid"),
    ("ka00001", (200, {}, {"return_code": 0}), "account_list_missing"),
    ("ka00001", (200, {}, {"return_code": 1, "return_msg": "x"}), "api_error"),
])
def test_missing_malformed_error_fail_closed(tr, resp, code):
    assert fail_code(FakeKiwoom({tr: resp})) == code


@pytest.mark.parametrize("tr", ["ust21070", "ust21110", "ust21150", "ust21050"])
@pytest.mark.parametrize("code", [501724, 20, 1])
def test_every_nonzero_return_code_fails_including_no_data(tr, code):
    resp = (200, {"cont-yn": "N"}, {"return_code": code, "return_msg": "[501724] 관련자료가 없습니다"})
    assert fail_code(FakeKiwoom({tr: resp})) == "api_error"


def test_no_data_on_later_page_also_fails():
    pages = iter([
        (200, {"cont-yn": "Y", "next-key": "k1"}, {"return_code": 0, "result_list": [HOLD]}),
        (200, {"cont-yn": "N"}, {"return_code": 501724, "return_msg": "x"}),
    ])
    assert fail_code(FakeKiwoom({"ust21070": lambda h, b: next(pages)})) == "api_error"


def test_transport_exception_is_sanitized():
    def boom(url, headers, body, timeout):
        raise OSError(f"conn failed {KEY} {SECRET}")
    with pytest.raises(audit.AuditError) as ei:
        run(boom)
    assert ei.value.code == "transport_error"
    assert KEY not in str(ei.value) and ei.value.__cause__ is None


# ── 업무 필드 엄격 검증 ─────────────────────────────────────────────
def _without(row, field):
    return {k: v for k, v in row.items() if k != field}


@pytest.mark.parametrize("tr,row,field", [
    ("ust21070", HOLD, "stk_cd"), ("ust21070", HOLD, "qty"), ("ust21070", HOLD, "poss_qty"),
    ("ust21150", ORDER, "stk_cd"), ("ust21150", ORDER, "ord_qty"),
    ("ust21150", ORDER, "cntr_qty"), ("ust21150", ORDER, "ord_remnq"),
    ("ust21050", ORDER, "stk_cd"), ("ust21050", ORDER, "ord_qty"),
    ("ust21050", ORDER, "cntr_qty"), ("ust21050", ORDER, "ord_remnq"),
])
def test_missing_required_business_field_fails(tr, row, field):
    assert fail_code(FakeKiwoom({tr: ok([_without(row, field)])})) == "field_missing_or_malformed"


@pytest.mark.parametrize("bad", ["NaN", "nan", "inf", "-Infinity", "-1", "-0.5", "abc", "", "  ", None, True, [1], {},
                                 "1e-999", "1E-400", "1e3", 1e-999, 0.5])
@pytest.mark.parametrize("tr,row,field", [
    ("ust21070", HOLD, "qty"), ("ust21070", HOLD, "poss_qty"),
    ("ust21150", ORDER, "ord_qty"), ("ust21150", ORDER, "cntr_qty"), ("ust21150", ORDER, "ord_remnq"),
    ("ust21050", ORDER, "ord_qty"), ("ust21050", ORDER, "cntr_qty"), ("ust21050", ORDER, "ord_remnq"),
])
def test_invalid_quantities_fail(tr, row, field, bad):
    with pytest.raises(audit.AuditError):
        run(FakeKiwoom({tr: ok([dict(row, **{field: bad})])}))


@pytest.mark.parametrize("qty,poss", [("5", "0"), ("0", "5"), ("0.0000", "0.0001"), ("5", "5")])
def test_holding_nonzero_if_either_quantity_positive(qty, poss):
    report = run(FakeKiwoom({"ust21070": ok([dict(HOLD, qty=qty, poss_qty=poss)])}))
    assert report["holdings"]["nonzero_position_rows"] == 1      # 결제/미결제 불일치도 빈 계좌로 보지 않음


def test_underflow_quantity_is_rejected_not_treated_as_zero():
    resp = ok([dict(HOLD, qty="0", poss_qty="1e-999")])
    assert fail_code(FakeKiwoom({"ust21070": resp})) == "field_not_numeric"


@pytest.mark.parametrize("row", [_without(HOLD, "stk_cd"), dict(HOLD, stk_cd=""), dict(HOLD, stk_cd=5)])
def test_holding_symbol_must_be_nonempty_string(row):
    with pytest.raises(audit.AuditError):
        run(FakeKiwoom({"ust21070": ok([row])}))


@pytest.mark.parametrize("rows,code", [
    ([], "usd_deposit_row_not_unique"),
    ([{"crnc_code": "KRW", "fc_entra": "1", "fc_ord_alowa": "1"}], "usd_deposit_row_not_unique"),
    (DEPOSIT[:1] * 2, "usd_deposit_row_not_unique"),
    ([{"crnc_code": "USD", "fc_ord_alowa": "1"}], "field_missing_or_malformed"),     # fc_entra 누락
    ([{"crnc_code": "USD", "fc_entra": "1"}], "field_missing_or_malformed"),         # fc_ord_alowa 누락
    ([{"crnc_code": "USD", "fc_entra": "NaN", "fc_ord_alowa": "1"}], "field_not_finite_nonnegative"),
    ([{"crnc_code": "USD", "fc_entra": "1", "fc_ord_alowa": "-3"}], "field_not_finite_nonnegative"),
    ([{"fc_entra": "1", "fc_ord_alowa": "1"}], "field_missing_or_malformed"),        # crnc_code 누락
])
def test_deposit_usd_row_strict(rows, code):
    assert fail_code(FakeKiwoom({"ust21110": ok(rows)})) == code


def test_zero_balances_report_false_booleans_without_values():
    zero = [{"crnc_code": "USD", "fc_entra": "0.0000", "fc_ord_alowa": "0.0000"}]
    report = run(FakeKiwoom({"ust21110": ok(zero), "ust21070": ok([dict(HOLD, poss_qty="0", qty="0")]),
                             "ust21150": ok([FILLED]), "ust21050": ok([FILLED])}))
    assert report["deposit"]["usd_deposit_nonzero"] is False
    assert report["deposit"]["usd_orderable_nonzero"] is False
    assert report["holdings"]["nonzero_position_rows"] == 0
    assert report["unfilled_orders"]["unfilled_rows"] == 0
    assert report["unfilled_orders"]["days_with_unfilled"] == 0


# ── 페이지네이션 ───────────────────────────────────────────────────
def test_pagination_follows_next_key_until_done():
    pages = iter([
        (200, {"cont-yn": "Y", "next-key": "k1"}, {"return_code": 0, "result_list": [HOLD, HOLD]}),
        (200, {"cont-yn": "Y", "next-key": "k2"}, {"return_code": 0, "result_list": [HOLD]}),
        (200, {"cont-yn": "N"}, {"return_code": 0, "result_list": [HOLD]}),
    ])
    seen = []

    def handler(h, b):
        seen.append((h["cont-yn"], h["next-key"]))
        return next(pages)
    report = run(FakeKiwoom({"ust21070": handler}))
    assert report["holdings"] == {"rows": 4, "pages": 3, "nonzero_position_rows": 4}
    assert seen == [("N", ""), ("Y", "k1"), ("Y", "k2")]


def test_unfilled_all_pages_every_day():
    state = {}

    def handler(h, b):
        n = state[b["ord_dt"]] = state.get(b["ord_dt"], 0) + 1
        if n == 1:
            return 200, {"cont-yn": "Y", "next-key": "k"}, {"return_code": 0, "result_list": [ORDER]}
        return ok([ORDER, FILLED])
    report = run(FakeKiwoom({"ust21050": handler}), start="20261205", end="20261207")
    assert state == {"20261205": 2, "20261206": 2, "20261207": 2}
    assert report["unfilled_orders"]["rows"] == 9 and report["unfilled_orders"]["pages"] == 6
    assert report["unfilled_orders"]["unfilled_rows"] == 6


@pytest.mark.parametrize("hdrs,code", [
    ({"cont-yn": "Y"}, "pagination_next_key_missing"),
    ({"cont-yn": "Y", "next-key": "  "}, "pagination_next_key_missing"),
    ({"cont-yn": "Y", "next-key": "same"}, "pagination_next_key_repeated"),
])
def test_pagination_incomplete_fail_closed(hdrs, code):
    resp = (200, hdrs, {"return_code": 0, "result_list": []})
    assert fail_code(FakeKiwoom({"ust21070": resp})) == code


def test_pagination_page_limit():
    n = {"i": 0}

    def handler(h, b):
        n["i"] += 1
        return 200, {"cont-yn": "Y", "next-key": f"k{n['i']}"}, {"return_code": 0, "result_list": []}
    assert fail_code(FakeKiwoom({"ust21070": handler})) == "pagination_page_limit"
    assert n["i"] == audit.MAX_PAGES


# ── 날짜 범위 / 요청 파라미터 ───────────────────────────────────────
@pytest.mark.parametrize("s,e,code", [
    ("", "20261207", "date_malformed"),
    ("20261207", "", "date_malformed"),
    ("2026-13-01", "20261207", "date_malformed"),
    ("abc", "20261207", "date_malformed"),
    ("20261208", "20261207", "date_range_inverted"),
    ("20261201", "20261208", "date_end_not_current_kst"),   # 미래
    ("20261101", "20261206", "date_end_not_current_kst"),   # 과거 종료일은 현재 미체결을 증명 못 함
    ("20261206", "20261206", "date_end_not_current_kst"),
    ("20261106", "20261207", "date_range_too_long"),        # 32일
])
def test_bad_date_range_rejected_before_any_call(s, e, code):
    fake = FakeKiwoom()
    assert fail_code(fake, start=s, end=e) == code
    assert fake.calls == []


def test_kst_and_et_current_dates_both_covered_when_they_differ():
    fake = FakeKiwoom()
    report = run(fake, start="20261207", end="20261208", now=NOW_SPLIT)
    days = [b["ord_dt"] for _, h, b in fake.calls if h.get("api-id") == "ust21050"]
    assert days == ["20261207", "20261208"]                  # ET 오늘(12-07)·KST 오늘(12-08) 모두 포함
    cov = report["coverage"]
    assert (cov["kst_today"], cov["et_today"]) == ("2026-12-08", "2026-12-07")
    assert report["unfilled_orders"]["days_queried"] == report["daily_orders"]["days_queried"] == 2


def test_range_must_end_on_kst_today_and_start_by_et_today():
    fake = FakeKiwoom()
    assert fail_code(fake, start="20261207", end="20261207", now=NOW_SPLIT) == "date_end_not_current_kst"
    assert fail_code(fake, start="20261208", end="20261208", now=NOW_SPLIT) == "date_start_after_et_today"
    assert fake.calls == []


def test_range_boundaries_accepted():
    run(FakeKiwoom(), start="20261107", end="20261207")      # 31일, 종료=KST 오늘


def test_unfilled_uses_documented_daily_params_and_no_period_fields():
    fake = FakeKiwoom()
    run(fake, start="2026-12-05", end="20261207")
    bodies = [b for _, h, b in fake.calls if h.get("api-id") == "ust21050"]
    assert bodies == [{"ord_dt": d, "slby_tp": "0", "stex_tp": "", "stk_cd": ""}
                      for d in ("20261205", "20261206", "20261207")]
    assert not any("strt_dt" in b or "end_dt" in b for b in bodies)
    daily = [b for _, h, b in fake.calls if h.get("api-id") == "ust21150"]
    assert [b["ord_dt"] for b in daily] == ["20261205", "20261206", "20261207"]
    assert all(b["query_tp"] == "1" and b["slby_tp"] == "0" and b["stk_cd"] == "" and b["stex_tp"] == ""
               for b in daily)
    hold = [b for _, h, b in fake.calls if h.get("api-id") == "ust21070"]
    assert hold == [{"stex_tp": "", "stk_cd": ""}]
    dep = [b for _, h, b in fake.calls if h.get("api-id") == "ust21110"]
    assert dep == [{}]


# ── 비밀/민감 정보 비노출 ───────────────────────────────────────────
def _all_output(capsys, fake, argv=None, expected=ACCT):
    argv = argv or ["20261206", "20261207"]
    env = {"GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main",
           "KIWOOM_APP_KEY": KEY, "KIWOOM_APP_SECRET": SECRET,
           "KIWOOM_AUDIT_EXPECTED_ACCOUNT": expected}
    rc = audit.main(list(argv), env, TokenAdapter(fake), lambda s: None, NOW)
    out = capsys.readouterr()
    return rc, out.out + out.err


SENSITIVE = (KEY, SECRET, TOKEN, ACCT, "5099999999", "SECRETSYM", "987654", "13579", "12345", "000000000013")


def test_success_output_has_no_sensitive_values(capsys, monkeypatch):
    rc, text = _all_output(capsys, FakeKiwoom())
    assert rc == 0 and text.startswith("AUDIT_OK ")
    for secret in SENSITIVE:
        assert secret not in text
    json.loads(text[len("AUDIT_OK "):])


def _soxl_probe_output(capsys, fake, mode="soxl_balance_probe"):
    env = {"GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main",
           "KIWOOM_AUDIT_MODE": mode, "KIWOOM_APP_KEY": KEY, "KIWOOM_APP_SECRET": SECRET,
           "KIWOOM_AUDIT_EXPECTED_ACCOUNT": ACCT}
    rc = audit.main([], env, TokenAdapter(fake), lambda s: None, NOW)
    out = capsys.readouterr()
    return rc, out.out + out.err, fake


def test_soxl_probe_is_fixed_single_read_and_emits_schema_only(capsys):
    row = {"stk_cd": "SOXL", "qty": "000000000000", "poss_qty": "000000000000",
           "frgn_stk_book_uv": "000000.0000"}
    fake = FakeKiwoom({"ust21070": (200, {"cont-yn": "N"}, {"return_code": 0, "result_list": [row]})})
    rc, text, fake = _soxl_probe_output(capsys, fake)
    assert rc == 0 and text.startswith("SOXL_PROBE_OK ")
    report = json.loads(text[len("SOXL_PROBE_OK "):])
    assert report["http_status"] == 200 and report["return_code"] == 0
    assert report["top_level_keys"] == ["result_list", "return_code"]
    assert report["list_candidates"] == {
        "result_list": {"present": True, "type": "list"},
        "output": {"present": False, "type": "missing"},
    }
    assert report["list_key"] == "result_list" and report["list_type"] == "list"
    assert report["result_rows"] == 1 and report["soxl_symbol_match_rows"] == 1
    assert report["continuation"] == {"cont_yn": "N", "next_key_present": False}
    assert report["field_formats"]["qty"] == [{"type": "string", "digits": 12,
                                                  "leading_sign": "none", "zero_padded": True,
                                                  "fraction_digits": 0}]
    assert report["field_formats"]["frgn_stk_book_uv"] == [{"type": "string", "digits": 6,
                                                               "leading_sign": "none", "zero_padded": True,
                                                               "fraction_digits": 4}]
    assert len(fake.calls) == 3  # token + ka00001 + exactly one balance query
    assert [h.get("api-id") for _, h, _ in fake.calls] == [None, "ka00001", "ust21070"]
    url, headers, body = fake.calls[-1]
    assert url == audit.DEMO_DOMAIN + "/api/us/acnt"
    assert headers["api-id"] == "ust21070"
    assert headers["cont-yn"] == "N" and headers["next-key"] == ""
    assert body == {"stex_tp": "NY", "stk_cd": "SOXL"}
    for value in (KEY, SECRET, TOKEN, ACCT, "000000000000", "000000.0000"):
        assert value not in text


def test_soxl_probe_empty_list_and_output_fallback(capsys):
    fake = FakeKiwoom({"ust21070": (200, {"cont-yn": "N"}, {"return_code": 0, "result_list": []})})
    rc, text, fake = _soxl_probe_output(capsys, fake)
    report = json.loads(text[len("SOXL_PROBE_OK "):])
    assert rc == 0 and report["result_rows"] == 0 and report["row_fields"] == []
    fake = FakeKiwoom({"ust21070": (200, {"cont-yn": "N"}, {"return_code": 0, "output": []})})
    rc, text, _ = _soxl_probe_output(capsys, fake)
    report = json.loads(text[len("SOXL_PROBE_OK "):])
    assert rc == 0 and report["list_key"] == "output" and report["result_rows"] == 0


def test_soxl_probe_reports_presence_and_type_for_both_list_candidates(capsys):
    fake = FakeKiwoom({"ust21070": (200, {"cont-yn": "N"},
        {"return_code": 0, "result_list": [], "output": {"unexpected": True}})})
    rc, text, _ = _soxl_probe_output(capsys, fake)
    report = json.loads(text[len("SOXL_PROBE_OK "):])
    assert rc == 0
    assert report["list_candidates"] == {
        "result_list": {"present": True, "type": "list"},
        "output": {"present": True, "type": "dict"},
    }


@pytest.mark.parametrize("row", [
    {"qty": "0", "poss_qty": "0"},
    {"stk_cd": "TQQQ", "qty": "0", "poss_qty": "0"},
])
def test_soxl_probe_rejects_nonempty_rows_without_confirmed_symbol(capsys, row):
    fake = FakeKiwoom({"ust21070": ok([row])})
    rc, text, fake = _soxl_probe_output(capsys, fake)
    assert rc == 1 and "reason=balance_symbol_unconfirmed" in text
    assert "SOXL_PROBE_OK" not in text
    assert len(fake.calls) == 3


def test_soxl_probe_never_follows_continuation(capsys):
    fake = FakeKiwoom({"ust21070": (200, {"cont-yn": "Y", "next-key": "SENSITIVE-PAGE-KEY"},
                                    {"return_code": 0, "result_list": []})})
    rc, text, fake = _soxl_probe_output(capsys, fake)
    assert rc == 1 and text.startswith("SOXL_PROBE_INCOMPLETE ")
    report = json.loads(text[len("SOXL_PROBE_INCOMPLETE "):])
    assert report["pagination_complete"] is False
    assert report["continuation"] == {"cont_yn": "Y", "next_key_present": True}
    assert "SENSITIVE-PAGE-KEY" not in text
    assert len(fake.calls) == 3 and fake.calls[-1][1]["api-id"] == "ust21070"


def test_soxl_probe_501724_is_error_and_raw_response_is_hidden(capsys):
    body = {"return_code": 501724, "return_msg": f"no rows {TOKEN} {ACCT}"}
    fake = FakeKiwoom({"ust21070": (200, {"cont-yn": "N"}, body)})
    rc, text, fake = _soxl_probe_output(capsys, fake)
    assert rc == 1 and text.startswith("SOXL_PROBE_FAILED reason=api_error http_status=200 return_code=501724 structure=")
    structure = json.loads(text.split(" structure=", 1)[1])
    assert structure["top_level_keys"] == ["return_code", "return_msg"]
    assert structure["list_candidates"]["result_list"] == {"present": False, "type": "missing"}
    assert structure["list_candidates"]["output"] == {"present": False, "type": "missing"}
    assert len(fake.calls) == 3
    for value in (SECRET, TOKEN, ACCT, "no rows"):
        assert value not in text


def test_soxl_probe_error_preserves_only_safe_structure_metadata(capsys):
    body = {"return_code": 501724, "result_list": [{
        "qty": "-00012.340", "poss_qty": "+0007", "frgn_stk_book_uv": "001.20"}],
        "private_field": "DO-NOT-PRINT"}
    fake = FakeKiwoom({"ust21070": (200, {"cont-yn": "N"}, body)})
    rc, text, _ = _soxl_probe_output(capsys, fake)
    structure = json.loads(text.split(" structure=", 1)[1])
    assert rc == 1
    assert structure["top_level_keys"] == ["private_field", "result_list", "return_code"]
    assert structure["list_candidates"]["result_list"] == {"present": True, "type": "list"}
    assert structure["field_formats"]["qty"] == [{"type": "string", "digits": 5,
        "leading_sign": "minus", "zero_padded": True, "fraction_digits": 3}]
    assert structure["field_formats"]["poss_qty"] == [{"type": "string", "digits": 4,
        "leading_sign": "plus", "zero_padded": True, "fraction_digits": 0}]
    assert structure["field_formats"]["frgn_stk_book_uv"] == [{"type": "string", "digits": 3,
        "leading_sign": "none", "zero_padded": True, "fraction_digits": 2}]
    assert "DO-NOT-PRINT" not in text and "-00012.340" not in text


@pytest.mark.parametrize("value,expected", [
    (7, {"type": "integer", "digits": 1, "leading_sign": "none", "zero_padded": False, "fraction_digits": 0}),
    (True, {"type": "boolean"}),
    (None, {"type": "non_string"}),
    ("", {"type": "string", "empty": True}),
    ("n/a", {"type": "string", "format": "other"}),
])
def test_probe_value_format_reports_only_type_and_shape(value, expected):
    assert audit._probe_value_format(value) == expected


@pytest.mark.parametrize("response,expected", [
    ((200, {"cont-yn": "N"}, {"return_code": 0}), "balance_list_missing"),
    ((200, {"cont-yn": "N"}, {"return_code": 0, "result_list": {}}), "balance_list_malformed"),
    ((200, {}, {"return_code": 0, "result_list": []}), "pagination_cont_yn_invalid"),
    ((200, {"cont-yn": "N"}, {"return_code": 1, "return_msg": "private"}), "api_error"),
])
def test_soxl_probe_fails_closed_on_bad_response(capsys, response, expected):
    fake = FakeKiwoom({"ust21070": response})
    rc, text, fake = _soxl_probe_output(capsys, fake)
    assert rc == 1 and text.startswith("SOXL_PROBE_FAILED ")
    assert f"reason={expected}" in text
    assert "private" not in text
    assert len(fake.calls) == 3


def test_soxl_probe_mode_only_allowed_on_main_and_rejects_args():
    fake = FakeKiwoom()
    env = {"GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/feature",
           "KIWOOM_AUDIT_MODE": "soxl_balance_probe"}
    assert audit.main([], env, TokenAdapter(fake)) == 1 and fake.calls == []
    env["GITHUB_REF"] = "refs/heads/main"
    assert audit.main(["unexpected"], env, TokenAdapter(fake)) == 2 and fake.calls == []


@pytest.mark.parametrize("tr", ["ka00001", "ust21070", "ust21110", "ust21150", "ust21050"])
def test_failure_output_has_no_raw_response(capsys, monkeypatch, tr):
    leak = {"return_code": 9, "return_msg": f"{ACCT} {TOKEN} {KEY}", "acctNo": ACCT}
    rc, text = _all_output(capsys, FakeKiwoom({tr: (200, {"cont-yn": "N"}, leak)}))
    assert rc == 1 and text.startswith("AUDIT_FAILED reason=")
    for secret in SENSITIVE:
        assert secret not in text


def test_mismatch_and_bad_field_output_has_no_values(capsys, monkeypatch):
    rc, text = _all_output(capsys, FakeKiwoom(), expected="5099999999")
    assert rc == 1 and text.strip() == "AUDIT_FAILED reason=account_ownership_mismatch"
    bad = dict(HOLD, poss_qty="NaN")
    rc, text = _all_output(capsys, FakeKiwoom({"ust21070": ok([bad])}))
    assert rc == 1 and "NaN" not in text and "SECRETSYM" not in text


# ── 브랜치 가드 / 정적 검증 ─────────────────────────────────────────
@pytest.mark.parametrize("env", [
    {"GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/feat/x"},
    {"GITHUB_ACTIONS": "true"},
    {"GITHUB_REF": "refs/heads/main"},
    {},
])
def test_main_refuses_outside_main_in_actions(env):
    fake = FakeKiwoom()
    env = dict(env, KIWOOM_APP_KEY=KEY, KIWOOM_APP_SECRET=SECRET, KIWOOM_AUDIT_EXPECTED_ACCOUNT=ACCT)
    assert audit.main(["20261101", "20261101"], env, TokenAdapter(fake), lambda s: None) == 1
    assert fake.calls == []


def test_script_imports_no_trading_code():
    tree = ast.parse(SCRIPT.read_text())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            mods.add((node.module or "").split(".")[0])
    # 표준 라이브러리 + requests(세션 래퍼) + broker.kiwoom.auth(운영 토큰 발급 재사용)뿐
    assert mods <= {"decimal", "hmac", "json", "os", "sys", "time", "datetime", "zoneinfo",
                    "pathlib", "requests", "broker"}, mods
    assert "urllib" not in mods                            # 중복 HTTP 클라이언트 없음
    broker_imports = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("broker")]
    assert broker_imports == ["broker.kiwoom", "broker.kiwoom.session"]   # auth(토큰)·KiwoomSession(조회)만
    text = SCRIPT.read_text()
    assert "ust2000" not in text and "place_order" not in text
    assert "501724" not in text          # 자료 없음 특례 제거
    assert "/oauth2/token" not in text.replace("TOKEN_PATH = \"/oauth2/token\"", "")   # 토큰 요청 본문 중복 구현 없음
    assert '"grant_type"' not in text and '"secretkey"' not in text


def test_workflow_static_constraints():
    wf = yaml.safe_load(WORKFLOW.read_text())
    on = wf[True]
    assert list(on) == ["workflow_dispatch"]
    assert set(on["workflow_dispatch"]["inputs"]) == {"mode", "start_date", "end_date"}
    assert on["workflow_dispatch"]["inputs"]["mode"]["default"] == "full_account"
    assert on["workflow_dispatch"]["inputs"]["mode"]["options"] == ["full_account", "soxl_balance_probe"]
    assert on["workflow_dispatch"]["inputs"]["start_date"]["required"] is False
    assert on["workflow_dispatch"]["inputs"]["end_date"]["required"] is False
    assert wf["permissions"] == {"contents": "read"}
    job = wf["jobs"]["audit"]
    assert job["if"] == "github.ref == 'refs/heads/main'"          # job 수준 main 가드
    assert job["environment"] == "kiwoom-demo"
    steps = job["steps"]
    assert "OPERATIONAL_REF" in steps[0]["run"] and "refs/heads/main" in wf["env"]["OPERATIONAL_REF"]
    assert "uses" not in steps[0] and "actions/checkout" in steps[1]["uses"]   # 가드가 checkout·비밀값보다 먼저
    assert steps[1]["with"]["persist-credentials"] is False
    text = WORKFLOW.read_text()
    for name in ("KIWOOM_APP_KEY", "KIWOOM_APP_SECRET", "KIWOOM_AUDIT_EXPECTED_ACCOUNT"):
        assert f"secrets.{name}" in text
    assert text.count("secrets.") == 3
    assert "uv sync --frozen --no-dev" in text and "python3 -I" not in text
    assert "uv run --frozen --no-dev --no-sync python -I ops/kiwoom_demo_account_audit.py" in text
    for banned in ("TELEGRAM", "trading_bot", "TRADE_MODE", "repository_dispatch", "schedule:"):
        assert banned not in text, banned
    assert "actions/cache" not in text and "upload-artifact" not in text


def test_redirect_with_large_body_is_bounded_and_not_followed(capsys):
    """3xx 큰 본문도 requests 의 resolve_redirects 가 통째로 읽지 못하게 상한(4096+청크)만 읽고 고정 코드로 거부."""
    original = audit._kiwoom_auth.requests
    big = b"X" * 5_000_000
    adapter = TokenAdapter(lambda url, headers, body, timeout: (302, {"location": "https://api.kiwoom.com/x"}, big))
    diag = audit.TokenDiag()
    with pytest.raises(audit.AuditError) as ei:
        audit.fetch_token(KEY, SECRET, adapter=adapter, diag=diag)
    assert ei.value.code == "http_status_302"        # transport_error 아님
    assert len(adapter.sent) == 1                     # 후속 요청 없음
    assert adapter.sent[0]["url"] == audit.DEMO_DOMAIN + audit.TOKEN_PATH
    assert adapter.bodies[0].max_pos <= 4096 + 1024   # 상한 + 1청크
    assert diag.status == 302
    assert audit._kiwoom_auth.requests is original
    assert audit._kiwoom_auth._cached_token is None
    out = capsys.readouterr()
    assert KEY not in out.out + out.err and SECRET not in out.out + out.err
