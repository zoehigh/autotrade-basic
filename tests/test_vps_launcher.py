"""`ops/vps/launcher.py` — 가짜 uv 로 실제 `ops/run_lifecycle.sh` 를 실행합니다 (브로커·네트워크 없음)."""
import fcntl
import json
import os
import re
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "src", ROOT / "ops" / "vps", ROOT / "tests"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import gate  # noqa: E402
import launcher  # noqa: E402

REVISION = "a" * 40
SECRETS = {
    "NHPLUG_APP_KEY": "dummy-key",
    "NHPLUG_APP_SECRET": "dummy-secret",
    "NHPLUG_ACCT_NO": "00000000",
    "ACCOUNT_FINGERPRINT_SECRET": "synthetic-fingerprint-secret",
}
FULL = ["GATE", "SETTLE", "PREVIEW", "APPROVE", "EXECUTE", "VERIFY"]
GATE = {
    "window": "open", "session": "2026-12-15", "reason": "주문 가능", "wait_seconds": 0,
    "settlement_due": "true", "settled_session": "2026-12-14", "state_hold": "",
    "state_status": "ok", "state_warning": "",
}
# 가짜 uv 를 감싸 STUB 설정을 넣고, 봇 호출마다 환경·열린 파일을 남깁니다. 런처는 환경을 새로
# 만들기 때문에 테스트의 값은 이 래퍼를 통해서만 전달됩니다.
WRAPPER = """#!{python}
import json, os, sys
os.environ["STUB_CONFIG"] = {config!r}
os.environ["STUB_LOG"] = {log!r}
if sys.argv[3] == "trading_bot.py":
    opened = []
    for name in os.listdir("/proc/self/fd"):
        try:
            opened.append(os.readlink("/proc/self/fd/" + name))
        except OSError:
            pass
    with open({envlog!r}, "a") as handle:
        handle.write(json.dumps({{"env": dict(os.environ), "cwd": os.getcwd(), "fds": opened}}) + "\\n")
    hook = {hook!r}
    if hook:
        exec(hook)
os.execv({python!r}, [{python!r}, {mock!r}, *sys.argv[1:]])
"""


class Site:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.release = tmp_path / "release"
        ignore = shutil.ignore_patterns("__pycache__", ".env", "mock_actions")
        for name in ("src", "ops"):
            shutil.copytree(ROOT / name, self.release / name, ignore=ignore)
        for name in ("trading_bot.py", "pyproject.toml"):
            shutil.copy(ROOT / name, self.release / name)
        (self.release / ".venv").mkdir()
        (self.release / "REVISION").write_text(REVISION + "\n")
        self.locks = tmp_path / "locks"
        self.locks.mkdir()
        self.account = self.make_account("a")
        self.environ = dict(SECRETS)
        self.calls = tmp_path / "calls.log"
        self.envlog = tmp_path / "env.log"

    def make_account(self, name, state=None, acct_no="00000000", init_head=True):
        account = self.tmp / f"acct-{name}"
        (account / "state").mkdir(parents=True)
        if state is None:
            import nhplug_manual_state

            guard = nhplug_manual_state.expected_guard(
                {**SECRETS, "NHPLUG_ACCT_NO": acct_no}, "3")
            state = {s: {"T": 0.0, "account_guard": guard} for s in ("TQQQ", "SOXL")}
        (account / "state" / ".state.json").write_text(json.dumps(state))
        if init_head and state:
            secrets = {**SECRETS, "NHPLUG_ACCT_NO": acct_no}
            try:
                gate.init(account, secrets, "3", "TQQQ:NAS,SOXL:AMS", REVISION)
            except gate.GateRefused:
                pass
        return account

    def config(self, account=None, extra="", hook="", stub=None, **overrides):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        wrapper = bin_dir / "uv"
        wrapper.write_text(WRAPPER.format(
            python=sys.executable, config=json.dumps(stub or {"gate": GATE}), log=str(self.calls),
            envlog=str(self.envlog), hook=hook, mock=str(ROOT / "ops" / "mock_actions" / "bin" / "uv"),
        ))
        wrapper.chmod(0o755)
        values = {
            "BROKER": "nhplug", "BROKER_MODE": "demo", "TRADE_MODE": "DRY",
            "NHPLUG_STATE_EPOCH": "3", "ACCOUNT_DIR": str(account or self.account),
            "LOCK_DIR": str(self.locks), "RELEASE_REVISION": REVISION,
            "UV_BIN_DIR": str(bin_dir), "TQQQ_SEED": "1000", "SOXL_SEED": "1000",
        }
        values.update(overrides)
        path = self.tmp / "account.conf"
        path.write_text("".join(f"{k}={v}\n" for k, v in values.items()) + extra)
        return path

    def launch(self, **kwargs):
        config = self.config(**kwargs)
        return launcher.launch(config, self.environ, release=self.release)

    def phases(self):
        if not self.calls.exists():
            return []
        return [line.split()[0] for line in self.calls.read_text().splitlines()]

    def bot_calls(self):
        return [json.loads(line) for line in self.envlog.read_text().splitlines()]

    def tree(self):
        return sorted(
            (str(p.relative_to(self.release)), p.stat().st_mtime_ns)
            for p in self.release.rglob("*") if "__pycache__" not in p.parts
        )


