"""NH-P3-H3-ATB: NHPlug IGW42903 로컬 fence 및 주문 UNKNOWN 계약 검증.

- 실제 관측 코드 IGW42903만 명시 처리 (미확인 코드는 fail-closed 유지)
- IGW42903 로컬 APP fence = TBK H1 익일 07:30 KST, 일반 HTTP429와 구분
- 로컬 fence는 공유 상태에 게시되지 않으며 분산 Consumer/Issuer로 자동 전달되지 않음
- 주문 전송 전 차단(OrderNotAcceptedError) vs 전송 후 불확실 응답(OrderError/UNKNOWN)
"""
import copy
import json
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import requests

import broker.nhplug.adapter as adapter_mod
from broker.base import AuthError, BrokerError, OrderError, OrderNotAcceptedError
from broker.nhplug.adapter import (
    NHPlugBroker,
    NHPlugQuotaError,
    _kst_next_day_at,
)
from broker.nhplug.shared_token import (
    LIVE_DOMAIN,
    READER_USER,
    ConsumerStateStore,
    SharedTokenConsumer,
    credential_digest,
    decode,
)

APP_KEY = "a" * 32
APP_SECRET = "b" * 32
CRED = credential_digest(APP_KEY, APP_SECRET)
GEN1 = "1" * 32
KST = ZoneInfo("Asia/Seoul")


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None):
        self.status_code = status_code
        self._body = body if body is not None else {"message": {"msg_code": "00000"}}
        self.headers = headers or {}
        self.text = ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(f"HTTP {self.status_code}")

    def json(self):
        return self._body


class MemoryStore:
    """SFTP 없이 동일 v3 계약을 구현하는 읽기 전용 저장소."""

    def __init__(self, state, credential=CRED):
        self.state = copy.deepcopy(state)
        self.credential = credential
        self.reads = 0

    def read(self):
        self.reads += 1
        return decode(json.dumps(self.state).encode(), self.credential)

    def external_publish(self, state):
        self.state = decode(json.dumps(state).encode(), self.credential)


class FakeSession:
    """독립 발급 POST 와 /oauth2/token 경로를 원천 차단하는 가짜 세션."""

    def __init__(self, responder):
        self.responder = responder
        self.calls = []

    def request(self, method, path, token, json_body=None, extra_headers=None, domain=None):
        self.calls.append({
            "method": method, "path": path, "token": token,
            "body": json_body, "domain": domain,
        })
        return self.responder(len(self.calls), token)

    def post(self, *args, **kwargs):
        raise AssertionError("독립 토큰 발급 POST 금지")

    def close(self):
        pass


def valid_state(*, token="tok-1", generation=GEN1, exp=None, invalid=False,
                status="ready", attempted_at=1000.0, blocked_until=0,
                credential=CRED):
    return {
        "version": 3, "credential": credential, "token": token,
        "generation": generation, "exp": time.time() + 3600 if exp is None else exp,
        "invalid": invalid, "issue_not_before": 0, "blocked_until": blocked_until,
        "issuance_status": status, "issuance_attempted_at": attempted_at,
    }


@pytest.fixture
def consumer(tmp_path, monkeypatch):
    store = MemoryStore(valid_state())
    c = SharedTokenConsumer(APP_KEY, APP_SECRET, store=store, config_root=str(tmp_path))
    monkeypatch.setattr(
        adapter_mod, "get_token_snapshot",
        lambda domain, key, secret, *, consumer=None: c.get_snapshot(),
    )
    return c, store


def make_broker(responder, consumer_obj):
    broker = NHPlugBroker.__new__(NHPlugBroker)
    broker._mode = "demo"
    broker._domain = "https://moapi.nhplug.com:8443"
    broker._live_domain = LIVE_DOMAIN
    broker._app_key = APP_KEY
    broker._app_secret = APP_SECRET
    broker._account_no = "12345678901"
    broker._acct_type = "03"
    broker._rate_limit_wait = 0
    broker._token_consumer = consumer_obj
    broker._session = FakeSession(responder)
    return broker


def local_fence(consumer_obj):
    with consumer_obj._locked() as dfd:
        return consumer_obj._read_local(dfd)


def _assert_no_issuance(broker, store):
    assert store.reads >= 1
    assert all(call["path"] != "/oauth2/token" for call in broker._session.calls)


def _expected_next_day_0730():
    now = time.time()
    day = datetime.fromtimestamp(now, KST).date() + timedelta(days=1)
    return datetime.combine(day, datetime.min.time().replace(hour=7, minute=30), tzinfo=KST).timestamp()


# ------------------------------------------------------------------
# 1. IGW42903 명시 차단 + 익일 07:30 KST 로컬 fence
# ------------------------------------------------------------------

