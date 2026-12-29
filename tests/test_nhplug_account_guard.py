"""NHPlug Demo 계좌 사전검증·오류 분류·urgent 알림 (mock/fixture 전용).

검증 항목:
  1. `/n2/acctinfo` 기반 Demo 계좌 바인딩(정확/정규화 비교, acct_type=03)
  2. real-only / 새 계좌 불일치 / 빈 목록 / malformed / HTTP·인증·네트워크 오류
  3. 계좌 오류는 AccountFaultError(retryable=False)로 분류되고 주문 미접수로 강등되지 않음
  4. 파이프라인은 history_unavailable 과 분리된 계좌 보류 사유 + 신규 주문 0건 + state 미저장
  5. urgent 알림은 프로세스당 1회, 발송 실패가 fail-closed 를 막지 않음
  6. 계좌/토큰/URL 원문이 메시지·예외·traceback·stdout 에 남지 않음

`RUN_BROKER_API_TESTS`/`ALLOW_BROKER_ORDERS` 는 설정하지 않으며 conftest 의
소켓/HTTP 차단이 그대로 적용됩니다.
"""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import json
import sys
import traceback

import pytest
import requests

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import broker.nhplug.adapter as adapter_mod
from broker.base import (
    AccountFaultError,
    Balance,
    BrokerError,
    OrderError,
    OrderNotAcceptedError,
    PurchaseAmount,
    ReadOnlyBroker,
)
from broker.nhplug.adapter import NHPlugBroker


@pytest.fixture(autouse=True)
def _reset_nhplug_account_validation_cache():
    """프로세스 성공 캐시를 테스트마다 격리합니다 (실패 캐시 금지 계약 포함)."""
    adapter_mod._reset_account_validation_cache_for_tests()
    yield
    adapter_mod._reset_account_validation_cache_for_tests()


class _HTTPResp:
    def __init__(self, data=None, status=200, headers=None):
        self._data = data
        self.status_code = status
        self.text = ""
        self.headers = headers or {}

    def json(self, **kwargs):
        # 실제 requests.Response.json(**kwargs) 처럼 parse_float 등을 받습니다 (JSON 원문으로 되돌려 다시 디코드).
        if kwargs:
            return json.loads(json.dumps(self._data), **kwargs)
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} error for "
                "https://api.nhplug.com:8443/secret?token=LEAKED_QUERY",
                response=self,
            )


class _FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def request(self, method, path, token, json_body=None, extra_headers=None, domain=None):
        self.calls.append({"path": path, "body": json_body, "token": token, "domain": domain})
        if not self._responses:
            raise AssertionError("준비된 응답보다 많이 호출되었습니다")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _broker(
    responses,
    account="12345678901",
    *,
    mode="demo",
    acct_type="03",
    app_key="TEST_APP_KEY",
    app_secret="TEST_APP_SECRET",
    domain="https://moapi.nhplug.com:8443",
    live_domain="https://api.nhplug.com:8443",
):
    broker = NHPlugBroker.__new__(NHPlugBroker)
    broker._mode = mode
    broker._acct_type = acct_type
    broker._account_no = account
    broker._app_key = app_key
    broker._app_secret = app_secret
    broker._domain = domain
    broker._live_domain = live_domain
    broker._rate_limit_wait = 0
    from broker.nhplug.shared_token import TokenSnapshot
    broker._get_token = lambda: "SECRET_TOKEN"
    broker._get_token_snapshot = lambda: TokenSnapshot("SECRET_TOKEN", "1" * 32, 1.0)
    broker._session = _FakeSession(responses)
    return broker


def _ok(rows):
    return _HTTPResp(
        {
            "Output_0": rows,
            "rsp_cd": "00000",
            "rsp_msg": "정상 처리되었습니다",
            "message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
        },
        status=200,
    )


# ── 1. 정상 Demo 바인딩 + 1회 조회 ────────────────────────────────────

def test_normal_demo_binding_succeeds_and_memoizes_single_inquiry():
    broker = _broker([_ok([{"acct_no": "12345678901", "acct_type": "03"}])])

    assert broker.validate_account() is True
    # 반복 호출해도 성공은 메모이즈되어 추가 조회가 없습니다.
    assert broker.validate_account() is True
    assert broker.validate_demo_account() is True

    assert broker.account_inquiry_count == 1
    assert len(broker._session.calls) == 1
    call = broker._session.calls[0]
    assert call["path"] == "/n2/acctinfo"
    assert call["body"] == {"Input_0": {}}
    assert call["domain"] is None  # 모드별(moapi) 도메인 유지


