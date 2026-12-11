"""KIS Demo read-only reconcile tests. All HTTP is a synthetic `requests.Session.send` stub — no socket/API/token call."""
import ast
import datetime
import io
import json
import sys
from pathlib import Path

import pytest
import requests
import yaml
from urllib.parse import parse_qsl

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import kis_balance_probe as probe  # noqa: E402
import kis_demo_readonly_reconcile as cli  # noqa: E402
import kis_readonly_reconcile as rec  # noqa: E402
from kis_readonly_transport import DEMO_BASE_URL, TOKEN_PATH  # noqa: E402

APP_KEY = "synthetic-app-key"
APP_SECRET = "synthetic-app-secret"
ACCOUNT = "12345678"
FP_SECRET = "synthetic-fingerprint-secret"
TOKEN = "synthetic-token-value"
EXPECTED_FP = probe.account_fingerprint(FP_SECRET, ACCOUNT)
TODAY = datetime.date(2026, 12, 10)
WORKFLOW = ROOT / ".github" / "workflows" / "kis_demo_readonly_reconcile.yml"
SENSITIVE = (APP_KEY, APP_SECRET, ACCOUNT, FP_SECRET, TOKEN, "99112233", "55443322", "0000123456", "7654321")


class _Raw:
    def __init__(self, data):
        self._data = io.BytesIO(data)

    def read(self, size, decode_content=False):
        return self._data.read(size)

    def close(self):
        self._data.close()


def _response(status, body, tr_cont="D"):
    result = requests.Response()
    result.status_code = status
    result.headers = {"tr_cont": tr_cont} if tr_cont is not None else {}
    result.raw = _Raw(json.dumps(body).encode("utf-8") if isinstance(body, (dict, list)) else body)
    return result


def _ok(**outputs):
    return {"rt_cd": "0", "msg_cd": "MCA00000", "msg1": "정상처리 되었습니다", **outputs}


BALANCE_OK = _ok(output1=[], output2={"tot_evlu_pfls_amt": "99112233"})
CCNL_OK = _ok(output=[
    {"odno": "0000123456", "nccs_qty": "3", "ft_ccld_qty": "0", "prdt_name": "SYNTH"},
    {"odno": "0000123457", "nccs_qty": "0", "ft_ccld_qty": "7", "prdt_name": "SYNTH"},
    {"odno": "0000123458", "ft_ccld_qty": "x"},
])
PRESENT_OK = _ok(output1=[], output2=[], output3={"tot_asst_amt": "55443322", "frcr_evlu_tota": "1.5"})
NCCS_OK = _ok(output=[{"odno": "0000123459", "nccs_qty": "5", "ft_ord_qty": "7654321"}])
BY_PATH = {rec.BALANCE_PATH: BALANCE_OK, rec.NCCS_PATH: NCCS_OK, rec.CCNL_PATH: CCNL_OK, rec.PRESENT_PATH: PRESENT_OK}


class Stub:
    """Synthetic Session.send: `script(path, page_no)` returns a Response; records every request."""

    def __init__(self, monkeypatch, script=None):
        self.calls = []
        self.pages = {}
        self.script = script or (lambda path, page: _response(200, BY_PATH[path], "D"))
        monkeypatch.setattr(requests.Session, "send", self._send)

    def _send(self, request, **kwargs):
        parts = requests.utils.urlparse(request.url)
        assert parts.netloc == probe.DEMO_HOST
        assert kwargs["allow_redirects"] is False
        self.calls.append(request)
        if parts.path == TOKEN_PATH:
            return _response(200, {"access_token": TOKEN, "token_type": "Bearer"}, None)
        first = not request.headers.get("tr_cont")
        page = self.pages[parts.path] = (0 if first else self.pages.get(parts.path, 0)) + 1
        return self.script(parts.path, page)

    @property
    def gets(self):
        return [c for c in self.calls if c.method == "GET"]


def _client(**kwargs):
    options = {
        "mode": "demo", "approval": rec.RECONCILE_ACK, "account_no": ACCOUNT, "acnt_prdt_cd": "01",
        "app_key": APP_KEY, "app_secret": APP_SECRET, "fingerprint_secret": FP_SECRET,
        "expected_account_fingerprint": EXPECTED_FP, "issue_date": "20261101", "end_date": "20261210",
        "pacer": lambda _s: None,
    }
    options.update(kwargs)
    return rec.KISDemoReconcileClient(**options)


def _assert_clean(result, extra=()):
    encoded = json.dumps(result, ensure_ascii=False)
    for value in (*SENSITIVE, *extra):
        assert value not in encoded
    assert "hmac-sha256:" not in encoded and "Bearer" not in encoded


