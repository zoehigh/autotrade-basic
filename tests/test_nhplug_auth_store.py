"""NHPlug 인증 임시 파일 저장소(PR B 임시파일 방식) — 오프라인 테스트.

- 실제 NH API·토큰 발급·주문·state·cache·workflow dispatch 는 없습니다. 발급 POST 는 전부 가짜 session 입니다.
- subprocess 는 (1) 이 저장소의 `python -c` 자식(가짜 session 주입, 네트워크 없음)과
  (2) `ops/run_lifecycle.sh` 의 NH 저장소 블록만 떼어 낸 bash 하네스(`uv` 는 스텁)뿐입니다.
- 모든 토큰/키는 합성(synthetic) 값입니다.
"""
import json
import os
import re
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import requests
from requests.structures import CaseInsensitiveDict

import config
from broker.base import AuthError, OrderError
from broker.nhplug import adapter as adapter_mod
from broker.nhplug import auth as auth_mod
from broker.nhplug import auth_store as store_mod
from broker.nhplug.adapter import NHPlugBroker

ROOT = Path(__file__).resolve().parents[1]
SRC = str(ROOT / "src")
APP_KEY = "SYNTH_APP_KEY_7f3a"
APP_SECRET = "SYNTH_APP_SECRET_c91e"
ACCOUNT = "99988877766"
LIVE = "https://api.nhplug.com:8443"
DEMO = "https://moapi.nhplug.com:8443"
KEY = "1001-1-trade"


def _token(n):
    return f"SYNTH_TOKEN_{n}_a1b2c3"


def _resp(status, body):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body).encode("utf-8")
    r.headers = CaseInsensitiveDict({})
    r.encoding = "utf-8"
    return r


def _token_ok(n):
    return _resp(200, {"access_token": _token(n), "expires_in": 86400})


class FakeHTTP:
    """토큰 발급 POST(`post`)와 API 요청(`request`)을 순서대로 응답하고 기록합니다."""

    def __init__(self, token=(), api=()):
        self.token = list(token)
        self.api = list(api)
        self.token_posts = []
        self.api_calls = []

    def post(self, url, **kwargs):
        self.token_posts.append(url)
        if not self.token:
            raise AssertionError("준비되지 않은 토큰 발급 POST")
        item = self.token.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def request(self, method, url, headers=None, json=None, timeout=None):
        path = url.split(":8443", 1)[-1]
        bearer = (headers or {}).get("Authorization", "").replace("Bearer ", "")
        self.api_calls.append((path, bearer))
        item = self.api.pop(0)
        if callable(item):
            item = item()
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self):
        pass


@pytest.fixture
def base(tmp_path):
    path = tmp_path / "runner_temp"
    path.mkdir(mode=0o700)
    return str(path)


@pytest.fixture
def store(base):
    return store_mod.init_store(base, KEY)


def _life(store_dir, http, key=APP_KEY, secret=APP_SECRET, domain=LIVE):
    return store_mod.NHPlugFileTokenLifecycle(store_dir, domain, key, secret, session=http)


def _state(store_dir):
    return json.loads(Path(store_dir, store_mod.STATE_NAME).read_text(encoding="utf-8"))


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.fixture(autouse=True)
def _no_real_post(monkeypatch):
    """어떤 경로로도 진짜 requests.post 가 불리면 즉시 실패 — 직접 발급 fallback 감시."""
    def boom(*a, **k):
        raise AssertionError("진짜 requests.post 호출 — fallback 금지")
    monkeypatch.setattr(requests, "post", boom)


# ── 1. init: 권한·1회성 ───────────────────────────────────────────────

def test_init_creates_private_dir_and_files(store):
    assert _mode(store) == 0o700
    names = sorted(os.listdir(store))
    assert names == sorted([store_mod.STATE_NAME, store_mod.MARKER_NAME, store_mod.LOCK_NAME, store_mod.LEASE_NAME])
    for name in names:
        assert _mode(os.path.join(store, name)) == 0o600
    state = _state(store)
    assert state["posts_used"] == 0 and state["token"] is None and state["failed"] is False


def test_init_permissions_hold_under_permissive_umask(base):
    old = os.umask(0)
    try:
        path = store_mod.init_store(base, "umask-test")
        _life(path, FakeHTTP(token=[_token_ok(1)])).current()
    finally:
        os.umask(old)
    assert _mode(path) == 0o700
    assert all(_mode(os.path.join(path, n)) == 0o600 for n in os.listdir(path))


def test_init_twice_is_refused_and_budget_not_reset(base):
    path = store_mod.init_store(base, KEY)
    http = FakeHTTP(token=[_token_ok(1)])
    _life(path, http).current()
    before = _state(path)
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        store_mod.init_store(base, KEY)
    assert _state(path) == before and before["posts_used"] == 1


def test_init_refuses_partial_leftover_dir(base):
    """init 도중 중단된 디렉터리(표식 없음)도 재초기화하지 않습니다."""
    os.mkdir(os.path.join(base, store_mod.DIR_PREFIX + KEY), 0o700)
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        store_mod.init_store(base, KEY)


def test_claim_marker_blocks_reinit_after_external_delete(base):
    """외부 삭제(terminal close 아님)는 claim 을 지우지 않으므로 재초기화가 계속 막힙니다."""
    import shutil
    path = store_mod.init_store(base, KEY)
    shutil.rmtree(path)
    assert store_mod.close_store(path) is False      # 이미 없음 — claim 보존
    assert os.path.lexists(path + store_mod.CLAIM_SUFFIX)
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        store_mod.init_store(base, KEY)


def test_terminal_close_removes_claim_and_allows_reuse(base):
    path = store_mod.init_store(base, KEY)
    assert store_mod.close_store(path) is True
    assert not os.path.exists(path)
    assert not os.path.lexists(path + store_mod.CLAIM_SUFFIX)
    assert store_mod.close_store(path) is False      # 이미 없음
    again = store_mod.init_store(base, KEY)          # cleanup 완료 후 새 lifecycle
    assert again == path and _state(again)["posts_used"] == 0