def test_normalized_account_compare_accepts_hyphen_and_space_without_rewriting_request():
    broker = _broker(
        [_ok([{"acct_no": "123-4567 8901", "acct_type": "03"}])],
        account="12345678901",
    )

    assert broker.validate_account() is True
    # 요청 바디는 설정 원문 그대로여야 합니다 (정규화는 비교에만 사용).
    assert broker._session.calls[0]["body"] == {"Input_0": {}}


def test_success_is_reused_across_instances_in_same_process():
    first = _broker([_ok([{"acct_no": "12345678901", "acct_type": "03"}])])
    second = _broker([])  # 응답을 준비하지 않음 — 호출되면 AssertionError

    assert first.validate_account() is True
    assert first.account_inquiry_count == 1
    assert second.validate_account() is True
    # 프로세스 성공 캐시로 두 번째 인스턴스는 acctinfo 를 다시 조회하지 않습니다.
    assert second.account_inquiry_count == 0
    assert second._session.calls == []


def test_failure_is_not_cached_and_revalidates_on_next_call():
    broker = _broker([
        _ok([{"acct_no": "99999999999", "acct_type": "03"}]),
        _ok([{"acct_no": "12345678901", "acct_type": "03"}]),
    ])

    with pytest.raises(AccountFaultError) as excinfo:
        broker.validate_account()
    assert excinfo.value.reason == "new_account_mismatch"
    assert broker.account_inquiry_count == 1

    # 실패는 프로세스 캐시에 남지 않으므로 다음 호출은 다시 검증합니다.
    assert broker.validate_account() is True
    assert broker.account_inquiry_count == 2
    assert len(broker._session.calls) == 2


# ── 1b. 성공 캐시 identity 바인딩 (P1) ──────────────────────────────

def test_same_identity_multi_instance_reuses_success_without_inquiry():
    first = _broker([_ok([{"acct_no": "12345678901", "acct_type": "03"}])])
    second = _broker([])

    assert adapter_mod._account_validation_key(first) == adapter_mod._account_validation_key(
        second
    )
    assert first.validate_account() is True
    assert second.validate_account() is True

    # 논리적 사전검증 1회 / transport 계좌 조회 1회만 발생합니다.
    assert first.account_inquiry_count == 1
    assert second.account_inquiry_count == 0
    assert len(first._session.calls) == 1
    assert second._session.calls == []


def test_same_account_different_app_key_revalidates():
    first = _broker([_ok([{"acct_no": "12345678901", "acct_type": "03"}])])
    second = _broker(
        [_ok([{"acct_no": "12345678901", "acct_type": "03"}])],
        app_key="TEST_APP_KEY_BETA",
    )

    assert adapter_mod._account_validation_key(first) != adapter_mod._account_validation_key(
        second
    )
    assert first.validate_account() is True
    assert second.validate_account() is True
    assert second.account_inquiry_count == 1
    assert len(second._session.calls) == 1


def test_same_instance_identity_change_revalidates():
    broker = _broker([
        _ok([{"acct_no": "12345678901", "acct_type": "03"}]),
        _ok([{"acct_no": "12345678901", "acct_type": "03"}]),
    ])

    assert broker.validate_account() is True
    assert broker.account_inquiry_count == 1

    # 같은 인스턴스라도 자격증명 identity 가 바뀌면 인스턴스 메모이즈를 재사용하지 않습니다.
    broker._app_key = "TEST_APP_KEY_ROTATED"
    assert broker.validate_account() is True
    assert broker.account_inquiry_count == 2
    assert len(broker._session.calls) == 2