def test_happy_path_uses_exact_contracts_and_records_structure_only(monkeypatch):
    stub = Stub(monkeypatch)
    result = _client().reconcile()
    assert result["overall"] == "complete"
    assert (result["sends_used"], result["gets_used"], result["send_budget"], result["get_budget"]) == (7, 6, 19, 18)
    by_label = {f["label"]: f for f in result["flows"]}
    assert list(by_label) == [
        "balance_NASD", "balance_AMEX", "open_orders_NASD", "open_orders_AMEX", "order_history_all", "present_balance_all"]
    assert all(f["status"] == "complete" and f["terminal_established"] for f in result["flows"])
    # path/TR/query contracts
    expected_tr = {rec.BALANCE_PATH: "VTTS3012R", rec.NCCS_PATH: "VTTS3018R", rec.CCNL_PATH: "VTTS3035R", rec.PRESENT_PATH: "VTRP6504R"}
    for request in stub.gets:
        path = requests.utils.urlparse(request.url).path
        assert request.headers["tr_id"] == expected_tr[path] and request.headers["custtype"] == "P"
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
    queries = {requests.utils.urlparse(r.url).path: dict(parse_qsl(requests.utils.urlparse(r.url).query, keep_blank_values=True)) for r in stub.gets}
    assert queries[rec.CCNL_PATH] == {
        "CANO": ACCOUNT, "ACNT_PRDT_CD": "01", "PDNO": "", "ORD_STRT_DT": "20261101", "ORD_END_DT": "20261210",
        "SLL_BUY_DVSN": "00", "CCLD_NCCS_DVSN": "00", "OVRS_EXCG_CD": "", "SORT_SQN": "DS", "ORD_DT": "",
        "ORD_GNO_BRNO": "", "ODNO": "", "CTX_AREA_NK200": "", "CTX_AREA_FK200": "",
    }
    assert queries[rec.NCCS_PATH] == {
        "CANO": ACCOUNT, "ACNT_PRDT_CD": "01", "OVRS_EXCG_CD": "AMEX", "SORT_SQN": "DS",
        "CTX_AREA_FK200": "", "CTX_AREA_NK200": "",
    }
    nccs_exchanges = [dict(parse_qsl(requests.utils.urlparse(r.url).query))["OVRS_EXCG_CD"]
                      for r in stub.gets if requests.utils.urlparse(r.url).path == rec.NCCS_PATH]
    assert nccs_exchanges == ["NASD", "AMEX"]
    assert by_label["open_orders_NASD"]["rows_total"] == 1 and "row_value_classes" not in by_label["open_orders_NASD"]
    assert queries[rec.PRESENT_PATH] == {
        "CANO": ACCOUNT, "ACNT_PRDT_CD": "01", "WCRC_FRCR_DVSN_CD": "02", "NATN_CD": "000",
        "TR_MKET_CD": "00", "INQR_DVSN_CD": "00",
    }
    assert [dict(parse_qsl(requests.utils.urlparse(r.url).query))["OVRS_EXCG_CD"] for r in stub.gets[:2]] == ["NASD", "AMEX"]
    assert result["conclusions"]["open_orders"]["not_summed"] is True
    # structure only
    assert by_label["order_history_all"]["row_value_classes"] == {
        "nccs_qty": {"positive": 1, "zero": 1, "absent": 1, "unparsable": 0},
        "ft_ccld_qty": {"positive": 1, "zero": 1, "absent": 0, "unparsable": 1},
    }
    out3 = by_label["present_balance_all"]["pages"][0]["outputs"]["output3"]
    assert out3["type"] == "dict" and out3["fields"]["tot_asst_amt"] == {"numeric_string": 1}
    assert result["conclusions"]["cash"] == "CASH_UNVERIFIED"
    initial = result["conclusions"]["initial_capital"]
    assert initial["configured_strategy_seed"] == "NOT_READ_BY_THIS_RUN" and initial["cross_inference"] == "FORBIDDEN"
    assert initial["actual_initial_deposit"] == "UNVERIFIED"
    _assert_clean(result)


def test_every_page_chain_is_capped_per_flow_and_globally(monkeypatch):
    # Pathological: broker always says "more pages" with a fresh context.
    stub = Stub(monkeypatch, lambda path, page: _response(
        200, {**BY_PATH[path], "ctx_area_fk200": f"fk{page}", "ctx_area_nk200": f"nk{page}"}, "M"))
    result = _client().reconcile()
    assert result["overall"] == "incomplete"
    assert len(stub.gets) == 3  # first flow stops at 3 pages, later flows never start
    assert result["flows"][0]["reasons"] == ["page_cap_reached_nonterminal"]
    assert result["flows_not_run"] == ["balance_AMEX", "open_orders_NASD", "open_orders_AMEX", "order_history_all", "present_balance_all"]
    assert [dict(parse_qsl(requests.utils.urlparse(r.url).query, keep_blank_values=True))["CTX_AREA_FK200"]
            for r in stub.gets] == ["", "fk1", "fk2"]
    assert [r.headers.get("tr_cont") for r in stub.gets] == [None, "N", "N"]


