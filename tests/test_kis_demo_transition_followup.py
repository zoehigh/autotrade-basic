"""KIS Demo 계좌 전환 후속 — 합성 입력·정적 검사·임시 파일만 사용 (네트워크/브로커/.env/state 없음).

(1) restore-keys: 워크플로 표현식과 Python `restore_key_prefixes()` 동치 (KIS Real 만 state-real- 폴백)
(2) verify_run 의 KIS Demo 신뢰 기대 가드 (같은 epoch, 다른 계좌 지문 Evidence 거부)
(3) 수동 초기화 경로 (정기 경로 자동 초기화 없음, REQUIRED 유지)
(4) FC-2 읽기 전용 잔고 프로브 (주입한 합성 transport)
"""
import ast
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import account_namespace  # noqa: E402
import config  # noqa: E402
import kis_balance_probe as probe  # noqa: E402
import kis_guard  # noqa: E402
import kis_manual_state as ms  # noqa: E402
import kis_manual_transition as cli  # noqa: E402
import kis_trusted_guard as tg  # noqa: E402
import pipeline  # noqa: E402
import state_policy  # noqa: E402
import verify_run  # noqa: E402

WORKFLOWS = ROOT / ".github" / "workflows"
SECRET = "synthetic-fingerprint-secret"
ACCT = "00000000-01"  # 합성
ENV = {"KIS_STATE_EPOCH": "4", "ACCOUNT_FINGERPRINT_SECRET": SECRET, "KIS_ACCOUNT_NO": ACCT}
SYMS = "TQQQ:NAS,SOXL:AMS"
SYMBOLS = ["TQQQ", "SOXL"]


# ═══════════════ (1) restore-keys: 워크플로 ↔ Python ═══════════════
_TOKEN = re.compile(r"\s*(?:('(?:[^']*)')|(==)|(&&)|(\|\|)|([(),])|([A-Za-z_][\w.]*))")


def _tokens(expr):
    pos, out = 0, []
    while pos < len(expr.rstrip()):
        m = _TOKEN.match(expr, pos)
        assert m, expr[pos:]
        pos = m.end()
        out.append(next(g for g in m.groups() if g is not None))
    return out


def _eval(expr, ctx):
    """GitHub Actions 표현식의 사용 부분집합(==, &&, ||, 괄호, format, 문자열, 컨텍스트 참조)만 평가합니다."""
    toks, i = _tokens(expr), 0

    def peek():
        return toks[i] if i < len(toks) else None

    def take():
        nonlocal i
        i += 1
        return toks[i - 1]

    def p_or():
        v = p_and()
        while peek() == "||":
            take()
            r = p_and()
            v = v if v else r
        return v

    def p_and():
        v = p_eq()
        while peek() == "&&":
            take()
            r = p_eq()
            v = r if v else v
        return v

    def p_eq():
        v = p_atom()
        if peek() == "==":
            take()
            return v == p_atom()
        return v

    def p_atom():
        t = take()
        if t == "(":
            v = p_or()
            assert take() == ")"
            return v
        if t.startswith("'"):
            return t[1:-1]
        if t == "format":
            assert take() == "("
            args = [p_or()]
            while peek() == ",":
                take()
                args.append(p_or())
            assert take() == ")"
            return re.sub(r"\{(\d)\}", lambda m: str(args[int(m.group(1)) + 1]), args[0])
        return ctx[t]

    value = p_or()
    assert i == len(toks)
    return value


def _workflow_restore_prefixes(broker, mode):
    text = (WORKFLOWS / "trade_base.yml").read_text(encoding="utf-8")
    block = text.split("restore-keys: |\n", 1)[1].split("\n\n", 1)[0]
    lines = [ln.strip() for ln in block.splitlines() if ln.strip().startswith("${{")]
    ctx = {
        "inputs.broker": broker, "inputs.broker_mode": mode, "github.run_id": "55",
        "vars.KIS_STATE_EPOCH": "4", "vars.NHPLUG_STATE_EPOCH": "3", "vars.KIWOOM_STATE_EPOCH": "2",
    }
    values = [_eval(ln[3:-2], ctx) for ln in lines]
    return [v for v in values if v and v != "_no-legacy_"]