def test_same_account_different_app_secret_revalidates():
    first = _broker([_ok([{"acct_no": "12345678901", "acct_type": "03"}])])
    second = _broker(
        [_ok([{"acct_no": "12345678901", "acct_type": "03"}])],
        app_secret="TEST_APP_SECRET_BETA",
    )

    assert adapter_mod._account_validation_key(first) != adapter_mod._account_validation_key(
        second
    )
    assert first.validate_account() is True
    assert second.validate_account() is True
    assert second.account_inquiry_count == 1
    assert len(second._session.calls) == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"domain": "https://moapi-other.nhplug.com:8443"},
        {"live_domain": "https://auth-other.nhplug.com:8443"},
    ],
    ids=["inquiry-endpoint", "auth-endpoint"],
)
def test_same_account_different_endpoint_revalidates(overrides):
    first = _broker([_ok([{"acct_no": "12345678901", "acct_type": "03"}])])
    second = _broker(
        [_ok([{"acct_no": "12345678901", "acct_type": "03"}])],
        **overrides,
    )

    assert adapter_mod._account_validation_key(first) != adapter_mod._account_validation_key(
        second
    )
    assert first.validate_account() is True
    assert second.validate_account() is True
    assert second.account_inquiry_count == 1
    assert len(second._session.calls) == 1


def test_identity_fingerprint_does_not_store_raw_credentials():
    broker = _broker(
        [],
        app_key="APP_KEY_SHOULD_NOT_APPEAR",
        app_secret="APP_SECRET_SHOULD_NOT_APPEAR",
    )
    key_text = repr(adapter_mod._account_validation_key(broker))
    assert "APP_KEY_SHOULD_NOT_APPEAR" not in key_text
    assert "APP_SECRET_SHOULD_NOT_APPEAR" not in key_text


def test_failed_validation_never_poisons_success_cache():
    failing = _broker([_ok([{"acct_no": "99999999999", "acct_type": "03"}])])
    succeeding = _broker([_ok([{"acct_no": "12345678901", "acct_type": "03"}])])

    with pytest.raises(AccountFaultError):
        failing.validate_account()
    assert adapter_mod._ACCOUNT_VALIDATION_OK == set()

    # 실패한 identity 는 캐시에 없으므로 같은 identity 의 다음 인스턴스는 반드시 조회합니다.
    assert succeeding.validate_account() is True
    assert succeeding.account_inquiry_count == 1
    assert len(succeeding._session.calls) == 1

    # 성공한 뒤에만 같은 identity 재사용이 가능합니다.
    cached = _broker([])
    assert cached.validate_account() is True
    assert cached.account_inquiry_count == 0
    assert cached._session.calls == []


# ── 2. fail-closed 사유 구분 ─────────────────────────────────────────

def test_real_only_list_fails_with_type_mismatch():
    broker = _broker([_ok([{"acct_no": "12345678901", "acct_type": "01"}])])
    with pytest.raises(AccountFaultError) as excinfo:
        broker.validate_account()
    error = excinfo.value
    assert error.reason == "type_mismatch"
    assert error.retryable is False
    assert "계좌" in str(error)


def test_real_mode_keeps_existing_classification_and_precheck_noop():
    # Real 은 계좌 오류 전용 분류/사전검증 대상이 아닙니다 (기존 BrokerError 유지).
    broker = _broker([
        _HTTPResp(
            {
                "message": {
                    "msg_code": "IGW40018",
                    "usr_msg": "토큰정보에 발급된 계좌정보가 존재하지 않습니다.",
                }
            },
            status=400,
        )
    ])
    broker._mode = "real"
    with pytest.raises(BrokerError) as excinfo:
        broker._request_with_rate_retry("/x", {}, "SECRET_TOKEN")
    assert not isinstance(excinfo.value, AccountFaultError)

    no_api = _broker([])
    no_api._mode = "real"
    assert no_api.validate_account() is True
    assert no_api._session.calls == []
    assert no_api.account_inquiry_count == 0


def test_new_account_mismatch_is_distinct_from_not_registered():
    broker = _broker(
        [_ok([{"acct_no": "99999999999", "acct_type": "03"}])],
        account="12345678901",
    )
    with pytest.raises(AccountFaultError) as mismatch:
        broker.validate_account()
    assert mismatch.value.reason == "new_account_mismatch"

    empty = _broker([_ok([])])
    with pytest.raises(AccountFaultError) as not_registered:
        empty.validate_account()
    assert not_registered.value.reason == "not_registered"
    assert mismatch.value.reason != not_registered.value.reason


def test_malformed_envelope_fails_closed():
    broker = _broker([_HTTPResp({"rsp_cd": "00000"}, status=200)])
    with pytest.raises(AccountFaultError) as excinfo:
        broker.validate_account()
    assert excinfo.value.reason == "malformed"


# ── 3. 오류 봉투 분류: HTTP 400 / HTTP 200 message / rsp / sibling ─────

