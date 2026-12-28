"""NH-P3-E: NHPlug 공유 토큰 Consumer 오프라인 계약 검증.

TBK PR #17 HEAD(82ec25b) v3 계약 재사용:
- Consumer 독립 발급 0회
- 읽기 전용 인증 복구 최대 1회 (신규 generation 확인 후)
- 매수·매도·취소 자동 재전송 0회 / 주문 unknown 계약 유지
- pending·만료·quota·generation rollback·credential 불일치 차단
- 실제 전송 generation 기준 인증 거부 처리
"""
import copy
import hashlib
import json
import time
import uuid
from unittest.mock import MagicMock

import pytest
import requests

import broker.nhplug.adapter as adapter_mod
from broker.base import AuthError, OrderError, OrderNotAcceptedError
from broker.nhplug import auth as nhplug_auth
from broker.nhplug.adapter import NHPlugBroker
from broker.nhplug.session import NHPlugSession
from broker.nhplug.shared_token import (
    LIVE_DOMAIN,
    READER_USER,
    ConsumerStateStore,
    SharedStateError,
    SharedTokenConsumer,
    TokenSnapshot,
    credential_digest,
    decode,
    scope_digest,
)

APP_KEY = "a" * 32
APP_SECRET = "b" * 32
CRED = credential_digest(APP_KEY, APP_SECRET)
SCOPE = scope_digest(APP_KEY)
GEN1 = "1" * 32
GEN2 = "2" * 32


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
    monkeypatch.setattr(adapter_mod, "get_token_snapshot",
                        lambda domain, key, secret, *, consumer=None: c.get_snapshot())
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


# ------------------------------------------------------------------
# 1. TBK PR #17 계약 정합성 / Reader 읽기 전용
# ------------------------------------------------------------------

class TestContractAlignment:
    def test_digest_matches_tbk_issuer_formula(self):
        assert scope_digest(APP_KEY) == hashlib.sha256(
            json.dumps([APP_KEY, LIVE_DOMAIN, "oob"], separators=(",", ":")).encode()
        ).hexdigest()
        assert CRED == hashlib.sha256(
            json.dumps([APP_KEY, APP_SECRET], separators=(",", ":")).encode()
        ).hexdigest()

    def test_sftp_reader_is_read_only_and_pinned(self, tmp_path):
        store = ConsumerStateStore(
            host="sftp.invalid", port=22, user=READER_USER,
            key=str(tmp_path / "key"), known_hosts=str(tmp_path / "known_hosts"),
            scope=SCOPE, credential=CRED,
        )
        assert store.remote == "/data/token-v3-" + SCOPE + ".json"
        assert "-oStrictHostKeyChecking=yes" in store.argv
        assert "-oBatchMode=yes" in store.argv
        assert "-oHostKeyAlgorithms=ssh-ed25519" in store.argv
        assert not hasattr(store, "publish")
        assert not hasattr(store, "initialize_empty")
        with pytest.raises(SharedStateError):
            ConsumerStateStore(
                host="sftp.invalid", port=22, user="nh-token-writer",
                key=str(tmp_path / "key"), known_hosts=str(tmp_path / "known_hosts"),
                scope=SCOPE, credential=CRED,
            )

    def test_token_snapshot_hides_token_in_repr(self):
        snapshot = TokenSnapshot("SECRET_TOKEN_VALUE", GEN1, 1000.0)
        assert "SECRET_TOKEN_VALUE" not in repr(snapshot)
        assert "SECRET_TOKEN_VALUE" not in str(snapshot)
        assert snapshot.token == "SECRET_TOKEN_VALUE"
        assert snapshot.generation == GEN1

    def test_session_post_is_blocked(self):
        session = NHPlugSession(LIVE_DOMAIN, APP_KEY, APP_SECRET)
        with pytest.raises(AuthError, match="독립 토큰 발급 금지"):
            session.post(LIVE_DOMAIN + "/oauth2/token")


# ------------------------------------------------------------------
# 2. Consumer 독립 발급 0회 / 읽기 전용 복구 최대 1회
# ------------------------------------------------------------------