def _python_prefixes(monkeypatch, broker, mode):
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "4")
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "3")
    monkeypatch.setattr(config, "KIWOOM_STATE_EPOCH", "2")
    return account_namespace.restore_key_prefixes(broker, mode)


@pytest.mark.parametrize("broker", ["kis", "kiwoom", "ls", "toss", "nhplug", "meritz"])
@pytest.mark.parametrize("mode", ["demo", "real"])
def test_restore_prefixes_workflow_matches_python_for_every_broker(monkeypatch, broker, mode):
    assert _workflow_restore_prefixes(broker, mode) == _python_prefixes(monkeypatch, broker, mode)


def test_only_kis_real_keeps_legacy_state_real_fallback(monkeypatch):
    assert _python_prefixes(monkeypatch, "kis", "real") == ["state-kis-real-", "state-real-"]
    assert _workflow_restore_prefixes("kis", "real") == ["state-kis-real-", "state-real-"]
    for broker, mode in [("kis", "demo"), ("kiwoom", "real"), ("ls", "real"), ("toss", "real"),
                         ("nhplug", "real"), ("meritz", "real"), ("ls", "demo")]:
        assert "state-real-" not in _python_prefixes(monkeypatch, broker, mode)
        assert "state-demo-" not in _python_prefixes(monkeypatch, broker, mode)
        assert "state-real-" not in _workflow_restore_prefixes(broker, mode)
    assert _python_prefixes(monkeypatch, "kis", "demo") == ["state-v4-kis-demo-"]
    assert _workflow_restore_prefixes("kis", "demo") == ["state-v4-kis-demo-"]


# ═══════════════ (2) verify_run KIS Demo 신뢰 가드 ═══════════════
def _evidence(tmp_path, guard):
    p = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    ev = {"run_id": "r1", "committed": True, "scope": "settlement_summary", "broker": "kis",
          "broker_mode": "demo", "mode": "LIVE"}
    if guard is not None:
        ev["account_guard"] = guard
    p.write_text(json.dumps(ev), encoding="utf-8")
    return p


def _guard_problems(path, **kw):
    _, problems = verify_run.verify_evidence_file(path, "kis", "LIVE", run_id="r1", broker_mode="demo", **kw)
    return [p for p in problems if "account_guard" in p or "신뢰 기대 가드" in p]


def _clear(monkeypatch):
    for k in ("EXPECTED_KIS_NAMESPACE", "EXPECTED_KIS_ACCOUNT_FINGERPRINT", *ENV):
        monkeypatch.delenv(k, raising=False)


def test_kis_verify_rejects_other_account_fingerprint_under_same_epoch(tmp_path, monkeypatch):
    _clear(monkeypatch)
    trusted = tg.expected_guard(ENV)
    other = tg.expected_guard({**ENV, "KIS_ACCOUNT_NO": "99999999-01"})
    assert other["namespace"] == trusted["namespace"] and other["account_id"] != trusted["account_id"]
    # 존재만으로는 부족: 신뢰 가드가 없으면 일관된 Evidence 라도 검증 불가
    assert any("신뢰 기대 가드" in p for p in _guard_problems(_evidence(tmp_path, trusted)))
    assert _guard_problems(_evidence(tmp_path, trusted), trusted_guard=trusted) == []
    assert any("account_id" in p for p in _guard_problems(_evidence(tmp_path, other), trusted_guard=trusted))
    other_epoch = tg.expected_guard({**ENV, "KIS_STATE_EPOCH": "5"})
    for g in (other_epoch, None, {}):
        assert _guard_problems(_evidence(tmp_path, g), trusted_guard=trusted)


def test_kis_verify_env_path_and_half_configuration(tmp_path, monkeypatch):
    _clear(monkeypatch)
    trusted = tg.expected_guard(ENV)
    monkeypatch.setenv("EXPECTED_KIS_NAMESPACE", trusted["namespace"])
    monkeypatch.setenv("EXPECTED_KIS_ACCOUNT_FINGERPRINT", trusted["account_id"])
    assert _guard_problems(_evidence(tmp_path, trusted)) == []
    other = tg.expected_guard({**ENV, "KIS_ACCOUNT_NO": "99999999-01"})
    assert _guard_problems(_evidence(tmp_path, other))
    monkeypatch.delenv("EXPECTED_KIS_ACCOUNT_FINGERPRINT")
    assert _guard_problems(_evidence(tmp_path, trusted))