def test_close_keeps_claim_when_rmtree_fails(base, monkeypatch):
    path = store_mod.init_store(base, KEY)

    def boom(_p):
        raise OSError("rmtree 실패")
    monkeypatch.setattr(store_mod.shutil, "rmtree", boom)
    with pytest.raises(OSError):
        store_mod.close_store(path)
    monkeypatch.undo()
    assert os.path.lexists(path + store_mod.CLAIM_SUFFIX)
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        store_mod.init_store(base, KEY)


def test_close_keeps_claim_when_dir_validation_fails(base):
    """디렉터리가 심볼릭 링크로 바뀐 경우 삭제도 claim 삭제도 하지 않습니다."""
    import shutil
    path = store_mod.init_store(base, KEY)
    shutil.rmtree(path)
    target = os.path.join(base, "elsewhere")
    os.mkdir(target)
    os.symlink(target, path)
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        store_mod.close_store(path)
    assert os.path.lexists(path + store_mod.CLAIM_SUFFIX) and os.path.isdir(target)


@pytest.mark.parametrize("kind", ["symlink", "nonempty", "dir"])
def test_close_preserves_unsafe_claim(base, kind):
    path = store_mod.init_store(base, KEY)
    claim = path + store_mod.CLAIM_SUFFIX
    os.unlink(claim)
    victim = os.path.join(base, "victim")
    Path(victim).write_text("x", encoding="utf-8")
    if kind == "symlink":
        os.symlink(victim, claim)
    elif kind == "nonempty":
        Path(claim).write_text("foreign", encoding="utf-8")
    else:
        os.mkdir(claim)
    assert store_mod.close_store(path) is True
    assert not os.path.exists(path)
    assert os.path.lexists(claim) and Path(victim).read_text(encoding="utf-8") == "x"
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        store_mod.init_store(base, KEY)


@pytest.mark.parametrize("key", ["", "../x", "a/b", ".hidden", "x" * 101, "sp ace", None])
def test_init_rejects_bad_keys(base, key):
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        store_mod.init_store(base, key)


def test_init_crash_between_state_and_marker_leaves_unusable_dir(base, monkeypatch):
    calls = {"n": 0}
    real = store_mod._atomic_write

    def flaky(dirfd, name, payload):
        calls["n"] += 1
        if name == store_mod.MARKER_NAME:
            raise OSError("synthetic crash before marker")
        return real(dirfd, name, payload)

    monkeypatch.setattr(store_mod, "_atomic_write", flaky)
    with pytest.raises(OSError):
        store_mod.init_store(base, KEY)
    monkeypatch.setattr(store_mod, "_atomic_write", real)
    path = os.path.join(base, store_mod.DIR_PREFIX + KEY)
    http = FakeHTTP(token=[_token_ok(1)])
    with pytest.raises(store_mod.NHPlugAuthStoreError):      # 표식 없음 → fail-closed
        _life(path, http).current()
    with pytest.raises(store_mod.NHPlugAuthStoreError):      # 재초기화도 불가
        store_mod.init_store(base, KEY)
    assert http.token_posts == []


# ── 2. phase 간 공유·상한 (같은 프로세스 안, lifecycle 객체를 phase 로 취급) ─────────

def test_phases_share_one_token_and_one_post(store):
    http = FakeHTTP(token=[_token_ok(1)])
    tokens = [_life(store, http).current().token for _ in range(5)]     # SETTLE…VERIFY
    assert set(tokens) == {_token(1)} and len(http.token_posts) == 1
    assert _state(store)["posts_used"] == 1


def test_recovery_shared_and_total_posts_never_exceed_two(store):
    http = FakeHTTP(token=[_token_ok(1), _token_ok(2), _token_ok(3)])
    first = _life(store, http).current()
    recovered = _life(store, http).recover(first)
    assert recovered.token == _token(2) and len(http.token_posts) == 2
    # 다른 phase 가 같은 거부 세대로 복구를 요청해도 이미 새 세대가 있으니 발급 없음
    again = _life(store, http).recover(first)
    assert again.token == _token(2) and len(http.token_posts) == 2
    # 새 세대까지 거부되면 sticky fail, 세 번째 POST 없음
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        _life(store, http).recover(recovered)
    assert len(http.token_posts) == 2
    assert _state(store)["failed"] is True and _state(store)["token"] is None
    for _ in range(3):                       # 이후 모든 phase: 토큰 재사용도 발급도 없음
        with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
            _life(store, http).current()
    assert len(http.token_posts) == 2


@pytest.mark.parametrize("failure", [
    requests.exceptions.ReadTimeout("synthetic timeout"),
    requests.exceptions.ConnectionError("synthetic reset"),
    _resp(500, {}),
    _resp(403, {}),
    _resp(200, {"error": "x"}),
])
def test_initial_post_failure_is_precharged_and_sticky(store, failure):
    http = FakeHTTP(token=[failure, _token_ok(2)])
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        _life(store, http).current()
    state = _state(store)
    assert state["posts_used"] == 1 and state["failed"] is True
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        _life(store, http).current()
    assert len(http.token_posts) == 1                      # 재시도 없음


def test_recovery_post_failure_counts_and_latches(store):
    http = FakeHTTP(token=[_token_ok(1), requests.exceptions.ReadTimeout("t"), _token_ok(3)])
    first = _life(store, http).current()
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        _life(store, http).recover(first)
    assert _state(store)["posts_used"] == 2 and _state(store)["failed"] is True
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        _life(store, http).current()
    assert len(http.token_posts) == 2


def test_post_never_sent_when_precharge_not_durable(store, monkeypatch):
    http = FakeHTTP(token=[_token_ok(1)])
    monkeypatch.setattr(store_mod, "_fsync", lambda fd: (_ for _ in ()).throw(OSError(5, "synthetic EIO")))
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        _life(store, http).current()
    assert http.token_posts == []


