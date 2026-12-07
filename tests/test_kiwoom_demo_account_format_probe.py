"""Kiwoom Demo 계좌 형식 프로브 — 오프라인 mock 테스트 (네트워크·비밀값·state 미사용)."""
import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "ops") not in sys.path:
    sys.path.insert(0, str(ROOT / "ops"))

import kiwoom_demo_account_audit as audit  # noqa: E402
import kiwoom_demo_account_format_probe as probe  # noqa: E402
from kiwoom_token_fakes import TokenAdapter  # noqa: E402

TOKEN_URL = "https://mockapi.kiwoom.com/oauth2/token"

SCRIPT = ROOT / "ops" / "kiwoom_demo_account_format_probe.py"
WORKFLOW = ROOT / ".github" / "workflows" / "kiwoom_demo_account_format_probe.yml"
KEY, SECRET, TOKEN = "APPKEY-SENTINEL", "APPSECRET-SENTINEL", "TOKEN-SENTINEL"
BASE, ACCT = "01234567", "0123456789"
ENV = {"KIWOOM_PROBE_MODE": "account", "GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main", "KIWOOM_APP_KEY": KEY,
       "KIWOOM_APP_SECRET": SECRET, "KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE": BASE}


class Fake:
    def __init__(self, account=ACCT, ka=None, token=None, status=200):
        self.calls = []
        self.account, self.ka, self.token, self.status = account, ka, token, status

    def __call__(self, url, headers, body, timeout):
        self.calls.append((url, dict(headers)))
        if self.status != 200:
            return self.status, {}, b"RAW-BODY-SENTINEL"
        if url.endswith("/oauth2/token"):
            return 200, {}, json.dumps(self.token or {"return_code": 0, "token": TOKEN}).encode()
        data = self.ka if self.ka is not None else {"return_code": 0, "acctNo": self.account}
        return 200, {}, json.dumps(data).encode()


def run(fake, env=None, capsys=None):
    rc = probe.main(env=env or ENV, transport=fake, token_adapter=TokenAdapter(fake))
    return rc, capsys.readouterr().out


def test_success_exact_two_calls(capsys):
    f = Fake()
    rc, out = run(f, capsys=capsys)
    assert rc == 0
    assert json.loads(out) == {"length": 10, "numeric": True, "suffix2": "89", "prefix_match": True}
    assert [c[0] for c in f.calls] == ["https://mockapi.kiwoom.com/oauth2/token",
                                        "https://mockapi.kiwoom.com/api/dostk/acnt"]
    assert f.calls[1][1]["api-id"] == "ka00001"
    for secret in (KEY, SECRET, TOKEN, ACCT, BASE):
        assert secret not in out


@pytest.mark.parametrize("base", [None, "", "1234567", "123456789", "1234567a", "１２３４５６７８",
                                  "12 34567", "1234567\n", "-1234567"])
def test_bad_base_before_network(base, capsys):
    env = dict(ENV)
    if base is None:
        env.pop("KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE")
    else:
        env["KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE"] = base
    f = Fake()
    rc, out = run(f, env, capsys)
    assert rc == 1 and f.calls == []
    assert "expected_base_malformed" in out
    if base:
        assert base not in out


@pytest.mark.parametrize("env_patch", [{"GITHUB_ACTIONS": "false"}, {"GITHUB_REF": "refs/heads/x"},
                                       {"GITHUB_REF": "refs/pull/1/merge"}])
def test_ref_checks(env_patch, capsys):
    f = Fake()
    rc, out = run(f, dict(ENV, **env_patch), capsys)
    assert rc == 1 and f.calls == [] and "ref_not_operational" in out


@pytest.mark.parametrize("status", [401, 302, 500])
def test_http_failure_no_retry(status, capsys):
    f = Fake(status=status)
    rc, out = run(f, capsys=capsys)
    assert rc == 1 and len(f.calls) == 1
    assert "RAW-BODY-SENTINEL" not in out and f"http_status_{status}" in out


def test_ka_failure_no_retry(capsys):
    f = Fake(ka={"return_code": 1, "acctNo": ACCT})
    rc, out = run(f, capsys=capsys)
    assert rc == 1 and len(f.calls) == 2 and "api_error" in out and ACCT not in out


def test_token_failure_no_ka_call(capsys):
    f = Fake(token={"return_code": 1})
    rc, out = run(f, capsys=capsys)
    assert rc == 1 and len(f.calls) == 1 and "auth_failed" in out


@pytest.mark.parametrize("code", ["0", 0.0, True, None, -1])
def test_return_code_strict(code, capsys):
    f = Fake(ka={"return_code": code, "acctNo": ACCT})
    rc, out = run(f, capsys=capsys)
    assert rc == 1 and ACCT not in out and "suffix2" not in out