def test_repeated_cursor_fails_closed_before_duplicate_request(monkeypatch):
    def script(path, page):
        # A third response would be terminal, but the repeated cursor must stop before it is sent.
        body = {**BY_PATH[path], "ctx_area_fk200": "same-fk", "ctx_area_nk200": "same-nk"}
        return _response(200, body, "M" if page <= 2 else "D")

    stub = Stub(monkeypatch, script)
    result = _client().reconcile()
    assert result["overall"] == "incomplete"
    assert len(stub.gets) == 2
    assert result["flows"][0]["status"] == "unavailable"
    assert result["flows"][0]["reasons"] == ["continuation_cursor_repeated"]
    assert result["flows"][0]["rows_total"] is None
    assert [dict(parse_qsl(requests.utils.urlparse(r.url).query, keep_blank_values=True))["CTX_AREA_FK200"]
            for r in stub.gets] == ["", "same-fk"]
    _assert_clean(result)


def test_worst_case_supported_chains_stay_within_nineteen(monkeypatch):
    def script(path, page):
        body = {**BY_PATH[path], "ctx_area_fk200": f"fk{page}", "ctx_area_nk200": f"nk{page}"}
        return _response(200, body, "D" if page == 3 else "F")

    stub = Stub(monkeypatch, script)
    client = _client()
    result = client.reconcile()
    assert result["overall"] == "complete", [(f["label"], f["reasons"], f["page_count"]) for f in result["flows"]]
    assert len(result["flows"]) == 6 and all(f["page_count"] == 3 for f in result["flows"])
    assert len(stub.calls) == rec.MAX_TOTAL_SENDS == 19 and len(stub.gets) == rec.MAX_GETS == 18
    assert (result["sends_used"], result["gets_used"]) == (19, 18)
    assert client.budget.max_sends == rec.MAX_TOTAL_SENDS == 19 and client.budget.max_gets == rec.MAX_GETS == 18
    # a 20th send of any kind (even a valid, allowlisted GET or a second token) is refused before Session.send
    client._active_authorization = f"Bearer {TOKEN}"
    with pytest.raises(probe.ProbeError):
        client._get(rec.PRESENT_SPEC, client._static_params(rec.PRESENT_SPEC, None), "")
    with pytest.raises(probe.ProbeError):
        client._issue_access_token()
    assert len(stub.calls) == 19


def test_global_budget_is_enforced_immediately_before_each_send(monkeypatch):
    stub = Stub(monkeypatch)
    client = _client()
    client._active_authorization = f"Bearer {TOKEN}"
    sent = 0
    with pytest.raises(probe.ProbeError, match="GET 요청 예산"):
        for _ in range(40):  # bypass the per-flow cap on purpose
            client._get(rec.PRESENT_SPEC, client._static_params(rec.PRESENT_SPEC, None), "")
            sent += 1
    assert sent == 18 and len(stub.gets) == 18
    # token + 18 GETs == 19 total; one more send of any kind is refused
    client.budget.used = 1  # pretend the token used its send
    with pytest.raises(probe.ProbeError):
        client._get(rec.PRESENT_SPEC, client._static_params(rec.PRESENT_SPEC, None), "")
    assert len(stub.gets) == 18


def test_total_budget_exhaustion_mid_flow_fails_closed(monkeypatch):
    stub = Stub(monkeypatch, lambda path, page: _response(
        200, {**BY_PATH[path], "ctx_area_fk200": f"fk{page}", "ctx_area_nk200": f"nk{page}"}, "M"))
    result = _client(budget=rec.ReconcileBudget(max_sends=3)).reconcile()
    assert len(stub.calls) == 3 and result["overall"] == "incomplete"
    assert any("예산" in reason for reason in result["flows"][0]["reasons"])


def test_budget_over_cap_is_rejected_before_any_send(monkeypatch):
    stub = Stub(monkeypatch)
    with pytest.raises(probe.ProbeError):
        rec.ReconcileBudget(max_gets=19)
    with pytest.raises(probe.ProbeError):
        _client(budget=rec.ReconcileBudget(max_sends=20))
    with pytest.raises(probe.ProbeError):
        _client(budget=probe.RequestBudget(8))  # plain budget has no GET cap
    assert stub.calls == []


