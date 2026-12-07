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

SCRIPT = ROOT / "ops" / "kiwoom_demo_account_format_probe.py"
WORKFLOW = ROOT / ".github" / "workflows" / "kiwoom_demo_account_format_probe.yml"
KEY, SECRET, TOKEN = "APPKEY-SENTINEL", "APPSECRET-SENTINEL", "TOKEN-SENTINEL"
BASE, ACCT = "01234567", "0123456789"
ENV = {"GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main", "KIWOOM_APP_KEY": KEY,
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
    rc = probe.main(env=env or ENV, transport=fake)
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


@pytest.mark.parametrize("calls", [
    [("https://api.kiwoom.com/oauth2/token", {})],                       # 실전 도메인
    [("https://mockapi.kiwoom.com/oauth2/token?x=1", {})],
    [("https://mockapi.kiwoom.com/api/dostk/acnt", {"api-id": "ka00001"})],   # 토큰 전에 ka
])
def test_wrapper_blocks_disallowed_first_call(calls):
    inner = Fake()
    w = probe.TwoCallTransport(inner)
    with pytest.raises(probe.FormatProbeError):
        w(calls[0][0], calls[0][1], b"", 1)
    assert inner.calls == []


def test_wrapper_state_machine():
    inner = Fake()
    w = probe.TwoCallTransport(inner)
    w(probe.TOKEN_URL, {}, b"", 1)
    with pytest.raises(probe.FormatProbeError):          # 토큰 재호출
        w(probe.TOKEN_URL, {}, b"", 1)
    assert len(inner.calls) == 1
    # 차단 후에는 정상 ka 호출도 불가 (fail closed)
    with pytest.raises(probe.FormatProbeError):
        w(probe.ACCOUNT_URL, {"api-id": "ka00001"}, b"", 1)
    assert len(inner.calls) == 1


@pytest.mark.parametrize("url,api", [
    (probe.ACCOUNT_URL, "ust21070"), (probe.ACCOUNT_URL, None),
    ("https://mockapi.kiwoom.com/api/us/acnt", "ka00001"),
    ("https://api.kiwoom.com/api/dostk/acnt", "ka00001"),
    (probe.TOKEN_URL, None),
])
def test_wrapper_blocks_second_call_variants(url, api):
    inner = Fake()
    w = probe.TwoCallTransport(inner)
    w(probe.TOKEN_URL, {}, b"", 1)
    with pytest.raises(probe.FormatProbeError):
        w(url, {"api-id": api} if api else {}, b"", 1)
    assert len(inner.calls) == 1


def test_wrapper_no_third_call_and_no_retry_after_inner_error():
    calls = []

    def inner(url, headers, body, timeout):
        calls.append(url)
        raise OSError("x")
    w = probe.TwoCallTransport(inner)
    with pytest.raises(OSError):
        w(probe.TOKEN_URL, {}, b"", 1)
    with pytest.raises(probe.FormatProbeError):          # 실패한 단계 재시도 불가
        w(probe.TOKEN_URL, {}, b"", 1)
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
    assert mods <= {"hmac", "json", "os", "sys", "pathlib", "kiwoom_demo_account_audit"}
    text = SCRIPT.read_text()
    assert "open(" not in text and "write" not in text


def test_workflow_hardening():
    text = WORKFLOW.read_text()
    wf = yaml.safe_load(text)
    on = wf.get("on", wf.get(True))
    assert on == {"workflow_dispatch": None}
    assert wf["permissions"] == {"contents": "read"}
    assert wf["concurrency"]["cancel-in-progress"] is False
    job = wf["jobs"]["probe"]
    assert job["if"] == "github.ref == 'refs/heads/main'" and job["timeout-minutes"] <= 10
    steps = job["steps"]
    assert next(s for s in steps if "checkout" in s.get("uses", ""))["with"] == {"persist-credentials": False}
    run_step = steps[-1]
    assert run_step["if"] == "github.ref == 'refs/heads/main'"
    assert set(run_step["env"]) == {"KIWOOM_APP_KEY", "KIWOOM_APP_SECRET",
                                    "KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE"}
    assert "inputs." not in text and "upload-artifact" not in text and "cache" not in text
    assert "python3 -I ops/kiwoom_demo_account_format_probe.py" in run_step["run"]


def test_existing_audit_unchanged():
    import subprocess as sp
    r = sp.run(["git", "diff", "--name-only", "c32b375", "--",
                "ops/kiwoom_demo_account_audit.py", ".github/workflows/kiwoom_demo_account_audit.yml",
                "tests/test_kiwoom_demo_account_audit.py", "docs/kiwoom-demo-account-audit.md"],
               cwd=ROOT, capture_output=True, text=True)
    assert r.stdout.strip() == ""
    assert audit.ALLOWED_TRS["ka00001"] == "/api/dostk/acnt"
