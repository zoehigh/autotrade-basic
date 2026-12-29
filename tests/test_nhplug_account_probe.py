"""NH-P5-F2 — AT-B NHPlug Demo Consumer 계좌 최소 검증 경로 오프라인 테스트.

conftest 의 소켓·HTTP 차단 + 합성 SFTP/HTTP transport 로 네트워크 0회 검증합니다.
실제 API·SFTP·토큰 발급·Actions 실행은 하지 않습니다.
"""
import copy
import json
import sys
import time
from pathlib import Path

import pytest
import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import broker.nhplug.adapter as adapter_mod  # noqa: E402
import nhplug_account_probe as probe  # noqa: E402
from broker.nhplug.shared_token import (  # noqa: E402
    LIVE_DOMAIN,
    READER_USER,
    SharedStateError,
    credential_digest,
    scope_digest,
)

WORKFLOW = ROOT / ".github" / "workflows" / "nhplug-consumer-account-probe.yml"
APP_KEY = "a" * 32
APP_SECRET = "b" * 32
ACCT_NO = "123-45-678901"
CRED = credential_digest(APP_KEY, APP_SECRET)
SCOPE = scope_digest(APP_KEY)
GEN1 = "1" * 32
TOKEN = "SECRET_TOKEN_DO_NOT_LEAK"
OUTPUT_KEYS = [
    "PROBE_RESULT", "CREDENTIAL_MATCH", "ACCOUNT_MATCH", "ACCOUNT_TYPE_MATCH",
    "API_CALL_COUNT", "HTTP_STATUS", "RSP_CD", "HOLD_REASONS",
]


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None):
        self.status_code = status_code
        self._body = body if body is not None else {"rsp_cd": "00000", "rsp_msg": "완료"}
        self.headers = headers or {}
        self.text = ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class MemoryStore:
    """SFTP 없이 v3 공유 상태 원문을 제공하는 읽기 전용 fixture."""

    def __init__(self, state, credential=CRED, raw=None):
        self.state = copy.deepcopy(state)
        self.credential = credential
        self.raw = raw
        self.reads = 0

    def read_raw(self) -> bytes:
        self.reads += 1
        if self.raw is not None:
            return self.raw
        return json.dumps(self.state).encode()

    def read(self) -> dict:
        from broker.nhplug.shared_token import decode
        return decode(self.read_raw(), self.credential)


def valid_state(*, token=TOKEN, generation=GEN1, exp=None, invalid=False,
                status="ready", attempted_at=1000.0, blocked_until=0,
                credential=CRED):
    return {
        "version": 3, "credential": credential, "token": token,
        "generation": generation, "exp": time.time() + 3600 if exp is None else exp,
        "invalid": invalid, "issue_not_before": 0, "blocked_until": blocked_until,
        "issuance_status": status, "issuance_attempted_at": attempted_at,
    }


def account_body(*, acct_no=ACCT_NO, acct_type="03", rsp_cd="00000", rsp_msg="완료"):
    return {
        "rsp_cd": rsp_cd, "rsp_msg": rsp_msg,
        "Output_0": [{"acct_no": acct_no, "acct_type": acct_type}],
    }


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "runner-temp"
    root.mkdir()
    return {
        "RUNNER_TEMP": str(root),
        "NH_CONFIG_PATH": str(root / "config"),
        "NHPLUG_APP_KEY": APP_KEY,
        "NHPLUG_APP_SECRET": APP_SECRET,
        "NHPLUG_ACCT_NO": ACCT_NO,
        "NHPLUG_ACCT_TYPE": "03",
        "NH_SFTP_HOST": "sftp.invalid",
        "NH_SFTP_PORT": "22",
        "NH_SFTP_USER": READER_USER,
        "NH_SFTP_KEY_PATH": str(root / "key"),
        "NH_SFTP_KNOWN_HOSTS_PATH": str(root / "known_hosts"),
        "NHPLUG_SHARED_TOKEN_ENABLED": "0",
    }