def test_http_400_igw40018_is_account_fault_not_expired():
    broker = _broker([
        _HTTPResp(
            {
                "message": {
                    "msg_code": "IGW40018",
                    "usr_msg": "토큰정보에 발급된 계좌정보가 존재하지 않습니다.",
                    "dvlp_msg": "계좌번호(act_no)를 확인해주세요.",
                }
            },
            status=400,
        )
    ])
    with pytest.raises(AccountFaultError) as excinfo:
        broker._request_with_rate_retry("/x", {}, "SECRET_TOKEN")
    error = excinfo.value
    assert error.code == "IGW40018"
    assert error.status == 400
    assert error.source == "message"
    assert error.reason == "unavailable"
    # IGW40018 은 계좌 확인 안내이지 만료가 아닙니다.
    assert error.expired is False
    assert "만료" not in str(error)


def test_http_200_message_envelope_account_sibling_is_classified():
    broker = _broker([
        _HTTPResp(
            {
                "message": {
                    "msg_code": "IGW40017",
                    "usr_msg": "계좌번호를 확인해주세요.",
                    "dvlp_msg": "",
                }
            },
            status=200,
        )
    ])
    with pytest.raises(AccountFaultError) as excinfo:
        broker._request_with_rate_retry("/x", {}, "SECRET_TOKEN")
    assert excinfo.value.reason == "unavailable"
    assert excinfo.value.source == "message"


def test_http_200_rsp_envelope_igw40018_is_classified():
    broker = _broker([
        _HTTPResp(
            {
                "rsp_cd": "IGW40018",
                "rsp_msg": "토큰정보에 발급된 계좌정보가 존재하지 않습니다.",
            },
            status=200,
        )
    ])
    with pytest.raises(AccountFaultError) as excinfo:
        broker._request_with_rate_retry("/x", {}, "SECRET_TOKEN")
    assert excinfo.value.code == "IGW40018"
    assert excinfo.value.source == "rsp_cd"


def test_place_order_does_not_downgrade_account_fault(monkeypatch):
    monkeypatch.setattr(adapter_mod.time, "sleep", lambda *_a, **_k: None)
    broker = _broker([
        _HTTPResp(
            {
                "message": {
                    "msg_code": "IGW40018",
                    "usr_msg": "계좌번호를 확인해주세요.",
                }
            },
            status=400,
        )
    ])
    with pytest.raises(AccountFaultError) as excinfo:
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
    error = excinfo.value
    assert not isinstance(error, OrderNotAcceptedError)
    assert not isinstance(error, OrderError)
    assert error.retryable is False


def test_auth_error_fails_closed_as_account_fault():
    broker = _broker([])

    def _raise_auth():
        raise adapter_mod.AuthError("auth failed")

    broker._get_token = _raise_auth
    broker._get_token_snapshot = _raise_auth
    with pytest.raises(AccountFaultError) as excinfo:
        broker.validate_account()
    assert excinfo.value.reason == "auth"


def test_network_error_fails_closed_as_transient(monkeypatch):
    monkeypatch.setattr(adapter_mod.time, "sleep", lambda *_a, **_k: None)
    broker = _broker([requests.exceptions.ConnectionError("boom")] * 4)
    with pytest.raises(AccountFaultError) as excinfo:
        broker.validate_account()
    assert excinfo.value.reason == "transient_network"


def test_network_retry_log_and_final_traceback_do_not_leak_secret(monkeypatch, capsys):
    monkeypatch.setattr(adapter_mod.time, "sleep", lambda *_a, **_k: None)
    secret = "SECRET_NETWORK_TOKEN_VALUE"
    raw_error = requests.exceptions.ConnectionError(
        f"failed https://api.nhplug.com:8443/secret?token={secret}"
    )
    broker = _broker([raw_error] * 4)

    with pytest.raises(requests.exceptions.ConnectionError) as excinfo:
        broker._request_with_rate_retry("/x", {"token": secret}, secret)

    out = capsys.readouterr().out
    tb_text = "".join(traceback.format_exception(excinfo.value))
    for leaked in (secret, "api.nhplug.com", "token="):
        assert leaked not in out
        assert leaked not in str(excinfo.value)
        assert leaked not in tb_text
    assert "타임아웃/연결 오류" in out
    # 재시도 횟수/조건은 그대로: 최초 1회 + 3회 재시도.
    assert len(broker._session.calls) == 4


