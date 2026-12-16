"""`ops/vps/gate.py` — state 확정 이력(head-log)·hold·실행 전 정합성 (가짜 uv, 브로커 호출 없음)."""
import json
import os
import signal
import sys
import time
from pathlib import Path

import pytest

_here = Path(__file__).resolve().parent
for _p in (_here, _here.parent, _here.parent / "src", _here.parent / "ops" / "vps"):
    sys.path.insert(0, str(_p))

import gate  # noqa: E402
import launcher  # noqa: E402
from test_vps_launcher import (  # noqa: E402,F401
    GATE, REVISION, SECRETS, ROOT, Site, _alive, _evidence_hook, live, site,
)

OTHER_SHA = "b" * 64


def release(site_, reason, sha, secrets=None, epoch="3", account=None, lock_dir=None):
    """대상 계좌 잠금 아래의 해제 (계좌 표식은 첫 실행·init 이 남기므로 테스트에서 맞춰 둡니다)."""
    secrets = secrets or SECRETS
    account = account or site_.account
    try:
        launcher.bind_account_dir(Path(account), launcher.account_key(SECRETS, "3"))
    except launcher.Refused:
        pass
    return gate.release_hold(account, reason, sha, secrets, epoch, "TQQQ:NAS,SOXL:AMS",
                             lock_dir or site_.locks)


def control_of(site_, account=None):
    return gate.Control(account or site_.account)


def head(site_):
    return control_of(site_).read_head()


def ok_run(site_, **kwargs):
    """검산까지 통과하는 DRY 1회 (head 확정 대상)."""
    return site_.launch(hook=_evidence_hook("DRY", False), **kwargs)


# ── 시작 조건 ────────────────────────────────────────────────────


def test_head_must_be_initialized_by_a_person(site):
    account = site.make_account("fresh", init_head=False)
    with pytest.raises(launcher.Refused, match="init"):
        site.launch(account=account)
    assert not (account / "runs").exists() or not list((account / "runs").iterdir())
    assert site.phases() == []


def test_init_records_state_hash_and_refuses_twice(site):
    entries = head(site)
    assert [e["kind"] for e in entries] == ["init"] and entries[0]["generation"] == 1
    assert entries[0]["state_sha256"] == gate.sha256_file(site.account / "state" / ".state.json")
    with pytest.raises(gate.GateRefused, match="이미"):
        gate.init(site.account, SECRETS, "3", "TQQQ:NAS,SOXL:AMS", REVISION)


def test_init_refuses_wrong_account_or_epoch(site):
    account = site.make_account("x", init_head=False)
    for secrets, epoch in (({**SECRETS, "NHPLUG_ACCT_NO": "99999999"}, "3"), (SECRETS, "4")):
        with pytest.raises(gate.GateRefused, match="계좌 가드"):
            gate.init(account, secrets, epoch, "TQQQ:NAS,SOXL:AMS", REVISION)
    assert not (account / "control" / "head-log").exists()


@pytest.mark.parametrize("mutate", ["missing_guard", "other_account", "other_epoch", "one_symbol"])
def test_state_guard_mismatch_is_refused_without_hold(site, mutate):
    path = site.account / "state" / ".state.json"
    data = json.loads(path.read_text())
    if mutate == "missing_guard":
        del data["SOXL"]["account_guard"]
    elif mutate == "other_account":
        data["TQQQ"]["account_guard"]["account_id"] = "hmac-sha256:" + "0" * 64
    elif mutate == "other_epoch":
        data["TQQQ"]["account_guard"]["namespace"] = "v9-nhplug-demo"
    else:
        data["SOXL"]["account_guard"]["broker_mode"] = "real"
    path.write_text(json.dumps(data))
    # head 도 새 내용에 맞춰 두어 가드 검사만 시험합니다.
    control = control_of(site)
    control.append_head("release", gate.sha256_file(path), reason="테스트에서 head 를 맞춤")
    with pytest.raises(launcher.Refused, match="계좌 가드"):
        site.launch()
    assert control.hold_reason() is None and site.phases() == []


# ── 확정과 다음 실행 ─────────────────────────────────────────────


def test_successful_run_commits_a_new_head_and_clears_marker(site):
    before = head(site)[-1]
    result = ok_run(site)
    after = head(site)
    assert result["exit_code"] == 0 and result["gate"] == "commit"
    assert [e["generation"] for e in after] == [1, 2]
    assert after[-1]["kind"] == "run" and after[-1]["run_id"] == result["run_id"]
    assert after[-1]["prev_state_sha256"] == before["state_sha256"]
    assert not control_of(site).in_progress.exists() and control_of(site).hold_reason() is None
    time.sleep(1.1)
    assert ok_run(site)["gate"] == "commit" and len(head(site)) == 3