def make_transport(response, *, calls=None):
    """단일 응답을 돌려주는 가짜 HTTP transport (allow_redirects=False 강제 검증)."""
    calls = [] if calls is None else calls

    def transport(method, url, headers=None, json=None, timeout=None, allow_redirects=None):
        calls.append({
            "method": method, "url": url, "headers": headers or {},
            "body": json, "timeout": timeout, "allow_redirects": allow_redirects,
        })
        return response

    return transport, calls


def as_dict(result):
    return dict(zip(OUTPUT_KEYS, [
        result.probe_result, result.credential_match, result.account_match,
        result.account_type_match, result.api_call_count, result.http_status,
        result.rsp_cd, ",".join(result.hold_reasons) or "NONE",
    ]))


# ------------------------------------------------------------------
# 1. 정상 응답 / 계약 필드 / Demo endpoint
# ------------------------------------------------------------------

def test_normal_response_passes_with_single_demo_acctinfo_call(env):
    store = MemoryStore(valid_state())
    transport, calls = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert as_dict(result) == {
        "PROBE_RESULT": "PASS", "CREDENTIAL_MATCH": "TRUE",
        "ACCOUNT_MATCH": "TRUE", "ACCOUNT_TYPE_MATCH": "TRUE",
        "API_CALL_COUNT": 1, "HTTP_STATUS": "200", "RSP_CD": "00000",
        "HOLD_REASONS": "NONE",
    }
    assert len(calls) == 1
    assert calls[0]["method"] == "POST"
    assert calls[0]["url"] == probe.DEMO_DOMAIN + "/n2/acctinfo"
    assert calls[0]["body"] == {"Input_0": {}}
    assert calls[0]["allow_redirects"] is False
    assert calls[0]["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert store.reads == 1  # SFTP 읽기 1회로 Consumer 검증·스냅샷 재사용


def test_output_contract_has_exactly_eight_keys(env, capsys):
    store = MemoryStore(valid_state())
    transport, _ = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, store=store, transport=transport)
    for line in result.lines():
        assert "=" in line
    assert [line.split("=", 1)[0] for line in result.lines()] == OUTPUT_KEYS


# ------------------------------------------------------------------
# 2. Credential 불일치 / 만료·fence → 실제 API 0회
# ------------------------------------------------------------------

def test_credential_mismatch_blocks_before_any_api_call(env):
    state = valid_state(credential="e" * 64)
    store = MemoryStore(state)
    transport, calls = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert as_dict(result) == {
        "PROBE_RESULT": "HOLD", "CREDENTIAL_MATCH": "FALSE",
        "ACCOUNT_MATCH": "NOT_EVALUATED", "ACCOUNT_TYPE_MATCH": "NOT_EVALUATED",
        "API_CALL_COUNT": 0, "HTTP_STATUS": "NONE", "RSP_CD": "NONE",
        "HOLD_REASONS": "credential_mismatch",
    }
    assert calls == []


def test_state_schema_invalid_blocks_before_any_api_call(env):
    store = MemoryStore(None, raw=b'{"version": 3, "credential": "' + b"e" * 64 + b'"}')
    transport, calls = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.credential_match == "FALSE"
    assert result.api_call_count == 0
    assert result.hold_reasons == ["state_contract_invalid"]
    assert calls == []


@pytest.mark.parametrize("kwargs,reason", [
    ({"exp": time.time() + 10}, "token_expired"),
    ({"blocked_until": time.time() + 600}, "token_fence_cooldown"),
    ({"status": "pending", "invalid": True}, "token_pending_or_invalid"),
    ({"invalid": True}, "token_pending_or_invalid"),
])
def test_token_expiry_and_fence_block_before_any_api_call(env, kwargs, reason):
    store = MemoryStore(valid_state(**kwargs))
    transport, calls = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.probe_result == "HOLD"
    assert result.credential_match == "TRUE"
    assert result.api_call_count == 0
    assert result.hold_reasons == [reason]
    assert calls == []


