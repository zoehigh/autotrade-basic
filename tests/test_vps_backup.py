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
    REVISION, SECRETS, Site, _evidence_hook, site,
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
    assert any(f.startswith("GAP") for f in backup.verify(box, VK, witness(tmp_path / "w2"))[0])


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
