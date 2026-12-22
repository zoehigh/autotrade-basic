"""NHPlug IGW40043 토큰 복구·발급 예산·동시성 안전장치 — 결정적 가짜 전송 테스트 (PR B).

- 실제 NH API·토큰 발급·주문은 없습니다. `NHPlugSession` 내부의 `requests.Session` 자리를 가짜 HTTP
  객체로 바꿔 **어댑터 → NHPlugSession.request(헤더 구성) → `_request_with_rate_retry`(HTTP/봉투 해석)**
  와 **lifecycle → `_post_token_once`(발급 응답 해석)** 를 그대로 통과합니다. 응답은 실제
  `requests.Response` 객체라 `raise_for_status()`·`json()` 경로도 실제 코드입니다.
- 모든 응답 fixture 는 합성(synthetic)입니다 — IGW40043 의 실측 응답 모양은 확보되지 않았으므로
  HTTP 오류/200 message 봉투/200 rsp_cd 봉투 세 가지를 모두 검사합니다.
"""
import json
import threading
import time
import traceback

import pytest
import requests
from requests.structures import CaseInsensitiveDict

import config
from broker.base import AuthError, OrderError, OrderNotAcceptedError
from broker.nhplug import adapter as adapter_mod
from broker.nhplug import auth as auth_mod
from broker.nhplug.adapter import NHPlugBroker

APP_KEY = "SYNTH_APP_KEY_7f3a"
APP_SECRET = "SYNTH_APP_SECRET_c91e"
ACCOUNT = "99988877766"
TOKENS = ["SYNTH_TOKEN_GEN_ONE_aa11", "SYNTH_TOKEN_GEN_TWO_bb22", "SYNTH_TOKEN_GEN_THREE_cc33"]
LIVE = "https://api.nhplug.com:8443"
DEMO = "https://moapi.nhplug.com:8443"
SECRETS = [APP_KEY, APP_SECRET, ACCOUNT, *TOKENS]


# ── 가짜 HTTP (requests.Session 자리) ─────────────────────────────────────────

def _response(status, body, headers=None, url="https://example.invalid/x"):
    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode("utf-8") if not isinstance(body, bytes) else body
    resp.headers = CaseInsensitiveDict(headers or {})
    resp.reason = "SYNTH"
    resp.url = url
    resp.encoding = "utf-8"
    return resp


