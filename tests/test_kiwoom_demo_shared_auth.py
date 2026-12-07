"""Kiwoom Demo 감사/프로브가 운영 auth.get_access_token 을 그대로 쓰는지 검증 (오프라인, 네트워크·비밀값 미사용)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "ops") not in sys.path:
    sys.path.insert(0, str(ROOT / "ops"))

import kiwoom_demo_account_audit as audit  # noqa: E402
import kiwoom_demo_account_format_probe as probe  # noqa: E402
from kiwoom_token_fakes import TokenAdapter, allow_guarded_session_request  # noqa: E402

from broker.kiwoom import auth  # noqa: E402  (운영 모듈 — 감사/프로브가 쓰는 것과 같은 객체여야 함)

KEY, SECRET, TOKEN = "APPKEY-SENTINEL", "APPSECRET-SENTINEL", "TOKEN-SENTINEL"
TOKEN_URL = "https://mockapi.kiwoom.com/oauth2/token"


def ok_inner(url, headers, body, timeout):
    return 200, {}, json.dumps({"return_code": 0, "token": TOKEN, "expires_dt": "20991231235959"}).encode()


def reply(status, data, headers=None):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return lambda url, h, b, t: (status, headers or {}, raw)


@pytest.fixture(autouse=True)
def _guarded_session_request(monkeypatch):
    allow_guarded_session_request(monkeypatch, audit)


@pytest.fixture(autouse=True)
def _clean_auth_cache():
    auth.clear_cached_token()
    yield
    auth.clear_cached_token()


def fetch(inner, **kw):
    adapter = TokenAdapter(inner)
    return adapter, audit.fetch_token(KEY, SECRET, adapter, **kw)


# ── 운영 구현 재사용 ───────────────────────────────────────────────
def test_audit_uses_the_operational_auth_module_object():
    assert audit._kiwoom_auth is sys.modules["broker.kiwoom.auth"] is auth
    assert audit._kiwoom_auth.get_access_token.__module__ == "broker.kiwoom.auth"
    for src in (ROOT / "ops" / "kiwoom_demo_account_audit.py", ROOT / "ops" / "kiwoom_demo_account_format_probe.py"):
        text = src.read_text()
        assert '"grant_type"' not in text and '"secretkey"' not in text and '"appkey"' not in text


def test_fetch_token_calls_shared_get_access_token_once_with_fixed_domain(monkeypatch):
    calls = []

    def spy(domain, app_key, app_secret, timeout=None):
        calls.append((domain, app_key, app_secret, timeout, auth.requests))
        return "SPY-TOKEN"

    monkeypatch.setattr(auth, "get_access_token", spy)
    assert audit.fetch_token(KEY, SECRET, TokenAdapter(ok_inner)) == "SPY-TOKEN"
    assert len(calls) == 1
    domain, k, s, timeout, req_during = calls[0]
    assert (domain, k, s, timeout) == ("https://mockapi.kiwoom.com", KEY, SECRET, audit.HTTP_TIMEOUT)
    assert req_during is not auth.requests          # 호출 중에만 래퍼, 이후 원복


@pytest.mark.parametrize("mode", ["token_only", "account"])
def test_probe_both_modes_use_shared_auth_once(monkeypatch, capsys, mode):
    calls = []
    real = auth.get_access_token

    def spy(*a, **kw):
        calls.append(a)
        return real(*a, **kw)

    monkeypatch.setattr(auth, "get_access_token", spy)
    env = {"KIWOOM_PROBE_MODE": mode, "GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main",
           "KIWOOM_APP_KEY": KEY, "KIWOOM_APP_SECRET": SECRET, "KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE": "01234567"}
    ka = []

    def inner(url, headers, body, timeout):
        if url.endswith("/oauth2/token"):
            return ok_inner(url, headers, body, timeout)
        ka.append(url)
        return 200, {}, json.dumps({"return_code": 0, "acctNo": "0123456789"}).encode()

    rc = probe.main(env=env, adapter=TokenAdapter(inner), sleep=lambda s: None)
    capsys.readouterr()
    assert rc == 0 and len(calls) == 1
    assert len(ka) == (1 if mode == "account" else 0)


# ── 요청 직렬화·헤더 ──────────────────────────────────────────────
def test_request_serialization_and_headers():
    adapter, token = fetch(ok_inner)
    assert token == TOKEN and len(adapter.sent) == 1
    sent = adapter.sent[0]
    assert sent["method"] == "POST" and sent["url"] == TOKEN_URL
    assert sent["headers"]["Content-Type"] == "application/json; charset=utf-8"
    assert json.loads(sent["body"]) == {"grant_type": "client_credentials", "appkey": KEY, "secretkey": SECRET}
    assert sent["kwargs"]["timeout"] == audit.HTTP_TIMEOUT
    assert sent["kwargs"]["stream"] is True
    assert not sent["kwargs"].get("proxies")           # 환경 프록시 미사용


@pytest.mark.parametrize("url", ["https://api.kiwoom.com/oauth2/token", TOKEN_URL + "?x=1",
                                 "https://mockapi.kiwoom.com/api/dostk/acnt", "http://mockapi.kiwoom.com/oauth2/token"])
def test_wrapper_rejects_any_url_but_fixed_token_url(url):
    adapter = TokenAdapter(ok_inner)
    shim = audit._TokenRequests(adapter, audit.TokenDiag())
    with pytest.raises(audit.AuditError) as ei:
        shim.post(url, headers={}, json={}, timeout=1)
    assert ei.value.code == "request_not_allowed" and adapter.sent == []


def test_wrapper_allows_only_one_request():
    adapter = TokenAdapter(ok_inner)
    shim = audit._TokenRequests(adapter, audit.TokenDiag())
    shim.post(TOKEN_URL, headers={}, json={}, timeout=1)
    with pytest.raises(audit.AuditError):
        shim.post(TOKEN_URL, headers={}, json={}, timeout=1)
    assert len(adapter.sent) == 1


# ── 리다이렉트 거부 ───────────────────────────────────────────────
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_rejected_and_never_followed(status):
    # 리다이렉트 응답이 유효한 토큰 JSON 을 담고 있어도 받아들이지 않는다
    seen = []

    def inner(url, headers, body, timeout):
        seen.append(url)
        return status, {"Location": "https://api.kiwoom.com/oauth2/token"}, json.dumps(
            {"return_code": 0, "token": TOKEN}).encode()
    adapter = TokenAdapter(inner)
    with pytest.raises(audit.AuditError) as ei:
        audit.fetch_token(KEY, SECRET, adapter)
    assert ei.value.code == f"http_status_{status}"
    assert seen == [TOKEN_URL] and len(adapter.sent) == 1          # 후속 요청 0건
    assert auth._cached_token is None


# ── 안전한 오류 / 진단 ────────────────────────────────────────────
@pytest.mark.parametrize("inner,code", [
    (reply(200, {"return_code": 3, "return_msg": "MSG-SENTINEL"}), "auth_failed"),
    (reply(200, {"return_code": 0}), "token_missing"),
    (reply(200, {"return_code": 0, "token": ""}), "token_missing"),
    (reply(200, {"return_code": 0, "token": 7}), "token_missing"),
    (reply(200, b"not json MSG-SENTINEL"), "response_not_json"),
    (reply(200, b"[1]"), "response_not_object"),
    (reply(200, {"return_code": True, "token": TOKEN}), "return_code_missing_or_malformed"),
    (reply(200, {"return_code": 0.0, "token": TOKEN}), "return_code_missing_or_malformed"),
    (reply(200, {"token": TOKEN}), "return_code_missing_or_malformed"),
    (reply(401, {"return_code": 3, "return_msg": "MSG-SENTINEL"}), "http_status_401"),
    (reply(500, b"MSG-SENTINEL"), "http_status_500"),
])
def test_failures_are_fixed_codes_without_raw_content(inner, code):
    with pytest.raises(audit.AuditError) as ei:
        audit.fetch_token(KEY, SECRET, TokenAdapter(inner))
    err = ei.value
    assert err.code == code and str(err) == code
    assert err.__cause__ is None and (err.__suppress_context__ or err.__context__ is None)
    for s in (KEY, SECRET, TOKEN, "MSG-SENTINEL"):
        assert s not in repr(err)
    assert auth._cached_token is None


def test_transport_exception_is_sanitized():
    def boom(url, headers, body, timeout):
        raise OSError(f"conn failed {KEY} {SECRET} {TOKEN}")
    with pytest.raises(audit.AuditError) as ei:
        audit.fetch_token(KEY, SECRET, TokenAdapter(boom))
    assert ei.value.code == "transport_error" and ei.value.__cause__ is None
    assert KEY not in repr(ei.value) and SECRET not in repr(ei.value)


def test_diag_records_status_and_safe_numeric_code_only():
    diag = audit.TokenDiag()
    with pytest.raises(audit.AuditError):
        audit.fetch_token(KEY, SECRET, TokenAdapter(reply(400, {"return_code": 7, "return_msg": "M"})), diag=diag)
    assert (diag.status, diag.return_code) == (400, 7)
    assert set(vars(diag)) == {"status", "return_code"}          # 본문·헤더·토큰은 저장하지 않음
    diag = audit.TokenDiag()
    with pytest.raises(audit.AuditError):
        audit.fetch_token(KEY, SECRET, TokenAdapter(reply(400, {"return_code": "7"})), diag=diag)
    assert diag.return_code is None


def test_oversize_body_not_read_beyond_bound_and_not_parsed():
    big = b'{"return_code": 0, "token": "' + b"a" * (audit.MAX_BODY_BYTES * 4) + b'"}'
    adapter = TokenAdapter(reply(200, big))
    with pytest.raises(audit.AuditError) as ei:
        audit.fetch_token(KEY, SECRET, adapter)
    assert ei.value.code == "response_not_json"
    assert adapter.bodies[0].max_pos <= audit.MAX_BODY_BYTES + 1024


def test_missing_credentials_no_request_and_cache_untouched():
    auth._cached_token, auth._cached_expires_at = "KEEP", 1.0
    adapter = TokenAdapter(ok_inner)
    with pytest.raises(audit.AuditError) as ei:
        audit.fetch_token("", SECRET, adapter)
    assert ei.value.code == "credentials_missing" and adapter.sent == []


# ── 메모리 캐시·원복·파일시스템 ────────────────────────────────────
def test_fresh_actual_auth_ignores_prior_cached_token_and_clears_after():
    import time
    auth._cached_token, auth._cached_expires_at = "STALE-CACHED", time.time() + 86400   # 캐시 히트 조건
    adapter, token = fetch(ok_inner)
    assert token == TOKEN and len(adapter.sent) == 1                  # 캐시를 쓰지 않고 실제 인증
    assert (auth._cached_token, auth._cached_expires_at) == (None, 0.0)


def test_cache_cleared_after_failure_too():
    with pytest.raises(audit.AuditError):
        audit.fetch_token(KEY, SECRET, TokenAdapter(reply(200, {"return_code": 3})))
    assert (auth._cached_token, auth._cached_expires_at) == (None, 0.0)


@pytest.mark.parametrize("inner", [ok_inner, reply(200, {"return_code": 3}), reply(302, {}),
                                   lambda u, h, b, t: (_ for _ in ()).throw(OSError("x")),
                                   lambda u, h, b, t: (_ for _ in ()).throw(KeyboardInterrupt())])
def test_auth_requests_restored_on_every_exit(inner):
    original = auth.requests
    try:
        audit.fetch_token(KEY, SECRET, TokenAdapter(inner))
    except (audit.AuditError, KeyboardInterrupt):
        pass
    assert auth.requests is original
    import requests
    assert auth.requests is requests                                  # 전역 영구 변경 없음
    assert (auth._cached_token, auth._cached_expires_at) == (None, 0.0)


def test_no_filesystem_access_during_token_call(monkeypatch, tmp_path):
    import builtins
    monkeypatch.chdir(tmp_path)
    real_open = builtins.open

    def guarded(file, mode="r", *a, **kw):
        if any(c in mode for c in "wax+"):
            raise AssertionError("쓰기 금지")
        return real_open(file, mode, *a, **kw)

    monkeypatch.setattr(builtins, "open", guarded)
    fetch(ok_inner)
    monkeypatch.undo()
    assert list(tmp_path.iterdir()) == []


def test_import_has_no_config_or_dotenv_side_effects():
    code = ("import sys; sys.path.insert(0, %r); import kiwoom_demo_account_format_probe; "
            "bad = [m for m in ('config', 'dotenv', 'broker.kiwoom.adapter', 'state', 'pipeline') if m in sys.modules]; "
            "print(bad); sys.exit(1 if bad else 0)") % str(ROOT / "ops")
    r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, cwd="/", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_operational_token_cache_semantics_unchanged():
    # 진단 래퍼는 auth 본체를 건드리지 않는다: 직접 호출 시 운영 동작(캐시 재사용) 그대로
    import requests
    assert auth.requests is requests
    auth._cached_token, auth._cached_expires_at = "OPS-CACHED", 4102444800.0
    assert auth.get_access_token("https://x", "k", "s") == "OPS-CACHED"