def test_zero_one_two_post_counts(store):
    http = FakeHTTP(token=[_token_ok(1), _token_ok(2)])
    assert _state(store)["posts_used"] == 0 and http.token_posts == []
    ref = _life(store, http).current()
    assert _state(store)["posts_used"] == 1
    _life(store, http).recover(ref)
    assert _state(store)["posts_used"] == 2 and len(http.token_posts) == 2


def test_expired_token_is_not_reissued(store):
    http = FakeHTTP(token=[_resp(200, {"access_token": _token(1), "expires_in": 30}), _token_ok(2)])
    _life(store, http).current()
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):   # 최초 발급 후 만료 → 자동 재발급 없음
        _life(store, http).current()
    assert len(http.token_posts) == 1


def test_different_credentials_cannot_reuse_shared_token(store):
    http = FakeHTTP(token=[_token_ok(1), _token_ok(2)])
    _life(store, http).current()
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        _life(store, http, key="OTHER_KEY", secret="OTHER_SECRET").current()
    assert len(http.token_posts) == 1 and _state(store)["failed"] is True


def test_missing_app_key_raises_before_touching_store(base):
    path = os.path.join(base, "nonexistent")
    with pytest.raises(AuthError):
        store_mod.NHPlugFileTokenLifecycle(path, LIVE, "", "").current()


# ── 3. 손상·누락·권한 위반: 재초기화·fallback 없음 ─────────────────────────────

def _break_remove_state(p): os.unlink(os.path.join(p, store_mod.STATE_NAME))
def _break_remove_marker(p): os.unlink(os.path.join(p, store_mod.MARKER_NAME))
def _break_remove_lock(p): os.unlink(os.path.join(p, store_mod.LOCK_NAME))
def _break_garbage(p): Path(p, store_mod.STATE_NAME).write_text("{not json", encoding="utf-8")
def _break_empty(p): Path(p, store_mod.STATE_NAME).write_text("", encoding="utf-8")
def _break_marker_garbage(p): Path(p, store_mod.MARKER_NAME).write_text("zz", encoding="utf-8")
def _break_chmod_state(p): os.chmod(os.path.join(p, store_mod.STATE_NAME), 0o644)
def _break_chmod_marker(p): os.chmod(os.path.join(p, store_mod.MARKER_NAME), 0o640)
def _break_chmod_dir(p): os.chmod(p, 0o755)
def _break_chmod_lock(p): os.chmod(os.path.join(p, store_mod.LOCK_NAME), 0o666)


def _break_symlink_state(p):
    target = Path(p).parent / "evil.json"
    target.write_text(Path(p, store_mod.STATE_NAME).read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(target, 0o600)
    os.unlink(os.path.join(p, store_mod.STATE_NAME))
    os.symlink(target, os.path.join(p, store_mod.STATE_NAME))


def _break_hardlink_state(p):
    os.link(os.path.join(p, store_mod.STATE_NAME), os.path.join(p, "extra-link"))


def _break_budget_overflow(p):
    s = _state(p)
    s["posts_used"] = 3
    Path(p, store_mod.STATE_NAME).write_text(json.dumps(s), encoding="utf-8")
    os.chmod(os.path.join(p, store_mod.STATE_NAME), 0o600)


def _break_wrong_lifecycle_id(p):
    s = _state(p)
    s["lifecycle_id"] = "0" * 32
    Path(p, store_mod.STATE_NAME).write_text(json.dumps(s), encoding="utf-8")
    os.chmod(os.path.join(p, store_mod.STATE_NAME), 0o600)


def _break_extra_field(p):
    s = _state(p)
    s["extra"] = 1
    Path(p, store_mod.STATE_NAME).write_text(json.dumps(s), encoding="utf-8")
    os.chmod(os.path.join(p, store_mod.STATE_NAME), 0o600)


def _break_inconsistent(p):
    s = _state(p)
    s["posts_used"] = 0           # 토큰이 있는데 발급 0회 — 예산 되돌리기 시도
    Path(p, store_mod.STATE_NAME).write_text(json.dumps(s), encoding="utf-8")
    os.chmod(os.path.join(p, store_mod.STATE_NAME), 0o600)


def _break_remove_dir(p):
    import shutil
    shutil.rmtree(p)


BREAKERS = [
    _break_remove_state, _break_remove_marker, _break_remove_lock, _break_garbage, _break_empty,
    _break_marker_garbage, _break_chmod_state, _break_chmod_marker, _break_chmod_dir, _break_chmod_lock,
    _break_symlink_state, _break_hardlink_state, _break_budget_overflow, _break_wrong_lifecycle_id,
    _break_extra_field, _break_inconsistent, _break_remove_dir,
]


@pytest.mark.parametrize("breaker", BREAKERS, ids=lambda f: f.__name__.replace("_break_", ""))
def test_store_damage_after_init_fails_closed_without_post_or_reinit(base, breaker):
    path = store_mod.init_store(base, KEY)
    http = FakeHTTP(token=[_token_ok(1), _token_ok(2)])
    _life(path, http).current()
    breaker(path)
    snapshot = sorted(os.listdir(path)) if os.path.isdir(path) else None
    for call in (
        lambda: _life(path, http).current(),
        lambda: _life(path, http).ref_for(_token(1)),
        lambda: _life(path, http).recover(auth_mod.TokenRef(_token(1), 1, ("nhplug", LIVE + "/oauth2/token", "x" * 32))),
    ):
        with pytest.raises(store_mod.NHPlugAuthStoreError):
            call()
    assert len(http.token_posts) == 1                          # 추가 발급 0
    assert (sorted(os.listdir(path)) if os.path.isdir(path) else None) == snapshot   # 읽는 쪽은 아무것도 만들지 않음
    with pytest.raises(store_mod.NHPlugAuthStoreError):         # 재초기화 불가
        store_mod.init_store(base, KEY)


def test_fail_on_broken_store_raises_and_never_posts(base):
    path = store_mod.init_store(base, KEY)
    _break_remove_state(path)
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        _life(path, FakeHTTP()).fail("x")


# ── 4. 원자성·중단 ────────────────────────────────────────────────────

def test_rename_interrupted_keeps_old_state_and_removes_tmp(store, monkeypatch):
    http = FakeHTTP(token=[_token_ok(1)])
    before = _state(store)
    monkeypatch.setattr(store_mod, "_rename", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "synthetic")))
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        _life(store, http).current()
    monkeypatch.setattr(store_mod, "_rename", os.rename)
    assert _state(store) == before and http.token_posts == []
    assert [n for n in os.listdir(store) if ".tmp-" in n] == []


