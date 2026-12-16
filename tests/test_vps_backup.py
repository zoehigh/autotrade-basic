"""`ops/vps/backup.py` — 백업 묶음·키 분리·독립 대조(롤백·분기·누락·지연)·복원 (가짜 uv, 실제 gpg, 브로커 호출 없음)."""
import json
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_here = Path(__file__).resolve().parent
for _p in (_here, _here.parent, _here.parent / "src", _here.parent / "ops" / "vps"):
    sys.path.insert(0, str(_p))

import backup  # noqa: E402
import gate  # noqa: E402
import launcher  # noqa: E402
from test_vps_launcher import (  # noqa: E402,F401
    REVISION, SECRETS, Site, _evidence_hook, live, site,
)

RK = "recovery-key-" + "a" * 16
VK = "verifier-key-" + "b" * 16


def ok_run(site_, **kwargs):
    return site_.launch(hook=_evidence_hook("DRY", False), **kwargs)


@pytest.fixture
def box(tmp_path):
    path = tmp_path / "backups"
    path.mkdir()
    return path


def make(site_, box, **kwargs):
    launcher.bind_account_dir(site_.account, launcher.account_key(SECRETS, "3"))
    return backup.create(site_.account, box, RK, VK, **kwargs)


def witness(tmp_path):
    return tmp_path / "witness.json"


# ── 키 ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("recovery,verifier", [("", VK), (RK, ""), ("short", VK), (RK, RK), (RK + "\n", VK)])
def test_keys_must_be_present_long_and_different(site, box, recovery, verifier):
    with pytest.raises(backup.BackupError):
        backup.create(site.account, box, recovery, verifier)
    assert list(box.iterdir()) == []


def test_verifier_key_cannot_open_the_bundle_and_recovery_key_cannot_open_the_manifest(site, box):
    make(site, box)
    bundle = (box / "bundle-000001.tar.gpg").read_bytes()
    sealed = (box / "manifest-000001.json.gpg").read_bytes()
    with pytest.raises(backup.BackupError):
        backup.decrypt(bundle, VK)
    with pytest.raises(backup.BackupError):
        backup.decrypt(sealed, RK)
    assert json.loads(backup.decrypt(sealed, VK))["head_generation"] == 1


def test_plaintext_files_do_not_contain_state_or_hashes(site, box):
    make(site, box)
    state_sha = gate.sha256_file(site.account / "state" / ".state.json")
    for path in box.iterdir():
        data = path.read_bytes()
        assert state_sha.encode() not in data and b"TQQQ" not in data


# ── 백업 ─────────────────────────────────────────────────────────


def test_backup_bundles_state_head_result_and_evidence(site, box):
    result = ok_run(site)
    status = make(site, box)
    assert status["status"] == "BACKED_UP" and status["head_generation"] == 2 and status["consistent"]
    files = backup._untar(backup.decrypt((box / "bundle-000001.tar.gpg").read_bytes(), RK))
    names = set(files)
    assert {"state/.state.json", "control/head-log", "control/account-key", "meta.json"} <= names
    run_id = result["run_id"]
    assert f"runs/{run_id}/result.json" in names
    assert any(n.startswith(f"runs/{run_id}/settlement-") or n.startswith(f"runs/{run_id}/final-settlement-")
               for n in names)
    manifest = json.loads(backup.decrypt((box / "manifest-000001.json.gpg").read_bytes(), VK))
    assert manifest["run_id"] == run_id and manifest["consistent"] and manifest["prev_manifest_sha256"] == ""


def test_same_generation_is_not_backed_up_twice(site, box):
    make(site, box)
    assert make(site, box)["status"] == "ALREADY_BACKED_UP"
    assert len(list(box.glob("bundle-*"))) == 1
    time.sleep(1.1)
    ok_run(site)
    assert make(site, box)["seq"] == 2


def test_backup_refuses_while_account_dir_lock_is_held(site, box):
    descriptor = gate.lock_account_dir(site.account)
    try:
        with pytest.raises(backup.BackupError, match="진행 중"):
            backup.create(site.account, box, RK, VK)
    finally:
        import os
        os.close(descriptor)
    assert list(box.iterdir()) == []