@pytest.mark.parametrize(
    "script,reason",
    [
        (lambda p, n: _response(200, b"not-json"), "body_not_json_object"),
        (lambda p, n: _response(200, [1, 2]), "body_not_json_object"),
        (lambda p, n: _response(500, {}), "http_error"),
        (lambda p, n: _response(302, {}), "redirect_refused"),
        (lambda p, n: _response(200, b"x" * (rec.KISDemoReconcileClient._max_budget * 4000)), "oversize_or_non_bytes_body"),
        (lambda p, n: _response(200, {**BY_PATH[p], "rt_cd": "1"}), "rt_cd_not_success"),
        (lambda p, n: _response(200, {k: v for k, v in BY_PATH[p].items() if not k.startswith("output")}), "missing_or_malformed"),
        (lambda p, n: _response(200, BY_PATH[p], ""), "terminal_not_established"),
        (lambda p, n: _response(200, BY_PATH[p], None), "terminal_not_established"),
        (lambda p, n: _response(200, BY_PATH[p], "X"), "terminal_not_established"),
        (lambda p, n: _response(200, {**BY_PATH[p], "ctx_area_fk200": "  ", "ctx_area_nk200": "n"}, "F"), "continuation_fields_unusable"),
        (lambda p, n: _response(200, {k: v for k, v in BY_PATH[p].items() if k != "output2"} if p == rec.BALANCE_PATH else BY_PATH[p]), "output2_missing_or_malformed"),
    ],
)
def test_malformed_or_nonterminal_responses_fail_closed_without_more_sends(monkeypatch, script, reason):
    stub = Stub(monkeypatch, script)
    result = _client().reconcile()
    assert result["overall"] == "incomplete"
    assert len(stub.gets) == 1 and result["flows"][0]["status"] == "unavailable"
    assert any(reason in r for r in result["flows"][0]["reasons"])
    assert result["flows"][0]["rows_total"] is None
    _assert_clean(result)


def test_transport_error_text_never_leaks_credentials(monkeypatch):
    def boom(session, request, **kwargs):
        if request.path_url == TOKEN_PATH:
            return _response(200, {"access_token": TOKEN, "token_type": "Bearer"}, None)
        raise requests.ConnectionError(f"failed for {ACCOUNT} {APP_KEY} {TOKEN} 7654321")

    monkeypatch.setattr(requests.Session, "send", boom)
    result = _client().reconcile()
    assert result["overall"] == "incomplete"
    _assert_clean(result)


def test_output_gate_discards_result_if_sensitive_value_survives():
    with pytest.raises(probe.ProbeError, match="폐기"):
        rec.assert_output_clean({"x": "contains " + ACCOUNT}, (ACCOUNT,))
    with pytest.raises(probe.ProbeError, match="폐기"):
        rec.assert_output_clean({"x": 1234567}, ())


@pytest.mark.parametrize(
    "path,method",
    [
        ("/uapi/overseas-stock/v1/trading/order", "POST"),
        ("/uapi/overseas-stock/v1/trading/order-rvsecncl", "POST"),
        ("/uapi/overseas-stock/v1/trading/inquire-psamount", "GET"),
        ("/uapi/overseas-stock/v1/trading/inquire-nccs-cancel", "GET"),
    ],
)
def test_non_allowlisted_paths_never_reach_session_send(monkeypatch, path, method):
    stub = Stub(monkeypatch)
    client = _client()
    client._active_authorization = "Bearer x"
    with pytest.raises(probe.ProbeError):
        client._send(method, DEMO_BASE_URL + path, headers={"authorization": "Bearer x"}, params={"CANO": ACCOUNT})
    assert stub.calls == [] and client.budget.used == 0


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: {**p, "CANO": "99999999"},
        lambda p: {**p, "CCLD_NCCS_DVSN": "02"},
        lambda p: {**p, "PDNO": "TQQQ"},
        lambda p: {**p, "ORD_END_DT": "20991231"},
        lambda p: {**p, "EXTRA": "1"},
        lambda p: {k: v for k, v in p.items() if k != "ODNO"},
        lambda p: {**p, "CTX_AREA_FK200": "x" * 300},
    ],
)
def test_tampered_query_is_refused_before_budget_and_send(monkeypatch, mutate):
    stub = Stub(monkeypatch)
    client = _client()
    client._active_authorization = "Bearer x"
    expected = {**client._static_params(rec.CCNL_SPEC, None), "CTX_AREA_FK200": "", "CTX_AREA_NK200": ""}
    client._expected = {"spec": rec.CCNL_SPEC, "params": expected, "tr_cont": ""}
    with pytest.raises(probe.ProbeError):
        client._send("GET", DEMO_BASE_URL + rec.CCNL_PATH, headers={
            "authorization": "Bearer x", "appkey": APP_KEY, "appsecret": APP_SECRET, "tr_id": "VTTS3035R", "custtype": "P",
        }, params=mutate(expected))
    assert stub.calls == [] and client.budget.used == 0