class TestObservedQuotaSignal:
    @pytest.mark.parametrize("response", [
        pytest.param(
            FakeResponse(200, {"message": {"msg_code": "IGW42903", "usr_msg": "호출 한도 초과"}}),
            id="http200-message-code",
        ),
        pytest.param(
            FakeResponse(200, {"message": {"msg_code": "E-LIMIT", "usr_msg": "IGW42903 호출 한도"}}),
            id="http200-message-text",
        ),
        pytest.param(
            FakeResponse(200, {"rsp_cd": "IGW42903", "rsp_msg": "호출 한도 초과"}),
            id="http200-rsp-cd-code",
        ),
        pytest.param(
            FakeResponse(200, {"rsp_cd": "14580", "rsp_msg": "IGW42903 호출 한도"}),
            id="http200-rsp-cd-text",
        ),
        pytest.param(
            FakeResponse(429, {"rsp_cd": "IGW42903", "rsp_msg": "호출 한도 초과"}),
            id="http429-rsp-envelope",
        ),
        pytest.param(
            FakeResponse(429, {"message": {"msg_code": "IGW42903", "usr_msg": "호출 한도 초과"}}),
            id="http429-message-envelope",
        ),
        pytest.param(
            FakeResponse(400, {"message": {"msg_code": "IGW42903", "usr_msg": "호출 한도 초과"}}),
            id="http400-message-envelope",
        ),
        pytest.param(
            FakeResponse(400, {"error": {"code": "IGW42903", "message": "호출 한도 초과"}}),
            id="http400-error-envelope",
        ),
        pytest.param(
            FakeResponse(500, {"rsp_cd": "IGW42903", "rsp_msg": "호출 한도 초과"}),
            id="http500-rsp-envelope",
        ),
    ])
    def test_igw42903_sets_next_day_0730_local_fence(self, consumer, response):
        c, store = consumer
        broker = make_broker(lambda n, t: response, c)
        shared_before = copy.deepcopy(store.state)

        with pytest.raises(AuthError, match="IGW42903"):
            broker.get_stock_price("TQQQ", "NAS")

        # 읽기 전용 경로지만 재시도/재요청 없음
        assert len(broker._session.calls) == 1
        _assert_no_issuance(broker, store)

        # TBK H1 정합: 익일 07:30 KST까지 로컬 fence
        expected = _expected_next_day_0730()
        assert abs(local_fence(c)["blocked_until"] - expected) < 5

        # 로컬 fence는 공유 상태에 게시되지 않음 (분산 전달 없음)
        assert store.state == shared_before

        # 후속 요청은 세션 호출 전 차단
        broker._session.responder = lambda n, t: FakeResponse()
        with pytest.raises(AuthError):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 1

    def test_retry_after_longer_than_next_day_0730_is_honored(self, consumer):
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(
                429, {"rsp_cd": "IGW42903"}, {"Retry-After": str(86400 * 3)}
            ),
            c,
        )
        before = time.time()
        with pytest.raises(AuthError, match="IGW42903"):
            broker.get_stock_price("TQQQ", "NAS")
        assert local_fence(c)["blocked_until"] >= before + 86400 * 3 - 5

    def test_quota_exception_class_preserved(self, consumer):
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(200, {"rsp_cd": "IGW42903", "rsp_msg": "호출 한도"}), c
        )
        with pytest.raises(NHPlugQuotaError):
            broker._request_once("/gbstock/quote/v1/current", {}, "tok")
        assert not hasattr(adapter_mod, "NHPlugIssuanceLimitError")

    def test_local_fence_is_not_distributed_to_shared_state(self, tmp_path):
        """Reader는 읽기 전용: 로컬 fence를 SFTP 공유 상태에 쓸 수 없다."""
        store = ConsumerStateStore(
            host="sftp.invalid", port=22, user=READER_USER,
            key=str(tmp_path / "key"), known_hosts=str(tmp_path / "known_hosts"),
            scope="a" * 64, credential=CRED,
        )
        assert not hasattr(store, "publish")
        assert not hasattr(store, "write")
        assert not hasattr(store, "delete")


# ------------------------------------------------------------------
# 2. 일반 HTTP429 / 미확인 오류 구분 (Fail-closed 유지)
# ------------------------------------------------------------------

class TestGenericAndUnconfirmedErrors:
    def test_plain_http_429_retries_then_succeeds(self, consumer):
        c, store = consumer
        responses = [
            FakeResponse(429),
            FakeResponse(200, {"Output_0": {"trdprc": "50.0", "open_prc": "49.0"}}),
        ]
        broker = make_broker(lambda n, t: responses[n - 1], c)
        price = broker.get_stock_price("TQQQ", "NAS")
        assert price.last == 50.0
        assert len(broker._session.calls) == 2
        # 일반 429 는 IGW42903 quota fence 대상이 아님
        assert local_fence(c)["blocked_until"] == 0

    def test_plain_http_429_exhausts_four_calls_then_broker_error(self, consumer):
        c, store = consumer
        broker = make_broker(lambda n, t: FakeResponse(429), c)
        with pytest.raises(BrokerError) as excinfo:
            broker._request_once("/x", {}, "tok")
        assert len(broker._session.calls) == 4
        assert "재시도 초과" in str(excinfo.value)
        assert local_fence(c)["blocked_until"] == 0

    @pytest.mark.parametrize("code,message", [
        ("IGW42903", "호출 한도 초과"),
        ("X", "IGW42903 호출 한도"),
    ])
    def test_quota_signal_never_treated_as_generic_rate_limit(self, code, message):
        assert NHPlugBroker._is_rate_limit_error(code, message) is False

    @pytest.mark.parametrize("code,message", [
        ("RATE_LIMIT", "초당 호출 제한"),
        ("X", "호출 제한 초과"),
    ])
    def test_generic_rate_limit_still_detected(self, code, message):
        assert NHPlugBroker._is_rate_limit_error(code, message) is True

    def test_unconfirmed_error_code_stays_fail_closed(self, consumer):
        """미확인 코드는 임의 재시도·자체 발급 없이 fail-closed 거부."""
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(200, {"message": {"msg_code": "IGW99999", "usr_msg": "미확인 오류"}}),
            c,
        )
        with pytest.raises(BrokerError, match="IGW99999"):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 1
        _assert_no_issuance(broker, store)