def test_logical_precheck_count_is_distinct_from_transport_retries(monkeypatch):
    """논리 사전검증 횟수(1)와 네트워크 재시도 transport 횟수(4)를 구분합니다."""
    monkeypatch.setattr(adapter_mod.time, "sleep", lambda *_a, **_k: None)
    broker = _broker([requests.exceptions.ConnectionError("boom")] * 4)

    with pytest.raises(AccountFaultError) as excinfo:
        broker.validate_account()

    assert excinfo.value.reason == "transient_network"
    # 동일 identity 의 논리 사전검증은 1회, transport 재시도는 기존대로 총 4회입니다.
    assert broker.account_inquiry_count == 1
    assert len(broker._session.calls) == 4


def test_order_network_error_is_sanitized_without_retry(monkeypatch):
    monkeypatch.setattr(adapter_mod.time, "sleep", lambda *_a, **_k: None)
    secret = "SECRET_ORDER_TOKEN"
    broker = _broker([
        requests.exceptions.Timeout(f"timeout https://api.nhplug.com?token={secret}")
    ])

    with pytest.raises(requests.exceptions.Timeout) as excinfo:
        broker._request_with_rate_retry("/x", {}, secret, retry_network=False)

    text = str(excinfo.value)
    tb_text = "".join(traceback.format_exception(excinfo.value))
    assert secret not in text and secret not in tb_text
    assert "api.nhplug.com" not in text and "api.nhplug.com" not in tb_text
    # 주문 경로는 재시도하지 않습니다 (기존 조건 불변).
    assert len(broker._session.calls) == 1


def test_shared_token_consumer_blocks_without_leaking_secret(monkeypatch, capsys):
    """공유 토큰 Consumer 차단 시 원문 URL/토큰을 로그·예외에 남기지 않습니다."""
    from broker.nhplug import auth as nhplug_auth
    from broker.nhplug.shared_token import SharedStateError

    secret = "SECRET_AUTH_TOKEN_VALUE"

    class _DenyStore:
        def read(self):
            raise SharedStateError(f"failed https://api.nhplug.com:8443/oauth2/token?token={secret}")

    consumer = nhplug_auth.SharedTokenConsumer("appkey", "appsecret", store=_DenyStore())
    with pytest.raises(nhplug_auth.AuthError) as excinfo:
        nhplug_auth.get_access_token(
            "https://api.nhplug.com:8443", "appkey", "appsecret", consumer=consumer
        )

    out = capsys.readouterr().out
    tb_text = "".join(traceback.format_exception(excinfo.value))
    for leaked in (secret, "api.nhplug.com", "token="):
        assert leaked not in out
        assert leaked not in str(excinfo.value)
        assert leaked not in tb_text


# ── 4. 마스킹: 계좌/토큰/URL/원문 body 미노출 ─────────────────────────

def test_account_token_and_url_are_not_exposed(capsys):
    secret_account = "12345678901"
    secret_token = "SECRET_TOKEN_VALUE"
    broker = _broker([
        _HTTPResp(
            {
                "message": {
                    "msg_code": "IGW40018",
                    "usr_msg": (
                        f"계좌 {secret_account} "
                        "https://api.nhplug.com:8443/secret?token=LEAKED_QUERY "
                        f"token={secret_token}"
                    ),
                }
            },
            status=400,
        )
    ])
    with pytest.raises(AccountFaultError) as excinfo:
        broker._request_with_rate_retry("/x", {"secret": secret_token}, secret_token)
    error = excinfo.value
    text = str(error)
    out = capsys.readouterr().out
    # 예외 체인(__context__/__cause__)까지 포함해 검사합니다.
    tb_text = "".join(traceback.format_exception(error))

    for leaked in (secret_account, secret_token, "LEAKED_QUERY", "https://api.nhplug.com"):
        assert leaked not in text
        assert leaked not in out
        assert leaked not in tb_text
    assert "IGW40018" in text


# ── 5. 파이프라인: 계좌 보류 + 주문 0 + state 미저장 + 알림 1회 ─────────