def test_local_generation_fence_blocks_before_any_api_call(env, tmp_path):
    store = MemoryStore(valid_state())
    transport, calls = make_transport(FakeResponse(200, account_body()))
    consumer = probe.SharedTokenConsumer(APP_KEY, APP_SECRET, config_root=env["NH_CONFIG_PATH"])
    consumer._store = probe._CachedRawStore(store)
    with consumer._locked() as dfd:
        consumer._write_local(dfd, {
            "credential": CRED, "generation": GEN1, "issued_at": 1000.0,
            "rejected": True, "blocked_until": 0,
        })
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.probe_result == "HOLD"
    assert result.api_call_count == 0
    assert result.hold_reasons == ["generation_rejected"]
    assert calls == []


def test_sftp_unavailable_blocks_before_any_api_call(env):
    class BrokenStore:
        credential = CRED
        def read_raw(self):
            raise SharedStateError("NH SFTP failed")

    transport, calls = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, store=BrokenStore(), transport=transport)
    assert result.probe_result == "HOLD"
    assert result.credential_match == "FALSE"
    assert result.api_call_count == 0
    assert result.hold_reasons == ["sftp_unavailable"]
    assert calls == []


# ------------------------------------------------------------------
# 3. 계좌 불일치 / 계좌구분 03 / Demo endpoint 계약
# ------------------------------------------------------------------

def test_account_mismatch_holds_with_single_call(env):
    store = MemoryStore(valid_state())
    transport, calls = make_transport(
        FakeResponse(200, account_body(acct_no="999-99-999999"))
    )
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert as_dict(result) == {
        "PROBE_RESULT": "HOLD", "CREDENTIAL_MATCH": "TRUE",
        "ACCOUNT_MATCH": "FALSE", "ACCOUNT_TYPE_MATCH": "NOT_EVALUATED",
        "API_CALL_COUNT": 1, "HTTP_STATUS": "200", "RSP_CD": "00000",
        "HOLD_REASONS": "account_mismatch",
    }
    assert len(calls) == 1


def test_account_type_mismatch_holds_with_single_call(env):
    store = MemoryStore(valid_state())
    transport, calls = make_transport(FakeResponse(200, account_body(acct_type="01")))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.account_match == "TRUE"
    assert result.account_type_match == "FALSE"
    assert result.api_call_count == 1
    assert result.hold_reasons == ["account_type_mismatch"]
    assert len(calls) == 1


def test_config_account_type_not_demo_blocks_before_any_call(env):
    env["NHPLUG_ACCT_TYPE"] = "01"
    store = MemoryStore(valid_state())
    transport, calls = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.probe_result == "HOLD"
    assert result.api_call_count == 0
    assert result.hold_reasons == ["account_type_not_demo"]
    assert store.reads == 0
    assert calls == []


def test_real_endpoint_config_rejected_before_any_call(env):
    env["NHPLUG_BASE_URL"] = LIVE_DOMAIN
    store = MemoryStore(valid_state())
    transport, calls = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.api_call_count == 0
    assert result.hold_reasons == ["endpoint_not_demo"]
    assert calls == []


def test_non_isolated_config_path_rejected(env, tmp_path):
    env["NH_CONFIG_PATH"] = str(tmp_path / "outside-runner-temp")
    store = MemoryStore(valid_state())
    transport, calls = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.api_call_count == 0
    assert result.hold_reasons == ["config_not_isolated"]
    assert calls == []


def test_reader_role_mismatch_rejected(env):
    env["NH_SFTP_USER"] = "nh-token-writer"
    transport, calls = make_transport(FakeResponse(200, account_body()))
    result = probe.run_probe(env=env, transport=transport)
    assert result.api_call_count == 0
    assert result.hold_reasons == ["reader_role_mismatch"]
    assert calls == []