def test_kis_real_and_other_brokers_do_not_require_trusted_guard(tmp_path, monkeypatch):
    _clear(monkeypatch)
    p = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    p.write_text(json.dumps({"run_id": "r1", "committed": True, "broker": "kis",
                             "broker_mode": "real", "mode": "LIVE"}), encoding="utf-8")
    _, problems = verify_run.verify_evidence_file(p, "kis", "LIVE", run_id="r1", broker_mode="real")
    assert not any("신뢰 기대 가드" in x or "account_guard" in x for x in problems)


def test_kis_trusted_guard_matches_pipeline_identity(monkeypatch):
    monkeypatch.setattr(config, "BROKER", "kis")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "4")
    monkeypatch.setattr(config, "BROKER_CONFIG", {"app_key": "k", "app_secret": "s", "account_no": ACCT}, raising=False)
    monkeypatch.setenv("ACCOUNT_FINGERPRINT_SECRET", SECRET)
    expected = tg.expected_guard(ENV)
    assert pipeline._broker_identity()["account_id"] == expected["account_id"]
    assert account_namespace.current_account_guard() == expected
    assert ms.expected_guard(ENV, "4") == expected


@pytest.mark.parametrize("missing", ["KIS_STATE_EPOCH", "ACCOUNT_FINGERPRINT_SECRET", "KIS_ACCOUNT_NO"])
def test_kis_trusted_guard_requires_every_input(missing):
    with pytest.raises(tg.TrustedGuardError):
        tg.expected_guard({k: v for k, v in ENV.items() if k != missing})
    assert kis_guard.main(["emit"], {k: v for k, v in ENV.items() if k != missing}) == 1


def test_kis_guard_emit_prints_no_account_or_secret(capsys):
    assert kis_guard.main(["emit"], ENV) == 0
    out = capsys.readouterr().out
    assert "namespace=v4-kis-demo" in out and "account_fingerprint=hmac-sha256:" in out
    assert ACCT not in out and SECRET not in out


def test_workflows_compute_and_pass_kis_trusted_guard():
    base = (WORKFLOWS / "trade_base.yml").read_text(encoding="utf-8")
    assert "python3 ops/kis_guard.py emit" in base
    assert "id: kis_guard" in base and "KIS_ACCOUNT_NO: ${{ secrets.KIS_ACCOUNT_NO }}" in base
    assert "kis_guard_namespace" in base and "kis_guard_fingerprint" in base
    assert base.index("id: kis_guard") < base.index("id: state-cache-restore")
    verify = (WORKFLOWS / "verify.yml").read_text(encoding="utf-8")
    assert "EXPECTED_KIS_NAMESPACE:" in verify and "EXPECTED_KIS_ACCOUNT_FINGERPRINT:" in verify
    assert "inputs.broker == 'kis' && inputs.broker_mode == 'demo'" in verify


# ═══════════════ (3) 수동 초기화 경로 ═══════════════
def _generated():
    guard = ms.expected_guard(ENV, "4")
    data, sha = ms.generate(SYMBOLS, guard)
    return data, sha, guard


def test_policy_stays_required_and_scheduled_paths_cannot_install():
    assert state_policy.init_policy("kis", "demo") == state_policy.REQUIRED
    for wf in WORKFLOWS.glob("*.yml"):
        text = wf.read_text(encoding="utf-8")
        if wf.name == "kis_demo_manual_state_install.yml":
            doc = yaml.safe_load(text)
            triggers = doc.get("on", doc.get(True))
            assert set(triggers) == {"workflow_dispatch"}
            assert "inputs.mode == 'install'" in doc["jobs"]["install"]["if"]
            continue
        assert "kis_manual_transition" not in text and "kis_manual_state" not in text, wf.name
    for name in ("pipeline.py", "state.py", "trading_bot.py"):
        path = ROOT / ("trading_bot.py" if name == "trading_bot.py" else f"src/{name}")
        assert "kis_manual_state" not in path.read_text(encoding="utf-8")