class TestConsumerRecovery:
    def test_consumer_never_issues_independently(self, consumer, monkeypatch):
        c, store = consumer
        monkeypatch.setattr(requests, "post", lambda *a, **k: pytest.fail("독립 발급 금지"))
        broker = make_broker(lambda n, t: FakeResponse(), c)
        assert broker.get_stock_price("TQQQ", "NAS") is not None
        assert len(broker._session.calls) == 1
        assert store.reads >= 1

    def test_read_only_retry_once_after_new_generation(self, consumer):
        c, store = consumer

        def responder(n, token):
            if n == 1:
                return FakeResponse(401, {"message": {"msg_code": "IGW40043", "usr_msg": "invalid token"}})
            return FakeResponse(200, {"Output_0": {"trdprc": "50.0", "open_prc": "49.0"}})

        broker = make_broker(responder, c)
        # 첫 전송 직후 외부 Issuer가 새 generation 게시
        original_request = broker._session.request

        def publish_after_first(*args, **kwargs):
            if len(broker._session.calls) == 0:
                store.external_publish(valid_state(token="tok-2", generation=GEN2, attempted_at=2000.0))
            return original_request(*args, **kwargs)

        broker._session.request = publish_after_first
        price = broker.get_stock_price("TQQQ", "NAS")
        assert price.last == 50.0
        assert len(broker._session.calls) == 2
        assert broker._session.calls[0]["token"] == "tok-1"
        assert broker._session.calls[1]["token"] == "tok-2"

    def test_read_only_retry_at_most_one_even_if_second_fails(self, consumer):
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(401, {"message": {"msg_code": "IGW40043"}}), c
        )
        original_request = broker._session.request

        def publish_after_first(*args, **kwargs):
            if len(broker._session.calls) == 0:
                store.external_publish(valid_state(token="tok-2", generation=GEN2, attempted_at=2000.0))
            return original_request(*args, **kwargs)

        broker._session.request = publish_after_first
        with pytest.raises(AuthError):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 2

    def test_no_retry_when_generation_unchanged(self, consumer):
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(401, {"message": {"msg_code": "IGW40043"}}), c
        )
        with pytest.raises(AuthError):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 1

    def test_issuer_proactive_renewal_invalidates_old_token_and_recovers_once(self, consumer):
        """24h 만료 전 선제 재발급으로 기존 토큰 무효화 → 신규 generation 채택 후 읽기 전용 1회 복구."""
        c, store = consumer

        def responder(n, token):
            if n == 1:
                assert token == "tok-1"
                return FakeResponse(401, {"message": {"msg_code": "IGW40043", "usr_msg": "유효하지 않은 token"}})
            assert token == "tok-2"
            return FakeResponse(200, {"Output_0": {"trdprc": "51.0", "open_prc": "50.0"}})

        broker = make_broker(responder, c)
        original_request = broker._session.request

        def publish_before_first(*args, **kwargs):
            if len(broker._session.calls) == 0:
                store.external_publish(valid_state(token="tok-2", generation=GEN2, attempted_at=2000.0))
            return original_request(*args, **kwargs)

        broker._session.request = publish_before_first
        price = broker.get_stock_price("TQQQ", "NAS")
        assert price.last == 51.0
        assert [call["token"] for call in broker._session.calls] == ["tok-1", "tok-2"]
        with c._locked() as dfd:
            local = c._read_local(dfd)
        assert local["generation"] == GEN2
        assert local["rejected"] is False


# ------------------------------------------------------------------
# 3. 주문 재전송 0회 / unknown 계약 유지
# ------------------------------------------------------------------

class TestOrderNoResend:
    @pytest.mark.parametrize("side", ["BUY", "SELL"])
    @pytest.mark.parametrize("failure", [
        FakeResponse(401, {"message": {"msg_code": "IGW40043"}}),
        FakeResponse(200, {"rsp_cd": "IGW42903", "rsp_msg": "호출 한도 초과"}),
        FakeResponse(400, {"message": {"msg_code": "E-AUTH", "usr_msg": "거부"}}),
    ])
    def test_order_sent_exactly_once(self, consumer, side, failure):
        c, store = consumer
        broker = make_broker(lambda n, t: failure, c)
        with pytest.raises((OrderError, OrderNotAcceptedError)):
            broker.place_order("TQQQ", "200", side, 1, 50.0, "LIMIT")
        assert len(broker._session.calls) == 1

    def test_post_send_auth_rejection_keeps_unknown_contract(self, consumer):
        """전송 후 인증 거부는 OrderError(unknown, fence 유지)로 처리."""
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(401, {"message": {"msg_code": "IGW40043"}}), c
        )
        with pytest.raises(OrderError) as exc:
            broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
        assert not isinstance(exc.value, OrderNotAcceptedError)
        assert len(broker._session.calls) == 1

    def test_pre_send_block_is_order_not_accepted(self, consumer):
        """전송 전 공유 토큰 차단은 확정 미접수(OrderNotAcceptedError)."""
        c, store = consumer
        store.external_publish(valid_state(status="pending", invalid=True))
        broker = make_broker(lambda n, t: FakeResponse(), c)
        with pytest.raises(OrderNotAcceptedError):
            broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
        assert len(broker._session.calls) == 0

    def test_order_not_resent_when_issuer_renews_before_expiry(self, consumer):
        """Issuer 선제 갱신으로 기존 토큰이 무효화돼도 주문은 재전송하지 않는다."""
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(401, {"message": {"msg_code": "IGW40043"}}), c
        )
        original_request = broker._session.request

        def publish_before_first(*args, **kwargs):
            if len(broker._session.calls) == 0:
                store.external_publish(valid_state(token="tok-2", generation=GEN2, attempted_at=2000.0))
            return original_request(*args, **kwargs)

        broker._session.request = publish_before_first
        with pytest.raises(OrderError) as exc:
            broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
        assert not isinstance(exc.value, OrderNotAcceptedError)
        assert len(broker._session.calls) == 1