def test_dir_fsync_failure_after_rename_leaves_complete_state(store, monkeypatch):
    calls = {"n": 0}
    real = os.fsync

    def flaky(fd):
        calls["n"] += 1
        if calls["n"] == 2:          # 1: 파일 fsync, 2: 디렉터리 fsync
            raise OSError(5, "synthetic dir fsync")
        return real(fd)

    monkeypatch.setattr(store_mod, "_fsync", flaky)
    http = FakeHTTP(token=[_token_ok(1)])
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        _life(store, http).current()
    monkeypatch.setattr(store_mod, "_fsync", real)
    state = _state(store)                       # 읽을 수 있는 완전한 JSON, 선차감이 이미 반영됨
    assert state["posts_used"] == 1 and http.token_posts == []
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):      # 최초 발급이 소비된 상태 → 재발급 없음
        _life(store, http).current()
    assert http.token_posts == []


def test_token_save_failure_after_post_closes_without_using_token(store, monkeypatch):
    http = FakeHTTP(token=[_token_ok(1)])
    real = store_mod._atomic_write
    calls = {"n": 0}

    def flaky(dirfd, name, payload):
        calls["n"] += 1
        if calls["n"] == 2:            # 선차감(1) 성공, 토큰 저장(2) 실패, latch 저장(3) 성공
            raise OSError(28, "synthetic ENOSPC")
        return real(dirfd, name, payload)

    monkeypatch.setattr(store_mod, "_atomic_write", flaky)
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        _life(store, http).current()
    monkeypatch.setattr(store_mod, "_atomic_write", real)
    state = _state(store)
    assert state["token"] is None and state["failed"] is True and state["posts_used"] == 1
    assert len(http.token_posts) == 1


def test_lock_timeout_fails_closed_without_post(store, monkeypatch):
    import fcntl
    holder = os.open(os.path.join(store, store_mod.LOCK_NAME), os.O_RDWR)
    fcntl.flock(holder, fcntl.LOCK_EX)
    monkeypatch.setattr(store_mod, "LOCK_TIMEOUT_SECONDS", 0.2)
    http = FakeHTTP(token=[_token_ok(1)])
    try:
        with pytest.raises(store_mod.NHPlugAuthStoreError):
            _life(store, http).current()
    finally:
        os.close(holder)
    assert http.token_posts == []


# ── 5. 동시성: 스레드·프로세스 ─────────────────────────────────────────────

CHILD = textwrap.dedent('''
    import json, os, sys, time
    sys.path.insert(0, {src!r})
    import requests
    from requests.structures import CaseInsensitiveDict
    from broker.nhplug.auth_store import NHPlugFileTokenLifecycle
    from broker.nhplug.auth import NHPlugAuthLifecycleError

    store, log, mode, action = sys.argv[1:5]

    def resp(n):
        r = requests.Response(); r.status_code = 200
        r._content = json.dumps({{"access_token": "SYNTH_TOKEN_%d_a1b2c3" % n, "expires_in": 86400}}).encode()
        r.headers = CaseInsensitiveDict({{}}); r.encoding = "utf-8"; return r

    class S:
        def post(self, url, **kw):
            fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.write(fd, b"POST\\n"); os.fsync(fd); os.close(fd)
            n = open(log).read().count("POST")
            time.sleep(0.05)
            if mode == "die":
                os._exit(9)
            if mode == "timeout":
                raise requests.exceptions.ReadTimeout("synthetic")
            return resp(n)

    life = NHPlugFileTokenLifecycle(store, "https://api.nhplug.com:8443", "SYNTH_APP_KEY_7f3a",
                                    "SYNTH_APP_SECRET_c91e", session=S())
    try:
        ref = life.current()
        if action == "recover":
            ref = life.recover(ref)
        print(json.dumps({{"ok": True, "token": ref.token}}))
    except NHPlugAuthLifecycleError as e:
        print(json.dumps({{"ok": False, "err": type(e).__name__}}))
''').format(src=SRC)


def _run_child(store, log, mode="ok", action="current"):
    env = {k: v for k, v in os.environ.items() if k != "NHPLUG_AUTH_STORE_DIR"}
    return subprocess.Popen(
        [sys.executable, "-I", "-c", CHILD, store, str(log), mode, action],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True,
    )


def _wait(procs):
    outs = []
    for p in procs:
        out, err = p.communicate(timeout=60)
        outs.append((p.returncode, out.strip(), err))
    return outs


def _last_json(out):
    return json.loads(out.strip().splitlines()[-1])


def _posts(log):
    return Path(log).read_text().count("POST") if Path(log).exists() else 0


def test_subprocess_phases_share_token_and_single_post(store, tmp_path):
    log = tmp_path / "posts.log"
    results = [_wait([_run_child(store, log)])[0] for _ in range(5)]        # 순차 phase 5개
    assert all(rc == 0 for rc, _o, _e in results)
    assert {_last_json(o)["token"] for _rc, o, _e in results} == {_token(1)}
    assert _posts(log) == 1


def test_concurrent_processes_issue_exactly_one_post(store, tmp_path):
    log = tmp_path / "posts.log"
    outs = _wait([_run_child(store, log) for _ in range(8)])
    assert all(rc == 0 for rc, _o, _e in outs), outs
    assert {_last_json(o)["token"] for _rc, o, _e in outs} == {_token(1)}
    assert _posts(log) == 1 and _state(store)["posts_used"] == 1