def test_generated_state_is_t0_empty_ledger_with_kis_guard_for_all_symbols():
    data, sha, guard = _generated()
    parsed = json.loads(data)
    assert sorted(parsed) == sorted(SYMBOLS) and guard["namespace"] == "v4-kis-demo"
    for record in parsed.values():
        assert record["T"] == 0 and record["position_qty"] == 0 and record["net_invested"] == 0
        assert record["settlement_ledger"] == {} and record["orders_meta"] == {}
        assert record["reverse_mode"] == {} and record["account_guard"] == guard
    assert ms.generate(SYMBOLS, guard) == (data, sha)


def test_guard_shape_and_validation_reject_other_epoch_account_or_missing_symbol():
    data, sha, guard = _generated()
    ms.require_valid(data, symbols=SYMBOLS, guard=guard, expected_sha256=sha)
    other = ms.expected_guard({**ENV, "KIS_ACCOUNT_NO": "99999999-01"}, "4")
    assert ms.validation_problems(data, symbols=SYMBOLS, guard=other)
    no_epoch_env = {k: v for k, v in ENV.items() if k != "KIS_STATE_EPOCH"}
    assert ms.validation_problems(data, symbols=SYMBOLS, guard=ms.expected_guard(no_epoch_env, "5"))
    assert ms.validation_problems(data, symbols=SYMBOLS + ["XYZ"], guard=guard)
    assert ms.validation_problems(data, symbols=SYMBOLS, guard={**guard, "broker": "kiwoom"})
    with pytest.raises(ms.ManualStateError):
        ms.expected_guard({**ENV, "KIS_STATE_EPOCH": "3"}, "4")
    with pytest.raises(ms.ManualStateError):
        ms.expected_guard(ENV, "04")


def test_install_requires_ack_and_never_overwrites(tmp_path):
    data, sha, guard = _generated()
    source, target = tmp_path / "src.json", tmp_path / "state.json"
    source.write_bytes(data)
    kwargs = dict(symbols=SYMBOLS, guard=guard, expected_sha256=sha)
    with pytest.raises(ms.ManualStateError):
        ms.install_initial_state(source, target, ack="INSTALL wrong", **kwargs)
    assert not target.exists()
    ack = ms.install_ack_text(guard, sha)
    assert ms.install_initial_state(source, target, ack=ack, **kwargs) == sha
    assert target.read_bytes() == data
    with pytest.raises(ms.ManualStateError):
        ms.install_initial_state(source, target, ack=ack, **kwargs)


def test_cli_generate_validate_install_roundtrip(tmp_path, capsys):
    out, target = tmp_path / "init.json", tmp_path / "installed.json"
    common = ["--symbols", SYMS, "--operational-symbols", SYMS, "--epoch", "4"]
    assert cli.main(["generate", *common, "--out", str(out)], ENV) == 0
    sha = ms.sha256_hex(out.read_bytes())
    guard = ms.expected_guard(ENV, "4")
    digest = ms.provenance_digest(guard)
    assert cli.main(["validate", *common, "--file", str(out), "--expected-sha256", sha], ENV) == 0
    ack = ms.install_ack_text(guard, sha)
    inst = ["install", *common, "--source", str(out), "--target", str(target), "--expected-sha256", sha,
            "--expected-guard-digest", digest, "--ack", ack]
    assert cli.main(inst, ENV) == 0
    assert cli.main(inst, ENV) == 1  # 이미 존재 → 거부
    printed = capsys.readouterr().out
    assert ACCT not in printed and SECRET not in printed
    # 운영 SYMBOLS 와 다르면 거부
    assert cli.main(["generate", "--symbols", "TQQQ:NAS", "--operational-symbols", SYMS, "--epoch", "4",
                     "--out", str(tmp_path / "x.json")], ENV) == 1