def test_wrong_tr_id_or_host_is_refused(monkeypatch):
    stub = Stub(monkeypatch)
    client = _client()
    client._active_authorization = "Bearer x"
    params = client._static_params(rec.PRESENT_SPEC, None)
    client._expected = {"spec": rec.PRESENT_SPEC, "params": params, "tr_cont": ""}
    headers = {"authorization": "Bearer x", "appkey": APP_KEY, "appsecret": APP_SECRET, "custtype": "P"}
    with pytest.raises(probe.ProbeError):
        client._send("GET", DEMO_BASE_URL + rec.PRESENT_PATH, headers={**headers, "tr_id": "CTRP6504R"}, params=params)
    with pytest.raises(probe.ProbeError):
        client._send("GET", "https://openapi.koreainvestment.com:9443" + rec.PRESENT_PATH, headers={**headers, "tr_id": "VTRP6504R"}, params=params)
    assert stub.calls == []


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"mode": "real"}, "모의 모드"),
        ({"approval": ""}, "승인 문구"),
        ({"expected_account_fingerprint": "hmac-sha256:" + "0" * 64}, "지문"),
        ({"issue_date": "2026-11-01"}, "YYYYMMDD"),
        ({"end_date": "20261001"}, "종료일"),
        ({"max_pages": 4}, "페이지 예산"),
    ],
)
def test_preflight_rejects_before_any_send(monkeypatch, kwargs, match):
    stub = Stub(monkeypatch)
    with pytest.raises(probe.ProbeError, match=match):
        _client(**kwargs)
    assert stub.calls == []


# ── CLI ───────────────────────────────────────────────────────────
def _env(**overrides):
    env = {
        "GITHUB_ACTIONS": "true", "GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF": "refs/heads/main",
        "BROKER": "kis", "BROKER_MODE": "demo", "KIS_MODE": "demo", "ACNT_PRDT_CD": "01",
        "KIS_APP_KEY": APP_KEY, "KIS_APP_SECRET": APP_SECRET, "KIS_ACCOUNT_NO": ACCOUNT,
        "ACCOUNT_FINGERPRINT_SECRET": FP_SECRET, "KIS_STATE_EPOCH": "1",
        "KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT": EXPECTED_FP,
    }
    env.update(overrides)
    return {k: v for k, v in env.items() if v is not None}


def _argv(**overrides):
    values = {"--execute": True, "--approval": rec.RECONCILE_ACK, "--epoch": "1", "--issue-date": "2026-11-01"}
    values.update(overrides)
    out = []
    for key, value in values.items():
        if value is None:
            continue
        out.append(key) if value is True else out.extend([key, value])
    return out


def test_cli_inert_without_flags_and_never_reads_env(monkeypatch, capsys):
    stub = Stub(monkeypatch)

    class Boom(dict):
        def get(self, *a, **k):
            raise AssertionError("environment must not be read")

    assert cli.main(["--approval", rec.RECONCILE_ACK], env=Boom(), today=TODAY) == 2
    assert cli.main(["--execute", "--approval", "wrong"], env=Boom(), today=TODAY) == 2
    assert "차단" in capsys.readouterr().out and stub.calls == []


@pytest.mark.parametrize(
    "env,argv",
    [
        (_env(GITHUB_REF="refs/heads/feature"), _argv()),
        (_env(GITHUB_REF="refs/pull/1/merge"), _argv()),
        (_env(GITHUB_EVENT_NAME="schedule"), _argv()),
        (_env(GITHUB_EVENT_NAME="repository_dispatch"), _argv()),
        (_env(GITHUB_ACTIONS=None), _argv()),
        (_env(BROKER="kiwoom"), _argv()),
        (_env(BROKER=None), _argv()),
        (_env(BROKER_MODE="real"), _argv()),
        (_env(BROKER_MODE=None), _argv()),
        (_env(KIS_MODE="real"), _argv()),
        (_env(KIS_STATE_EPOCH="2"), _argv()),
        (_env(KIS_STATE_EPOCH=None), _argv(**{"--epoch": ""})),
        (_env(), _argv(**{"--epoch": "2"})),
        (_env(KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT=None), _argv()),
        (_env(KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT="hmac-sha256:" + "1" * 64), _argv()),
        (_env(KIS_ACCOUNT_NO=None), _argv()),
        (_env(ACCOUNT_FINGERPRINT_SECRET=None), _argv()),
        (_env(KIS_APP_KEY=None), _argv()),
        (_env(KIS_APP_SECRET=""), _argv()),
        (_env(), _argv(**{"--issue-date": ""})),
        (_env(), _argv(**{"--issue-date": "20261101"})),
        (_env(), _argv(**{"--issue-date": "2026-02-30"})),
        (_env(), _argv(**{"--issue-date": "2026-12-11"})),
        (_env(), _argv(**{"--issue-date": "2025-01-01"})),
    ],
)
def test_cli_fails_closed_before_any_send(monkeypatch, capsys, env, argv):
    stub = Stub(monkeypatch)
    assert cli.main(argv, env=env, today=TODAY) == 2
    out = capsys.readouterr().out
    assert "실패" in out and stub.calls == []
    for value in SENSITIVE:
        assert value not in out