_REAL_BOT_ENV = launcher.bot_env


@pytest.fixture
def site(tmp_path, monkeypatch):
    # 운영 launcher 는 RUNNER_TEMP 를 주지 않습니다(NH 파일 인증 저장소는 hosted 러너 전용).
    # 이 하네스는 NH 단계 흐름을 검증하려고 테스트 안에서만 임시 RUNNER_TEMP 를 주입합니다.
    def with_runner_temp(*args, **kwargs):
        env = _REAL_BOT_ENV(*args, **kwargs)
        env["RUNNER_TEMP"] = env["TMPDIR"]
        return env
    monkeypatch.setattr(launcher, "bot_env", with_runner_temp)
    return Site(tmp_path)


def test_real_launcher_bot_env_never_provides_runner_temp(tmp_path):
    """VPS 경로에서 NH 파일 토큰 저장소를 켜지 않는다 — 실제 bot_env 는 RUNNER_TEMP 를 넣지 않는다."""
    run_dir = tmp_path / "run"
    env = _REAL_BOT_ENV({}, {}, tmp_path / "release", run_dir, tmp_path / "acct", "rid", "rev")
    assert "RUNNER_TEMP" not in env
    assert "NHPLUG_AUTH_STORE_DIR" not in env


@pytest.fixture
def live(monkeypatch):
    """게이트 구현 전의 LIVE 차단을 테스트 안에서만 풉니다 (가짜 uv)."""
    monkeypatch.setattr(launcher, "LIVE_ENABLED", True)
    monkeypatch.setattr(launcher, "LIVE_REQUIRES_BACKUP", False)


# ── LIVE 차단 ────────────────────────────────────────────────────


def test_live_is_blocked_before_anything_happens(site):
    assert launcher.LIVE_ENABLED is False
    site.environ.update(LIVE_ENABLED="1", TRADE_MODE="LIVE")
    with pytest.raises(launcher.Refused, match="LIVE"):
        site.launch(TRADE_MODE="LIVE")
    assert not (site.account / "runs").exists()
    assert list(site.locks.iterdir()) == []
    assert site.phases() == []


@pytest.mark.parametrize("mode", ["live", " ", "REPAIR", "INVALID"])
def test_only_explicit_dry_or_live_is_accepted(site, mode):
    with pytest.raises(launcher.Refused):
        site.launch(TRADE_MODE=mode)
    assert site.phases() == []


@pytest.mark.parametrize("line", [
    "LIVE_ENABLED=1", "STATE_REPAIR_ONLY=true", "TQQQ_FORCE_T=9", "FORCE_T_REINFERENCE=true",
    "AUTO_EXECUTE=true", "RUN_PHASE=EXECUTE", "PLAN_DIR=/tmp/p", "APPROVALS_DIR=/tmp/a",
    "STATE_FILE=/tmp/s", "NHPLUG_APP_SECRET=x", "TQQQ_SEED=1", "no-equals",
])
def test_unknown_secret_and_repair_settings_are_refused(site, line):
    with pytest.raises(launcher.Refused):
        site.launch(extra=line + "\n")
    assert site.phases() == []