def test_manual_modules_have_no_network_broker_or_config_imports():
    forbidden = {"requests", "config", "pipeline", "broker", "market_data", "telegram", "trading_bot", "dotenv",
                 "http", "socket", "httpx", "urllib.request"}
    for rel in ("src/kis_manual_state.py", "src/kis_trusted_guard.py", "ops/kis_manual_transition.py",
                "ops/kis_guard.py", "src/kis_balance_probe.py"):
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    roots.update({a.name, a.name.split(".")[0]})
            elif isinstance(node, ast.ImportFrom) and node.module:
                roots.update({node.module, node.module.split(".")[0]})
        assert not (roots & forbidden), (rel, roots & forbidden)


# ═══════════════ (4) FC-2 읽기 전용 잔고 프로브 (합성 transport) ═══════════════
BASE = "https://" + probe.DEMO_HOST
FP = probe.account_fingerprint(SECRET, ACCT)
TOKEN = "synthetic-access-token-0123456789abcdef"


def _body(**over):
    body = {"rt_cd": "0", "msg_cd": "KIOK0510", "msg1": "정상처리 되었습니다.", "output1": [],
            "output2": {}, "ctx_area_fk200": "", "ctx_area_nk200": ""}
    body.update(over)
    return {k: v for k, v in body.items() if v is not ...}