def test_concurrent_recover_issues_exactly_two_posts_total(store, tmp_path):
    log = tmp_path / "posts.log"
    outs = _wait([_run_child(store, log, action="recover") for _ in range(6)])
    assert all(rc == 0 for rc, _o, _e in outs), outs
    assert _posts(log) <= 2 and _state(store)["posts_used"] <= 2
    assert not _state(store)["failed"] or _posts(log) == 2


def test_concurrent_threads_in_process_issue_one_post(store):
    http = FakeHTTP(token=[_token_ok(1), _token_ok(2)])
    results, errors = [], []

    def work():
        try:
            results.append(_life(store, http).current().token)
        except Exception as error:   # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert not errors and set(results) == {_token(1)} and len(http.token_posts) == 1


def test_process_dying_mid_post_keeps_precharge_and_blocks_next_phase(store, tmp_path):
    log = tmp_path / "posts.log"
    [(rc, _o, _e)] = _wait([_run_child(store, log, mode="die")])
    assert rc == 9 and _posts(log) == 1 and _state(store)["posts_used"] == 1
    [(rc2, out2, _e2)] = _wait([_run_child(store, log)])
    assert rc2 == 0 and _last_json(out2)["ok"] is False and _posts(log) == 1


def test_subprocess_timeout_counts_and_latches_for_other_processes(store, tmp_path):
    log = tmp_path / "posts.log"
    [(_rc, out, _e)] = _wait([_run_child(store, log, mode="timeout")])
    assert _last_json(out)["ok"] is False
    [(_rc2, out2, _e2)] = _wait([_run_child(store, log)])
    assert _last_json(out2)["ok"] is False and _posts(log) == 1


# ── 6. 누출 검사 ──────────────────────────────────────────────────────

def test_token_only_in_state_file_and_no_secrets_on_disk(base, store, capsys):
    http = FakeHTTP(token=[_token_ok(1), _token_ok(2)])
    ref = _life(store, http).current()
    _life(store, http).recover(ref)
    out = capsys.readouterr()
    holders = []
    for root, _dirs, files in os.walk(os.path.dirname(store)):
        for name in files:
            text = Path(root, name).read_bytes().decode("utf-8", "replace")
            for secret in (APP_KEY, APP_SECRET, ACCOUNT):
                assert secret not in text, f"비밀값이 {name} 에 있음"
            if _token(2) in text:
                holders.append(name)
    assert holders == [store_mod.STATE_NAME]
    assert _token(1) not in Path(store, store_mod.STATE_NAME).read_text()        # 거부된 세대는 지워짐
    for text in (out.out, out.err):
        for secret in (APP_KEY, APP_SECRET, _token(1), _token(2)):
            assert secret not in text
    assert not any(_token(2) in v for v in os.environ.values())                 # env 로 새지 않음


def test_error_messages_never_contain_token_or_secrets(store):
    leak = _resp(200, {"error": APP_KEY, "error_description": f"{APP_SECRET} Bearer {_token(9)}"})
    http = FakeHTTP(token=[leak])
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError) as caught:
        _life(store, http).current()
    text = str(caught.value) + Path(store, store_mod.STATE_NAME).read_text()
    for secret in (APP_KEY, APP_SECRET, _token(9)):
        assert secret not in text


def test_store_dir_from_env_returns_path_only(monkeypatch, store):
    monkeypatch.delenv("TRADE_MODE", raising=False)
    monkeypatch.setenv(store_mod.STORE_ENV, store)
    assert store_mod.store_dir_from_env() == store
    monkeypatch.setenv("TRADE_MODE", "REPAIR")
    assert store_mod.store_dir_from_env() is None
    monkeypatch.setenv("TRADE_MODE", "LIVE")
    monkeypatch.setenv(store_mod.STORE_ENV, "  ")
    assert store_mod.store_dir_from_env() is None


# ── 7. stale 정리: 소유/age/lock 구분 ───────────────────────────────────