@pytest.mark.parametrize("acct,length,numeric", [
    ("01234567", 8, True), ("01234567890", 11, True), ("0123456a89", 10, False),
    ("012345678\n", 10, False), (" 012345678", 10, False), ("0123-45678", 10, False),
    ("01234567,0123456789", 19, False), ("０１２３４５６７８９", 10, False),
])
def test_malformed_account_fails_closed(acct, length, numeric, capsys):
    f = Fake(account=acct)
    rc, out = run(f, capsys=capsys)
    assert rc == 1 and "account_malformed" in out and "suffix2" not in out
    assert f"length={length}" in out and f"numeric={str(numeric).lower()}" in out
    assert acct not in out


@pytest.mark.parametrize("acct", [None, 123456789, ["0123456789"]])
def test_non_string_account(acct, capsys):
    f = Fake(ka={"return_code": 0, "acctNo": acct})
    rc, out = run(f, capsys=capsys)
    assert rc == 1 and "account_missing" in out


def test_mismatch_no_suffix(capsys):
    f = Fake(account="9876543255")
    rc, out = run(f, capsys=capsys)
    assert rc == 1 and out.strip() == "FORMAT_PROBE_FAILED reason=account_base_mismatch"


def test_exception_output_sanitized(capsys):
    def boom(url, headers, body, timeout):
        raise RuntimeError(f"{KEY} {SECRET} {BASE} {TOKEN}")
    rc, out = run(boom, capsys=capsys)
    assert rc == 1
    for s in (KEY, SECRET, BASE, TOKEN):
        assert s not in out


@pytest.mark.parametrize("url,headers", [
    ("https://api.kiwoom.com/api/dostk/acnt", {"api-id": "ka00001"}),            # 실전 도메인
    ("https://mockapi.kiwoom.com/api/dostk/acnt?x=1", {"api-id": "ka00001"}),
    (TOKEN_URL, {}),                                                              # 토큰은 이 전송으로 못 보냄
    (probe.ACCOUNT_URL, {"api-id": "ust21070"}), (probe.ACCOUNT_URL, {}),
    ("https://mockapi.kiwoom.com/api/us/acnt", {"api-id": "ka00001"}),
])
def test_account_guard_blocks_disallowed_first_call(url, headers):
    inner = Fake()
    w = probe.SingleAccountCall(inner)
    with pytest.raises(probe.FormatProbeError):
        w(url, headers, b"", 1)
    assert inner.calls == []


def test_account_guard_allows_exactly_one_call():
    inner = Fake()
    w = probe.SingleAccountCall(inner)
    w(probe.ACCOUNT_URL, {"api-id": "ka00001"}, b"", 1)
    with pytest.raises(probe.FormatProbeError):          # 2번째 호출 불가
        w(probe.ACCOUNT_URL, {"api-id": "ka00001"}, b"", 1)
    assert len(inner.calls) == 1


def test_account_guard_no_retry_after_inner_error():
    calls = []

    def inner(url, headers, body, timeout):
        calls.append(url)
        raise OSError("x")
    w = probe.SingleAccountCall(inner)
    with pytest.raises(OSError):
        w(probe.ACCOUNT_URL, {"api-id": "ka00001"}, b"", 1)
    with pytest.raises(probe.FormatProbeError):          # 실패한 호출 재시도 불가
        w(probe.ACCOUNT_URL, {"api-id": "ka00001"}, b"", 1)
    assert len(calls) == 1


def test_cli_isolated_mode_imports_sibling():
    r = subprocess.run([sys.executable, "-I", str(SCRIPT)], capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin"}, cwd="/", timeout=30)
    assert r.returncode == 1 and "ref_not_operational" in r.stdout


def test_script_imports_only_safe_modules():
    tree = ast.parse(SCRIPT.read_text())
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add((n.module or "").split(".")[0])
    assert mods <= {"hmac", "json", "os", "sys", "urllib", "pathlib", "kiwoom_demo_account_audit"}
    text = SCRIPT.read_text()
    assert not any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "open"
                   for n in ast.walk(tree))               # 파일 open 금지 (urllib opener.open 은 전송용)
    assert "write" not in text