def _ok(data=None, headers=None):
    body = {"message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""}}
    body.update(data or {})
    return _response(200, body, headers)


def _igw40043(kind="http"):
    """합성 IGW40043 — HTTP 오류 / 200 message 봉투 / 200 rsp_cd 봉투."""
    leak = f"Bearer {TOKENS[0]} appkey={APP_KEY}"
    if kind == "http":
        return _response(401, {"message": {"msg_code": "IGW40043", "usr_msg": f"토큰 오류 {leak}"}})
    if kind == "message":
        return _response(200, {"message": {"msg_code": "IGW40043", "usr_msg": f"토큰 오류 {leak}"}})
    return _response(200, {"rsp_cd": "IGW40043", "rsp_msg": f"토큰 오류 {leak}"})


def _token_ok(index):
    return _response(200, {"access_token": TOKENS[index], "expires_in": 86400})


class FakeHTTP:
    """토큰 발급 POST 와 API 요청을 순서대로 응답하고 전부 기록합니다."""

    def __init__(self, api=(), token=()):
        self.api = list(api)
        self.token = list(token)
        self.api_calls = []      # (path, bearer token)
        self.token_posts = []    # kwargs (data 제외 키만)
        self.lock = threading.Lock()
        self.post_delay = 0.0

    def request(self, method, url, headers=None, json=None, timeout=None):
        path = url.split(":8443", 1)[-1]
        bearer = (headers or {}).get("Authorization", "").replace("Bearer ", "")
        with self.lock:
            self.api_calls.append((path, bearer))
            if not self.api:
                raise AssertionError(f"준비되지 않은 API 호출: {path}")
            item = self.api.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item(path, bearer) if callable(item) else item

    def post(self, url, **kwargs):
        with self.lock:
            self.token_posts.append({"url": url, **{k: v for k, v in kwargs.items() if k != "data"}})
            if not self.token:
                raise AssertionError("준비되지 않은 토큰 발급 POST")
            item = self.token.pop(0)
        if self.post_delay:
            time.sleep(self.post_delay)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        pass


def _make_broker(monkeypatch, http, *, mode="real", app_key=APP_KEY, app_secret=APP_SECRET, live=LIVE):
    monkeypatch.setattr(config, "BROKER_MODE", mode, raising=False)
    monkeypatch.setattr(config, "HTTP_TIMEOUT", (1, 1), raising=False)
    monkeypatch.setattr(config, "BROKER_CONFIG", {
        "app_key": app_key, "app_secret": app_secret, "account_no": ACCOUNT,
        "acct_type": "01" if mode == "real" else "03",
        "domain": LIVE if mode == "real" else DEMO, "live_domain": live,
    }, raising=False)
    broker = NHPlugBroker()
    broker._rate_limit_wait = 0
    broker._session._session = http   # NHPlugSession 은 그대로 — 헤더 구성·도메인 라우팅 통과
    return broker


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(adapter_mod.time, "sleep", lambda *_a, **_k: None)


def _balance_ok(symbol="TQQQ"):
    return _ok({"Output_1": [{"iem_cd": symbol, "cns_bse_bnc_qty": "3", "fc_phs_uit_pr": "50.0"}]},
               headers={"cts_flag": "N"})


def _price_ok():
    return _ok({"Output_0": {"trdprc": "52.0", "open_prc": "50.0"}})


def _assert_no_secret(*texts):
    for text in texts:
        for secret in SECRETS:
            assert secret not in text, f"비밀값 노출: {secret[:10]}…"


# ── 1. 발급 POST 횟수 0/1/2 ───────────────────────────────────────────────────

def test_first_query_issues_exactly_one_token_post(monkeypatch):
    http = FakeHTTP(api=[_price_ok(), _price_ok()], token=[_token_ok(0)])
    broker = _make_broker(monkeypatch, http)
    broker.get_stock_price("TQQQ", "NAS")
    broker.get_stock_price("SOXL", "AMS")
    assert len(http.token_posts) == 1 and broker._auth.post_attempts == 1
    assert [b for _p, b in http.api_calls] == [TOKENS[0], TOKENS[0]]
    # 발급 POST 는 리다이렉트를 따라가지 않고, 모의 도메인이 아닌 운영 endpoint 로 갑니다
    assert http.token_posts[0]["allow_redirects"] is False
    assert http.token_posts[0]["url"] == LIVE + "/oauth2/token"


def test_cache_hit_same_identity_issues_zero_posts(monkeypatch):
    http = FakeHTTP(api=[_price_ok(), _price_ok()], token=[_token_ok(0)])
    _make_broker(monkeypatch, http).get_stock_price("TQQQ", "NAS")
    second = _make_broker(monkeypatch, http)
    second.get_stock_price("TQQQ", "NAS")
    assert second._auth.post_attempts == 0 and len(http.token_posts) == 1
    assert http.api_calls[-1][1] == TOKENS[0]


def test_recovery_success_uses_exactly_two_posts_and_retries_query_once(monkeypatch):
    http = FakeHTTP(api=[_igw40043("http"), _price_ok()], token=[_token_ok(0), _token_ok(1)])
    broker = _make_broker(monkeypatch, http)
    price = broker.get_stock_price("TQQQ", "NAS")
    assert price.last == 52.0
    assert len(http.token_posts) == 2 and broker._auth.post_attempts == 2
    assert broker._auth.recovery_used and not broker._auth.failed
    assert http.api_calls == [("/gbstock/quote/v1/current", TOKENS[0]),
                              ("/gbstock/quote/v1/current", TOKENS[1])]


@pytest.mark.parametrize("kind", ["http", "message", "rsp_cd"])
def test_igw40043_in_every_envelope_triggers_single_recovery(monkeypatch, kind):
    http = FakeHTTP(api=[_igw40043(kind), _balance_ok()], token=[_token_ok(0), _token_ok(1)])
    broker = _make_broker(monkeypatch, http)
    balance = broker.get_balance("TQQQ", "NAS")
    assert balance.quantity == 3
    assert len(http.token_posts) == 2
    assert [b for _p, b in http.api_calls] == [TOKENS[0], TOKENS[1]]


def test_second_recovery_for_current_generation_is_refused_without_post():
    http = FakeHTTP(token=[_token_ok(0), _token_ok(1), _token_ok(2)])
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, APP_KEY, APP_SECRET, session=http)
    recovered = lifecycle.recover(lifecycle.current())
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        lifecycle.recover(recovered)
    assert len(http.token_posts) == 2 and lifecycle.failed