def _make_old_dir(base, name, age=7200.0, with_lease=True):
    path = os.path.join(base, store_mod.DIR_PREFIX + name)
    os.mkdir(path, 0o700)
    if with_lease:
        fd = os.open(os.path.join(path, store_mod.LEASE_NAME), os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
    old = time.time() - age
    os.utime(path, (old, old))
    return path


def test_sweep_removes_only_dead_old_owned_dirs(base):
    import fcntl
    dead = _make_old_dir(base, "dead")
    dead_partial = _make_old_dir(base, "dead-partial", with_lease=False)
    fresh = _make_old_dir(base, "fresh", age=10.0)
    active = _make_old_dir(base, "active")
    lease_fd = os.open(os.path.join(active, store_mod.LEASE_NAME), os.O_RDONLY)
    fcntl.flock(lease_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    other = os.path.join(base, "other-dir")
    os.mkdir(other)
    old = time.time() - 7200
    os.utime(other, (old, old))
    link_target = os.path.join(base, "victim")
    os.mkdir(link_target)
    link = os.path.join(base, store_mod.DIR_PREFIX + "symlink")
    os.symlink(link_target, link)
    file_like = os.path.join(base, store_mod.DIR_PREFIX + "file")
    Path(file_like).write_text("x")
    try:
        removed = store_mod.sweep_stale(base, keep_name=store_mod.DIR_PREFIX + "keep")
    finally:
        os.close(lease_fd)
    assert sorted(removed) == sorted([os.path.basename(dead), os.path.basename(dead_partial)])
    for survivor in (fresh, active, other, link_target, link, file_like):
        assert os.path.lexists(survivor), survivor
    assert not os.path.exists(dead) and not os.path.exists(dead_partial)


def test_init_sweeps_stale_but_keeps_active_lifecycle(base):
    stale = _make_old_dir(base, "stale")
    active = store_mod.init_store(base, "active-one")
    old = time.time() - 7200
    os.utime(active, (old, old))
    import fcntl
    lease = os.open(os.path.join(active, store_mod.LEASE_NAME), os.O_RDONLY)
    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        new = store_mod.init_store(base, "new-one")
    finally:
        os.close(lease)
    assert not os.path.exists(stale) and os.path.isdir(active) and os.path.isdir(new)


# ── 8. 어댑터 통합: 직접 CLI 의미·복구·주문 ────────────────────────────────

def _make_broker(monkeypatch, http, *, mode="real", env_dir=None, trade_mode="LIVE"):
    if env_dir:
        monkeypatch.setenv(store_mod.STORE_ENV, env_dir)
    else:
        monkeypatch.delenv(store_mod.STORE_ENV, raising=False)
    monkeypatch.setenv("TRADE_MODE", trade_mode)
    monkeypatch.setattr(config, "BROKER_MODE", mode, raising=False)
    monkeypatch.setattr(config, "HTTP_TIMEOUT", (1, 1), raising=False)
    monkeypatch.setattr(config, "BROKER_CONFIG", {
        "app_key": APP_KEY, "app_secret": APP_SECRET, "account_no": ACCOUNT,
        "acct_type": "01" if mode == "real" else "03",
        "domain": LIVE if mode == "real" else DEMO, "live_domain": LIVE,
    }, raising=False)
    monkeypatch.setattr(adapter_mod.time, "sleep", lambda *_a, **_k: None)
    broker = NHPlugBroker()
    broker._rate_limit_wait = 0
    broker._session._session = http
    return broker


def _price_ok():
    return _resp(200, {"message": {"msg_code": "", "usr_msg": "", "dvlp_msg": ""},
                       "Output_0": {"trdprc": "52.0", "open_prc": "50.0"}})


def _igw():
    return _resp(401, {"message": {"msg_code": "IGW40043", "usr_msg": "synthetic"}})


def test_direct_cli_without_env_keeps_in_memory_lifecycle(monkeypatch):
    broker = _make_broker(monkeypatch, FakeHTTP(token=[_token_ok(1)], api=[_price_ok()]))
    assert isinstance(broker._auth, auth_mod.NHPlugTokenLifecycle)
    broker.get_stock_price("TQQQ", "NAS")
    assert broker._auth.post_attempts == 1


def test_repair_and_empty_env_do_not_use_file_backend(monkeypatch, store):
    broker = _make_broker(monkeypatch, FakeHTTP(), env_dir=store, trade_mode="REPAIR")
    assert isinstance(broker._auth, auth_mod.NHPlugTokenLifecycle)
    assert _state(store)["posts_used"] == 0


def test_env_selects_file_backend_and_shares_across_brokers(monkeypatch, store):
    http = FakeHTTP(token=[_token_ok(1)], api=[_price_ok(), _price_ok()])
    first = _make_broker(monkeypatch, http, env_dir=store)
    second = _make_broker(monkeypatch, http, env_dir=store)
    assert isinstance(first._auth, store_mod.NHPlugFileTokenLifecycle)
    first.get_stock_price("TQQQ", "NAS")
    second.get_stock_price("SOXL", "AMS")
    assert len(http.token_posts) == 1 and [b for _p, b in http.api_calls] == [_token(1)] * 2


def test_read_recovery_through_file_store_is_two_posts_total(monkeypatch, store):
    http = FakeHTTP(token=[_token_ok(1), _token_ok(2)], api=[_igw(), _price_ok()])
    broker = _make_broker(monkeypatch, http, env_dir=store)
    assert broker.get_stock_price("TQQQ", "NAS").last == 52.0
    assert len(http.token_posts) == 2 and _state(store)["recovery_used"] is True
    assert [b for _p, b in http.api_calls] == [_token(1), _token(2)]


def test_second_read_failure_sets_shared_sticky_latch(monkeypatch, store):
    http = FakeHTTP(token=[_token_ok(1), _token_ok(2), _token_ok(3)], api=[_igw(), _igw()])
    broker = _make_broker(monkeypatch, http, env_dir=store)
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.get_stock_price("TQQQ", "NAS")
    assert _state(store)["failed"] is True and len(http.token_posts) == 2
    later = _make_broker(monkeypatch, http, env_dir=store)           # 다음 phase 의 새 broker
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        later.get_stock_price("TQQQ", "NAS")
    assert len(http.token_posts) == 2 and len(http.api_calls) == 2


def test_recovery_issue_failure_sets_shared_latch(monkeypatch, store):
    http = FakeHTTP(token=[_token_ok(1), requests.exceptions.ReadTimeout("t")], api=[_igw()])
    broker = _make_broker(monkeypatch, http, env_dir=store)
    with pytest.raises(auth_mod.NHPlugAuthLifecycleError):
        broker.get_stock_price("TQQQ", "NAS")
    assert _state(store)["failed"] is True and _state(store)["posts_used"] == 2


def test_order_igw40043_has_no_recovery_no_resend_and_keeps_fence(monkeypatch, store):
    http = FakeHTTP(token=[_token_ok(1), _token_ok(2)], api=[_igw(), _price_ok()])
    broker = _make_broker(monkeypatch, http, env_dir=store)
    with pytest.raises(OrderError):
        broker.place_order("TQQQ", broker.exchange_code("NAS"), "BUY", 1, 50.0, "LIMIT")
    assert len(http.token_posts) == 1 and len(http.api_calls) == 1      # 재발급 0, 재전송 0
    assert _state(store)["failed"] is True
    assert http.api[0] is not None                                       # 두 번째 응답은 소비되지 않음


def test_order_store_failure_before_send_sends_nothing_and_does_not_fallback(monkeypatch, store):
    http = FakeHTTP(token=[_token_ok(1)], api=[_price_ok()])
    broker = _make_broker(monkeypatch, http, env_dir=store)
    _break_remove_state(store)
    with pytest.raises(AuthError):
        broker.place_order("TQQQ", broker.exchange_code("NAS"), "BUY", 1, 50.0, "LIMIT")
    assert http.token_posts == [] and http.api_calls == []


def test_order_rejection_not_masked_when_latch_write_fails(monkeypatch, store):
    """주문 IGW40043 뒤 latch 저장이 깨져도 OrderError(fence 유지)가 그대로 올라옵니다."""
    def igw_and_break():
        _break_remove_state(store)
        return _igw()

    http = FakeHTTP(token=[_token_ok(1)], api=[igw_and_break])
    broker = _make_broker(monkeypatch, http, env_dir=store)
    with pytest.raises(OrderError):
        broker.place_order("TQQQ", broker.exchange_code("NAS"), "BUY", 1, 50.0, "LIMIT")
    assert len(http.api_calls) == 1


def test_read_store_failure_does_not_fallback_to_direct_post(monkeypatch, store):
    http = FakeHTTP(token=[_token_ok(1)], api=[_price_ok()])
    broker = _make_broker(monkeypatch, http, env_dir=store)
    _break_garbage(store)
    with pytest.raises(AuthError):
        broker.get_stock_price("TQQQ", "NAS")
    assert http.token_posts == [] and http.api_calls == []


# ── 9. 다른 브로커·정적 계약 ──────────────────────────────────────────────

def test_other_broker_modules_do_not_reference_file_store():
    for broker_dir in ("kis", "kiwoom", "ls", "toss", "meritz"):
        for path in (ROOT / "src" / "broker" / broker_dir).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            assert "auth_store" not in text and "NHPLUG_AUTH_STORE_DIR" not in text, path
    users = [p for p in (ROOT / "src").rglob("*.py") if "auth_store" in p.read_text(encoding="utf-8")]
    assert {p.name for p in users} == {"adapter.py"}


def test_only_run_lifecycle_sh_bootstraps_and_no_workflow_exports_token():
    mentions = [
        p for p in list((ROOT / "ops").rglob("*")) + list((ROOT / ".github").rglob("*"))
        if p.is_file() and "nhplug_auth_store.py" in p.read_text(encoding="utf-8", errors="ignore")
    ]
    assert {p.name for p in mentions} == {"run_lifecycle.sh"}
    workflows = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / ".github" / "workflows").glob("*.yml"))
    assert "NHPLUG_AUTH_STORE_DIR" not in workflows              # env 는 스크립트 안에서만 export
    assert "access_token" not in (ROOT / "ops" / "run_lifecycle.sh").read_text(encoding="utf-8")
    uses_store = [p.name for p in (ROOT / ".github" / "workflows").glob("*.yml")
                  if "run_lifecycle.sh" in p.read_text(encoding="utf-8")]
    assert uses_store == ["trade_base.yml"]                      # verify.yml·backup·install 은 사용 안 함