def test_backup_of_mismatched_state_is_marked_inconsistent(site, box):
    path = site.account / "state" / ".state.json"
    path.write_text(path.read_text() + " ")
    assert make(site, box)["consistent"] is False


def test_backup_refuses_broken_head_log(site, box):
    (site.account / "control" / "head-log").write_text("garbage\n")
    with pytest.raises(backup.BackupError, match="head-log"):
        make(site, box)
    assert list(box.iterdir()) == []


# ── 시작 전 차단 정책 (운영 호스트) ───────────────────────────────


def test_start_requires_current_generation_to_be_backed_up(site, box):
    with pytest.raises(gate.GateRefused, match="백업이 없습니다"):
        backup.check_fresh(site.account, box)
    make(site, box)
    assert backup.check_fresh(site.account, box)["head_generation"] == 1
    control = gate.Control(site.account)
    control.append_head("release", gate.sha256_file(control.state), reason="테스트용 새 generation")
    with pytest.raises(gate.GateRefused, match="백업되지 않았습니다"):
        backup.check_fresh(site.account, box)


def test_start_refuses_when_backup_is_ahead_of_head(site, box):
    ok_run(site)
    make(site, box)
    log = site.account / "control" / "head-log"
    lines = log.read_text().splitlines(keepends=True)
    log.write_text(lines[0])  # head-log 만 한 단계 되돌림
    with pytest.raises(gate.GateRefused, match="롤백"):
        backup.check_fresh(site.account, box)


def launch_with_backup(site_, box, **kwargs):
    site_.environ.update({"BACKUP_RECOVERY_KEY": RK, "BACKUP_VERIFIER_KEY": VK})
    return ok_run(site_, BACKUP_DIR=str(box), **kwargs)


def test_launcher_requires_backup_keys_and_initial_backup(site, box):
    with pytest.raises(launcher.Refused, match="백업 키"):
        ok_run(site, BACKUP_DIR=str(box))
    site.environ.update({"BACKUP_RECOVERY_KEY": RK, "BACKUP_VERIFIER_KEY": RK})
    with pytest.raises(launcher.Refused, match="달라야"):
        ok_run(site, BACKUP_DIR=str(box))
    site.environ["BACKUP_VERIFIER_KEY"] = VK
    with pytest.raises(launcher.Refused, match="백업이 없습니다"):
        ok_run(site, BACKUP_DIR=str(box))
    assert site.phases() == []


def test_launcher_backs_up_after_each_confirmed_run_and_keys_stay_out_of_the_bot(site, box):
    launcher.bind_account_dir(site.account, launcher.account_key(SECRETS, "3"))
    backup.create(site.account, box, RK, VK)
    result = launch_with_backup(site, box)
    assert result["gate"] == "commit" and result["backup"] == "BACKED_UP" and result["exit_code"] == 0
    assert backup.check_fresh(site.account, box)["head_generation"] == 2
    assert not any("BACKUP_" in key for call in site.bot_calls() for key in call.get("env", call))
    time.sleep(1.1)
    assert launch_with_backup(site, box)["backup"] == "BACKED_UP"


def test_backup_failure_fails_the_run_and_blocks_the_next_start(site, box, monkeypatch):
    launcher.bind_account_dir(site.account, launcher.account_key(SECRETS, "3"))
    backup.create(site.account, box, RK, VK)

    def broken(*args, **kwargs):
        raise backup.BackupError("disk full")

    monkeypatch.setattr(backup, "create", broken)
    result = launch_with_backup(site, box)
    assert result["backup"] == "FAILED" and result["exit_code"] == 1 and "백업 실패" in result["reason"]
    monkeypatch.undo()
    time.sleep(1.1)
    with pytest.raises(launcher.Refused, match="백업되지 않았습니다"):
        launch_with_backup(site, box)
    assert backup.create(site.account, box, RK, VK)["status"] == "BACKED_UP"
    time.sleep(1.1)
    assert launch_with_backup(site, box)["backup"] == "BACKED_UP"


# ── 독립 대조 (개발 VPS) ──────────────────────────────────────────


def copy_to_verifier(box, tmp_path, name="dev"):
    target = tmp_path / name
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(box, target)
    return target