def test_run_records_in_progress_while_running(site):
    hook = _evidence_hook("DRY", False) + (
        f'import pathlib\nseen = pathlib.Path({str(site.account / "control" / "in-progress")!r})\n'
        f'open({str(site.tmp / "seen")!r}, "w").write(seen.read_text())\n'
    )
    result = site.launch(hook=hook)
    marker = json.loads((site.tmp / "seen").read_text())
    assert marker["run_id"] == result["run_id"]
    assert marker["state_sha256"] == head(site)[0]["state_sha256"]


def test_restored_old_state_holds_and_stays_held(site):
    path = site.account / "state" / ".state.json"
    original = path.read_text()
    path.write_text(original.replace('"T": 0.0', '"T": 1.0', 1))  # 확정되지 않은 변경 (복원·수동 편집)
    with pytest.raises(launcher.Refused, match="hold"):
        site.launch()
    control = control_of(site)
    assert "head 와 다릅니다" in control.hold_reason() and site.phases() == []
    path.write_text(original)  # 원래대로 되돌려도 자동 해제되지 않습니다.
    with pytest.raises(launcher.Refused, match="hold 상태"):
        site.launch()
    assert len(head(site)) == 1


def test_leftover_in_progress_becomes_hold(site, monkeypatch):
    def crash(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(gate, "finish", crash)
    with pytest.raises(OSError):
        ok_run(site)
    monkeypatch.undo()
    assert control_of(site).in_progress.exists()
    with pytest.raises(launcher.Refused, match="확정되지 않"):
        ok_run(site)
    assert "in-progress" in control_of(site).hold_reason()
    assert len(head(site)) == 1


def test_interrupted_run_holds_and_keeps_head(site, live, monkeypatch):
    pid_file = site.tmp / "bot.pid"
    hook = (
        'if os.environ.get("RUN_PHASE") == "EXECUTE":\n'
        f"    import signal, time\n    open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n    time.sleep(60)\n"
    )
    monkeypatch.setattr(launcher, "KILL_GRACE_SECONDS", 1)
    original = launcher.run_lifecycle
    monkeypatch.setattr(
        launcher, "run_lifecycle", lambda env, run_dir, lock_fd, _t: original(env, run_dir, lock_fd, 6))
    result = site.launch(TRADE_MODE="LIVE", hook=hook)
    assert result["gate"] == "hold" and result["exit_code"] == 1
    assert "timeout" in control_of(site).hold_reason() and len(head(site)) == 1
    time.sleep(0.3)
    assert not _alive(int(pid_file.read_text()))
    with pytest.raises(launcher.Refused, match="hold"):
        site.launch(TRADE_MODE="LIVE")


def test_failure_after_settlement_started_holds(site, live):
    result = site.launch(TRADE_MODE="LIVE", stub={"gate": GATE, "rc": {"SETTLE": 1}})
    assert result["gate"] == "hold" and len(head(site)) == 1
    assert "실행 실패" in control_of(site).hold_reason()


def test_failure_before_anything_started_does_not_hold(site, live):
    result = site.launch(TRADE_MODE="LIVE", stub={"gate_rc": 1})
    assert result["outcome"] == "NOT_STARTED" and result["exit_code"] == 1
    assert result["gate"] == "clear" and control_of(site).hold_reason() is None
    assert len(head(site)) == 1 and not control_of(site).in_progress.exists()


def test_decide_not_started_but_state_changed_holds(site):
    control = control_of(site)
    before = gate.sha256_file(control.state)
    result = {"exit_code": 1, "outcome": "NOT_STARTED", "settlement": "", "stopped": "",
              "snapshot_ok": True, "outputs_ok": True, "state_may_change": "false",
              "reason_specific": True}
    assert gate.decide(control, before, result)[0] == "clear"
    control.state.write_text(control.state.read_text() + " ")
    assert gate.decide(control, before, result)[0] == "hold"
    result["settlement"] = "ATTEMPTED"
    assert gate.decide(control, gate.sha256_file(control.state), result)[0] == "hold"


def test_decide_not_started_with_unresolved_fence_holds(site):
    control = control_of(site)
    data = json.loads(control.state.read_text())
    data["SOXL"]["pending_order_batch"] = [1]
    control.state.write_text(json.dumps(data))
    before = gate.sha256_file(control.state)
    result = {"exit_code": 1, "outcome": "NOT_STARTED", "settlement": "", "stopped": "",
              "snapshot_ok": True, "verify": "failed", "outputs_ok": True,
              "state_may_change": "false", "reason_specific": True}
    decision, reason = gate.decide(control, before, result)
    assert decision == "hold" and "pending_order_batch" in reason


def test_decide_not_started_without_snapshot_holds(site):
    control = control_of(site)
    result = {"exit_code": 1, "outcome": "NOT_STARTED", "settlement": "", "stopped": "",
              "snapshot_ok": False, "verify": "failed", "outputs_ok": True,
              "state_may_change": "false", "reason_specific": True}
    assert gate.decide(control, gate.sha256_file(control.state), result)[0] == "hold"
    assert gate.decide(control, gate.sha256_file(control.state), {**result, "snapshot_ok": True})[0] == "clear"


@pytest.mark.parametrize("content", ["null", "[]", "{broken", ""])
def test_odd_in_progress_marker_is_preserved_and_cleared_on_release(site, content):
    control = control_of(site)
    control.in_progress.write_text(content)
    control.set_hold("테스트 hold")
    entry = release(site, "브로커 대사 완료: 주문 없음", gate.sha256_file(control.state))
    assert entry["cleared_in_progress"] == {"unreadable": True}
    assert not control.in_progress.exists() and ok_run(site)["gate"] == "commit"


def test_interrupted_leftover_can_be_released_by_a_person(site, monkeypatch):
    def crash(*args, **kwargs):
        raise OSError("power loss")

    monkeypatch.setattr(gate, "finish", crash)
    with pytest.raises(OSError):
        ok_run(site)
    monkeypatch.undo()
    with pytest.raises(launcher.Refused, match="확정되지 않"):
        ok_run(site)
    control = control_of(site)
    assert control.in_progress.exists() and control.hold_reason() is not None
    marker = json.loads(control.in_progress.read_text())
    entry = release(site, "재부팅 뒤 브로커 대사 완료: 주문 없음", gate.sha256_file(control.state))
    assert entry["cleared_in_progress"]["run_id"] == marker["run_id"]
    assert not control.in_progress.exists() and control.hold_reason() is None
    assert ok_run(site)["gate"] == "commit"


def test_success_with_unresolved_fence_holds(site):
    path = site.account / "state" / ".state.json"
    hook = _evidence_hook("DRY", False) + (
        f"import json as j\np = {str(path)!r}\nd = j.load(open(p))\n"
        'd["SOXL"]["pending_order_intent"] = {"x": 1}\nj.dump(d, open(p, "w"))\n'
    )
    result = site.launch(hook=hook)
    assert result["gate"] == "hold" and result["exit_code"] == 1
    assert "pending_order_intent" in control_of(site).hold_reason()
    assert len(head(site)) == 1


def test_state_removed_during_run_holds(site):
    path = site.account / "state" / ".state.json"
    hook = _evidence_hook("DRY", False) + f"os.unlink({str(path)!r})\n"
    result = site.launch(hook=hook)
    assert result["gate"] == "hold" and result["exit_code"] == 1


# ── head-log 무결성 ──────────────────────────────────────────────


def _tamper(site_, how):
    log = site_.account / "control" / "head-log"
    lines = log.read_text().split("\n")[:-1]
    if how == "truncate_newline":
        log.write_text("\n".join(lines))
    elif how == "garbage":
        log.write_text("\n".join(lines) + "\nnot json\n")
    elif how == "edited":
        entry = json.loads(lines[0])
        entry["state_sha256"] = OTHER_SHA
        lines[0] = json.dumps(entry, sort_keys=True)
        log.write_text("\n".join(lines) + "\n")
    elif how == "generation_gap":
        entry = json.loads(lines[-1])
        entry["generation"] = 5
        log.write_text("\n".join(lines[:-1] + [json.dumps(entry, sort_keys=True)]) + "\n")
    elif how == "dropped_first":
        log.write_text("\n".join(lines[1:]) + "\n")
    elif how == "bad_kind":
        entry = json.loads(lines[-1])
        entry["kind"] = "other"
        log.write_text("\n".join(lines[:-1] + [json.dumps(entry, sort_keys=True)]) + "\n")


@pytest.mark.parametrize("how", ["truncate_newline", "garbage", "edited", "generation_gap",
                                 "dropped_first", "bad_kind"])
def test_tampered_head_log_holds(site, how):
    ok_run(site)
    time.sleep(1.1)
    ok_run(site)
    _tamper(site, how)
    with pytest.raises(launcher.Refused):
        ok_run(site)
    assert "head-log 이상" in control_of(site).hold_reason()


def test_unreadable_hold_file_still_holds(site):
    (site.account / "control" / "hold").write_text("{broken")
    with pytest.raises(launcher.Refused, match="hold 상태"):
        site.launch()
    assert site.phases() == []


def test_hold_keeps_the_first_reason(site):
    control = control_of(site)
    control.set_hold("처음 사유")
    control.set_hold("나중 사유")
    assert control.hold_reason() == "처음 사유"


# ── hold 해제 ────────────────────────────────────────────────────


def _hold(site_):
    path = site_.account / "state" / ".state.json"
    path.write_text(path.read_text() + " ")
    with pytest.raises(launcher.Refused):
        site_.launch()
    return path


def test_release_requires_reason_hash_and_records_head(site):
    path = _hold(site)
    sha = gate.sha256_file(path)
    for reason, given, message in (
        ("짧음", sha, "10자"), ("브로커 대사 완료: 주문 없음", "abc", "64자리"),
        ("브로커 대사 완료: 주문 없음", OTHER_SHA, "다릅니다"),
    ):
        with pytest.raises(gate.GateRefused, match=message):
            release(site, reason, given)
        assert control_of(site).hold_reason() is not None
    entry = release(site, "브로커 대사 완료: 주문 없음", sha)
    assert entry["kind"] == "release" and entry["state_sha256"] == sha and entry["generation"] == 2
    assert control_of(site).hold_reason() is None
    assert ok_run(site)["gate"] == "commit"


def test_release_refuses_without_hold_or_with_broken_chain(site):
    ok_run(site)  # 사슬 변조를 탐지하려면 항목이 둘 이상이어야 합니다 (마지막 줄 단독 변조는 외부 증인의 몫).
    sha = gate.sha256_file(site.account / "state" / ".state.json")
    with pytest.raises(gate.GateRefused, match="hold 가 없습니다"):
        release(site, "브로커 대사 완료: 주문 없음", sha)
    path = _hold(site)
    sha = gate.sha256_file(path)
    _tamper(site, "edited")
    with pytest.raises(gate.GateRefused, match="사슬"):
        release(site, "브로커 대사 완료: 주문 없음", sha)
    assert control_of(site).hold_reason() is not None


def test_release_cannot_be_used_to_skip_the_state_check(site):
    """해제 뒤에도 head 는 '그 시점 state' 이므로 이후 다른 state 는 다시 hold 입니다."""
    path = _hold(site)
    release(site, "브로커 대사 완료: 주문 없음", gate.sha256_file(path))
    path.write_text(path.read_text() + " ")
    with pytest.raises(launcher.Refused):
        site.launch()
    assert control_of(site).hold_reason() is not None


# ── CLI ──────────────────────────────────────────────────────────


def test_cli_init_status_release(site, monkeypatch, capsys):
    account = site.make_account("cli", init_head=False)
    config = site.config(account=account)
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    assert gate.main(["init", "--config", str(config)]) == 0
    assert gate.main(["init", "--config", str(config)]) == 2  # 이미 있음
    capsys.readouterr()
    assert gate.main(["status", "--config", str(config)]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["generation"] == 1 and status["hold"] is None
    path = account / "state" / ".state.json"
    path.write_text(path.read_text() + " ")
    gate.Control(account).set_hold("테스트 hold")
    assert gate.main(["release", "--config", str(config), "--reason", "브로커 대사 완료: 주문 없음",
                      "--state-sha256", gate.sha256_file(path)]) == 0
    assert gate.Control(account).hold_reason() is None


def test_cli_waits_for_the_account_lock(site, monkeypatch):
    key = launcher.account_key(SECRETS, "3")
    descriptor = launcher.lock_account(site.locks, key)
    try:
        for name, value in SECRETS.items():
            monkeypatch.setenv(name, value)
        account = site.make_account("lock", init_head=False)
        assert gate.main(["init", "--config", str(site.config(account=account))]) == 2
    finally:
        os.close(descriptor)


def test_live_is_still_blocked_with_the_gate_in_place(site):
    assert launcher.LIVE_ENABLED is False
    with pytest.raises(launcher.Refused, match="LIVE"):
        site.launch(TRADE_MODE="LIVE")
    assert len(head(site)) == 1 and control_of(site).hold_reason() is None


# ── #67 보완: release 검증·result 영속화 순서·lifecycle 출력 fail-closed ──────────


def _held_with(site_, mutate):
    """state 를 mutate 로 바꾸고 head 를 맞춘 뒤 hold 를 겁니다 (state 변조 단독 hold 와 구분)."""
    path = site_.account / "state" / ".state.json"
    data = json.loads(path.read_text())
    mutate(data)
    path.write_text(json.dumps(data))
    control = control_of(site_)
    control.set_hold("테스트 hold")
    return path


@pytest.mark.parametrize("key", ["pending_order_intent", "pending_order_batch", "balance_mismatch"])
def test_release_refuses_unresolved_fence(site, key):
    path = _held_with(site, lambda d: d["TQQQ"].__setitem__(key, {"x": 1}))
    with pytest.raises(gate.GateRefused, match="fence"):
        release(site, "브로커 대사 완료: 주문 없음", gate.sha256_file(path))
    assert control_of(site).hold_reason() is not None and len(head(site)) == 1


@pytest.mark.parametrize("mutate", ["missing_guard", "other_account", "other_epoch", "other_mode"])
def test_release_refuses_account_guard_mismatch(site, mutate):
    def change(data):
        if mutate == "missing_guard":
            del data["SOXL"]["account_guard"]
        elif mutate == "other_account":
            data["TQQQ"]["account_guard"]["account_id"] = "hmac-sha256:" + "0" * 64
        elif mutate == "other_epoch":
            data["TQQQ"]["account_guard"]["namespace"] = "v9-nhplug-demo"
        else:
            data["SOXL"]["account_guard"]["broker_mode"] = "real"

    path = _held_with(site, change)
    with pytest.raises(gate.GateRefused, match="계좌 가드"):
        release(site, "브로커 대사 완료: 주문 없음", gate.sha256_file(path))
    assert control_of(site).hold_reason() is not None and len(head(site)) == 1


def test_release_refuses_when_account_lock_is_held(site):
    path = _held_with(site, lambda d: None)
    key = launcher.account_key(SECRETS, "3")
    descriptor = launcher.lock_account(site.locks, key)
    try:
        with pytest.raises(gate.GateRefused, match="진행 중"):
            release(site, "브로커 대사 완료: 주문 없음", gate.sha256_file(path))
    finally:
        os.close(descriptor)
    assert control_of(site).hold_reason() is not None


def test_release_refuses_other_account_credentials_for_this_dir(site):
    """ACCOUNT_DIR 와 다른 계좌의 자격증명으로는 (그 계좌의 잠금을 잡더라도) 해제할 수 없습니다."""
    path = _held_with(site, lambda d: None)
    other = {**SECRETS, "NHPLUG_ACCT_NO": "99999999"}
    with pytest.raises(gate.GateRefused, match="계좌"):
        release(site, "브로커 대사 완료: 주문 없음", gate.sha256_file(path), secrets=other)
    assert control_of(site).hold_reason() is not None


def test_release_requires_lock_dir_and_account_key(site):
    path = _held_with(site, lambda d: None)
    (site.account / "control" / "account-key").unlink(missing_ok=True)
    with pytest.raises(gate.GateRefused, match="account-key"):
        gate.release_hold(site.account, "브로커 대사 완료: 주문 없음", gate.sha256_file(path),
                          SECRETS, "3", "TQQQ:NAS,SOXL:AMS", site.locks)


def test_release_detects_state_change_after_hash_check(site, monkeypatch):
    path = _held_with(site, lambda d: None)
    sha = gate.sha256_file(path)
    original = gate._unresolved_fence

    def racing(state_path):
        path.write_text(path.read_text() + " ")
        return original(state_path)

    monkeypatch.setattr(gate, "_unresolved_fence", racing)
    with pytest.raises(gate.GateRefused, match="바뀌었"):
        release(site, "브로커 대사 완료: 주문 없음", sha)
    assert control_of(site).hold_reason() is not None and len(head(site)) == 1


def test_cli_release_uses_lock_of_the_account_dir(site, monkeypatch):
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    path = _held_with(site, lambda d: None)
    launcher.bind_account_dir(site.account, launcher.account_key(SECRETS, "3"))
    other = site.make_account("other", acct_no="99999999")
    config = site.config(account=other)
    # 입력한 자격증명(계좌 00000000)은 other(99999999) 의 ACCOUNT_DIR 와 맞지 않아 거부됩니다.
    control_of(site, other).set_hold("테스트 hold")
    assert gate.main(["release", "--config", str(config), "--reason", "브로커 대사 완료: 주문 없음",
                      "--state-sha256", gate.sha256_file(other / "state" / ".state.json")]) == 2
    assert control_of(site, other).hold_reason() is not None


def test_result_json_is_persisted_before_head_and_marker_removal(site, monkeypatch):
    order = []
    original_append = gate.Control.append_head
    original_write = gate._write_atomic

    def append(self, *args, **kwargs):
        order.append(("head", (site.account / "runs").glob("*/result.json").__next__().exists()))
        return original_append(self, *args, **kwargs)

    monkeypatch.setattr(gate.Control, "append_head", append)
    result = ok_run(site)
    assert order == [("head", True)] and result["gate"] == "commit"
    saved = json.loads(next((site.account / "runs").glob("*/result.json")).read_text())
    assert saved["gate"] == "commit" and saved["run_id"] == result["run_id"]


def test_crash_while_persisting_result_keeps_marker_and_head(site, monkeypatch):
    original = gate._write_atomic

    def crash(path, text):
        if Path(path).name == "result.json":
            raise OSError("disk full")
        return original(path, text)

    monkeypatch.setattr(gate, "_write_atomic", crash)
    with pytest.raises(OSError):
        ok_run(site)
    monkeypatch.undo()
    assert len(head(site)) == 1 and control_of(site).in_progress.exists()
    with pytest.raises(launcher.Refused, match="확정되지 않"):
        ok_run(site)


def test_crash_after_result_before_head_still_blocks_next_start(site, monkeypatch):
    def crash(self, *args, **kwargs):
        raise OSError("power loss")

    monkeypatch.setattr(gate.Control, "append_head", crash)
    with pytest.raises(OSError):
        ok_run(site)
    monkeypatch.undo()
    assert len(head(site)) == 1 and control_of(site).in_progress.exists()
    with pytest.raises(launcher.Refused, match="확정되지 않"):
        ok_run(site)


@pytest.mark.parametrize("damage", ["missing", "truncated", "other_run", "not_commit"])
def test_next_start_holds_when_last_committed_result_is_missing_or_bad(site, damage):
    result = ok_run(site)
    path = Path(result["run_dir"]) / "result.json"
    if damage == "missing":
        path.unlink()
    elif damage == "truncated":
        path.write_text(path.read_text()[:20])
    elif damage == "other_run":
        path.write_text(json.dumps({**json.loads(path.read_text()), "run_id": "x"}))
    else:
        path.write_text(json.dumps({**json.loads(path.read_text()), "gate": "hold"}))
    time.sleep(1.1)
    with pytest.raises(launcher.Refused, match="result.json"):
        ok_run(site)
    assert "result.json" in control_of(site).hold_reason() and len(head(site)) == 2


NOT_STARTED = {
    "exit_code": 1, "outcome": "NOT_STARTED", "settlement": "", "stopped": "", "snapshot_ok": True,
    "outputs_ok": True, "state_may_change": "false", "reason_specific": True,
}


@pytest.mark.parametrize("change", [
    {"outputs_ok": False}, {"state_may_change": ""}, {"state_may_change": "true"},
    {"reason_specific": False}, {"outputs_ok": None},
])
def test_decide_not_started_needs_complete_lifecycle_outputs(site, change):
    control = control_of(site)
    before = gate.sha256_file(control.state)
    assert gate.decide(control, before, NOT_STARTED)[0] == "clear"
    assert gate.decide(control, before, {**NOT_STARTED, **change})[0] == "hold"


@pytest.mark.parametrize("content,ok", [
    ("", False), ("run_outcome=NOT_STARTED", False), ("run_outcome=NOT_STARTED\nrun_re", False),
    ("garbage\nrun_outcome=X\n", False), ("run_outcome=X\nstate_may_change=false\n", True),
])
def test_read_outputs_integrity(tmp_path, content, ok):
    path = tmp_path / "outputs"
    path.write_text(content)
    values, clean = launcher.read_outputs(path)
    assert clean is ok
    assert launcher.read_outputs(tmp_path / "none") == ({}, False)


def test_truncated_outputs_never_clear_the_marker(site, live):
    """초기 NOT_STARTED 줄만 남고 뒤가 잘린 출력은 시작 전 거부로 믿지 않고 hold 합니다."""
    original = launcher.read_outputs

    def truncated(path):
        return {"run_outcome": "NOT_STARTED", "run_reason": "세션 게이트 판정 실패",
                "state_may_change": "false"}, False

    import pytest as _p
    mp = _p.MonkeyPatch()
    mp.setattr(launcher, "read_outputs", truncated)
    try:
        result = site.launch(TRADE_MODE="LIVE", stub={"gate_rc": 1})
    finally:
        mp.undo()
    assert result["gate"] == "hold" and control_of(site).hold_reason() is not None
    assert len(head(site)) == 1


def test_status_reports_dangling_symlink_in_progress(site):
    control = control_of(site)
    control.in_progress.symlink_to(site.tmp / "nowhere")
    assert gate.status(site.account)["in_progress"] is True


# ── 2차 리뷰 반영 ────────────────────────────────────────────────


def test_failed_init_does_not_bind_account_dir_to_wrong_account(site):
    account = site.make_account("fresh2", init_head=False)
    other = {**SECRETS, "NHPLUG_ACCT_NO": "99999999"}
    with pytest.raises(gate.GateRefused, match="계좌 가드"):
        gate.init(account, other, "3", "TQQQ:NAS,SOXL:AMS", REVISION, lock_dir=site.locks)
    assert not (account / "control" / "account-key").exists()
    entry = gate.init(account, SECRETS, "3", "TQQQ:NAS,SOXL:AMS", REVISION, lock_dir=site.locks)
    assert entry["kind"] == "init"


def test_release_refuses_while_account_dir_lock_is_held(site, tmp_path):
    """LOCK_DIR 가 달라도 같은 ACCOUNT_DIR 의 실행 중에는 해제할 수 없습니다."""
    path = _held_with(site, lambda d: None)
    other_locks = tmp_path / "other-locks"
    other_locks.mkdir()
    descriptor = gate.lock_account_dir(site.account)
    try:
        with pytest.raises(gate.GateRefused, match="진행 중"):
            release(site, "브로커 대사 완료: 주문 없음", gate.sha256_file(path), lock_dir=other_locks)
    finally:
        os.close(descriptor)
    assert control_of(site).hold_reason() is not None


def test_launch_refuses_while_account_dir_lock_is_held(site):
    descriptor = gate.lock_account_dir(site.account)
    try:
        with pytest.raises(launcher.Refused, match="진행 중"):
            site.launch()
    finally:
        os.close(descriptor)
    assert site.phases() == []


def test_release_rechecks_hold_inside_the_lock(site, monkeypatch):
    path = _held_with(site, lambda d: None)
    sha = gate.sha256_file(path)
    original = gate._account_lock

    def hold_removed_while_waiting(*args, **kwargs):
        fds = original(*args, **kwargs)
        control_of(site).hold.unlink()
        return fds

    monkeypatch.setattr(gate, "_account_lock", hold_removed_while_waiting)
    with pytest.raises(gate.GateRefused, match="hold 가 없습니다"):
        release(site, "브로커 대사 완료: 주문 없음", sha)
    assert len(head(site)) == 1


@pytest.mark.parametrize("reason,expected", [
    ("세션 게이트 판정 실패", True), ("세션 게이트 출력 오류", True), ("프리장 대기 시간 예산 초과", True),
    ("보류 상태 잔존: SOXL:x", False), ("보류 상태 잔존: SOXL", False), ("보류 상태 잔존: ", False),
    ("봇 실행 전 중단 (게이트/설정 확인)", False), ("봇 실행 전 중단 (게이트/설정 확안)", False),
    ("세션 게이트 판정 실", False), ("", False),
])
def test_only_exact_lifecycle_rejection_reasons_count_as_specific(reason, expected):
    assert launcher.specific_not_started_reason(reason) is expected


def test_release_does_not_require_old_run_result_again(site):
    """사람이 해제한 뒤(마지막 항목이 release)에는 이전 실행의 result.json 을 다시 요구하지 않습니다."""
    result = ok_run(site)
    (Path(result["run_dir"]) / "result.json").unlink()
    time.sleep(1.1)
    with pytest.raises(launcher.Refused):
        ok_run(site)
    release(site, "브로커 대사 완료: 주문 없음", gate.sha256_file(control_of(site).state))
    time.sleep(1.1)
    assert ok_run(site)["gate"] == "commit"


def test_lock_failures_leave_no_open_lock(site, tmp_path):
    """잠금 하나를 잡은 뒤 다른 단계가 실패해도 fd 가 남지 않아 곧바로 다시 잡을 수 있습니다."""
    path = _held_with(site, lambda d: None)
    gate_lock = site.account / "control" / "gate.lock"
    gate_lock.mkdir()  # open() 이 EISDIR 로 실패
    with pytest.raises(OSError):
        release(site, "브로커 대사 완료: 주문 없음", gate.sha256_file(path))
    key = launcher.account_key(SECRETS, "3")
    descriptor = launcher.lock_account(site.locks, key)  # 누수가 있었다면 여기서 Refused
    os.close(descriptor)


def test_init_binds_only_under_lock_after_guard_check(site):
    account = site.make_account("fresh3", init_head=False)
    key = launcher.account_key(SECRETS, "3")
    descriptor = launcher.lock_account(site.locks, key)
    try:
        with pytest.raises(gate.GateRefused, match="진행 중"):
            gate.init(account, SECRETS, "3", "TQQQ:NAS,SOXL:AMS", REVISION, lock_dir=site.locks)
    finally:
        os.close(descriptor)
    assert not (account / "control" / "account-key").exists()


def test_lock_account_closes_fd_on_unexpected_flock_error(site, monkeypatch):
    import errno
    import fcntl

    def boom(*args):
        raise OSError(errno.EIO, "io")

    before = set(os.listdir("/proc/self/fd"))
    monkeypatch.setattr(fcntl, "flock", boom)
    with pytest.raises(OSError):
        launcher.lock_account(site.locks, "nhplug-test")
    monkeypatch.undo()
    assert set(os.listdir("/proc/self/fd")) - before <= set()


# ── 최종 확인: 출력 손상 시 확정 차단, fence state 의 시작·init 차단 ─────────


RUN_OK = {"exit_code": 0, "outcome": "COMPLETED", "stopped": "", "outputs_ok": True,
          "state_may_change": "true", "settlement": ""}


@pytest.mark.parametrize("change", [
    {"outputs_ok": False}, {"outputs_ok": None}, {"outcome": "UNKNOWN"}, {"outcome": ""},
    {"outcome": "SKIPPE"}, {"outcome": "NOT_STARTED"}, {"outcome": "FAILED"},
    {"state_may_change": ""}, {"outcome": "SKIPPED"}, {"settlement": "SKIPPED"},
    {"settlement": "ATTEMPTE"},
])
def test_exit_code_zero_with_bad_lifecycle_outputs_is_not_committed(site, change):
    control = control_of(site)
    before = gate.sha256_file(control.state)
    assert gate.decide(control, before, RUN_OK)[0] == "commit"
    assert gate.decide(control, before, {**RUN_OK, **change})[0] == "hold"


@pytest.mark.parametrize("damage", ["missing", "truncated"])
def test_launcher_holds_when_outputs_file_is_missing_or_truncated_despite_rc0(site, damage, monkeypatch):
    original = launcher.read_outputs

    def damaged(path):
        values, _ = original(path)
        if damage == "missing":
            return {}, False
        return values, False

    monkeypatch.setattr(launcher, "read_outputs", damaged)
    result = ok_run(site)
    assert result["gate"] == "hold" and len(head(site)) == 1
    assert control_of(site).hold_reason() is not None and not control_of(site).in_progress.exists()


@pytest.mark.parametrize("key", ["pending_order_intent", "pending_order_batch", "balance_mismatch"])
def test_preflight_refuses_state_with_unresolved_fence(site, key):
    path = site.account / "state" / ".state.json"
    data = json.loads(path.read_text())
    data["SOXL"][key] = {"x": 1}
    path.write_text(json.dumps(data))
    control_of(site).append_head("release", gate.sha256_file(path), reason="테스트에서 head 를 맞춤")
    with pytest.raises(launcher.Refused, match="fence"):
        site.launch()
    assert site.phases() == [] and not control_of(site).in_progress.exists()


@pytest.mark.parametrize("key", ["pending_order_intent", "pending_order_batch", "balance_mismatch"])
def test_init_refuses_state_with_unresolved_fence_without_binding(site, key):
    account = site.make_account("fenced", init_head=False)
    path = account / "state" / ".state.json"
    data = json.loads(path.read_text())
    data["TQQQ"][key] = True
    path.write_text(json.dumps(data))
    for kwargs in ({}, {"lock_dir": site.locks}):
        with pytest.raises(gate.GateRefused, match="fence"):
            gate.init(account, SECRETS, "3", "TQQQ:NAS,SOXL:AMS", REVISION, **kwargs)
    assert not (account / "control" / "head-log").exists()
    assert not (account / "control" / "account-key").exists()


def test_exit_code_zero_skip_and_normal_outcomes_still_commit(site):
    control = control_of(site)
    before = gate.sha256_file(control.state)
    skip = {**RUN_OK, "outcome": "SKIPPED", "settlement": "SKIPPED", "state_may_change": "false"}
    assert gate.decide(control, before, skip)[0] == "commit"
    for outcome in ("COMPLETED", "SETTLE_ONLY", "ORDERS_EXECUTED"):
        assert gate.decide(control, before, {**RUN_OK, "outcome": outcome})[0] == "commit"


def test_truncated_skip_outputs_never_commit(site, monkeypatch):
    monkeypatch.setattr(launcher, "read_outputs", lambda path: (
        {"settlement_status": "SKIPPED", "run_outcome": "SKIPPE"}, True))
    result = ok_run(site)
    assert result["gate"] == "hold" and len(head(site)) == 1


def test_init_refusal_after_binding_check_leaves_no_account_key(site, monkeypatch):
    account = site.make_account("race", init_head=False)
    calls = []
    original = gate._unresolved_fence

    def appears_late(state_path):
        calls.append(1)
        return "TQQQ 에 미해결 pending_order_intent" if len(calls) > 1 else original(state_path)

    monkeypatch.setattr(gate, "_unresolved_fence", appears_late)
    entry = gate.init(account, SECRETS, "3", "TQQQ:NAS,SOXL:AMS", REVISION, lock_dir=site.locks)
    assert entry["kind"] == "init" and len(calls) == 1  # fence 는 바인딩 전에 한 번만 확인합니다


def test_init_write_failure_does_not_leave_new_account_key(site, monkeypatch):
    account = site.make_account("enospc", init_head=False)

    def full(self, *args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(gate.Control, "append_head", full)
    with pytest.raises(OSError):
        gate.init(account, SECRETS, "3", "TQQQ:NAS,SOXL:AMS", REVISION, lock_dir=site.locks)
    monkeypatch.undo()
    assert not (account / "control" / "account-key").exists()
    assert gate.init(account, SECRETS, "3", "TQQQ:NAS,SOXL:AMS", REVISION,
                     lock_dir=site.locks)["kind"] == "init"