def test_post_budget_is_checked_before_any_network_send():
    http = FakeHTTP(token=[_token_ok(0), _token_ok(1)])
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, APP_KEY, APP_SECRET, session=http, max_posts=1)
    first = lifecycle.current()
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        lifecycle.recover(first)
    assert len(http.token_posts) == 1 and lifecycle.post_attempts == 1 and lifecycle.failed


def test_lifecycle_budget_cannot_be_raised_above_two():
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, APP_KEY, APP_SECRET, max_posts=10)
    assert lifecycle._max_posts == auth_mod.MAX_TOKEN_POSTS_PER_LIFECYCLE == 2


# ── 2. 최초 발급 실패/타임아웃 — 재시도 없음, sticky ─────────────────────────

@pytest.mark.parametrize("failure", [
    requests.exceptions.ReadTimeout("read timed out"),
    requests.exceptions.ConnectTimeout("connect timed out"),
    requests.exceptions.ConnectionError("reset"),
    "http401", "http500", "no_token",
])
def test_initial_issuance_failure_is_one_post_and_sticky(monkeypatch, failure):
    if failure == "http401":
        failure = _response(401, {"error": "invalid_client"})
    elif failure == "http500":
        failure = _response(500, {"error": "server"})
    elif failure == "no_token":
        failure = _response(200, {"error": "invalid", "error_description": f"bad {APP_SECRET}"})
    http = FakeHTTP(api=[], token=[failure])
    broker = _make_broker(monkeypatch, http)
    with pytest.raises(AuthError):
        broker.get_stock_price("TQQQ", "NAS")
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.get_balance("SOXL", "AMS")
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
    assert len(http.token_posts) == 1 and broker._auth.failed
    assert http.api_calls == []          # 조회·주문 모두 전송되지 않음


def test_timeout_counts_as_consumed_attempt_before_network(monkeypatch):
    http = FakeHTTP(token=[requests.exceptions.ReadTimeout("x")])
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, APP_KEY, APP_SECRET, session=http)
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError) as excinfo:
        lifecycle.current()
    assert lifecycle.post_attempts == 1 and "POST 1/2" in str(excinfo.value)


def test_missing_credentials_send_nothing():
    http = FakeHTTP()
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, "", "", session=http)
    with pytest.raises(AuthError):
        lifecycle.current()
    assert http.token_posts == [] and lifecycle.post_attempts == 0


# ── 3. 복구 실패·재거부 — 즉시 fail-closed, 추가 발급 없음 ───────────────────

@pytest.mark.parametrize("recovery_failure", [
    requests.exceptions.ReadTimeout("t"), "http403",
])
def test_recovery_issuance_failure_poisons_without_query_retry(monkeypatch, recovery_failure):
    if recovery_failure == "http403":
        recovery_failure = _response(403, {"error": "forbidden"})
    http = FakeHTTP(api=[_igw40043("http")], token=[_token_ok(0), recovery_failure])
    broker = _make_broker(monkeypatch, http)
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.get_balance("TQQQ", "NAS")
    assert len(http.token_posts) == 2 and len(http.api_calls) == 1
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.get_balance("SOXL", "AMS")
    assert len(http.token_posts) == 2 and len(http.api_calls) == 1