# ── 시작 전 확인 ─────────────────────────────────────────────────


@pytest.mark.parametrize("overrides", [
    {"BROKER": "kis"}, {"BROKER_MODE": "real"}, {"NHPLUG_STATE_EPOCH": "0"},
    {"RELEASE_REVISION": "b" * 40}, {"RELEASE_REVISION": ""}, {"ACCOUNT_DIR": "relative"},
    {"LOCK_DIR": "/nonexistent-lock-dir"},
])
def test_invalid_settings_are_refused(site, overrides):
    with pytest.raises(launcher.Refused):
        site.launch(**overrides)
    assert site.phases() == []


@pytest.mark.parametrize("state", [None, "not json", "[]", "{}", '{"TQQQ": {"T": 1}}', "link"])
def test_missing_or_partial_state_is_never_initialized(site, state):
    path = site.account / "state" / ".state.json"
    path.unlink()
    if state == "link":
        (site.tmp / "elsewhere.json").write_text('{"TQQQ": {}, "SOXL": {}}')
        path.symlink_to(site.tmp / "elsewhere.json")
    elif state is not None:
        path.write_text(state)
    with pytest.raises(launcher.Refused, match="state"):
        site.launch()
    assert site.phases() == []


def test_missing_secret_is_refused_without_echoing_values(site):
    del site.environ["NHPLUG_ACCT_NO"]
    with pytest.raises(launcher.Refused) as error:
        site.launch()
    assert "NHPLUG_ACCT_NO" in str(error.value) and "dummy" not in str(error.value)


@pytest.mark.parametrize("where", ["release/.env", "release/src/.env", "acct-a/.env", ".env"])
def test_dotenv_anywhere_on_the_search_path_is_refused(site, where):
    (site.tmp / where).write_text("TRADE_MODE=LIVE\n")
    with pytest.raises(launcher.Refused, match=".env"):
        site.launch()
    assert site.phases() == []


# ── 계좌 격리 ────────────────────────────────────────────────────


def test_same_account_cannot_run_twice_at_once(site):
    key = launcher.account_key(site.environ, "3")
    descriptor = launcher.lock_account(site.locks, key)
    try:
        with pytest.raises(launcher.Refused, match="이미 진행"):
            site.launch()
    finally:
        os.close(descriptor)
    assert site.phases() == []


def test_account_directory_is_bound_to_one_account(site):
    site.launch()
    site.environ["NHPLUG_ACCT_NO"] = "11111111"
    with pytest.raises(launcher.Refused, match="다른 계좌"):
        site.launch()


def test_two_accounts_use_separate_locks_state_and_work(site):
    first = site.launch()
    other = site.make_account("b", acct_no="11111111")
    site.environ["NHPLUG_ACCT_NO"] = "11111111"
    second = site.launch(account=other)
    assert len(list(site.locks.iterdir())) == 2
    assert Path(second["run_dir"]).parent == other / "runs"
    assert Path(first["run_dir"]).parent == site.account / "runs"
    calls = site.bot_calls()
    for call, account in zip(calls, (site.account, other)):
        env = call["env"]
        assert env["STATE_FILE"] == str(account / "state" / ".state.json")
        assert env["RUN_LOCK_PATH"] == str(account / "control" / "run.lock")
        assert call["cwd"].startswith(str(account / "runs"))
    # 잠금 파일 이름에 계좌번호가 들어가지 않습니다.
    assert not any("00000000" in p.name or "11111111" in p.name for p in site.locks.iterdir())


# ── 실행 ─────────────────────────────────────────────────────────