# ── 10. run_lifecycle.sh NH 블록 (bash 하네스, uv 는 스텁) ──────────────────

def _extract_block():
    text = (ROOT / "ops" / "run_lifecycle.sh").read_text(encoding="utf-8")
    start = text.index("# ══ NH 인증 임시 저장소")
    end = text.index("# ── 단일 단계 / 레거시 실행")
    return text[start:end]


def _run_block(tmp_path, env_extra, tail="", broker="nhplug", live_norm="LIVE", keep_runner_temp=True, close_fails=False):
    runner_temp = tmp_path / "rt"
    runner_temp.mkdir(exist_ok=True)
    stubs = tmp_path / "bin"
    stubs.mkdir(exist_ok=True)
    stub = stubs / "uv"
    # `uv run python <args...>` → 현재 파이썬으로 같은 인자 실행 (네트워크·패키지 설치 없음)
    fail = '[[ "$2" == "close" ]] && exit 1\n' if close_fails else ""
    stub.write_text(f'#!/usr/bin/env bash\nshift 2\n{fail}exec "{sys.executable}" "$@"\n')
    stub.chmod(0o755)
    script = tmp_path / "harness.sh"
    script.write_text(
        "set -eo pipefail\n"
        'set_outcome() { echo "OUTCOME:$1:$2"; }\n'
        f'live_norm="{live_norm}"\n'
        + _extract_block()
        + 'echo "DIR=${NHPLUG_AUTH_STORE_DIR:-}"\n'
        + tail
    )
    env = {"PATH": f"{stubs}:{os.environ['PATH']}", "BROKER": broker, "HOME": str(tmp_path)}
    if keep_runner_temp:
        env["RUNNER_TEMP"] = str(runner_temp)
    env.update(env_extra)
    return subprocess.run(["bash", str(script)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60), runner_temp


GH = {"GITHUB_RUN_ID": "555", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_JOB": "trade"}


def test_shell_block_creates_exports_path_only_and_cleans_on_exit(tmp_path):
    result, rt = _run_block(tmp_path, GH)
    assert result.returncode == 0, result.stderr
    dir_line = [ln for ln in result.stdout.splitlines() if ln.startswith("DIR=")][0]
    created = dir_line[4:]
    assert created.startswith(str(rt / "nhplug-auth-555-1-trade"))
    assert not os.path.exists(created)                              # EXIT trap 이 지움
    assert not (rt / "nhplug-auth-555-1-trade.init").exists()     # terminal close 성공 → claim 도 정리
    assert "token" not in result.stdout.lower().replace("토큰", "")


def test_shell_block_second_run_same_key_reusable_after_terminal_close(tmp_path):
    first, rt = _run_block(tmp_path, GH)
    assert first.returncode == 0 and list(rt.iterdir()) == []
    second, _ = _run_block(tmp_path, GH)
    assert second.returncode == 0 and "DIR=" in second.stdout and list(rt.iterdir()) == []


def test_shell_block_refused_when_claim_left_by_unclosed_lifecycle(tmp_path):
    """terminal close 가 안 된 lifecycle(claim 만 남음)은 같은 키로 재초기화되지 않습니다."""
    (tmp_path / "rt").mkdir()
    (tmp_path / "rt" / "nhplug-auth-555-1-trade.init").write_text("")
    second, _ = _run_block(tmp_path, GH)
    assert second.returncode == 1 and "OUTCOME:NOT_STARTED" in second.stdout and "DIR=" not in second.stdout


def test_shell_fallback_cleanup_removes_dir_and_claim_when_cli_close_fails(tmp_path):
    """CLI close 실패 → fallback rm 이 디렉터리를 실제로 지운 뒤에만 claim 도 지웁니다."""
    result, rt = _run_block(tmp_path, GH, close_fails=True)
    assert result.returncode == 0 and list(rt.iterdir()) == []


def test_shell_fallback_keeps_claim_when_dir_not_removed(tmp_path):
    """fallback 이 디렉터리를 못 지우면(삭제 불가) claim 을 남겨 fail-closed."""
    tail = 'chmod 0500 "$RUNNER_TEMP"\n'          # rt 쓰기 금지 → rm -rf 실패
    result, rt = _run_block(tmp_path, GH, tail=tail, close_fails=True)
    try:
        names = sorted(p.name for p in rt.iterdir())
        assert "nhplug-auth-555-1-trade.init" in names and "nhplug-auth-555-1-trade" in names
    finally:
        os.chmod(rt, 0o700)


@pytest.mark.parametrize("extra,kwargs", [
    (GH, {"broker": "kis"}),
    (GH, {"broker": "nhplug", "live_norm": "REPAIR"}),
    (GH, {"broker": "kiwoom"}),
])
def test_shell_block_skips_non_nh_and_repair(tmp_path, extra, kwargs):
    result, rt = _run_block(tmp_path, extra, **kwargs)
    assert result.returncode == 0 and "DIR=\n" in result.stdout + "\n"
    assert list(rt.iterdir()) == []


def test_shell_block_fails_closed_without_runner_temp(tmp_path):
    result, _ = _run_block(tmp_path, GH, keep_runner_temp=False)
    assert result.returncode == 1 and "OUTCOME:NOT_STARTED" in result.stdout


def test_shell_block_refuses_preset_store_env(tmp_path):
    result, rt = _run_block(tmp_path, {**GH, "NHPLUG_AUTH_STORE_DIR": "/somewhere"})
    assert result.returncode == 1 and "OUTCOME:NOT_STARTED" in result.stdout
    assert list(rt.iterdir()) == []


@pytest.mark.parametrize("sig,code", [("TERM", 143), ("INT", 130), ("HUP", 129)])
def test_shell_block_cleans_up_on_signals(tmp_path, sig, code):
    tail = f'kill -{sig} $$\nsleep 5\n'
    result, rt = _run_block(tmp_path, GH, tail=tail)
    assert result.returncode == code, (result.returncode, result.stderr)
    assert not (rt / "nhplug-auth-555-1-trade").exists()


def test_shell_block_cleans_up_on_failure_exit(tmp_path):
    result, rt = _run_block(tmp_path, GH, tail="exit 7\n")
    assert result.returncode == 7 and not (rt / "nhplug-auth-555-1-trade").exists()


def test_shell_block_holds_lease_while_running(tmp_path):
    """실행 중에는 lease flock 이 잡혀 있어 stale 정리가 지우지 못합니다."""
    script_tail = textwrap.dedent(f'''
        "{sys.executable}" -I - <<'PY'
        import fcntl, os
        fd = os.open(os.environ["NHPLUG_AUTH_STORE_DIR"] + "/lease", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            print("LEASE_FREE")
        except OSError:
            print("LEASE_HELD")
        PY
    ''')
    result, _ = _run_block(tmp_path, GH, tail=script_tail)
    assert result.returncode == 0, result.stderr
    assert "LEASE_HELD" in result.stdout


# ── 11. CLI ───────────────────────────────────────────────────────────

def test_cli_init_prints_path_only_and_close(tmp_path):
    runner_temp = tmp_path / "rt"
    runner_temp.mkdir()
    run = lambda *a: subprocess.run([sys.executable, "-I", str(ROOT / "ops" / "nhplug_auth_store.py"), *a],
                                    capture_output=True, text=True, timeout=60)
    out = run("init", "--base", str(runner_temp), "--key", "k-1")
    assert out.returncode == 0 and out.stdout.strip() == str(runner_temp / "nhplug-auth-k-1") and out.stderr == ""
    again = run("init", "--base", str(runner_temp), "--key", "k-1")
    assert again.returncode == 1 and again.stdout == ""
    assert run("close", out.stdout.strip()).returncode == 0
    assert run("close", out.stdout.strip()).returncode == 0       # 이미 없어도 정상
    assert run("init", "--base", str(runner_temp), "--key", "k-1").returncode == 0   # terminal close 후 새 lifecycle 로 재사용
    assert run("close", str(tmp_path)).returncode == 1            # 이름 규칙 밖은 지우지 않음
    assert tmp_path.exists()


def test_close_refuses_symlink_and_foreign_names(base):
    target = os.path.join(base, "victim")
    os.mkdir(target)
    link = os.path.join(base, store_mod.DIR_PREFIX + "lnk")
    os.symlink(target, link)
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        store_mod.close_store(link)
    with pytest.raises(store_mod.NHPlugAuthStoreError):
        store_mod.close_store(os.path.join(base, "victim"))
    assert os.path.isdir(target)


# ── 리뷰 보완: _token_and_ref 는 current() 의 단일 snapshot 만 씁니다 ─────────

@pytest.mark.parametrize("backend", ["file", "memory"])
def test_token_and_ref_uses_single_current_snapshot(monkeypatch, store, backend):
    """current() 직후 세대가 바뀌어도(ref_for 가 None/다른 ref) token 과 ref 가 같은 snapshot 이어야 한다."""
    http = FakeHTTP(token=[_token_ok(1)])
    if backend == "file":
        broker = _make_broker(monkeypatch, http, env_dir=store)
        assert isinstance(broker._auth, store_mod.NHPlugFileTokenLifecycle)
    else:
        auth_mod._TOKEN_CACHE.clear()
        broker = _make_broker(monkeypatch, http)
        assert isinstance(broker._auth, auth_mod.NHPlugTokenLifecycle)

    def racing_ref_for(token):
        raise AssertionError("ref_for 를 별도로 호출하면 snapshot 이 갈라진다")
    monkeypatch.setattr(broker._auth, "ref_for", racing_ref_for)

    token, ref = broker._token_and_ref()
    assert token == _token(1)
    assert ref is not None and ref.token == token
    assert ref.generation == broker._auth.current().generation
    assert len(http.token_posts) == 1