def test_retried_query_rejected_again_poisons_lifecycle(monkeypatch):
    http = FakeHTTP(api=[_igw40043("http"), _igw40043("message")], token=[_token_ok(0), _token_ok(1)])
    broker = _make_broker(monkeypatch, http)
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.get_balance("TQQQ", "NAS")
    assert broker._auth.failed and len(http.token_posts) == 2 and len(http.api_calls) == 2
    # 다음 종목·다른 조회·주문 모두 전송 없이 즉시 실패 (오래된/거부된 토큰 재사용 없음)
    for call in (lambda: broker.get_balance("SOXL", "AMS"),
                 lambda: broker.get_stock_price("SOXL", "AMS"),
                 lambda: broker.place_order("SOXL", "200", "BUY", 1, 20.0, "LIMIT")):
        with pytest.raises(AuthError):
            call()
    assert len(http.token_posts) == 2 and len(http.api_calls) == 2


def test_second_igw40043_on_later_query_after_recovery_is_sticky_failure(monkeypatch):
    http = FakeHTTP(
        api=[_igw40043("http"), _balance_ok(), _igw40043("rsp_cd")],
        token=[_token_ok(0), _token_ok(1)],
    )
    broker = _make_broker(monkeypatch, http)
    broker.get_balance("TQQQ", "NAS")
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.get_balance("SOXL", "AMS")
    assert len(http.token_posts) == 2           # 세 번째 발급 없음
    assert [b for _p, b in http.api_calls] == [TOKENS[0], TOKENS[1], TOKENS[1]]
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.get_stock_price("SOXL", "AMS")
    assert len(http.api_calls) == 3


def test_new_lifecycle_in_same_process_is_not_auto_created(monkeypatch):
    http = FakeHTTP(api=[_igw40043("http"), _igw40043("http")], token=[_token_ok(0), _token_ok(1), _token_ok(2)])
    broker = _make_broker(monkeypatch, http)
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.get_balance("TQQQ", "NAS")
    fresh = _make_broker(monkeypatch, http)        # 같은 자격증명으로 새 인스턴스
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        fresh.get_balance("TQQQ", "NAS")
    assert len(http.token_posts) == 2 and fresh._auth.post_attempts == 0
    assert len(http.api_calls) == 2


# ── 4. 여러 종목/페이지 — 복구 뒤 오래된 토큰 재사용 없음 ─────────────────────

def test_multi_symbol_uses_latest_token_after_recovery(monkeypatch):
    http = FakeHTTP(
        api=[_balance_ok("TQQQ"), _igw40043("http"), _balance_ok("SOXL"),
             _ok({"Output_0": {"orr_pbl_amt": "1000"}}), _price_ok()],
        token=[_token_ok(0), _token_ok(1)],
    )
    broker = _make_broker(monkeypatch, http)
    broker.get_balance("TQQQ", "NAS")
    broker.get_balance("SOXL", "AMS")
    broker.get_purchase_amount("SOXL", "AMS")
    broker.get_stock_price("SOXL", "AMS")
    assert [b for _p, b in http.api_calls] == [TOKENS[0], TOKENS[0], TOKENS[1], TOKENS[1], TOKENS[1]]
    assert len(http.token_posts) == 2


def _hist_row(odno):
    return {"orr_no": str(odno), "orr_dt": "20261117", "iem_cd": "TQQQ", "sby_dit_nm": "2",
            "orr_qty": "1", "cns_qty": "1", "cns_pr": "50.0", "ny_cns_orr_qty": "0"}


def test_history_pages_use_latest_token_after_mid_pagination_recovery(monkeypatch):
    asc = _ok({"Output_0": [_hist_row(i) for i in range(1, 16)]}, headers={"cts_flag": "N"})
    desc = _ok({"Output_0": [_hist_row(i) for i in range(15, 0, -1)]}, headers={"cts_flag": "N"})
    http = FakeHTTP(api=[asc, _igw40043("http"), desc], token=[_token_ok(0), _token_ok(1)])
    broker = _make_broker(monkeypatch, http)
    rows = broker._collect_day_rows("TQQQ", "20261117")
    assert len(rows) == 15
    assert [b for _p, b in http.api_calls] == [TOKENS[0], TOKENS[0], TOKENS[1]]
    assert {p for p, _b in http.api_calls} == {"/gbstock/inquiry/v1/unexecuted"}