# ------------------------------------------------------------------
# 4. pending·만료·quota·generation rollback·credential 불일치 차단
# ------------------------------------------------------------------

class TestFailClosedBlocks:
    @pytest.mark.parametrize("state,label", [
        (valid_state(status="pending", invalid=True), "pending"),
        (valid_state(exp=time.time() + 10), "expiry"),
        (valid_state(invalid=True), "invalid"),
        (valid_state(blocked_until=time.time() + 600), "shared_cooldown"),
    ])
    def test_shared_state_blocks_before_request(self, consumer, state, label):
        c, store = consumer
        store.external_publish(state)
        broker = make_broker(lambda n, t: FakeResponse(), c)
        with pytest.raises(AuthError):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 0, label

    def test_quota_blocks_followup_requests(self, consumer):
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(429, {"rsp_cd": "IGW42903"}, {"Retry-After": "1200"}), c
        )
        with pytest.raises(AuthError, match="IGW42903"):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 1
        broker._session.responder = lambda n, t: FakeResponse()
        with pytest.raises(AuthError):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 1

    def test_generation_rollback_blocked(self, consumer):
        c, store = consumer
        store.external_publish(valid_state(token="tok-2", generation=GEN2, attempted_at=2000.0))
        broker = make_broker(lambda n, t: FakeResponse(), c)
        assert broker.get_stock_price("TQQQ", "NAS") is not None
        assert len(broker._session.calls) == 1
        store.external_publish(valid_state(token="tok-1", generation=GEN1, attempted_at=1000.0))
        with pytest.raises(AuthError, match="rollback|mismatch"):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 1

    def test_credential_mismatch_blocked(self, consumer):
        c, store = consumer
        # credential 불일치 상태를 SFTP 응답으로 시뮬레이션
        store.state = valid_state(credential="e" * 64)
        broker = make_broker(lambda n, t: FakeResponse(), c)
        with pytest.raises(AuthError):
            broker.get_stock_price("TQQQ", "NAS")
        assert len(broker._session.calls) == 0

    def test_invalidation_uses_actual_transmitted_generation(self, consumer):
        """전송 generation(GEN1)이 거부되면 신규 generation(GEN2)만 채택된다."""
        c, store = consumer
        broker = make_broker(
            lambda n, t: FakeResponse(401, {"message": {"msg_code": "IGW40043"}}), c
        )
        original_request = broker._session.request

        def publish_after_first(*args, **kwargs):
            if len(broker._session.calls) == 0:
                store.external_publish(valid_state(token="tok-2", generation=GEN2, attempted_at=2000.0))
            return original_request(*args, **kwargs)

        broker._session.request = publish_after_first
        with pytest.raises(AuthError):
            broker.get_stock_price("TQQQ", "NAS")
        # GEN2가 로컬 fence에 채택되고 2차 거부로 cooldown까지 설정됨
        with c._locked() as dfd:
            local = c._read_local(dfd)
        assert local["generation"] == GEN2
        assert local["rejected"] is True
        assert local["blocked_until"] > time.time()
        with pytest.raises(AuthError, match="cooldown"):
            c.get_snapshot()

    def test_issuer_app_level_blocked_until_blocks_order_before_send(self, consumer):
        """Issuer가 공유 상태로 전달한 APP 단위 제한(blocked_until)은 주문 전송 전 차단."""
        c, store = consumer
        store.external_publish(valid_state(blocked_until=time.time() + 600))
        broker = make_broker(lambda n, t: FakeResponse(), c)
        with pytest.raises(OrderNotAcceptedError):
            broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
        assert len(broker._session.calls) == 0