def test_dry_runs_preview_in_fresh_work_directory(site):
    site.environ.update(STATE_REPAIR_ONLY="true", PLAN_DIR="/tmp/x", KIS_APP_KEY="other")
    before = site.tree()
    result = site.launch()
    assert site.phases() == ["LEGACY"]
    assert result["lifecycle_rc"] == 0 and result["outcome"] == "COMPLETED"
    run_dir = Path(result["run_dir"])
    for name in launcher.WORK_LINKS:
        assert (run_dir / name).resolve() == (site.release / name).resolve()
    call = site.bot_calls()[0]
    env = call["env"]
    assert env["TRADE_MODE"] == "DRY" and env["TZ"] == "UTC" and env["UV_NO_SYNC"] == "1"
    assert env["UV_PROJECT"] == str(site.release) and env["CODE_VERSION"] == REVISION
    for leaked in ("STATE_REPAIR_ONLY", "PLAN_DIR", "APPROVALS_DIR", "KIS_APP_KEY"):
        assert leaked not in env
    # 런처가 죽어도 잠금이 남도록 자식이 잠금 파일을 물려받습니다.
    assert any(str(site.locks) in path for path in call["fds"])
    assert site.tree() == before, "release 에 쓰면 안 됩니다"
    snapshot = json.loads((run_dir / f"final-settlement-{result['run_id']}.json").read_text())
    assert result["snapshot_ok"] and snapshot["trade_mode"] == "DRY"
    assert json.loads((run_dir / "result.json").read_text())["run_id"] == result["run_id"]


def test_live_lifecycle_uses_the_shared_script_and_requires_evidence(site, live):
    result = site.launch(TRADE_MODE="LIVE")
    assert site.phases() == FULL
    assert result["outcome"] == "ORDERS_EXECUTED" and result["order_verify"] == "PASS"
    # 가짜 봇의 근거는 비어 있으므로 검산이 실패해야 합니다.
    assert result["verify"] == "failed" and result["exit_code"] == 1
    run_dir = Path(result["run_dir"])
    assert sorted(p.name for p in (run_dir / "plans").iterdir()) == ["P1.json"]
    assert sorted(p.name for p in (run_dir / "approvals").iterdir()) == ["P1.json"]


def test_valid_evidence_passes_independent_verification(site, live):
    """봇이 일관된 근거와 state 를 남기면 verify.yml 과 같은 검산이 통과합니다."""
    hook = f"""
if os.environ.get("RUN_PHASE") == "SETTLE":
    sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'src')!r}, {str(ROOT / 'tests')!r}]
    work = os.getcwd()
    from test_verify_final_snapshot_seed_and_selection import SEED, _evidence
    os.chdir(work)  # verify_run 은 import 때 저장소로 chdir 합니다.
    from nhplug_manual_state import expected_guard
    guard = expected_guard(dict(os.environ), "3")
    state = {{}}
    for symbol in ("TQQQ", "SOXL"):
        evidence = _evidence(
            symbol=symbol, run_id=os.environ["RUN_ID"], broker="nhplug", broker_mode="demo",
            code_version=os.environ["CODE_VERSION"], account_guard=guard,
        )
        with open("settlement-" + symbol + "-20261215T000000Z.json", "w") as handle:
            json.dump(evidence, handle)
        state[symbol] = {{"T": 0.0, "net_invested": 0.0, "effective_seed": SEED,
                          "cycle_start_date": "", "last_updated": ""}}
    with open(os.environ["STATE_FILE"], "w") as handle:
        json.dump(state, handle)
"""
    result = site.launch(TRADE_MODE="LIVE", hook=hook, stub={"gate": GATE, "no_evidence": True})
    log = (Path(result["run_dir"]) / "verify.log").read_text()
    assert result["verify"] == "passed", log
    assert result["exit_code"] == 0