def test_verifier_accepts_a_clean_chain_and_advances_its_witness(site, box, tmp_path):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)
    make(site, box)
    findings, state = backup.verify(copy_to_verifier(box, tmp_path), VK, witness(tmp_path))
    assert findings == [] and state["seq"] == 2 and state["head_generation"] == 2
    assert json.loads(witness(tmp_path).read_text())["seq"] == 2


def snapshot(path, tmp_path, name):
    target = tmp_path / name
    shutil.copytree(path, target)
    return target


def roll_back(account, old):
    for part in ("state", "control", "runs"):
        shutil.rmtree(account / part, ignore_errors=True)
        if (old / part).exists():
            shutil.copytree(old / part, account / part)


def test_simultaneous_rollback_of_state_and_head_log_is_blocked_on_the_host_and_seen_by_the_verifier(
        site, box, tmp_path):
    make(site, box)
    old = snapshot(site.account, tmp_path, "disk-gen1")
    time.sleep(1.1)
    ok_run(site)
    make(site, box)  # generation 2 까지 백업, 개발 VPS 가 확인
    assert backup.verify(copy_to_verifier(box, tmp_path), VK, witness(tmp_path))[0] == []
    roll_back(site.account, old)  # state·head-log·runs 가 함께 generation 1 로 되돌아감
    gate.Control(site.account).read_head()  # 호스트의 사슬 검사만으로는 정상으로 보임
    with pytest.raises(gate.GateRefused, match="롤백"):
        backup.check_fresh(site.account, box)
    # 사람이 시작 전 확인을 우회해 백업을 강제로 만들면 generation 이 낮은 새 manifest 가 생김 → 검산이 잡음
    assert backup.create(site.account, box, RK, VK)["head_generation"] == 1
    findings, _ = backup.verify(copy_to_verifier(box, tmp_path, "dev-b"), VK, witness(tmp_path))
    assert any(f.startswith("ROLLBACK") for f in findings)
    assert json.loads(witness(tmp_path).read_text())["head_generation"] == 2


def test_full_disk_rollback_including_backup_dir_forks_against_the_witness(site, box, tmp_path):
    make(site, box)
    old_account = snapshot(site.account, tmp_path, "disk-account")
    old_box = snapshot(box, tmp_path, "disk-box")
    time.sleep(1.1)
    ok_run(site)
    make(site, box)
    assert backup.verify(copy_to_verifier(box, tmp_path), VK, witness(tmp_path))[0] == []
    roll_back(site.account, old_account)
    shutil.rmtree(box)
    shutil.copytree(old_box, box)
    time.sleep(1.1)
    ok_run(site)  # 롤백된 디스크에서 계속 운영 → 같은 seq 2 에 다른 내용
    make(site, box)
    findings, _ = backup.verify(copy_to_verifier(box, tmp_path, "dev-b"), VK, witness(tmp_path))
    assert any(f.startswith(("FORK", "DIVERGED")) for f in findings)


def test_truncated_backup_set_is_detected(site, box, tmp_path):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)
    make(site, box)
    assert backup.verify(copy_to_verifier(box, tmp_path), VK, witness(tmp_path))[0] == []
    for path in box.glob("*-000002.*"):
        path.unlink()
    findings, _ = backup.verify(copy_to_verifier(box, tmp_path, "dev-b"), VK, witness(tmp_path))
    assert any(f.startswith("BACKUP_SET_ROLLBACK") for f in findings)


def test_missing_gap_stale_and_empty_backups_are_reported(site, box, tmp_path):
    assert any(f.startswith("MISSING") for f in backup.verify(box, VK, witness(tmp_path))[0])
    make(site, box)
    far = datetime.now(timezone.utc) + timedelta(hours=40)
    findings, _ = backup.verify(box, VK, witness(tmp_path), now=far)
    assert any(f.startswith("STALE") for f in findings)
    time.sleep(1.1)
    ok_run(site)
    make(site, box)
    (box / "manifest-000001.json.gpg").unlink()
    assert any(f.startswith("GAP") for f in backup.verify(box, VK, tmp_path / "w2.json")[0])


