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
              "snapshot_ok": True}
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
              "snapshot_ok": True, "verify": "failed"}
    decision, reason = gate.decide(control, before, result)
    assert decision == "hold" and "pending_order_batch" in reason


def test_decide_not_started_without_snapshot_holds(site):
    control = control_of(site)
    result = {"exit_code": 1, "outcome": "NOT_STARTED", "settlement": "", "stopped": "",
              "snapshot_ok": False, "verify": "failed"}
    assert gate.decide(control, gate.sha256_file(control.state), result)[0] == "hold"
    assert gate.decide(control, gate.sha256_file(control.state), {**result, "snapshot_ok": True})[0] == "clear"


@pytest.mark.parametrize("content", ["null", "[]", "{broken", ""])
def test_odd_in_progress_marker_is_preserved_and_cleared_on_release(site, content):
    control = control_of(site)
    control.in_progress.write_text(content)
    control.set_hold("테스트 hold")
    entry = gate.release_hold(
        site.account, "브로커 대사 완료: 주문 없음", gate.sha256_file(control.state))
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
    entry = gate.release_hold(
        site.account, "재부팅 뒤 브로커 대사 완료: 주문 없음", gate.sha256_file(control.state))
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
            gate.release_hold(site.account, reason, given)
        assert control_of(site).hold_reason() is not None
    entry = gate.release_hold(site.account, "브로커 대사 완료: 주문 없음", sha)
    assert entry["kind"] == "release" and entry["state_sha256"] == sha and entry["generation"] == 2
    assert control_of(site).hold_reason() is None
    assert ok_run(site)["gate"] == "commit"


def test_release_refuses_without_hold_or_with_broken_chain(site):
    ok_run(site)  # 사슬 변조를 탐지하려면 항목이 둘 이상이어야 합니다 (마지막 줄 단독 변조는 외부 증인의 몫).
    sha = gate.sha256_file(site.account / "state" / ".state.json")
    with pytest.raises(gate.GateRefused, match="hold 가 없습니다"):
        gate.release_hold(site.account, "브로커 대사 완료: 주문 없음", sha)
    path = _hold(site)
    sha = gate.sha256_file(path)
    _tamper(site, "edited")
    with pytest.raises(gate.GateRefused, match="사슬"):
        gate.release_hold(site.account, "브로커 대사 완료: 주문 없음", sha)
    assert control_of(site).hold_reason() is not None


def test_release_cannot_be_used_to_skip_the_state_check(site):
    """해제 뒤에도 head 는 '그 시점 state' 이므로 이후 다른 state 는 다시 hold 입니다."""
    path = _hold(site)
    gate.release_hold(site.account, "브로커 대사 완료: 주문 없음", gate.sha256_file(path))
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