def test_workflow_hardening():
    text = WORKFLOW.read_text()
    wf = yaml.safe_load(text)
    on = wf.get("on", wf.get(True))
    assert on == {"workflow_dispatch": {"inputs": {"mode": {
        "description": on["workflow_dispatch"]["inputs"]["mode"]["description"],
        "type": "choice", "options": ["token_only", "account"], "default": "token_only"}}}}
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"]["cancel-in-progress"] is False
    job = wf["jobs"]["probe"]
    assert job["if"] == "github.ref == 'refs/heads/main'" and job["timeout-minutes"] <= 10
    steps = job["steps"]
    assert next(s for s in steps if "checkout" in s.get("uses", ""))["with"] == {"persist-credentials": False}
    tok, acct = steps[-2], steps[-1]
    assert tok["if"] == "github.ref == 'refs/heads/main' && inputs.mode == 'token_only'"
    assert acct["if"] == "github.ref == 'refs/heads/main' && inputs.mode == 'account'"
    # token_only step 에는 계좌 Secret 이 주입되지 않는다
    assert set(tok["env"]) == {"KIWOOM_PROBE_MODE", "KIWOOM_APP_KEY", "KIWOOM_APP_SECRET"}
    assert set(acct["env"]) == {"KIWOOM_PROBE_MODE", "KIWOOM_APP_KEY", "KIWOOM_APP_SECRET",
                                "KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE"}
    assert "inputs." not in tok["run"] + acct["run"]       # 입력은 shell 에 보간하지 않음
    assert "upload-artifact" not in text and "cache" not in text
    for st in (tok, acct):
        assert "uv run --frozen --no-dev --no-sync python -I ops/kiwoom_demo_account_format_probe.py" in st["run"]
        assert "python3" not in st["run"]
    sync = next(s for s in steps if "uv sync" in s.get("run", ""))       # 비밀값 없는 단계에서만 의존성 설치
    assert "env" not in sync and "uv sync --frozen --no-dev" in sync["run"]
    assert steps.index(sync) < steps.index(tok)


TOKEN_ENV = {k: v for k, v in ENV.items()
             if k not in ("KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE", "KIWOOM_PROBE_MODE")}


def test_token_only_default_one_call_no_account_secret(capsys):
    f = Fake()
    rc, out = run(f, TOKEN_ENV, capsys)          # 모드 미지정 = token_only, 계좌 Secret 없음
    assert rc == 0 and len(f.calls) == 1 and f.calls[0][0] == TOKEN_URL
    assert out.strip() == "TOKEN_ONLY_OK stage=token http_status=200 return_code=0"
    for secret in (KEY, SECRET, TOKEN):
        assert secret not in out


def test_explicit_token_only_ignores_account_base(capsys):
    f = Fake()
    rc, out = run(f, dict(ENV, KIWOOM_PROBE_MODE="token_only", KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE="bad"), capsys)
    assert rc == 0 and len(f.calls) == 1 and "TOKEN_ONLY_OK" in out


def test_invalid_mode_before_network(capsys):
    f = Fake()
    rc, out = run(f, dict(ENV, KIWOOM_PROBE_MODE="both"), capsys)
    assert rc == 1 and f.calls == [] and "mode_invalid" in out


def test_token_only_missing_credentials_no_call(capsys):
    f = Fake()
    rc, out = run(f, {k: v for k, v in TOKEN_ENV.items() if k != "KIWOOM_APP_SECRET"}, capsys)
    assert rc == 1 and f.calls == [] and "credentials_missing" in out


@pytest.mark.parametrize("status", [400, 401, 429, 500])
def test_token_only_http_error_reports_status_and_code(status, capsys):
    calls = []

    def transport(url, headers, body, timeout):
        calls.append(url)
        return status, {}, json.dumps({"return_code": 3, "return_msg": "MSG-SENTINEL"}).encode()
    rc, out = run(transport, TOKEN_ENV, capsys)
    assert rc == 1 and len(calls) == 1
    assert out.strip() == f"FORMAT_PROBE_FAILED reason=http_status_{status} stage=token http_status={status} return_code=3"
    assert "MSG-SENTINEL" not in out


@pytest.mark.parametrize("body,expect", [
    (b"", "none"), (b"not json", "none"), (b"[1]", "none"), (b'{"return_code": true}', "none"),
    (b'{"return_code": "3"}', "none"), (b'{"return_code": 3.0}', "none"),
    (b'{"return_code": 1000000}', "none"), (b'{"return_code": -1000000}', "none"),
    (b'{"return_code": -7}', "-7"),
    (b'{"return_code": 3, "x": "' + b"a" * 5000 + b'"}', "none"),   # 크기 상한 초과
])
def test_return_code_bounded_strict(body, expect, capsys):
    rc, out = run(lambda u, h, b, t: (500, {}, body), TOKEN_ENV, capsys)
    assert rc == 1 and f"return_code={expect}" in out and "http_status=500" in out


def test_token_only_api_error_200(capsys):
    f = Fake(token={"return_code": 8, "return_msg": "MSG-SENTINEL", "token": TOKEN})
    rc, out = run(f, TOKEN_ENV, capsys)
    assert rc == 1 and len(f.calls) == 1
    assert out.strip() == "FORMAT_PROBE_FAILED reason=auth_failed stage=token http_status=200 return_code=8"
    assert "MSG-SENTINEL" not in out and TOKEN not in out