@pytest.mark.parametrize("damage", ["manifest", "bundle", "bundle_missing", "wrong_key"])
def test_tampering_is_detected_and_witness_does_not_advance(site, box, tmp_path, damage):
    make(site, box)
    key = VK
    if damage == "manifest":
        path = box / "manifest-000001.json.gpg"
        path.write_bytes(path.read_bytes()[:-5] + b"xxxxx")
    elif damage == "bundle":
        path = box / "bundle-000001.tar.gpg"
        path.write_bytes(path.read_bytes() + b"x")
    elif damage == "bundle_missing":
        (box / "bundle-000001.tar.gpg").unlink()
    else:
        key = "another-verifier-key-" + "c" * 8
    findings, _ = backup.verify(box, key, witness(tmp_path))
    assert any(f.split(":")[0] in ("TAMPERED", "BUNDLE_MISMATCH", "BUNDLE_MISSING") for f in findings)
    assert not witness(tmp_path).exists()


def test_inconsistent_backup_is_reported_without_advancing_the_head_witness(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    assert backup.verify(box, VK, witness(tmp_path))[0] == []
    path = site.account / "state" / ".state.json"
    path.write_text(path.read_text() + " ")
    gate.Control(site.account).append_head("release", "f" * 64, reason="head 만 앞서는 불일치 만들기")
    backup.create(site.account, box, RK, VK)
    findings, state = backup.verify(box, VK, witness(tmp_path))
    assert any(f.startswith("INCONSISTENT") for f in findings) and state["head_generation"] == 2


def test_account_change_is_reported(site, box, tmp_path):
    make(site, box)
    assert backup.verify(box, VK, witness(tmp_path))[0] == []
    other = site.make_account("other", acct_no="99999999")
    launcher.bind_account_dir(other, launcher.account_key({**SECRETS, "NHPLUG_ACCT_NO": "99999999"}, "3"))
    backup.create(other, box, RK, VK)
    findings, _ = backup.verify(box, VK, witness(tmp_path))
    assert any(f.startswith(("ACCOUNT_CHANGED", "FORK")) for f in findings)


# ── 복원 ─────────────────────────────────────────────────────────


def test_restore_roundtrip_installs_nothing_live_and_leaves_a_hold(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    target = tmp_path / "restored"
    summary = backup.restore(box / "bundle-000001.tar.gpg", RK, target)
    assert summary["head_generation"] == 2
    for name in ("state/.state.json", "control/head-log"):
        assert (target / name).read_bytes() == (site.account / name).read_bytes()
    control = gate.Control(target)
    assert control.hold_reason() is not None and "복원" in control.hold_reason()
    # hold 때문에 사람이 대사하고 release 해야 합니다 (계좌 표식 포함 복원)
    entry = gate.release_hold(target, "복원 뒤 브로커 대사 완료: 주문 없음", gate.sha256_file(control.state),
                              SECRETS, "3", "TQQQ:NAS,SOXL:AMS", site.locks)
    assert entry["kind"] == "release"


def test_restore_refuses_wrong_key_nonempty_target_old_generation_and_tampered_bundle(site, box, tmp_path):
    make(site, box)
    bundle = box / "bundle-000001.tar.gpg"
    with pytest.raises(backup.BackupError):
        backup.restore(bundle, VK, tmp_path / "t1")
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "x").write_text("1")
    with pytest.raises(backup.BackupError, match="빈 디렉터리"):
        backup.restore(bundle, RK, busy)
    with pytest.raises(backup.BackupError, match="롤백 복원"):
        backup.restore(bundle, RK, tmp_path / "t2", min_generation=5)
    broken = tmp_path / "broken.gpg"
    broken.write_bytes(bundle.read_bytes()[:-9] + b"corrupted")
    with pytest.raises(backup.BackupError):
        backup.restore(broken, RK, tmp_path / "t3")
    assert not (tmp_path / "t1").exists() or not any((tmp_path / "t1").iterdir())


def test_restore_rejects_path_traversal_members(tmp_path):
    import io
    import tarfile

    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo("../evil")
        info.size = 1
        archive.addfile(info, io.BytesIO(b"x"))
    bundle = tmp_path / "evil.gpg"
    bundle.write_bytes(backup.encrypt(buffer.getvalue(), RK))
    with pytest.raises(backup.BackupError, match="허용하지 않는"):
        backup.restore(bundle, RK, tmp_path / "out")
    assert not (tmp_path / "evil").exists()


def test_restore_rejects_state_and_head_log_that_do_not_match(site, box, tmp_path):
    state = site.account / "state" / ".state.json"
    state.write_text(state.read_text() + " ")  # head 와 다른 state 를 일관되지 않게 백업
    make(site, box)
    with pytest.raises(backup.BackupError, match="서로 맞지 않습니다"):
        backup.restore(box / "bundle-000001.tar.gpg", RK, tmp_path / "out")


def test_cli_create_verify_restore(site, box, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BACKUP_RECOVERY_KEY", RK)
    monkeypatch.setenv("BACKUP_VERIFIER_KEY", VK)
    launcher.bind_account_dir(site.account, launcher.account_key(SECRETS, "3"))
    config = site.config(BACKUP_DIR=str(box))
    assert backup.main(["create", "--config", str(config)]) == 0
    assert backup.main(["verify", "--backup-dir", str(box), "--witness", str(witness(tmp_path))]) == 0
    assert backup.main(["restore", "--bundle", str(box / "bundle-000001.tar.gpg"),
                        "--target", str(tmp_path / "r")]) == 0
    monkeypatch.setenv("BACKUP_VERIFIER_KEY", RK)
    assert backup.main(["create", "--config", str(config)]) == 2
    assert backup.main(["restore", "--bundle", str(box / "bundle-000001.tar.gpg"),
                        "--target", str(tmp_path / "r")]) == 2  # 비어 있지 않은 대상


# ── Codex 리뷰 반영 ──────────────────────────────────────────────


def test_start_gate_checks_that_index_points_to_real_unmodified_files(site, box):
    make(site, box)
    assert backup.check_fresh(site.account, box)
    bundle = box / "bundle-000001.tar.gpg"
    bundle.write_bytes(bundle.read_bytes() + b"x")
    with pytest.raises(gate.GateRefused, match="이상"):
        backup.check_fresh(site.account, box)
    bundle.unlink()
    with pytest.raises(gate.GateRefused, match="이상"):
        backup.check_fresh(site.account, box)
    with pytest.raises(backup.BackupError, match="이상"):
        backup.create(site.account, box, RK, VK)  # 있는 척 ALREADY 로 넘기지 않음


def test_forged_index_without_files_does_not_open_the_gate(site, box):
    control = gate.Control(site.account)
    generation, last_line = backup._head_summary(control)[:2]
    (box / "index.jsonl").write_text(json.dumps({
        "seq": 1, "head_generation": generation, "head_last_line_sha256": last_line,
        "manifest_file": "manifest-000001.json.gpg", "manifest_sha256": "0" * 64,
        "bundle_file": "bundle-000001.tar.gpg", "bundle_sha256": "0" * 64}) + "\n")
    with pytest.raises(gate.GateRefused, match="이상"):
        backup.check_fresh(site.account, box)


def test_live_requires_backup_dir(site, live, monkeypatch):
    monkeypatch.setattr(launcher, "LIVE_REQUIRES_BACKUP", True)
    with pytest.raises(launcher.Refused, match="BACKUP_DIR"):
        site.launch(TRADE_MODE="LIVE")


def test_higher_generation_on_a_different_branch_is_detected(site, box, tmp_path):
    make(site, box)
    old = snapshot(site.account, tmp_path, "gen1")
    time.sleep(1.1)
    ok_run(site)
    make(site, box)  # 개발 VPS 가 generation 2 를 봄
    assert backup.verify(copy_to_verifier(box, tmp_path), VK, witness(tmp_path))[0] == []
    # 호스트가 generation 1 로 되돌아간 뒤 다른 경로로 generation 3 까지 확정
    roll_back(site.account, old)
    control = gate.Control(site.account)
    state = site.account / "state" / ".state.json"
    for note in ("분기 A", "분기 B"):
        data = json.loads(state.read_text())
        data["TQQQ"]["T"] = data["TQQQ"].get("T", 0) + 1
        state.write_text(json.dumps(data))
        control.append_head("release", gate.sha256_file(state), reason=note + " 로 새 head")
    assert backup.create(site.account, box, RK, VK)["head_generation"] == 3
    findings, _ = backup.verify(copy_to_verifier(box, tmp_path, "dev-b"), VK, witness(tmp_path))
    assert any(f.startswith("DIVERGED") for f in findings)
    assert json.loads(witness(tmp_path).read_text())["head_generation"] == 2


def test_restore_stages_then_renames_and_leaves_nothing_when_interrupted(site, box, tmp_path, monkeypatch):
    make(site, box)
    target = tmp_path / "out" / "restored"

    def crash(*args, **kwargs):
        raise OSError("killed before hold")

    monkeypatch.setattr(gate, "_write_atomic", crash)
    with pytest.raises(OSError):
        backup.restore(box / "bundle-000001.tar.gpg", RK, target)
    monkeypatch.undo()
    assert not target.exists() and list((tmp_path / "out").iterdir()) == []


def test_restore_refuses_symlink_target(site, box, tmp_path):
    make(site, box)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(backup.BackupError, match="심볼릭"):
        backup.restore(box / "bundle-000001.tar.gpg", RK, link)
    assert list(real.iterdir()) == []


def test_backup_binds_the_confirmed_run_and_the_latest_unconfirmed_run(site, box):
    first = ok_run(site)
    unconfirmed = Path(first["run_dir"]).parent / "vps-99999999T999999Z-1"
    unconfirmed.mkdir()
    (unconfirmed / "result.json").write_text("{}")
    make(site, box)
    names = set(backup._untar(backup.decrypt((box / "bundle-000001.tar.gpg").read_bytes(), RK)))
    assert f"runs/{first['run_id']}/result.json" in names and f"runs/{unconfirmed.name}/result.json" in names


def test_missing_confirmed_result_makes_backup_inconsistent(site, box):
    result = ok_run(site)
    (Path(result["run_dir"]) / "result.json").unlink()
    assert make(site, box)["consistent"] is False


def test_oversized_evidence_file_fails_the_backup(site, box):
    result = ok_run(site)
    (Path(result["run_dir"]) / "outputs").write_bytes(b"x" * ((8 << 20) + 1))
    with pytest.raises(backup.BackupError, match="8MiB"):
        make(site, box)
    assert list(box.iterdir()) == []


def test_hold_after_same_generation_is_backed_up_and_reported(site, box, tmp_path):
    make(site, box)
    gate.Control(site.account).set_hold("테스트 hold")
    status = make(site, box)
    assert status["status"] == "BACKED_UP" and status["seq"] == 2
    findings, _ = backup.verify(box, VK, witness(tmp_path))
    assert any(f.startswith("HOLD") for f in findings)
    again, _ = backup.verify(box, VK, witness(tmp_path))
    assert any(f.startswith("HOLD") for f in again)  # 이미 본 항목이어도 계속 보고


def test_inconsistent_latest_backup_keeps_being_reported(site, box, tmp_path):
    path = site.account / "state" / ".state.json"
    path.write_text(path.read_text() + " ")
    make(site, box)
    for _ in range(2):
        findings, _state = backup.verify(box, VK, witness(tmp_path))
        assert any(f.startswith("INCONSISTENT") for f in findings)


def test_already_seen_bundle_is_rechecked_every_time(site, box, tmp_path):
    make(site, box)
    assert backup.verify(box, VK, witness(tmp_path))[0] == []
    (box / "bundle-000001.tar.gpg").unlink()
    findings, _ = backup.verify(box, VK, witness(tmp_path))
    assert any(f.startswith("BUNDLE_MISSING") for f in findings)


def test_manifest_hides_file_names_and_symbols(site, box):
    ok_run(site)
    make(site, box)
    manifest = json.loads(backup.decrypt((box / "manifest-000001.json.gpg").read_bytes(), VK))
    assert "files" not in manifest and manifest["file_count"] >= 4
    assert "settlement" not in json.dumps(manifest) and "TQQQ" not in json.dumps(manifest)


def test_gpg_leaves_no_plaintext_temp_files(site, box, tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setenv("TMPDIR", str(tmp_path / "t"))
    (tmp_path / "t").mkdir()
    tempfile.tempdir = None
    try:
        make(site, box)
        backup.restore(box / "bundle-000001.tar.gpg", RK, tmp_path / "r2")
    finally:
        tempfile.tempdir = None
    assert list((tmp_path / "t").iterdir()) == []


def test_interrupted_publish_is_recovered_on_retry(site, box, tmp_path, monkeypatch):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)
    # 번들만 쓰고 중단 → 재시도가 정리하고 같은 순번으로 다시 만든다
    monkeypatch.setattr(backup, "_append_index", lambda *a, **k: (_ for _ in ()).throw(OSError("killed")))
    with pytest.raises(OSError):
        backup.create(site.account, box, RK, VK)
    monkeypatch.undo()
    assert (box / "manifest-000002.json.gpg").exists() and len(backup.read_index(box)) == 1
    status = backup.create(site.account, box, RK, VK)  # manifest·bundle 이 완전하면 색인만 이어 붙임
    assert status["status"] == "ALREADY_BACKED_UP" and [e["seq"] for e in backup.read_index(box)] == [1, 2]
    assert backup.verify(box, VK, witness(tmp_path))[0] == []


def test_bundle_without_manifest_is_discarded_on_retry(site, box):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)
    (box / "bundle-000002.tar.gpg").write_bytes(b"partial")
    assert backup.create(site.account, box, RK, VK)["seq"] == 2
    assert backup.decrypt((box / "bundle-000002.tar.gpg").read_bytes(), RK)


def test_partial_index_tail_is_repaired(site, box):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)
    with open(box / "index.jsonl", "a") as handle:
        handle.write('{"seq": 2, "head_gen')
    assert backup.create(site.account, box, RK, VK)["seq"] == 2
    assert [e["seq"] for e in backup.read_index(box)] == [1, 2]