def _base_state():
    return {
        "T": 2.0,
        "last_updated": "2026-10-20T11:14:03+00:00",
        "cycle_start_date": "",
        "effective_seed": 0.0,
        "net_invested": 500.0,
        "net_invested_status": "valid",
        "last_processed_ordno": "",
        "additional_loc_odno": [],
        "orders_meta": {},
        "balance_mismatch": {},
        "state_version": "v2",
        "close_prices": [],
        "reverse_mode": {},
        "pending_order_intent": None,
        "pending_order_batch": None,
        "position_qty": 10,
        "sell_t_effects": {},
        "last_settlement_id": "run-test",
        "last_settlement_evidence": "",
        "settled_session": "2026-10-23",
        "execution_session": "2026-10-26",
    }


def _symbol_config(symbol="TQQQ"):
    return {
        "symbol": symbol,
        "exchange": "NAS",
        "splits": 20,
        "symbol_type": symbol,
        "seed": 8000.0,
        "additional_loc_levels": 3,
    }


@pytest.fixture
def pipeline_io(monkeypatch, tmp_path):
    loaded = {}
    saved = []
    notifications = []

    monkeypatch.setenv("TQQQ_SEED", "8000")
    monkeypatch.setenv("SOXL_SEED", "8000")
    import pipeline
    import trading_bot

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUN_ID", "run-nhplug-account-guard")
    monkeypatch.setenv("RUN_PHASE", "EXECUTE")
    monkeypatch.setenv("RUN_LOCK_PATH", str(tmp_path / ".run.lock"))
    monkeypatch.delenv("RUN_LOCK_HELD", raising=False)
    monkeypatch.delenv("RUN_LOCK_FD", raising=False)
    monkeypatch.setenv("APPROVALS_DIR", str(tmp_path / "approvals"))
    monkeypatch.setenv("PLAN_DIR", str(tmp_path / "plans"))
    monkeypatch.setattr(trading_bot, "load_state", lambda symbol: loaded[symbol])
    monkeypatch.setattr(
        trading_bot, "save_state", lambda symbol, state: saved.append(deepcopy(state))
    )
    monkeypatch.setattr(
        trading_bot, "notify", lambda message, urgent=False: notifications.append(message)
    )
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "LIVE")
    monkeypatch.setattr(trading_bot, "BROKER_MODE", "demo")
    monkeypatch.setattr(trading_bot, "BROKER", "nhplug")
    trading_bot._reset_account_fault_alarm_for_tests()
    return {
        "pipeline": pipeline,
        "trading_bot": trading_bot,
        "saved": saved,
        "notifications": notifications,
        "load": lambda symbol, state: loaded.__setitem__(symbol, state),
    }


def test_pipeline_account_fault_halts_without_orders_or_state_save(
    monkeypatch, pipeline_io, capsys
):
    fixed = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: fixed)

    nhplug = _broker([
        _HTTPResp(
            {
                "message": {
                    "msg_code": "IGW40018",
                    "usr_msg": "계좌번호를 확인해주세요.",
                }
            },
            status=400,
        )
    ])

    broker = type("BrokerStub", (), {})()
    broker.name = "nhplug"
    broker.is_trading_day = lambda: True
    broker.get_order_history = lambda *a, **k: nhplug.get_order_history(*a, **k)
    broker.get_balance = lambda *a, **k: Balance(quantity=10, avg_price=50.0)
    broker.get_purchase_amount = lambda *a, **k: PurchaseAmount(orderable_cash=10000.0)
    broker.exchange_code = lambda *a, **k: "200"
    broker.place_order = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("계좌 오류에서 주문이 호출되면 안 됩니다")
    )
    broker.supports_open_orders_query = False

    pipeline_io["load"]("TQQQ", _base_state())
    settled = pipeline_io["pipeline"].settle_positions(
        ReadOnlyBroker(broker),
        _symbol_config(),
        now=fixed,
    )

    out = capsys.readouterr().out
    assert settled.halt_reason == "account_unavailable"
    assert settled.halt_reason != "history_unavailable"
    assert pipeline_io["saved"] == []
    assert len(pipeline_io["notifications"]) == 1
    assert "IGW40018" in pipeline_io["notifications"][0]
    assert "계좌" in pipeline_io["notifications"][0]
    assert "12345678901" not in pipeline_io["notifications"][0]
    assert "SECRET_TOKEN" not in pipeline_io["notifications"][0]
    assert "[보류]" in out