# ------------------------------------------------------------------
# 4. 인증 오류 / 전송 상한 / 재시도·캐시 우회 방지
# ------------------------------------------------------------------

def test_auth_error_holds_immediately_without_retry_or_token_reissuance(env, monkeypatch):
    store = MemoryStore(valid_state())
    transport, calls = make_transport(
        FakeResponse(401, {"message": {"msg_code": "IGW40043", "usr_msg": "invalid token"}})
    )
    monkeypatch.setattr(probe.SharedTokenConsumer, "invalidate",
                        lambda *a, **k: pytest.fail("인증 오류 시 generation 무효화/재발급 금지"))
    monkeypatch.setattr(probe.SharedTokenConsumer, "block_quota",
                        lambda *a, **k: pytest.fail("인증 오류 시 quota fence 금지"))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert as_dict(result) == {
        "PROBE_RESULT": "HOLD", "CREDENTIAL_MATCH": "TRUE",
        "ACCOUNT_MATCH": "NOT_EVALUATED", "ACCOUNT_TYPE_MATCH": "NOT_EVALUATED",
        "API_CALL_COUNT": 1, "HTTP_STATUS": "401", "RSP_CD": "IGW40043",
        "HOLD_REASONS": "auth_error",
    }
    assert len(calls) == 1


def test_quota_signal_holds_immediately_without_retry(env):
    store = MemoryStore(valid_state())
    transport, calls = make_transport(FakeResponse(429, {"rsp_cd": "IGW42903"}))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.api_call_count == 1
    assert result.http_status == "429"
    assert result.rsp_cd == "IGW42903"
    assert result.hold_reasons == ["auth_error"]
    assert len(calls) == 1


def test_transmission_cap_blocks_generic_429_retry(env):
    store = MemoryStore(valid_state())
    transport, calls = make_transport(FakeResponse(429, {"rsp_cd": "99999"}))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.api_call_count == 1
    assert result.http_status == "429"
    assert "call_limit_exceeded" in result.hold_reasons
    assert "http_rate_limit" in result.hold_reasons
    assert len(calls) == 1


def test_single_call_session_rejects_second_request(env):
    transport, calls = make_transport(FakeResponse(200, account_body()))
    session = probe._SingleCallSession(probe.DEMO_DOMAIN, APP_KEY, APP_SECRET, transport=transport)
    session.request("POST", "/n2/acctinfo", TOKEN, json_body={"Input_0": {}})
    with pytest.raises(probe.ProbeGuardError, match="call_limit_exceeded"):
        session.request("POST", "/n2/acctinfo", TOKEN, json_body={"Input_0": {}})
    assert len(calls) == 1


def test_single_call_session_rejects_other_endpoint_and_method(env):
    transport, calls = make_transport(FakeResponse(200, account_body()))
    session = probe._SingleCallSession(probe.DEMO_DOMAIN, APP_KEY, APP_SECRET, transport=transport)
    with pytest.raises(probe.ProbeGuardError, match="endpoint_or_method_mismatch"):
        session.request("POST", "/oauth2/token", TOKEN)
    with pytest.raises(probe.ProbeGuardError, match="endpoint_or_method_mismatch"):
        session.request("GET", "/n2/acctinfo", TOKEN)
    with pytest.raises(probe.ProbeGuardError, match="endpoint_or_method_mismatch"):
        session.request("POST", "/n2/acctinfo", TOKEN, domain=LIVE_DOMAIN)
    assert calls == []


def test_redirect_response_is_not_followed(env):
    store = MemoryStore(valid_state())
    transport, calls = make_transport(FakeResponse(302, {"rsp_cd": "REDIRECT"}))
    result = probe.run_probe(env=env, store=store, transport=transport)
    assert result.api_call_count == 1
    assert result.http_status == "302"
    assert result.probe_result == "HOLD"
    assert len(calls) == 1
    assert calls[0]["allow_redirects"] is False