def test_history_auth_failure_is_not_wrapped_as_paging_error(monkeypatch):
    http = FakeHTTP(api=[_igw40043("http"), _igw40043("http")], token=[_token_ok(0), _token_ok(1)])
    broker = _make_broker(monkeypatch, http)
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError) as excinfo:
        broker.get_order_history("TQQQ", "NAS", days=0)
    assert not isinstance(excinfo.value, adapter_mod.NHPlugPagingError)


def test_demo_account_validation_recovers_through_allowlisted_acctinfo(monkeypatch):
    rows = _ok({"Output_0": [{"acct_no": ACCOUNT, "acct_type": "03"}]})
    http = FakeHTTP(api=[_igw40043("http"), rows], token=[_token_ok(0), _token_ok(1)])
    broker = _make_broker(monkeypatch, http, mode="demo")
    adapter_mod._reset_account_validation_cache_for_tests()
    assert broker.validate_account() is True
    assert [p for p, _b in http.api_calls] == ["/n2/acctinfo", "/n2/acctinfo"]


# ── 5. 주문: 인증 오류여도 1회 전송, 재발급·재전송 없음 ───────────────────────

@pytest.mark.parametrize("kind", ["http", "message", "rsp_cd"])
@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_order_auth_error_sends_once_and_never_recovers(monkeypatch, kind, side):
    http = FakeHTTP(api=[_igw40043(kind)], token=[_token_ok(0), _token_ok(1)])
    broker = _make_broker(monkeypatch, http)
    with pytest.raises(OrderError) as excinfo:
        broker.place_order("TQQQ", "200", side, 1, 50.0, "LIMIT")
    # 접수 여부를 단정하지 않습니다 (fence 유지) — 미접수 확정으로 강등하지 않음
    assert not isinstance(excinfo.value, OrderNotAcceptedError)
    assert len(http.api_calls) == 1
    assert http.api_calls[0][0] == f"/gbstock/order/v1/{side.lower()}"
    assert len(http.token_posts) == 1 and not broker._auth.recovery_used
    assert broker._auth.failed
    with pytest.raises(AuthError):
        broker.get_balance("TQQQ", "NAS")
    assert len(http.api_calls) == 1 and len(http.token_posts) == 1


def test_order_network_error_is_not_resent_and_issues_no_extra_token(monkeypatch):
    http = FakeHTTP(api=[requests.exceptions.ReadTimeout("t")], token=[_token_ok(0)])
    broker = _make_broker(monkeypatch, http)
    with pytest.raises(OrderError) as excinfo:
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")
    assert not isinstance(excinfo.value, OrderNotAcceptedError)
    assert len(http.api_calls) == 1 and len(http.token_posts) == 1
    assert not broker._auth.failed          # 인증 오류가 아니므로 lifecycle 은 그대로


def test_read_network_retry_behaviour_is_unchanged_and_issues_no_token(monkeypatch):
    http = FakeHTTP(api=[requests.exceptions.ConnectionError("x"), _price_ok()], token=[_token_ok(0)])
    broker = _make_broker(monkeypatch, http)
    assert broker.get_stock_price("TQQQ", "NAS").last == 52.0
    assert len(http.api_calls) == 2 and len(http.token_posts) == 1


def test_non_auth_api_error_does_not_trigger_recovery(monkeypatch):
    http = FakeHTTP(api=[_response(400, {"message": {"msg_code": "IGW40011", "usr_msg": "type"}})],
                    token=[_token_ok(0), _token_ok(1)])
    broker = _make_broker(monkeypatch, http)
    with pytest.raises(adapter_mod.NHPlugHTTPError):
        broker.get_stock_price("TQQQ", "NAS")
    assert len(http.token_posts) == 1 and len(http.api_calls) == 1 and not broker._auth.failed


# ── 6. 조회 allowlist ─────────────────────────────────────────────────────────

def test_read_query_allowlist_is_exactly_the_adapter_read_paths():
    assert adapter_mod._READ_QUERY_PATHS == {
        "/n2/acctinfo",
        "/gbstock/quote/v1/current",
        "/gbstock/quote/v1/period",
        "/gbstock/inquiry/v1/balance",
        "/gbstock/inquiry/v1/buyableAmount",
        "/gbstock/inquiry/v1/unexecuted",
    }
    assert not any("/order/" in p for p in adapter_mod._READ_QUERY_PATHS)