def test_concurrent_verifiers_are_serialized_by_the_witness_lock(site, box, tmp_path):
    import fcntl
    import os

    make(site, box)
    lock = os.open(str(witness(tmp_path)) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(lock, fcntl.LOCK_EX)
    import threading
    done = []
    thread = threading.Thread(target=lambda: done.append(backup.verify(box, VK, witness(tmp_path))))
    thread.start()
    time.sleep(0.5)
    assert done == []  # 잠금이 풀리기 전에는 진행하지 않음
    os.close(lock)
    thread.join(10)
    assert done and done[0][0] == []


# ── 2차 리뷰 반영 ────────────────────────────────────────────────


def test_index_forged_to_new_generation_is_caught_by_manifest_content(site, box):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)  # generation 2, 백업은 아직 1
    control = gate.Control(site.account)
    generation, last_line = backup._head_summary(control)[:2]
    entries = backup.read_index(box)
    entries[-1].update(head_generation=generation, head_last_line_sha256=last_line)
    (box / "index.jsonl").write_text(json.dumps(entries[-1], sort_keys=True) + "\n")
    assert backup.check_fresh(site.account, box)  # 색인만 보면 통과하지만
    with pytest.raises(gate.GateRefused, match="manifest 가"):
        backup.check_fresh(site.account, box, VK)