# ------------------------------------------------------------------
# 3. 주문: 전송 전 차단(미접수 확정) vs 전송 후 불확실(UNKNOWN, 재전송 금지)
# ------------------------------------------------------------------

@pytest.mark.parametrize("failure", [
    pytest.param(
        lambda: FakeResponse(200, {"message": {"msg_code": "IGW42903", "usr_msg": "호출 한도"}}),
        id="call-quota-message",
    ),
    pytest.param(
        lambda: FakeResponse(200, {"rsp_cd": "IGW42903", "rsp_msg": "호출 한도"}),
        id="call-quota-rsp",
    ),
    pytest.param(
        lambda: FakeResponse(429, {"rsp_cd": "IGW42903"}, {"Retry-After": "1200"}),
        id="call-quota-http429",
    ),
])
def test_post_send_igw42903_stays_unknown_and_never_resends(consumer, monkeypatch, failure):
    """전송 후 IGW42903은 미접수 근거가 없으므로 UNKNOWN(OrderError) 유지."""
    c, store = consumer
    monkeypatch.setattr(
        requests, "post",
        lambda *a, **k: pytest.fail("독립 토큰 발급(/oauth2/token) 금지"),
    )
    broker = make_broker(lambda n, t: failure(), c)

    with pytest.raises(OrderError) as excinfo:
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

    assert not isinstance(excinfo.value, OrderNotAcceptedError)
    assert len(broker._session.calls) == 1
    assert broker._session.calls[0]["path"] == "/gbstock/order/v1/buy"
    _assert_no_issuance(broker, store)
    assert abs(local_fence(c)["blocked_until"] - _expected_next_day_0730()) < 5


def test_post_send_auth_recovery_failure_stays_unknown(consumer):
    """전송 후 인증 복구 실패(AuthError)도 UNKNOWN 유지, 재전송 금지."""
    c, store = consumer
    broker = make_broker(
        lambda n, t: FakeResponse(401, {"message": {"msg_code": "IGW40043"}}), c
    )
    with pytest.raises(OrderError) as excinfo:
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
    assert not isinstance(excinfo.value, OrderNotAcceptedError)
    assert len(broker._session.calls) == 1


def test_pre_send_shared_block_is_order_not_accepted(consumer):
    """전송 전 공유 상태 차단만 미접수 확정(OrderNotAcceptedError)."""
    c, store = consumer
    store.external_publish(valid_state(blocked_until=time.time() + 600))
    broker = make_broker(lambda n, t: FakeResponse(), c)
    with pytest.raises(OrderNotAcceptedError):
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
    assert len(broker._session.calls) == 0


def test_explicit_broker_rejection_remains_order_not_accepted(consumer):
    """명시적 브로커 거부 응답은 기존대로 미접수 확정."""
    c, store = consumer
    broker = make_broker(
        lambda n, t: FakeResponse(200, {"rsp_cd": "14580", "rsp_msg": "모의투자 장종료"}), c
    )
    with pytest.raises(OrderNotAcceptedError):
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
    assert len(broker._session.calls) == 1


@pytest.mark.parametrize("failure", [
    pytest.param(
        lambda: FakeResponse(200, {"message": {"msg_code": "IGW42903", "usr_msg": "호출 한도"}}),
        id="call-quota",
    ),
    pytest.param(
        lambda: FakeResponse(200, {"message": {"msg_code": "IGW99999", "usr_msg": "미확인 오류"}}),
        id="unconfirmed-error",
    ),
])
def test_read_only_path_never_retries_on_quota_or_unconfirmed(consumer, monkeypatch, failure):
    c, store = consumer
    monkeypatch.setattr(
        requests, "post",
        lambda *a, **k: pytest.fail("독립 토큰 발급(/oauth2/token) 금지"),
    )
    responses = [failure(), FakeResponse(200, {"Output_0": {"trdprc": "50.0"}})]
    broker = make_broker(lambda n, t: responses[min(n - 1, 1)], c)

    with pytest.raises((AuthError, BrokerError)):
        broker.get_stock_price("TQQQ", "NAS")

    assert len(broker._session.calls) == 1
    _assert_no_issuance(broker, store)