def test_every_read_query_call_site_uses_an_allowlisted_path_and_orders_do_not():
    import inspect
    import re

    source = inspect.getsource(adapter_mod)
    literals = re.findall(r'_read_query\(\s*"([^"]+)"', source)
    assert literals and set(literals) <= adapter_mod._READ_QUERY_PATHS
    order_src = inspect.getsource(NHPlugBroker.place_order)
    assert "self._read_query(" not in order_src and ".recover(" not in order_src
    # 원시 전송 래퍼를 직접 부르는 곳은 _read_query(복구 포함)와 place_order(복구 없음)뿐입니다
    callers = [name for name, fn in inspect.getmembers(NHPlugBroker, inspect.isfunction)
               if "self._request_with_rate_retry(" in inspect.getsource(fn)]
    assert sorted(callers) == ["_read_query", "place_order"]


def test_read_query_rejects_non_allowlisted_path_without_network(monkeypatch):
    http = FakeHTTP(token=[_token_ok(0)])
    broker = _make_broker(monkeypatch, http)
    for path in ("/gbstock/order/v1/buy", "/gbstock/order/v1/sell", "/gbstock/order/v1/cancel", "/x"):
        with pytest.raises(adapter_mod.BrokerError):
            broker._read_query(path, {})
    assert http.api_calls == [] and http.token_posts == []


# ── 7. 캐시 identity 분리 · 조건부 무효화 · 같은 프로세스 동시성 ──────────────

def test_cache_is_separated_by_credential_and_auth_domain(monkeypatch):
    http = FakeHTTP(api=[_price_ok()] * 3, token=[_token_ok(0), _token_ok(1), _token_ok(2)])
    a = _make_broker(monkeypatch, http)
    b = _make_broker(monkeypatch, http, app_key=APP_KEY + "_other")
    c = _make_broker(monkeypatch, http, live="https://other-auth.example.invalid:8443")
    for broker in (a, b, c):
        broker.get_stock_price("TQQQ", "NAS")
    assert len({a._auth.identity, b._auth.identity, c._auth.identity}) == 3
    assert len(http.token_posts) == 3
    assert len({bearer for _p, bearer in http.api_calls}) == 3     # 서로의 토큰을 쓰지 않음


def test_demo_and_real_share_identity_only_when_credentials_match():
    real = auth_mod.token_identity(LIVE, APP_KEY, APP_SECRET)
    demo = auth_mod.token_identity(DEMO, APP_KEY, APP_SECRET)   # 모의도 운영 도메인에서 발급
    assert real == demo
    assert auth_mod.token_identity(DEMO, APP_KEY, APP_SECRET + "x") != real


def test_identity_and_refs_contain_no_raw_secret_or_token(monkeypatch):
    http = FakeHTTP(token=[_token_ok(0)])
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, APP_KEY, APP_SECRET, session=http)
    ref = lifecycle.current()
    _assert_no_secret(repr(lifecycle.identity), repr(ref), repr(auth_mod._TOKEN_CACHE),
                      repr(list(auth_mod._TOKEN_CACHE)))


def test_stale_rejection_does_not_invalidate_newer_token():
    http = FakeHTTP(token=[_token_ok(0), _token_ok(1)])
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, APP_KEY, APP_SECRET, session=http)
    old = lifecycle.current()
    new = lifecycle.recover(old)
    assert new.generation != old.generation
    assert auth_mod.invalidate_token(old) is False            # 늦게 온 거부는 새 토큰을 못 지움
    assert lifecycle.current().token == TOKENS[1]
    # 같은 오래된 세대로 또 복구를 요청하면 발급 없이 이미 있는 새 토큰을 받습니다
    again = lifecycle.recover(old)
    assert again.token == TOKENS[1] and len(http.token_posts) == 2