def _evidence_hook(mode, committed, symbols=("TQQQ", "SOXL")):
    return f"""
if os.environ.get("RUN_PHASE") in ("", "SETTLE"):
    work = os.getcwd()
    sys.path[:0] = [{str(ROOT)!r}, {str(ROOT / 'src')!r}, {str(ROOT / 'tests')!r}]
    from test_verify_final_snapshot_seed_and_selection import SEED, _evidence
    os.chdir(work)
    from nhplug_manual_state import expected_guard
    guard = expected_guard(dict(os.environ), "3")
    for symbol in {symbols!r}:
        evidence = _evidence(symbol=symbol, run_id=os.environ["RUN_ID"], broker="nhplug",
            broker_mode="demo", code_version=os.environ["CODE_VERSION"], account_guard=guard,
            mode={mode!r}, committed={committed!r})
        with open("settlement-" + symbol + "-20261215T000000Z.json", "w") as handle:
            json.dump(evidence, handle)
"""


def test_normal_dry_preview_exits_zero_when_evidence_is_consistent(site):
    result = site.launch(hook=_evidence_hook("DRY", False))
    log = (Path(result["run_dir"]) / "verify.log").read_text()
    assert result["outcome"] == "COMPLETED" and result["verify"] == "passed", log
    assert result["exit_code"] == 0 and result["snapshot_ok"]


@pytest.mark.parametrize("symbols", [(), ("TQQQ",)])
def test_dry_with_missing_evidence_is_not_a_success(site, symbols):
    result = site.launch(hook=_evidence_hook("DRY", False, symbols))
    assert result["verify"] == "failed" and result["exit_code"] == 1


def test_previous_run_evidence_survives_the_next_run(site):
    hook = _evidence_hook("DRY", False) + 'open("odno-map-" + os.environ["RUN_ID"] + ".jsonl", "w").write("{}")\n'
    first = site.launch(hook=hook)
    ledger = Path(first["run_dir"]) / f"odno-map-{first['run_id']}.jsonl"
    assert ledger.exists()
    time.sleep(1.1)  # run_id 는 초 단위입니다.
    second = site.launch(hook=hook)
    assert second["run_dir"] != first["run_dir"] and ledger.exists()


def test_failed_bot_is_reported_and_still_snapshotted(site, live):
    result = site.launch(TRADE_MODE="LIVE", stub={"gate": GATE, "rc": {"SETTLE": 1}})
    assert result["outcome"] == "FAILED" and result["exit_code"] == 1
    assert result["snapshot_ok"] and result["verify"] == "failed"


def test_successful_skip_needs_no_verification(site, live):
    gate = {**GATE, "window": "closed", "settlement_due": "false"}
    result = site.launch(TRADE_MODE="LIVE", stub={"gate": gate})
    assert result["outcome"] == "SKIPPED" and result["verify"] == "skipped"
    assert result["exit_code"] == 0 and site.phases() == ["GATE"]


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return Path(f"/proc/{pid}/stat").read_text().split(") ")[-1][0] != "Z"


@pytest.mark.parametrize("how", ["signal", "timeout"])
def test_interruption_kills_the_bot_and_reports_it(site, live, monkeypatch, how):
    pid_file = site.tmp / "bot.pid"
    # EXECUTE 에서 SIGTERM 을 무시하는 봇 — 유예 뒤 SIGKILL 로 끝나야 합니다.
    hook = (
        'if os.environ.get("RUN_PHASE") == "EXECUTE":\n'
        f"    import signal, time\n    open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n    time.sleep(60)\n"
    )
    monkeypatch.setattr(launcher, "KILL_GRACE_SECONDS", 1)
    original = launcher.run_lifecycle
    if how == "timeout":
        monkeypatch.setattr(
            launcher, "run_lifecycle",
            lambda env, run_dir, lock_fd, _timeout: original(env, run_dir, lock_fd, 8),
        )
    else:
        def send():
            for _ in range(200):
                if pid_file.exists():
                    break
                time.sleep(0.1)
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=send, daemon=True).start()
    previous = signal.getsignal(signal.SIGTERM)
    started = time.monotonic()
    result = site.launch(TRADE_MODE="LIVE", hook=hook)
    assert time.monotonic() - started < 40
    assert signal.getsignal(signal.SIGTERM) == previous
    assert result["exit_code"] == 1 and result["reason"].startswith(how)
    assert result["outcome"] == "PARTIAL_FAILURE"
    time.sleep(0.3)
    assert not _alive(int(pid_file.read_text()))