def test_inconsistent_backup_does_not_satisfy_the_start_gate_and_is_redone(site, box):
    path = site.account / "state" / ".state.json"
    good = path.read_text()
    path.write_text(good + " ")
    assert make(site, box)["consistent"] is False
    with pytest.raises(gate.GateRefused, match="일관되지"):
        backup.check_fresh(site.account, box, VK)
    with pytest.raises(gate.GateRefused, match="일관되지"):
        backup.check_fresh(site.account, box)
    path.write_text(good)  # 정상 state 로 되돌린 뒤 같은 generation 을 다시 백업
    again = backup.create(site.account, box, RK, VK)
    assert again["status"] == "BACKED_UP" and again["seq"] == 2 and again["consistent"] is True
    assert backup.check_fresh(site.account, box, VK)["seq"] == 2


def test_orphan_bundle_is_preserved_not_deleted(site, box):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)
    (box / "bundle-000002.tar.gpg").write_bytes(b"possibly the only recoverable copy")
    assert backup.create(site.account, box, RK, VK)["seq"] == 2
    kept = list(box.glob("orphan-bundle-000002.tar.gpg.*"))
    assert len(kept) == 1 and kept[0].read_bytes() == b"possibly the only recoverable copy"


def test_account_change_inside_a_first_time_verification_is_reported(site, box, tmp_path):
    make(site, box)
    time.sleep(1.1)
    (site.account / "control" / "account-key").write_text("nhplug-" + "f" * 32 + "\n")
    gate.Control(site.account).set_hold("계좌 표식 변경 테스트")
    backup.create(site.account, box, RK, VK)
    findings, state = backup.verify(box, VK, witness(tmp_path))
    assert any(f.startswith("ACCOUNT_CHANGED") for f in findings) and state["seq"] == 1