def test_cli_success_writes_clean_artifact_and_refuses_clobber(monkeypatch, capsys, tmp_path):
    Stub(monkeypatch)
    monkeypatch.setattr(rec.KISDemoReconcileClient, "__init__", _fast_init(rec.KISDemoReconcileClient.__init__))
    target = tmp_path / "out.json"
    assert cli.main(_argv(**{"--out": str(target)}), env=_env(), today=TODAY) == 0
    printed = capsys.readouterr().out
    saved = target.read_text(encoding="utf-8")
    assert json.loads(saved)["overall"] == "complete" and printed.strip() == saved.strip()
    for value in SENSITIVE:
        assert value not in saved
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    assert cli.main(_argv(**{"--out": str(target)}), env=_env(), today=TODAY) == 2  # no clobber
    assert target.read_text(encoding="utf-8") == saved


def _fast_init(original):
    def init(self, **kwargs):
        kwargs["pacer"] = lambda _s: None
        original(self, **kwargs)

    return init


def test_cli_incomplete_run_exits_nonzero(monkeypatch, capsys):
    Stub(monkeypatch, lambda path, page: _response(200, BY_PATH[path], ""))
    monkeypatch.setattr(rec.KISDemoReconcileClient, "__init__", _fast_init(rec.KISDemoReconcileClient.__init__))
    assert cli.main(_argv(), env=_env(), today=TODAY) == 2
    assert json.loads(capsys.readouterr().out)["overall"] == "incomplete"


# ── output sanitization ──────────────────────────────────────────
# All codes below are fictional; none was taken from a real broker response.
def _patched(**changes):
    """Every path answers with its OK body plus `changes`."""
    return lambda path, page: _response(200, {**BY_PATH[path], **changes}, "D")


def _msg_codes(result):
    return [page["msg_cd"] for flow in result["flows"] for page in flow["pages"]]


@pytest.mark.parametrize("code", ["EGW00123", "EGW00201"])
def test_confirmed_response_codes_are_recorded_verbatim_without_deciding_success(monkeypatch, code):
    Stub(monkeypatch, _patched(msg_cd=code))
    result = _client().reconcile()
    assert result["overall"] == "complete" and _msg_codes(result) == [code] * 6
    Stub(monkeypatch, _patched(msg_cd=code, rt_cd="1"))
    failed = _client().reconcile()
    assert failed["overall"] == "incomplete" and _msg_codes(failed) == [code]
    assert failed["flows"][0]["reasons"] == ["rt_cd_not_success"]


@pytest.mark.parametrize("code", ["90000009", "9000000009", "ZZ999999", "9999999Z", "zz_999999"])
def test_unlisted_long_digit_response_code_is_classified_and_never_emitted(monkeypatch, capsys, tmp_path, code):
    Stub(monkeypatch, _patched(msg_cd=code))
    monkeypatch.setattr(rec.KISDemoReconcileClient, "__init__", _fast_init(rec.KISDemoReconcileClient.__init__))
    target = tmp_path / "out.json"
    assert cli.main(_argv(**{"--out": str(target)}), env=_env(), today=TODAY) == 0
    printed = capsys.readouterr().out
    result = json.loads(printed)
    assert result["overall"] == "complete" and _msg_codes(result) == [rec.LONG_DIGIT_CODE] * 6
    assert code not in printed and code not in target.read_text(encoding="utf-8")
    Stub(monkeypatch, _patched(msg_cd=code, rt_cd="1"))
    assert _client().reconcile()["flows"][0]["reasons"] == ["rt_cd_not_success"]


@pytest.mark.parametrize(
    "code",
    ["90000009", "9000000009", "ZZ999999", "\uff19\uff10\uff10\uff10\uff10\uff10\uff10\uff19999999"],
)
def test_raw_long_digit_response_code_at_the_gate_fails_closed(code):
    with pytest.raises(rec.SanitizationError) as error:
        rec.assert_output_clean({"flows": [{"pages": [{"msg_cd": code}]}]}, ())
    assert error.value.failure == "unsafe_response_code"


def test_gate_exempts_only_exact_allowlisted_codes_at_the_response_code_field(monkeypatch):
    # The real allowlist has no 6-digit run, so a fictional entry exercises the exemption itself.
    monkeypatch.setattr(rec, "_CONFIRMED_MSG_CODES", frozenset({"ZZ999999"}))
    rec.assert_output_clean({"flows": [{"pages": [{"msg_cd": "ZZ999999"}]}]}, ())
    for result, failure in (
        ({"flows": [{"pages": [{"msg_cd": "ZZ9999990"}]}]}, "unsafe_response_code"),
        ({"flows": [{"pages": [{"msg_cd": "AB999999"}]}]}, "unsafe_response_code"),  # old 8-char shape
        ({"flows": [{"pages": [{"rt_cd": "ZZ999999"}]}]}, "long_digit_run"),
        ({"x": "ZZ999999"}, "long_digit_run"),
    ):
        with pytest.raises(rec.SanitizationError) as error:
            rec.assert_output_clean(result, ())
        assert error.value.failure == failure
    with pytest.raises(rec.SanitizationError) as error:
        rec.assert_output_clean({"flows": [{"pages": [{"msg_cd": "ZZ999999"}]}]}, ("ZZ999999",))
    assert error.value.failure == "sensitive_value"