def test_account_alarm_is_deduplicated_across_symbols_and_phases(
    monkeypatch, pipeline_io
):
    fixed = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: fixed)

    def _fault_broker():
        nhplug = _broker([
            _HTTPResp(
                {"message": {"msg_code": "IGW40018", "usr_msg": "계좌번호 확인"}},
                status=400,
            )
        ])
        broker = type("BrokerStub", (), {})()
        broker.name = "nhplug"
        broker.is_trading_day = lambda: True
        broker.get_order_history = lambda *a, **k: nhplug.get_order_history(*a, **k)
        broker.get_balance = lambda *a, **k: Balance(quantity=10, avg_price=50.0)
        broker.get_purchase_amount = lambda *a, **k: PurchaseAmount(orderable_cash=10000.0)
        broker.exchange_code = lambda *a, **k: "200"
        broker.supports_open_orders_query = False
        return broker

    for symbol in ("TQQQ", "SOXL"):
        pipeline_io["load"](symbol, _base_state())
        settled = pipeline_io["pipeline"].settle_positions(
            ReadOnlyBroker(_fault_broker()),
            _symbol_config(symbol),
            now=fixed,
        )
        assert settled.halt_reason == "account_unavailable"

    assert len(pipeline_io["notifications"]) == 1


def test_alarm_failure_does_not_bypass_fail_closed(monkeypatch):
    monkeypatch.setenv("TQQQ_SEED", "8000")
    monkeypatch.setenv("SOXL_SEED", "8000")
    import trading_bot

    trading_bot._reset_account_fault_alarm_for_tests()

    def _notify_fails(*_args, **_kwargs):
        raise RuntimeError("telegram down")

    monkeypatch.setattr(trading_bot, "notify", _notify_fails)
    error = AccountFaultError("계좌 오류", code="IGW40018", reason="unavailable")

    # 알림 실패는 예외를 밖으로 던지지 않지만, 가드는 세워져 재발송도 없습니다.
    assert trading_bot.notify_account_fault_once(error) is True
    assert trading_bot.notify_account_fault_once(error) is False


# ── 6. 범위 제한: NHPlug Demo LIVE 에서만 사전검증 ─────────────────────

class _ValidateSpy:
    def __init__(self):
        self.calls = 0

    def validate_account(self):
        self.calls += 1
        return True


def test_precheck_only_runs_for_nhplug_demo_live(monkeypatch):
    import trading_bot

    spy = _ValidateSpy()
    cases = [
        ("nhplug", "demo", "LIVE", 1),
        ("nhplug", "demo", "DRY", 0),
        ("nhplug", "real", "LIVE", 0),
        ("kis", "demo", "LIVE", 0),
    ]
    for broker_name, broker_mode, trade_mode, expected in cases:
        monkeypatch.setattr(trading_bot, "BROKER", broker_name)
        monkeypatch.setattr(trading_bot, "BROKER_MODE", broker_mode)
        monkeypatch.setattr(trading_bot, "TRADE_MODE", trade_mode)
        before = spy.calls
        trading_bot._assert_nhplug_demo_account_ready(spy)
        assert spy.calls - before == expected


# ── 7. P1-1: 계좌 오류는 실행 전체를 중단 (다음 종목 주문 0건) ──────────

class _PlanStub:
    def __init__(self, symbol):
        self.symbol = symbol


def test_preview_account_fault_aborts_remaining_symbols(monkeypatch, pipeline_io):
    """PREVIEW 계획 생성 중 계좌 오류 → 디스패처가 재전파해 다음 종목을 처리하지 않는다."""
    tb = pipeline_io["trading_bot"]
    monkeypatch.setattr(tb, "AUTO_EXECUTE", False)
    monkeypatch.setattr(
        tb, "SYMBOLS", [_symbol_config("TQQQ"), _symbol_config("SOXL")]
    )

    previewed = []
    ordered = []

    def _preview(symbol_config, broker, plans_dir):
        previewed.append(symbol_config["symbol"])
        raise AccountFaultError("계좌 오류", code="IGW40018", reason="unavailable")

    def _execute(approval_file, broker):
        ordered.append(approval_file)
        return {"failed": 0}

    monkeypatch.setattr(tb, "_preview_symbol_plan", _preview)
    monkeypatch.setattr(tb, "_execute_auto_approved_plan", _execute)

    with pytest.raises(AccountFaultError):
        tb._dispatch_pipeline_phase("PREVIEW", type("BrokerStub", (), {})())

    assert previewed == ["TQQQ"], "첫 종목 오류 뒤 두 번째 종목 계획을 만들면 안 됩니다"
    assert ordered == [], "두 번째 종목 주문이 실행되면 안 됩니다"
    assert len(pipeline_io["notifications"]) == 1