def test_bot_left_behind_by_a_dead_step_shell_is_killed(site, live, monkeypatch):
    """봇 스텝 셸만 죽으면(OOM 등) 남은 봇을 끝낸 뒤에 스냅샷·검산을 합니다."""
    pid_file = site.tmp / "bot.pid"
    hook = (
        'if os.environ.get("RUN_PHASE") == "EXECUTE":\n'
        f"    import signal, time\n    open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    os.kill(os.getppid(), signal.SIGKILL)\n    time.sleep(60)\n"
    )
    monkeypatch.setattr(launcher, "KILL_GRACE_SECONDS", 1)
    alive_at_snapshot = []
    original = launcher.run_python

    def spy(code, *args):
        alive_at_snapshot.append(_alive(int(pid_file.read_text())))
        return original(code, *args)

    monkeypatch.setattr(launcher, "run_python", spy)
    started = time.monotonic()
    result = site.launch(TRADE_MODE="LIVE", hook=hook)
    assert time.monotonic() - started < 40
    assert alive_at_snapshot and not any(alive_at_snapshot)
    assert result["exit_code"] == 1 and result["reason"].startswith("orphan")
    assert result["lifecycle_rc"] == -signal.SIGKILL


def test_summary_is_sent_without_broker_secrets(site, monkeypatch):
    sent = []
    real_run = launcher.subprocess.run

    def spy(args, **kwargs):
        if args[-1] == launcher.NOTIFY_CODE:
            sent.append(kwargs["env"])
        return real_run(args, **kwargs)

    monkeypatch.setattr(launcher.subprocess, "run", spy)
    site.launch()
    env = sent[0]
    assert "[nhplug-demo]" in env["RUN_SUMMARY_MESSAGE"]
    assert not set(launcher.REQUIRED_SECRETS) & set(env)


def test_refusal_exit_code_and_alert(site, monkeypatch, capsys):
    alerts = []
    monkeypatch.setattr(launcher, "alert", alerts.append)
    assert launcher.main(["--config", str(site.config(TRADE_MODE="LIVE"))]) == 2
    assert alerts and "LIVE" in alerts[0]


# ── Actions 와의 차이 ────────────────────────────────────────────

# 봇 스텝 env 중 런처가 의도적으로 넘기지 않는 것
NOT_PASSED = re.compile(
    r"^(KIS|KIWOOM|LS_APP|TOSS|MERITZ)_"          # 다른 브로커의 자격증명·설정
    r"|^STATE_(REPAIR|CLEAR_FENCE|NET_INVESTED|ASSUME|REVERSE)_"  # 일회성 복구·감사 모드
    r"|^(FORCE_T_REINFERENCE|TQQQ_FORCE_T|SOXL_FORCE_T)$"       # state 강제 보정
    r"|^(PLAN_ID|APPROVAL_PLAN_ID|AUTO_EXECUTE|REVIEWED|REVIEWED_PLAN_HASH)$"  # 수동 단계
    r"|^(BROKER_ACCOUNT_BINDING|FINNHUB_API_KEY|LIFECYCLE_MAX_WAIT_SECONDS)$"
)


def test_every_bot_step_env_is_either_provided_or_deliberately_excluded(site):
    """workflow 에 새 env 가 생기면 VPS 에도 필요한지 여기서 판단하게 합니다."""
    yaml = pytest.importorskip("yaml")
    workflow = yaml.safe_load((ROOT / ".github/workflows/trade_base.yml").read_text(encoding="utf-8"))
    step = next(
        s for s in workflow["jobs"]["run-trade"]["steps"] if s.get("name") == "자동매매 봇 실행"
    )
    site.launch()
    provided = set(site.bot_calls()[0]["env"]) | set(launcher.BOT_KEYS) | set(launcher.OPTIONAL_SECRETS)
    unexplained = {key for key in step["env"] if key not in provided and not NOT_PASSED.search(key)}
    assert unexplained == set()