def test_response_code_classification_leaves_sensitive_matches_unmodified():
    assert rec._msg_code("ZZ999999", (ACCOUNT,)) == rec.LONG_DIGIT_CODE
    assert rec._msg_code(ACCOUNT, (ACCOUNT,)) == ACCOUNT
    assert rec._msg_code(f"ZZ{ACCOUNT}", (ACCOUNT,)) == f"ZZ{ACCOUNT}"


@pytest.mark.parametrize(
    "result,sensitive,failure",
    [
        # a code that equals a sensitive value is still rejected
        ({"flows": [{"pages": [{"msg_cd": ACCOUNT}]}]}, (ACCOUNT,), "sensitive_value"),
        ({"flows": [{"pages": [{"msg_cd": TOKEN}]}]}, (TOKEN,), "sensitive_value"),
        ({"x": "hmac-sha256:abc"}, (), "account_fingerprint"),
        ({"x": "Bearer abc"}, (), "bearer_token"),
        ({"x": 1234567}, (), "long_digit_run"),
        ({"flows": [{"pages": [{"msg_cd": 1234567}]}]}, (), "long_digit_run"),
        ({"flows": [{"pages": [{"outputs": {"output": {"fields": {"f1234567": {}}}}}]}]}, (), "unsafe_field_name"),
        ({"flows": [{"pages": [{"outputs": {"output": {"fields": {"bad name": {}}}}}]}]}, (), "unsafe_field_name"),
    ],
)
def test_output_gate_failure_types(result, sensitive, failure):
    with pytest.raises(rec.SanitizationError, match="폐기") as error:
        rec.assert_output_clean(result, sensitive)
    assert error.value.failure == failure


def test_msg1_body_never_reaches_the_output(monkeypatch):
    Stub(monkeypatch, _patched(msg1="9000000009 " + ACCOUNT))
    result = _client().reconcile()
    assert result["overall"] == "complete"
    assert "9000000009" not in json.dumps(result)
    _assert_clean(result)


@pytest.mark.parametrize(
    "changes,failure,raw",
    [
        ({"msg_cd": f"ZZ{ACCOUNT}"}, "sensitive_value", ACCOUNT),
        ({"msg_cd": ACCOUNT}, "sensitive_value", ACCOUNT),
        ({"output": [{"f9000000009": "1"}], "output1": [{"f9000000009": "1"}]}, "unsafe_field_name", "9000000009"),
    ],
)
def test_sanitization_failure_emits_only_the_fixed_diagnostic(monkeypatch, capsys, tmp_path, changes, failure, raw):
    Stub(monkeypatch, _patched(**changes))
    monkeypatch.setattr(rec.KISDemoReconcileClient, "__init__", _fast_init(rec.KISDemoReconcileClient.__init__))
    target = tmp_path / "out.json"
    assert cli.main(_argv(**{"--out": str(target)}), env=_env(), today=TODAY) == 2
    printed = capsys.readouterr().out
    expected = {
        "diagnostic": "sanitization_failure", "failure": failure, "stage": "output_sanitization",
        "send_attempts": 7, "get_attempts": 6, "flows_run": 6, "flows_completed": 6, "pages_recorded": 6,
    }
    assert json.loads(printed) == expected
    assert target.read_text(encoding="utf-8") == printed
    assert oct(target.stat().st_mode & 0o777) == "0o600"
    for value in (*SENSITIVE, raw, "msg_cd", "정상처리"):
        assert value not in printed


def test_sanitization_diagnostic_counts_a_partial_run(monkeypatch):
    def script(path, page):
        if path == rec.NCCS_PATH:
            return _response(500, {})
        return _response(200, {**BY_PATH[path], "msg_cd": ACCOUNT}, "D")

    Stub(monkeypatch, script)
    with pytest.raises(rec.SanitizationError) as error:
        _client().reconcile()
    diagnostic = error.value.diagnostic
    assert (diagnostic["send_attempts"], diagnostic["get_attempts"]) == (4, 3)
    assert (diagnostic["flows_run"], diagnostic["flows_completed"], diagnostic["pages_recorded"]) == (3, 2, 3)
    assert error.value.__cause__ is None


def test_diagnostic_write_failure_fails_closed_without_clobber(monkeypatch, capsys, tmp_path):
    Stub(monkeypatch, _patched(msg_cd=ACCOUNT))
    monkeypatch.setattr(rec.KISDemoReconcileClient, "__init__", _fast_init(rec.KISDemoReconcileClient.__init__))
    target = tmp_path / "out.json"
    target.write_text("keep", encoding="utf-8")
    assert cli.main(_argv(**{"--out": str(target)}), env=_env(), today=TODAY) == 2
    printed = capsys.readouterr().out
    assert target.read_text(encoding="utf-8") == "keep"
    assert ACCOUNT not in printed and "실패" in printed
    assert json.loads(printed.splitlines()[0])["failure"] == "sensitive_value"