def test_overlong_key_is_rejected_before_gpg(site, box):
    with pytest.raises(backup.BackupError):
        backup.create(site.account, box, "k" * 20000, VK)


# ── 3차 리뷰 반영 ────────────────────────────────────────────────


def test_swapped_bundle_with_matching_index_hash_is_caught_by_the_manifest(site, box):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)
    make(site, box)
    entries = backup.read_index(box)
    fake = backup.encrypt(b"not the real bundle", RK)
    (box / "bundle-000002.tar.gpg").write_bytes(fake)
    entries[-1]["bundle_sha256"] = backup._sha(fake)
    (box / "index.jsonl").write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in entries))
    assert backup.check_fresh(site.account, box)  # 색인만 보면 속습니다
    with pytest.raises(gate.GateRefused, match="bundle 이 manifest"):
        backup.check_fresh(site.account, box, VK)


def test_two_orphans_of_the_same_seq_are_both_preserved(site, box, monkeypatch):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)
    monkeypatch.setattr(backup.time, "time_ns", lambda: 1234)
    for payload in (b"first", b"second"):
        (box / "bundle-000002.tar.gpg").write_bytes(payload)
        backup._recover_orphans(box, backup.read_index(box), VK)
    kept = sorted(p.read_bytes() for p in box.glob("orphan-*"))
    assert kept == [b"first", b"second"]


