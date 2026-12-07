"""Kiwoom Demo 감사/프로브 공용 조회 경로 — 오프라인 mock 테스트 (네트워크·비밀값·state 미사용).

모든 조회가 운영 KiwoomSession.request_with_tr → 좁은 범위 requests 세션 → (가짜) 전송 어댑터로 가는지,
실제로 준비된 요청이 기대와 같은지, 리다이렉트/재시도가 없는지, 전송 간격이 1.1초 이상인지(가짜 시계)를 검증한다.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "ops", ROOT / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import kiwoom_demo_account_audit as audit  # noqa: E402
import kiwoom_demo_account_format_probe as probe  # noqa: E402
from broker.kiwoom import auth  # noqa: E402
from broker.kiwoom.session import KiwoomSession  # noqa: E402
from broker.kiwoom.tr_registry import get_endpoint  # noqa: E402
from kiwoom_token_fakes import TokenAdapter, allow_guarded_session_request  # noqa: E402

KEY, SECRET, TOKEN, ACCT = "APPKEY-SENTINEL", "APPSECRET-SENTINEL", "TOKEN-SENTINEL", "5012345678"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
ROW = {"stk_cd": "SYM", "ord_qty": "2", "cntr_qty": "1", "ord_remnq": "1", "qty": "1", "poss_qty": "1"}
DEPOSIT = [{"crnc_code": "USD", "fc_entra": "1", "fc_ord_alowa": "1"}]


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    allow_guarded_session_request(monkeypatch, audit)
    auth.clear_cached_token()
    yield
    auth.clear_cached_token()


class Clock:
    """가짜 시계: sleep 이 시계를 진행시킨다(실제 지연 없음)."""

    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def make_inner(clock=None, overrides=None, send_times=None):
    overrides = overrides or {}

    def inner(url, headers, body, timeout):
        if send_times is not None:
            send_times.append((clock(), headers.get("api-id", "token")))
        key = "token" if url.endswith("/oauth2/token") else headers["api-id"]
        if key in overrides:
            status, hdrs, data = overrides[key]
        elif key == "token":
            status, hdrs, data = 200, {}, {"return_code": 0, "token": TOKEN}
        elif key == "ka00001":
            status, hdrs, data = 200, {}, {"return_code": 0, "acctNo": ACCT}
        else:
            rows = DEPOSIT if key == "ust21110" else [ROW]
            status, hdrs, data = 200, {"cont-yn": "N"}, {"return_code": 0, "result_list": rows}
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        return status, hdrs, raw
    return inner


def run_audit(adapter, clock=None, **kw):
    clock = clock or Clock()
    return audit.run_audit(adapter, KEY, SECRET, ACCT, "20261206", "20261207", clock.sleep, now=NOW, clock=clock, **kw)


# ── 공용 경로 ──────────────────────────────────────────────────────
def test_registry_entries_and_existing_mappings_unchanged():
    assert get_endpoint("ka00001") == ("POST", "/api/dostk/acnt")
    assert get_endpoint("ust21050") == ("POST", "/api/us/acnt")
    for tr, path in {"ust20000": "/api/us/ordr", "ust20001": "/api/us/ordr", "ust20002": "/api/us/ordr",
                     "ust20003": "/api/us/ordr", "ust21070": "/api/us/acnt", "ust21100": "/api/us/acnt",
                     "ust21150": "/api/us/acnt", "ust21110": "/api/us/acnt", "usa20100": "/api/us/mrkcond",
                     "usa20101": "/api/us/mrkcond", "usa06012": "/api/us/chart"}.items():
        assert get_endpoint(tr) == ("POST", path)
    for tr, path in audit.ALLOWED_TRS.items():       # 감사 허용 목록 경로 = 운영 레지스트리 경로
        assert get_endpoint(tr) == ("POST", path)


def test_every_allowlisted_tr_uses_request_with_tr_and_expected_prepared_request(monkeypatch):
    spy = []
    real = KiwoomSession.request_with_tr

    def wrapped(self, tr_id, body, token, extra_headers=None):
        spy.append((self.domain, tr_id, body, token, extra_headers))
        return real(self, tr_id, body, token, extra_headers)

    monkeypatch.setattr(KiwoomSession, "request_with_tr", wrapped)
    adapter = TokenAdapter(make_inner())
    run_audit(adapter)
    queries = adapter.sent[1:]
    assert adapter.sent[0]["url"] == audit.DEMO_DOMAIN + "/oauth2/token"
    assert len(spy) == len(queries) > 0                                   # 모든 조회가 request_with_tr 경유
    assert {t for _, t, *_ in spy} == set(audit.ALLOWED_TRS) == {"ka00001", "ust21070", "ust21110", "ust21150",
                                                                  "ust21050"}                # ust21050 포함
    for (domain, tr, body, token, extra), sent in zip(spy, queries):
        assert domain == audit.DEMO_DOMAIN and token == TOKEN
        assert sent["method"] == "POST"
        assert sent["url"] == audit.DEMO_DOMAIN + audit.ALLOWED_TRS[tr]
        h = sent["headers"]
        assert h["Authorization"] == f"Bearer {TOKEN}" and h["api-id"] == tr
        assert h["Content-Type"] == "application/json; charset=utf-8"
        assert h["cont-yn"] == "N" and h["next-key"] == ""
        assert json.loads(sent["body"]) == body
        assert sent["kwargs"]["timeout"] == audit.HTTP_TIMEOUT
        assert sent["kwargs"]["stream"] is True                           # 본문 선읽기 없음
        assert not sent["kwargs"].get("proxies")                          # trust_env=False


def test_continuation_headers_sent_and_response_headers_retained():
    pages = iter([(200, {"cont-yn": "Y", "next-key": "NK1"}, {"return_code": 0, "result_list": [ROW]}),
                  (200, {"cont-yn": "N"}, {"return_code": 0, "result_list": [ROW]})])
    inner = make_inner()

    def handler(url, headers, body, timeout):
        if headers.get("api-id") == "ust21070":
            return json_resp(next(pages))
        return inner(url, headers, body, timeout)
    adapter = TokenAdapter(handler)
    run_audit(adapter)
    hold = [s for s in adapter.sent if s["headers"].get("api-id") == "ust21070"]
    assert [(s["headers"]["cont-yn"], s["headers"]["next-key"]) for s in hold] == [("N", ""), ("Y", "NK1")]


def json_resp(t):
    status, hdrs, data = t
    return status, hdrs, json.dumps(data).encode()


# ── 리다이렉트 / 재시도 / 본문 상한 ──────────────────────────────────
def test_big_302_on_query_not_prebuffered_and_not_followed():
    big = b"X" * 5_000_000
    inner = make_inner(overrides={"ust21070": (302, {"location": "https://api.kiwoom.com/x"}, big)})
    adapter = TokenAdapter(inner)
    with pytest.raises(audit.AuditError) as ei:
        run_audit(adapter)
    assert ei.value.code == "http_status_302"
    sent_urls = [s["url"] for s in adapter.sent]
    assert all(u.startswith("https://mockapi.kiwoom.com/") for u in sent_urls)   # 실전 도메인으로 안 감
    assert [s["headers"].get("api-id") for s in adapter.sent] == [None, "ka00001", "ust21070"]   # 후속/재시도 없음
    assert adapter.bodies[-1].max_pos <= audit.MAX_BODY_BYTES + 1024


@pytest.mark.parametrize("status", [401, 429, 500])
def test_http_error_no_retry(status):
    adapter = TokenAdapter(make_inner(overrides={"ust21110": (status, {}, {"return_code": 3})}))
    with pytest.raises(audit.AuditError) as ei:
        run_audit(adapter)
    assert ei.value.code == f"http_status_{status}"
    assert [s["headers"].get("api-id") for s in adapter.sent].count("ust21110") == 1


def test_transport_exception_no_retry_and_sanitized():
    def inner(url, headers, body, timeout):
        if headers.get("api-id") == "ust21070":
            raise OSError(f"conn {KEY} {SECRET} {TOKEN}")
        return make_inner()(url, headers, body, timeout)
    adapter = TokenAdapter(inner)
    with pytest.raises(audit.AuditError) as ei:
        run_audit(adapter)
    assert ei.value.code == "transport_error" and ei.value.__cause__ is None
    assert KEY not in str(ei.value) and TOKEN not in str(ei.value)
    assert [s["headers"].get("api-id") for s in adapter.sent].count("ust21070") == 1


def test_success_body_bounded_but_larger_than_error_bound():
    rows = [dict(ROW, stk_cd=f"S{i}") for i in range(200)]            # 4096B 초과 정상 응답은 허용
    adapter = TokenAdapter(make_inner(overrides={"ust21070": (200, {"cont-yn": "N"},
                                                              {"return_code": 0, "result_list": rows})}))
    assert len(json.dumps(rows)) > audit.MAX_BODY_BYTES
    assert run_audit(adapter)["holdings"]["rows"] == 200
    huge = b"[" + b"1," * (audit.MAX_QUERY_BYTES // 2 + 10) + b"1]"
    adapter = TokenAdapter(make_inner(overrides={"ust21070": (200, {"cont-yn": "N"}, huge)}))
    with pytest.raises(audit.AuditError) as ei:
        run_audit(adapter)
    assert ei.value.code == "response_too_large"
    assert adapter.bodies[-1].max_pos <= audit.MAX_QUERY_BYTES + 1024


def test_error_body_bound_gives_no_return_code():
    body = b'{"return_code": 3, "x": "' + b"a" * 5000 + b'"}'
    diag = audit.TokenDiag()
    client = audit.QueryClient(TOKEN, TokenAdapter(lambda *a: (400, {}, body)), diag=diag)
    with pytest.raises(audit.AuditError):
        client.call("ust21070", {})
    assert diag.status == 400 and diag.return_code is None


def test_non_allowlisted_tr_sends_nothing_and_uses_no_session():
    adapter = TokenAdapter(make_inner())
    client = audit.QueryClient(TOKEN, adapter)
    for tr in ("ust20000", "ust21100", "usa20100", "ka00002"):
        with pytest.raises(audit.AuditError) as ei:
            client.call(tr, {})
        assert ei.value.code == "tr_not_allowed"
    assert adapter.sent == []


# ── 전송 간격 (가짜 시계) ────────────────────────────────────────────
def test_full_audit_min_interval_from_token_to_first_query_and_between_all_queries():
    clock, times = Clock(), []
    adapter = TokenAdapter(make_inner(clock, send_times=times))
    run_audit(adapter, clock)
    stamps = [t for t, _ in times]
    assert times[0][1] == "token" and times[1][1] == "ka00001"
    assert len(stamps) == 8        # 토큰 + ka + 잔고 + 예수금 + 일별 2 + 미체결 2
    assert all(b - a >= audit.MIN_INTERVAL for a, b in zip(stamps, stamps[1:]))   # TR 경계·페이지 포함 전부
    assert audit.MIN_INTERVAL == 1.1


def test_pagination_pages_are_paced():
    clock, times, n = Clock(), [], {"i": 0}

    def inner(url, headers, body, timeout):
        times.append((clock(), headers.get("api-id", "token")))
        if headers.get("api-id") == "ust21070":
            n["i"] += 1
            more = n["i"] < 3
            return 200, ({"cont-yn": "Y", "next-key": f"k{n['i']}"} if more else {"cont-yn": "N"}), \
                json.dumps({"return_code": 0, "result_list": [ROW]}).encode()
        return make_inner()(url, headers, body, timeout)
    run_audit(TokenAdapter(inner), clock)
    hold = [t for t, tr in times if tr == "ust21070"]
    assert len(hold) == 3 and all(b - a >= 1.1 for a, b in zip(hold, hold[1:]))


def test_pacer_unit_no_wait_when_enough_time_elapsed_and_waits_remainder():
    clock = Clock()
    pacer = audit.Pacer(clock, clock.sleep)
    pacer.before_send()
    assert clock.slept == []                          # 첫 전송은 대기 없음
    clock.now += 0.4
    pacer.before_send()
    assert clock.slept == [pytest.approx(0.7)]
    clock.now += 5
    pacer.before_send()
    assert len(clock.slept) == 1                      # 충분히 지났으면 추가 대기 없음


def test_probe_account_min_interval_token_to_ka00001_and_exact_call_counts(capsys):
    clock, times = Clock(), []
    adapter = TokenAdapter(make_inner(clock, send_times=times, overrides={"ka00001": (200, {}, {"return_code": 0, "acctNo": "0123456789"})}))
    env = {"KIWOOM_PROBE_MODE": "account", "GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main",
           "KIWOOM_APP_KEY": KEY, "KIWOOM_APP_SECRET": SECRET, "KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE": "01234567"}
    assert probe.main(env=env, adapter=adapter, sleep=clock.sleep, clock=clock) == 0
    assert [tr for _, tr in times] == ["token", "ka00001"]            # 토큰 1 + ka00001 1
    assert times[1][0] - times[0][0] >= 1.1
    assert capsys.readouterr().out


def test_probe_token_only_one_send_no_account_secret(capsys):
    clock, times = Clock(), []
    adapter = TokenAdapter(make_inner(clock, send_times=times))
    env = {"KIWOOM_PROBE_MODE": "token_only", "GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main",
           "KIWOOM_APP_KEY": KEY, "KIWOOM_APP_SECRET": SECRET}
    assert probe.main(env=env, adapter=adapter, sleep=clock.sleep, clock=clock) == 0
    assert [tr for _, tr in times] == ["token"] and clock.slept == []
    assert auth._cached_token is None                                  # 호출 후 캐시 비움


def test_probe_ka00001_uses_request_with_tr_and_single_call_guard(monkeypatch):
    seen = []
    real = KiwoomSession.request_with_tr

    def wrapped(self, tr_id, *a, **k):
        seen.append(tr_id)
        return real(self, tr_id, *a, **k)
    monkeypatch.setattr(KiwoomSession, "request_with_tr", wrapped)
    clock = Clock()
    rec = probe.Recorder()
    adapter = TokenAdapter(make_inner(clock, overrides={"ka00001": (200, {}, {"return_code": 0, "acctNo": "0123456789"})}))
    probe.run_probe(rec, adapter, audit.Pacer(clock, clock.sleep), KEY, SECRET, "01234567")
    assert seen == ["ka00001"] and rec.stage == "ka00001" and rec.status == 200 and rec.return_code == 0
    assert adapter.sent[1]["headers"]["api-id"] == "ka00001"
    assert adapter.sent[1]["url"] == "https://mockapi.kiwoom.com/api/dostk/acnt"


def test_ops_scripts_have_no_urllib_http_client():
    for name in ("kiwoom_demo_account_audit.py", "kiwoom_demo_account_format_probe.py"):
        text = (ROOT / "ops" / name).read_text()
        assert "import urllib" not in text and "urllib.request" not in text


def test_slow_token_response_still_waits_after_token_completion():
    """토큰 응답이 1.1초 넘게 걸려도 완료 후 최소 1.1초 뒤에 첫 조회를 보낸다 (가짜 시계, 실제 sleep 없음)."""
    clock, times = Clock(), []
    base = make_inner(clock, send_times=times)

    def slow(url, headers, body, timeout):
        out = base(url, headers, body, timeout)
        clock.now += 2.5 if url.endswith("/oauth2/token") else 0.3     # 응답 지연 시뮬레이션
        return out
    run_audit(TokenAdapter(slow), clock)
    stamps = [t for t, _ in times]
    # 각 전송의 응답 완료 시각 = 다음 전송 시작 - 대기. 시작 간격이 (지연 + 1.1) 이상이어야 한다.
    assert stamps[1] - stamps[0] >= 2.5 + 1.1 - 1e-9
    assert all(b - a >= 0.3 + 1.1 - 1e-9 for a, b in zip(stamps[1:], stamps[2:]))
    assert clock.slept and all(x > 0 for x in clock.slept)