def test_token_only_no_retry_on_transport_exception(capsys):
    calls = []

    def boom(url, headers, body, timeout):
        calls.append(url)
        raise RuntimeError(f"{KEY} {SECRET} {TOKEN} RAW-EXC-SENTINEL")
    rc, out = run(boom, TOKEN_ENV, capsys)
    assert rc == 1 and len(calls) == 1
    assert "stage=token http_status=none return_code=none" in out
    for s in (KEY, SECRET, TOKEN, "RAW-EXC-SENTINEL"):
        assert s not in out


def test_account_mode_failure_stage_ka00001(capsys):
    f = Fake(ka={"return_code": 5, "return_msg": "MSG-SENTINEL", "acctNo": ACCT})
    rc, out = run(f, capsys=capsys)
    assert rc == 1 and len(f.calls) == 2
    assert out.strip() == "FORMAT_PROBE_FAILED reason=api_error stage=ka00001 http_status=200 return_code=5"
    assert ACCT not in out and "MSG-SENTINEL" not in out


def test_bounded_transport_reads_limited_body(monkeypatch):
    import io
    import urllib.error

    class Resp(io.BytesIO):
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Opener:
        def __init__(self, resp):
            self.resp = resp

        def open(self, req, timeout=None):
            if isinstance(self.resp, Exception):
                raise self.resp
            return self.resp

    class Big(io.BytesIO):
        pos_at_close = None

        def close(self):
            self.pos_at_close = self.tell()
            super().close()

    big = Big(b"x" * (probe.MAX_BODY_BYTES * 3))
    err = urllib.error.HTTPError("u", 401, "m", {}, big)
    monkeypatch.setattr(probe.urllib.request, "build_opener", lambda *a: Opener(err))
    assert probe.bounded_transport("https://x", {}, b"", 1) == (401, {}, b"")
    assert big.pos_at_close <= probe.MAX_BODY_BYTES + 1          # 상한 + 1바이트까지만 읽음
    small = urllib.error.HTTPError("u", 400, "m", {}, io.BytesIO(b'{"return_code": 2}'))
    monkeypatch.setattr(probe.urllib.request, "build_opener", lambda *a: Opener(small))
    assert probe.bounded_transport("https://x", {}, b"", 1) == (400, {}, b'{"return_code": 2}')


@pytest.mark.parametrize("mode,fail_at,stage,code", [
    ("token_only", 0, "token", 7), ("account", 0, "token", 7), ("account", 1, "ka00001", 9)])
def test_default_transport_http_error_diagnostics(monkeypatch, capsys, mode, fail_at, stage, code):
    """토큰은 기본(실제 HTTPAdapter) 경로에서 소켓 전송 단계만 대체, ka00001 은 urllib opener 를 대체한다."""
    import io
    import urllib.error

    import requests
    opened, closed, sent = [], [], []

    class Body(io.BytesIO):
        def close(self):
            closed.append(1)
            super().close()

    def err_body():
        return json.dumps({"return_code": code, "return_msg": "MSG-SENTINEL", "token": TOKEN}).encode()

    def fake_send(self, request, **kwargs):
        sent.append(request.url)
        resp = requests.Response()
        resp.status_code = 400 if fail_at == 0 else 200
        resp.url = request.url
        resp.request = request
        resp.raw = Body(err_body() if fail_at == 0 else json.dumps({"return_code": 0, "token": TOKEN}).encode())
        return resp

    class Opener:
        def open(self, req, timeout=None):
            opened.append(req.full_url)
            raise urllib.error.HTTPError(req.full_url, 400, "RAW-REASON", {}, Body(err_body()))

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", fake_send)
    monkeypatch.setattr(probe.urllib.request, "build_opener", lambda *a: Opener())
    rc = probe.main(env={**ENV, "KIWOOM_PROBE_MODE": mode})
    out = capsys.readouterr().out
    assert rc == 1 and sent == [TOKEN_URL]                    # 토큰 1회, 재시도 없음
    assert len(opened) == fail_at                             # ka00001 은 토큰 성공 때만 1회
    assert out.strip() == (f"FORMAT_PROBE_FAILED reason=http_status_400 stage={stage} "
                           f"http_status=400 return_code={code}")
    assert closed                                              # 응답 닫음
    for s in (KEY, SECRET, TOKEN, ACCT, "MSG-SENTINEL", "RAW-REASON"):
        assert s not in out


def test_audit_trs_and_domain_unchanged():
    assert audit.ALLOWED_TRS["ka00001"] == "/api/dostk/acnt"
    assert set(audit.ALLOWED_TRS) == {"ka00001", "ust21070", "ust21110", "ust21150", "ust21050"}
    assert audit.DEMO_DOMAIN == "https://mockapi.kiwoom.com"