class FakeTransport:
    """합성 응답을 순서대로 돌려주는 transport — 호출을 기록하고 네트워크를 쓰지 않습니다."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, headers, params, max_bytes):
        self.calls.append((method, url, dict(headers), dict(params), max_bytes))
        status, resp_headers, body = self.responses.pop(0)
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return status, resp_headers, raw


def _run(transport, **over):
    kwargs = dict(base_url=BASE, tr_id=probe.BALANCE_TR_ID, access_token=TOKEN, account_no=ACCT,
                  acnt_prdt_cd="01", fingerprint_secret=SECRET, expected_account_fingerprint=FP,
                  budget=probe.RequestBudget(6, used=1))
    kwargs.update(over)
    return probe.run_probe(transport, **kwargs)


def test_terminal_established_only_with_explicit_D_or_E_header():
    t = FakeTransport((200, {"tr_cont": "D"}, _body()), (200, {"tr_cont": "E"}, _body(output1=[{}, {}])))
    result = _run(t)
    assert [e["status"] for e in result["exchanges"]] == ["complete", "complete"]
    assert [c[3]["OVRS_EXCG_CD"] for c in t.calls] == ["NASD", "AMEX"]
    assert result["exchanges"][1]["output1_rows_total"] == 2 and result["read_only"] is True
    assert result["sends_used"] == 3


@pytest.mark.parametrize("headers", [{}, {"tr_cont": ""}, {"tr_cont": "X"}])
def test_absent_empty_or_unknown_continuation_is_unavailable_not_no_holdings(headers):
    result = _run(FakeTransport((200, headers, _body()), (200, headers, _body())))
    for e in result["exchanges"]:
        assert e["status"] == "unavailable" and "terminal_not_established" in e["reasons"]
        assert e["output1_rows_total"] is None
    assert result["exchanges"][0]["pages"][0]["tr_cont_header"]["present"] == bool(headers)


@pytest.mark.parametrize("overrides,reason", [
    ({"output1": ...}, "output1_missing_or_malformed"),
    ({"output1": None}, "output1_missing_or_malformed"),
    ({"output1": "x"}, "output1_missing_or_malformed"),
    ({"output2": ...}, "output2_missing_or_malformed"),
    ({"output2": None}, "output2_missing_or_malformed"),
    ({"rt_cd": "1", "msg1": "거절"}, "rt_cd_not_success"),
])
def test_missing_null_or_malformed_structures_are_unavailable(overrides, reason):
    result = _run(FakeTransport((200, {"tr_cont": "D"}, _body(**overrides)), (200, {"tr_cont": "D"}, _body())))
    first = result["exchanges"][0]
    assert first["status"] == "unavailable" and reason in first["reasons"]


def test_continuation_uses_broker_fields_and_respects_page_cap():
    page1 = _body(ctx_area_fk200="FK-VALUE  ", ctx_area_nk200="NK-VALUE")
    t = FakeTransport((200, {"tr_cont": "M"}, page1), (200, {"tr_cont": "D"}, _body()),
                      (200, {"tr_cont": "D"}, _body()))
    result = _run(t)
    assert result["exchanges"][0]["status"] == "complete" and result["exchanges"][0]["page_count"] == 2
    second = t.calls[1]
    assert second[2]["tr_cont"] == "N" and second[3]["CTX_AREA_FK200"] == "FK-VALUE  "
    assert second[3]["CTX_AREA_NK200"] == "NK-VALUE"
    assert result["exchanges"][0]["pages"][0]["ctx_fk200"] == {
        "present": True, "type": "str", "class": "padded_value"}
    # 상한: 계속 'M' 이면 page cap 에서 멈추고 unavailable
    forever = [(200, {"tr_cont": "M"}, page1)] * 4
    capped = _run(FakeTransport(*forever, (200, {"tr_cont": "D"}, _body())), max_pages=2,
                  budget=probe.RequestBudget(9, used=1))
    assert capped["exchanges"][0]["status"] == "unavailable"
    assert "page_cap_reached_nonterminal" in capped["exchanges"][0]["reasons"]
    assert capped["exchanges"][0]["page_count"] == 2


def test_more_pages_without_usable_continuation_fields_is_unavailable():
    result = _run(FakeTransport((200, {"tr_cont": "M"}, _body(ctx_area_fk200="   ")),
                                (200, {"tr_cont": "D"}, _body())))
    assert "continuation_fields_unusable" in result["exchanges"][0]["reasons"]


@pytest.mark.parametrize("overrides,expected", [
    ({"ctx_area_fk200": ...}, {"present": False, "type": "absent", "class": "absent"}),
    ({"ctx_area_fk200": None}, {"present": True, "type": "null", "class": "null"}),
    ({"ctx_area_fk200": ""}, {"present": True, "type": "str", "class": "empty"}),
    ({"ctx_area_fk200": "   "}, {"present": True, "type": "str", "class": "whitespace_only"}),
    ({"ctx_area_fk200": " K "}, {"present": True, "type": "str", "class": "padded_value"}),
    ({"ctx_area_fk200": "K"}, {"present": True, "type": "str", "class": "value"}),
    ({"ctx_area_fk200": 7}, {"present": True, "type": "int", "class": "non_string"}),
])
def test_continuation_key_presence_is_kept_separate_from_null_and_blank(overrides, expected):
    result = _run(FakeTransport((200, {"tr_cont": "D"}, _body(**overrides)), (200, {"tr_cont": "D"}, _body())))
    page = result["exchanges"][0]["pages"][0]
    assert page["ctx_fk200"] == expected
    assert page["ctx_nk200"] == {"present": True, "type": "str", "class": "empty"}
    assert "K" not in json.dumps(page["ctx_fk200"]).replace("class", "")  # 값은 기록하지 않음


@pytest.mark.parametrize("key", ["ctx_area_fk200", "ctx_area_nk200"])
@pytest.mark.parametrize("value", [..., None, "", "  ", 7])
def test_nonterminal_page_with_unusable_continuation_field_is_unavailable_without_second_send(key, value):
    page = _body(ctx_area_fk200="FK", ctx_area_nk200="NK")
    page.pop(key)
    if value is not ...:
        page[key] = value
    t = FakeTransport((200, {"tr_cont": "M"}, page), (200, {"tr_cont": "D"}, _body()))
    result = _run(t, exchanges=("NASD",))
    first = result["exchanges"][0]
    assert first["status"] == "unavailable" and "continuation_fields_unusable" in first["reasons"]
    assert len(t.calls) == 1


def test_budget_exhaustion_stops_before_sending():
    t = FakeTransport((200, {"tr_cont": "D"}, _body()), (200, {"tr_cont": "D"}, _body()))
    result = _run(t, budget=probe.RequestBudget(2, used=1))  # 토큰 1 + 조회 1 만 허용
    assert len(t.calls) == 1 and result["sends_used"] == 2
    assert result["exchanges"][0]["status"] == "complete"
    assert result["exchanges"][1]["status"] == "unavailable" and result["exchanges"][1]["page_count"] == 0
    with pytest.raises(probe.ProbeError):
        probe.RequestBudget(0)


def test_redirect_oversize_http_error_and_transport_errors_are_not_retried_or_followed():
    for response, outcome in [((302, {"location": "https://elsewhere.example"}, b""), "redirect_refused"),
                              ((500, {}, b"{}"), "http_error"),
                              ((200, {}, b"x" * 100), "oversize"),
                              ((200, {}, b"not json"), "malformed_body")]:
        t = FakeTransport(response, response)
        result = _run(t, max_bytes=50)
        assert result["exchanges"][0]["pages"][0]["transport_outcome"] == outcome
        assert result["exchanges"][0]["status"] == "unavailable"
        assert len(t.calls) == 2  # 거래소당 1회, 재시도 없음

    def boom(*_a):
        raise RuntimeError(f"secret {ACCT} {TOKEN}")

    result = _run(boom)
    dumped = json.dumps(result, ensure_ascii=False)
    assert ACCT not in dumped and TOKEN not in dumped and "transport_error:RuntimeError" in dumped


def test_evidence_is_redacted_and_contains_no_raw_request_or_response():
    leaky = _body(msg1=f"계좌 {ACCT} 토큰 {TOKEN} 주문번호 0001234567 hmac-sha256:{'a' * 64}",
                  output1=[{"ovrs_pdno": "TQQQ", "ovrs_cblc_qty": "7", "odno": "0001234567"}],
                  msg_cd="KIOK0510")
    result = _run(FakeTransport((200, {"tr_cont": "D"}, leaky), (200, {"tr_cont": "D"}, _body())))
    dumped = json.dumps(result, ensure_ascii=False)
    for secret in (ACCT, TOKEN, SECRET, "0001234567", "a" * 64, "TQQQ", "ovrs_cblc_qty", "CANO"):
        assert secret not in dumped
    assert result["exchanges"][0]["pages"][0]["output1"] == {"present": True, "type": "list", "rows": 1}


@pytest.mark.parametrize("override", [
    {"base_url": "https://openapi.koreainvestment.com:9443"},
    {"base_url": "http://" + probe.DEMO_HOST},
    {"base_url": BASE + "/extra"},
    {"base_url": "https://user@" + probe.DEMO_HOST},
    {"base_url": "https://" + probe.DEMO_HOST + ".evil.example"},
    {"tr_id": "TTTS3012R"},
    {"expected_account_fingerprint": probe.account_fingerprint(SECRET, "99999999-01")},
    {"expected_account_fingerprint": ""},
    {"fingerprint_secret": ""},
    {"account_no": ""},
])
def test_invalid_demo_binding_stops_before_any_send(override):
    t = FakeTransport()
    with pytest.raises(probe.ProbeError):
        _run(t, **override)
    assert t.calls == []


def test_invalid_exchange_or_limits_rejected_before_send():
    for bad in [dict(exchanges=("NYSE",)), dict(exchanges=("NASD", "NASD")), dict(exchanges=()),
                dict(max_pages=0), dict(max_bytes=0)]:
        t = FakeTransport()
        with pytest.raises(probe.ProbeError):
            _run(t, **bad)
        assert t.calls == []


def test_only_get_balance_request_is_ever_built_and_orders_are_unreachable():
    t = FakeTransport((200, {"tr_cont": "D"}, _body()), (200, {"tr_cont": "D"}, _body()))
    _run(t)
    for method, url, headers, params, _ in t.calls:
        assert method == "GET" and url == BASE + probe.BALANCE_PATH and headers["tr_id"] == "VTTS3012R"
        assert "ORD_" not in " ".join(params)
    for method, path, tr in [("POST", probe.BALANCE_PATH, "VTTS3012R"),
                             ("GET", "/uapi/overseas-stock/v1/trading/order", "VTTT1002U"),
                             ("GET", probe.BALANCE_PATH, "VTTT1002U")]:
        with pytest.raises(probe.ProbeError):
            probe._assert_read_only(method, path, tr)
    source = (ROOT / "src/kis_balance_probe.py").read_text(encoding="utf-8")
    constants = [n.value for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    assert not [c for c in constants if "/order" in c.lower() or c.startswith("/uapi") and c != probe.BALANCE_PATH]