# ── static checks ─────────────────────────────────────────────────
def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


@pytest.mark.parametrize("path", [ROOT / "src" / "kis_readonly_reconcile.py", ROOT / "ops" / "kis_demo_readonly_reconcile.py"])
def test_modules_import_no_state_config_broker_or_order_code(path):
    forbidden = {"config", "state", "pipeline", "broker", "trading_bot", "market_data", "telegram", "notifier", "strategy", "dotenv"}
    assert not (_imports(path) & forbidden)
    source = path.read_text(encoding="utf-8")
    source = source.replace(ast.get_docstring(ast.parse(source), clean=False) or "", "")
    code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    for needle in (".state.json", "load_dotenv", "place_order", "/trading/order", "inquire-psamount", "order-rvsecncl"):
        assert needle not in code.replace('"""', "")


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_workflow_is_dispatch_only_one_job_on_kis_demo_environment():
    data = _workflow()
    triggers = data.get("on", data.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    assert set(triggers["workflow_dispatch"]["inputs"]) == {"confirm", "epoch", "account_issue_date"}
    assert all(item["required"] for item in triggers["workflow_dispatch"]["inputs"].values())
    assert data["permissions"] == {"contents": "read"}
    job = data["jobs"]["reconcile"]
    assert list(data["jobs"]) == ["reconcile"] and job["environment"] == "kis-demo"
    assert job["permissions"] == {"contents": "read"} and job["timeout-minutes"] <= 10


def test_workflow_has_no_cache_state_order_or_dispatch_paths():
    text = WORKFLOW.read_text(encoding="utf-8")
    data = _workflow()
    uses = [step["uses"] for step in data["jobs"]["reconcile"]["steps"] if "uses" in step]
    assert uses == ["actions/checkout@v4", "astral-sh/setup-uv@v5", "actions/upload-artifact@v4"]
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    for needle in ("actions/cache", "actions: write", "contents: write", "repository_dispatch", "schedule", "cron",
                   "gh workflow", "gh api", "trading_bot", "trade_base", ".state.json", "workflow_call", "workflow_run",
                   "pull_request", "GITHUB_TOKEN", "github.token"):
        assert needle not in code


def test_workflow_gates_ref_before_secrets_and_scopes_secrets_to_the_run_step():
    steps = _workflow()["jobs"]["reconcile"]["steps"]
    assert "refs/heads/main" in steps[0]["run"] and "workflow_dispatch" in steps[0]["run"]
    assert "secrets." not in json.dumps(steps[:4]) and "vars." not in json.dumps(steps[:4])
    run_step = next(step for step in steps if "ops/kis_demo_readonly_reconcile.py" in step.get("run", ""))
    env = run_step["env"]
    assert env["BROKER"] == "kis" and env["BROKER_MODE"] == "demo" and env["KIS_MODE"] == "demo"
    for name in ("KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ACCOUNT_NO", "ACCOUNT_FINGERPRINT_SECRET"):
        assert env[name] == "${{ secrets.%s }}" % name
    for name in ("KIS_STATE_EPOCH", "KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT"):
        assert env[name] == "${{ vars.%s }}" % name
    # inputs reach the shell only through env, never interpolated into the script body
    assert "${{" not in run_step["run"]
    others = [step for step in steps if step is not run_step]
    assert "secrets." not in json.dumps(others)
    assert "--out" in run_step["run"] and "$RUNNER_TEMP" in run_step["run"]
    artifact = steps[-1]
    assert artifact["uses"] == "actions/upload-artifact@v4" and artifact["with"]["retention-days"] <= 14
    assert artifact["with"]["path"].endswith("kis-demo-reconcile.json")


def test_no_trade_workflow_references_the_reconcile_workflow():
    for path in (ROOT / ".github" / "workflows").glob("*.yml"):
        if path != WORKFLOW:
            assert "kis_demo_readonly_reconcile" not in path.read_text(encoding="utf-8")


def test_docs_name_every_required_secret_variable_and_gate():
    text = (ROOT / "docs" / "kis-demo-readonly-reconcile.md").read_text(encoding="utf-8")
    for needle in ("kis-demo", "KIS_APP_KEY", "KIS_APP_SECRET", "KIS_ACCOUNT_NO", "ACCOUNT_FINGERPRINT_SECRET",
                   "KIS_STATE_EPOCH", "KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT", "ops/kis_guard.py emit",
                   "account_issue_date", rec.RECONCILE_ACK, "CASH_UNVERIFIED", "19", "별도 승인"):
        assert needle in text
