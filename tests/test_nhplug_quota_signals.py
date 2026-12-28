"""NH-P3-H2 item 4: NHPlug quota 신호(IGW42903 / IGW402903) 오프라인 계약 검증.

NH 공식 지원 안내(2026-12-28):
- 토큰 유효 24시간, 만료 전 1회 재발급, 신규 발급 시 이전 토큰 무효화
- IGW402903 = 발급 한도 (다음 날 발급 권장)
- IGW42903 = 호출 한도 (call quota)

검증 범위:
- IGW402903 이 HTTP 200 message / rsp_cd / HTTP 429·4xx 봉투에서 모두 차단되는지
- IGW42903 기존 동작 유지, 일반 HTTP 429 재시도 계약 유지
- 두 신호 모두 로컬 blocked_until fence 설정 + 읽기 전용 재시도 없음
- 주문 자동 재전송 0회 (OrderNotAcceptedError), 독립 토큰 발급 0회
"""
import copy
import json
import time

import pytest
import requests

import broker.nhplug.adapter as adapter_mod
from broker.base import AuthError, BrokerError, OrderNotAcceptedError
from broker.nhplug.adapter import (
    NHPlugBroker,
    NHPlugIssuanceLimitError,
    NHPlugQuotaError,
)
from broker.nhplug.shared_token import (
    LIVE_DOMAIN,
    SharedTokenConsumer,
    credential_digest,
    decode,
)

APP_KEY = "a" * 32
APP_SECRET = "b" * 32
CRED = credential_digest(APP_KEY, APP_SECRET)
GEN1 = "1" * 32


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
    """Consumer 독립 발급 0회: 공유 상태 읽기만 하고 /oauth2/token 요청 없음."""
    assert store.reads >= 1
    assert all(call["path"] != "/oauth2/token" for call in broker._session.calls)


# ------------------------------------------------------------------
# 1. IGW402903 봉투별 차단 (HTTP 200 message / rsp_cd, HTTP 429/4xx)
# ------------------------------------------------------------------

class TestIssuanceLimitEnvelopes:
    @pytest.mark.parametrize("response", [
        pytest.param(
            FakeResponse(200, {"message": {"msg_code": "IGW402903", "usr_msg": "토큰 발급 한도 초과"}}),
            id="http200-message-code",
        ),
        pytest.param(
            FakeResponse(200, {"message": {"msg_code": "E-LIMIT", "usr_msg": "IGW402903 토큰 발급 한도"}}),
            id="http200-message-text",
        ),
        pytest.param(
            FakeResponse(200, {"rsp_cd": "IGW402903", "rsp_msg": "발급 한도 초과"}),
            id="http200-rsp-cd-code",
        ),
        pytest.param(
            FakeResponse(200, {"rsp_cd": "14580", "rsp_msg": "IGW402903 발급 한도"}),
            id="http200-rsp-cd-text",
        ),
        pytest.param(
            FakeResponse(429, {"rsp_cd": "IGW402903", "rsp_msg": "발급 한도 초과"}),
            id="http429-rsp-envelope",
        ),
        pytest.param(
            FakeResponse(429, {"message": {"msg_code": "IGW402903", "usr_msg": "발급 한도 초과"}}),
            id="http429-message-envelope",
        ),
        pytest.param(
            FakeResponse(400, {"message": {"msg_code": "IGW402903", "usr_msg": "발급 한도 초과"}}),
            id="http400-message-envelope",
        ),
        pytest.param(
            FakeResponse(400, {"error": {"code": "IGW402903", "message": "발급 한도 초과"}}),
            id="http400-error-envelope",
        ),
        pytest.param(
            FakeResponse(500, {"rsp_cd": "IGW402903", "rsp_msg": "발급 한도 초과"}),
            id="http500-rsp-envelope",
        ),
    ])
    def test_issuance_limit_blocks_once_with_local_fence(self, consumer, response):
        c, store = consumer
        broker = make_broker(lambda n, t: response, c)
        before = time.time()

        with pytest.raises(AuthError, match="IGW402903"):
            broker.get_stock_price("TQQQ", "NAS")

        # 읽기 전용 경로지만 재시도/재요청 없음
        assert len(broker._session.calls) == 1
        _assert_no_issuance(broker, store)

        # 로컬 APP/credential fence: 헤더 없으면 다음 날 발급 권장(24h) cooldown
        local = local_fence(c)
        assert local["blocked_until"] >= before + 86400 - 5
        assert local["blocked_until"] <= time.time() + 86400 + 60

        # 후속 요청은 세션 호출 전 차단
        broker._session.responder = lambda n, t: FakeResponse()
        with pytest.raises(AuthError):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 1

    def test_issuance_limit_honors_retry_after_header(self, consumer):
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(
                429,
                {"message": {"msg_code": "IGW402903", "usr_msg": "발급 한도 초과"}},
                {"Retry-After": "1200"},
            ),
            c,
        )
        before = time.time()
        with pytest.raises(AuthError, match="IGW402903"):
            broker.get_stock_price("TQQQ", "NAS")
        local = local_fence(c)
        assert local["blocked_until"] >= before + 1200 - 5
        assert local["blocked_until"] <= time.time() + 1200 + 60

    def test_issuance_limit_raises_distinct_exception_class(self, consumer):
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(
                200, {"message": {"msg_code": "IGW402903", "usr_msg": "발급 한도 초과"}}
            ),
            c,
        )
        with pytest.raises(NHPlugIssuanceLimitError) as excinfo:
            broker._request_once("/gbstock/quote/v1/current", {}, "tok")
        assert not isinstance(excinfo.value, NHPlugQuotaError)
        assert excinfo.value.retry_after == 86400
        assert len(broker._session.calls) == 1