def test_preview_auto_execute_account_fault_aborts_remaining_symbols(
    monkeypatch, pipeline_io
):
    """AUTO_EXECUTE 중 계좌 오류 → 디스패처가 재전파해 다음 종목 주문을 막는다."""
    tb = pipeline_io["trading_bot"]
    monkeypatch.setattr(tb, "AUTO_EXECUTE", True)
    monkeypatch.setattr(
        tb, "SYMBOLS", [_symbol_config("TQQQ"), _symbol_config("SOXL")]
    )

    previewed = []
    executed = []
    ordered = []

    def _preview(symbol_config, broker, plans_dir):
        symbol = symbol_config["symbol"]
        previewed.append(symbol)
        return _PlanStub(symbol), f"{symbol}.approval"

    def _execute(approval_file, broker):
        executed.append(approval_file)
        if approval_file.startswith("TQQQ"):
            raise AccountFaultError(
                "계좌 오류", code="IGW40018", reason="unavailable"
            )
        ordered.append(approval_file)
        return {"failed": 0}

    monkeypatch.setattr(tb, "_preview_symbol_plan", _preview)
    monkeypatch.setattr(tb, "_execute_auto_approved_plan", _execute)

    with pytest.raises(AccountFaultError):
        tb._dispatch_pipeline_phase("PREVIEW", type("BrokerStub", (), {})())

    assert previewed == ["TQQQ"]
    assert executed == ["TQQQ.approval"]
    assert ordered == [], "두 번째 종목 주문이 실행되면 안 됩니다"
    assert len(pipeline_io["notifications"]) == 1


# ── 8. P2(c): VERIFY 사전검증 실패는 기존 경로로 누락 없이 전파 ─────────

def test_verify_account_fault_propagates_before_verify_reads(monkeypatch, tmp_path):
    """VERIFY 전용 urgent 는 후속 과제 — 현재도 예외가 전파되어 exit≠0 으로 실패한다."""
    import trading_bot

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "LIVE")
    monkeypatch.setattr(trading_bot, "BROKER", "nhplug")
    monkeypatch.setattr(trading_bot, "BROKER_MODE", "demo")
    monkeypatch.setenv("RUN_PHASE", "VERIFY")
    monkeypatch.setenv("RUN_ID", "run-verify-precheck")
    monkeypatch.setenv("RUN_LOCK_PATH", str(tmp_path / ".run.lock"))
    monkeypatch.delenv("RUN_LOCK_HELD", raising=False)
    monkeypatch.delenv("RUN_LOCK_FD", raising=False)
    for name in (
        "STATE_DIAGNOSTIC_ONLY",
        "STATE_REPAIR_ONLY",
        "STATE_CLEAR_FENCE_ONLY",
        "STATE_REVERSE_AUDIT_ONLY",
        "STATE_REVERSE_RECONCILE_ONLY",
        "STATE_NET_INVESTED_REPAIR_ONLY",
        "STATE_ASSUME_REVERSE_EXPIRY_ONLY",
        "STATE_SET_CYCLE_START_ONLY",
    ):
        monkeypatch.setattr(trading_bot, name, False)

    class _VerifyBroker:
        def __init__(self):
            self.closed = False

        def validate_account(self):
            raise AccountFaultError(
                "계좌 오류", code="IGW40018", reason="unavailable"
            )

        def close(self):
            self.closed = True

    broker = _VerifyBroker()
    monkeypatch.setattr(trading_bot, "create_broker", lambda: broker)
    verify_calls = []
    monkeypatch.setattr(
        trading_bot,
        "_run_verify_phase",
        lambda broker=None: verify_calls.append(broker) or 0,
    )
    state_reads = []
    monkeypatch.setattr(
        trading_bot, "load_state", lambda symbol: state_reads.append(symbol) or {}
    )

    with pytest.raises(AccountFaultError):
        trading_bot._main_locked()

    assert verify_calls == [], "사전검증 실패 시 VERIFY 본문을 실행하면 안 됩니다"
    assert state_reads == [], "사전검증 실패 시 state/근거를 읽으면 안 됩니다"
    assert broker.closed is True