def test_process_validation_cache_cannot_bypass_actual_verification(env):
    """기존 validate_account 성공 캐시가 미리 채워져도 실제 1회 조회로 불일치를 잡습니다."""
    store = MemoryStore(valid_state())
    transport, calls = make_transport(
        FakeResponse(200, account_body(acct_no="999-99-999999"))
    )
    fake_broker = probe.NHPlugBroker.__new__(probe.NHPlugBroker)
    fake_broker._mode = "demo"
    fake_broker._domain = probe.DEMO_DOMAIN
    fake_broker._live_domain = LIVE_DOMAIN
    fake_broker._acct_type = "03"
    fake_broker._account_no = ACCT_NO
    fake_broker._app_key = APP_KEY
    fake_broker._app_secret = APP_SECRET
    fake_broker._session = probe._SingleCallSession(
        probe.DEMO_DOMAIN, APP_KEY, APP_SECRET, transport=transport
    )
    adapter_mod._ACCOUNT_VALIDATION_OK.add(adapter_mod._account_validation_key(fake_broker))
    try:
        result = probe.run_probe(env=env, store=store, transport=transport)
        assert result.probe_result == "HOLD"
        assert result.account_match == "FALSE"
        assert result.api_call_count == 1
        assert len(calls) == 1
    finally:
        adapter_mod._ACCOUNT_VALIDATION_OK.clear()


# ------------------------------------------------------------------
# 5. 민감값 미출력
# ------------------------------------------------------------------

def test_no_sensitive_values_in_output(env):
    secret_marker = "SENSITIVE_MARKER_987654321"
    env["NHPLUG_APP_SECRET"] = secret_marker
    store = MemoryStore(valid_state(token=secret_marker + "_TOKEN"))
    transport, _ = make_transport(
        FakeResponse(401, {
            "message": {"msg_code": "IGW40043", "usr_msg": f"invalid {secret_marker} token {ACCT_NO}"},
        })
    )
    result = probe.run_probe(env=env, store=store, transport=transport)
    output = "\n".join(result.lines())
    assert secret_marker not in output
    assert TOKEN not in output
    assert ACCT_NO not in output
    assert APP_KEY not in output
    assert [line.split("=", 1)[0] for line in result.lines()] == OUTPUT_KEYS


def test_rsp_cd_sanitizes_unexpected_text():
    assert probe._safe_code("00000") == "00000"
    assert probe._safe_code("IGW40043") == "IGW40043"
    assert probe._safe_code("SECRET_TOKEN_DO_NOT_LEAK") == "REDACTED"
    assert probe._safe_code(None) == "NONE"


# ------------------------------------------------------------------
# 6. 워크플로 정적 계약
# ------------------------------------------------------------------

def test_workflow_contract():
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert set(wf.get("on", wf.get(True))) == {"workflow_dispatch"}
    assert wf["permissions"] == {}
    job = wf["jobs"]["probe"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["timeout-minutes"] == 3
    assert job["environment"] == "nhplug-demo"
    assert job["env"]["NHPLUG_SHARED_TOKEN_ENABLED"] == "0"
    steps = job["steps"]
    text = json.dumps(steps, ensure_ascii=False)
    assert "nh-token-reader-nhplug" in text
    assert "ops/nhplug_account_probe.py" in text
    assert "secrets.NHPLUG_APP_KEY" in text
    assert "secrets.NHPLUG_APP_SECRET" in text
    assert "secrets.NHPLUG_ACCT_NO" in text
    assert "vars.NHPLUG_ACCT_TYPE" in text
    assert "secrets.NH_SFTP_PRIVATE_KEY" in text
    assert "vars.NH_SFTP_HOST_KEY" in text
    assert "actions/cache" not in text
    assert "trade_base.yml" not in text
    assert "TELEGRAM" not in text
    assert "NHPLUG_SHARED_TOKEN_ENABLED: '1'" not in text
    assert any(s.get("if") == "always()" and "rm -rf" in s.get("run", "") for s in steps)