# ------------------------------------------------------------------
# 2. IGW42903 기존 동작 유지
# ------------------------------------------------------------------

class TestCallQuotaSignalStillBlocks:
    @pytest.mark.parametrize("response", [
        pytest.param(
            FakeResponse(200, {"message": {"msg_code": "IGW42903", "usr_msg": "호출 한도 초과"}}),
            id="http200-message",
        ),
        pytest.param(
            FakeResponse(200, {"rsp_cd": "IGW42903", "rsp_msg": "호출 한도 초과"}),
            id="http200-rsp",
        ),
        pytest.param(
            FakeResponse(429, {"rsp_cd": "IGW42903"}, {"Retry-After": "1200"}),
            id="http429-rsp",
        ),
        pytest.param(
            FakeResponse(400, {"message": {"msg_code": "IGW42903", "usr_msg": "호출 한도"}}),
            id="http400-message",
        ),
    ])
    def test_call_quota_blocks_without_retry(self, consumer, response):
        c, store = consumer
        broker = make_broker(lambda n, t: response, c)
        with pytest.raises(AuthError, match="IGW42903"):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 1
        _assert_no_issuance(broker, store)
        assert local_fence(c)["blocked_until"] > time.time()

    def test_call_quota_exception_class_preserved(self, consumer):
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(200, {"rsp_cd": "IGW42903", "rsp_msg": "호출 한도"}),
            c,
        )
        with pytest.raises(NHPlugQuotaError):
            broker._request_once("/gbstock/quote/v1/current", {}, "tok")


# ------------------------------------------------------------------
# 3. 일반 HTTP 429 / rate-limit 재시도 계약 유지
# ------------------------------------------------------------------

class TestGenericRateLimitContractUnchanged:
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
        # 일반 429 는 quota fence 대상이 아님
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
        ("IGW402903", "발급 한도 초과"),
        ("X", "IGW42903 호출 한도"),
        ("X", "IGW402903 발급 한도"),
    ])
    def test_quota_signals_never_treated_as_generic_rate_limit(self, code, message):
        assert NHPlugBroker._is_rate_limit_error(code, message) is False

    @pytest.mark.parametrize("code,message", [
        ("RATE_LIMIT", "초당 호출 제한"),
        ("X", "호출 제한 초과"),
    ])
    def test_generic_rate_limit_still_detected(self, code, message):
        assert NHPlugBroker._is_rate_limit_error(code, message) is True


# ------------------------------------------------------------------
# 4. 주문 재전송 0회 / 독립 발급 0회 / 읽기 전용 재시도 0회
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
        lambda: FakeResponse(200, {"message": {"msg_code": "IGW402903", "usr_msg": "발급 한도"}}),
        id="issuance-limit-message",
    ),
    pytest.param(
        lambda: FakeResponse(200, {"rsp_cd": "IGW402903", "rsp_msg": "발급 한도"}),
        id="issuance-limit-rsp",
    ),
    pytest.param(
        lambda: FakeResponse(429, {"rsp_cd": "IGW402903"}, {"Retry-After": "1200"}),
        id="issuance-limit-http429",
    ),
])
def test_order_no_resend_no_issuance_and_pre_send_not_accepted(consumer, monkeypatch, failure):
    c, store = consumer
    monkeypatch.setattr(
        requests, "post",
        lambda *a, **k: pytest.fail("독립 토큰 발급(/oauth2/token) 금지"),
    )
    broker = make_broker(lambda n, t: failure(), c)

    with pytest.raises(OrderNotAcceptedError):
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

    # 주문은 정확히 1회만 전송, 재전송 없음
    assert len(broker._session.calls) == 1
    assert broker._session.calls[0]["path"] == "/gbstock/order/v1/buy"
    _assert_no_issuance(broker, store)
    assert local_fence(c)["blocked_until"] > time.time()


@pytest.mark.parametrize("failure", [
    pytest.param(
        lambda: FakeResponse(200, {"message": {"msg_code": "IGW42903", "usr_msg": "호출 한도"}}),
        id="call-quota",
    ),
    pytest.param(
        lambda: FakeResponse(200, {"message": {"msg_code": "IGW402903", "usr_msg": "발급 한도"}}),
        id="issuance-limit",
    ),
])
def test_read_only_path_never_retries_on_quota_signals(consumer, monkeypatch, failure):
    c, store = consumer
    monkeypatch.setattr(
        requests, "post",
        lambda *a, **k: pytest.fail("독립 토큰 발급(/oauth2/token) 금지"),
    )
    responses = [failure(), FakeResponse(200, {"Output_0": {"trdprc": "50.0"}})]
    broker = make_broker(lambda n, t: responses[min(n - 1, 1)], c)

    with pytest.raises(AuthError):
        broker.get_stock_price("TQQQ", "NAS")

    assert len(broker._session.calls) == 1
    _assert_no_issuance(broker, store)
    assert local_fence(c)["blocked_until"] > time.time()