def test_concurrent_stale_rejections_share_one_recovery():
    http = FakeHTTP(token=[_token_ok(0), _token_ok(1)])
    http.post_delay = 0.05
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, APP_KEY, APP_SECRET, session=http)
    old = lifecycle.current()
    results, errors = [], []

    def worker():
        try:
            results.append(lifecycle.recover(old).token)
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert errors == [] and set(results) == {TOKENS[1]}
    assert len(http.token_posts) == 2


def test_concurrent_initial_get_issues_single_post():
    http = FakeHTTP(token=[_token_ok(0), _token_ok(1)])
    http.post_delay = 0.05
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, APP_KEY, APP_SECRET, session=http)
    results = []
    threads = [threading.Thread(target=lambda: results.append(lifecycle.current().token)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert results == [TOKENS[0]] * 8 and len(http.token_posts) == 1


def test_expired_cache_after_initial_issue_does_not_reissue(monkeypatch):
    http = FakeHTTP(token=[_response(200, {"access_token": TOKENS[0], "expires_in": 30}), _token_ok(1)])
    lifecycle = auth_mod.NHPlugTokenLifecycle(LIVE, APP_KEY, APP_SECRET, session=http)
    lifecycle.current()          # 만료 여유(60초)보다 짧아 즉시 무효
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        lifecycle.current()
    assert len(http.token_posts) == 1


# ── 8. 전송 계층 재시도 비활성 · 디스크 비저장 ────────────────────────────────

def test_session_transport_has_no_automatic_retries():
    from broker.nhplug.session import NHPlugSession

    session = NHPlugSession(LIVE, "k", "s")
    for prefix in ("https://", "http://"):
        adapter = session._session.get_adapter(prefix + "api.nhplug.com")
        assert adapter.max_retries.total == 0
        assert adapter.max_retries.connect == 0 or adapter.max_retries.connect is None
    session.close()


def test_auth_module_never_writes_to_disk():
    import inspect

    source = inspect.getsource(auth_mod)
    for forbidden in ("open(", "write_text", "write_bytes", "json.dump", "pickle", "shelve"):
        assert forbidden not in source


# ── 9. 비밀값·토큰 비노출 ────────────────────────────────────────────────────

def _collect(excinfo, capsys):
    out = capsys.readouterr()
    tb = "".join(traceback.format_exception(excinfo.value))
    return out.out + out.err, str(excinfo.value), tb


def test_recovery_success_logs_contain_no_secret(monkeypatch, capsys):
    http = FakeHTTP(api=[_igw40043("http"), _price_ok()], token=[_token_ok(0), _token_ok(1)])
    _make_broker(monkeypatch, http).get_stock_price("TQQQ", "NAS")
    out = capsys.readouterr()
    _assert_no_secret(out.out, out.err)
    assert "IGW40043" in out.out


@pytest.mark.parametrize("scenario", ["retry_rejected", "recovery_timeout", "order", "initial_no_token"])
def test_failure_paths_redact_secrets_in_logs_errors_and_tracebacks(monkeypatch, capsys, scenario):
    if scenario == "retry_rejected":
        http = FakeHTTP(api=[_igw40043("http"), _igw40043("message")], token=[_token_ok(0), _token_ok(1)])
        call = lambda b: b.get_balance("TQQQ", "NAS")  # noqa: E731
    elif scenario == "recovery_timeout":
        http = FakeHTTP(api=[_igw40043("rsp_cd")],
                        token=[_token_ok(0), requests.exceptions.ReadTimeout(f"t {LIVE}?token={TOKENS[1]}")])
        call = lambda b: b.get_balance("TQQQ", "NAS")  # noqa: E731
    elif scenario == "order":
        http = FakeHTTP(api=[_igw40043("http")], token=[_token_ok(0)])
        call = lambda b: b.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")  # noqa: E731
    else:
        http = FakeHTTP(token=[_response(200, {
            "error": f"bad_{APP_KEY}", "error_description": f"secret={APP_SECRET} token={TOKENS[0]}"})])
        call = lambda b: b.get_balance("TQQQ", "NAS")  # noqa: E731
    broker = _make_broker(monkeypatch, http)
    with pytest.raises(AuthError if scenario != "order" else OrderError) as excinfo:
        call(broker)
    _assert_no_secret(*_collect(excinfo, capsys))