def test_forged_consistent_flag_in_index_cannot_suppress_a_redo(site, box):
    path = site.account / "state" / ".state.json"
    good = path.read_text()
    path.write_text(good + " ")
    make(site, box)
    path.write_text(good)
    entries = backup.read_index(box)
    entries[-1]["consistent"] = True
    (box / "index.jsonl").write_text(json.dumps(entries[-1], sort_keys=True) + "\n")
    assert backup.create(site.account, box, RK, VK)["status"] == "BACKED_UP"


def test_overlong_keys_are_rejected_for_verify_and_restore_too(site, box, tmp_path):
    make(site, box)
    with pytest.raises(backup.BackupError):
        backup.restore(box / "bundle-000001.tar.gpg", "k" * 20000, tmp_path / "r")
    findings, _ = backup.verify(box, "k" * 20000, witness(tmp_path))
    assert any(f.startswith("TAMPERED") for f in findings) and not witness(tmp_path).exists()


def test_create_does_not_trust_a_swapped_bundle_or_a_reused_manifest(site, box):
    make(site, box)
    entries = backup.read_index(box)
    fake = backup.encrypt(b"not the real bundle", RK)
    (box / "bundle-000001.tar.gpg").write_bytes(fake)
    entries[-1]["bundle_sha256"] = backup._sha(fake)
    (box / "index.jsonl").write_text(json.dumps(entries[-1], sort_keys=True) + "\n")
    with pytest.raises(backup.BackupError, match="bundle 이 manifest"):
        backup.create(site.account, box, RK, VK)


def test_create_rejects_an_index_row_that_points_to_an_older_manifest(site, box):
    path = site.account / "state" / ".state.json"
    good = path.read_text()
    make(site, box)  # seq 1, 일관
    time.sleep(1.1)
    ok_run(site)
    path.write_text(path.read_text() + " ")
    make(site, box)  # seq 2, 일관되지 않음
    path.write_text(json.dumps(json.loads(good)))
    entries = backup.read_index(box)
    entries[1]["manifest_file"], entries[1]["manifest_sha256"] = entries[0]["manifest_file"], entries[0]["manifest_sha256"]
    (box / "index.jsonl").write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in entries))
    with pytest.raises(backup.BackupError, match="다릅니다"):
        backup.create(site.account, box, RK, VK)
