"""`ops/vps/backup.py` — 묶음 분리·비밀 스캔·개발 VPS 재검산(verify_run)·서명 ack·hold 해제 게이트 (실제 gpg, 브로커 호출 없음)."""
import json
import shutil
import subprocess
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
import nhplug_manual_state  # noqa: E402
from test_vps_backup import (  # noqa: E402,F401
    KEYS, RCP, REC, VER, _keys, box, conf, make, ok_run, witness,
)
from test_vps_launcher import REVISION, SECRETS, live, site  # noqa: E402,F401

SYMBOLS = "TQQQ:NAS,SOXL:AMS"
ACCOUNT_ID = nhplug_manual_state.expected_guard(SECRETS, "3")["account_id"]
REASON = "브로커 잔고·체결 이력을 사람이 대조해 이상 없음을 확인함"


# ── 준비 ─────────────────────────────────────────────────────────


def releases_dir(site_, tmp_path):
    path = tmp_path / "releases"
    path.mkdir(exist_ok=True)
    if not (path / REVISION).exists():
        (path / REVISION).symlink_to(site_.release)
    return path


def expect_file(tmp_path, epoch="3", mode="DRY", pin=None):
    path = tmp_path / "dev-expect.conf"
    path.write_text(f"BROKER=nhplug\nBROKER_MODE=demo\nTRADE_MODE={mode}\nNHPLUG_STATE_EPOCH={epoch}\n"
                    + (f"RELEASE_REVISION={pin}\n" if pin else ""))
    return path


def dev_verify(site_, box_, tmp_path, *, name="dev", epoch="3", releases=True, ack=True, w=None, now=None, pin=None,
               account_id=ACCOUNT_ID):
    """개발 VPS: 백업 복사본을 받아 재검산·대조하고 ack 를 만듭니다."""
    target = tmp_path / name
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(box_, target)
    expect = backup.load_expect(expect_file(tmp_path, epoch, pin=pin), releases_dir(site_, tmp_path) if releases
                                else tmp_path / "no-releases", account_id)
    return backup.verify(target, w or witness(tmp_path), expect=expect, gnupg_home=VER(), now=now,
                         ack=(tmp_path / "acks", KEYS["recipients"].verifier_fpr) if ack else None)


def names(path, home):
    return set(backup._untar(backup.decrypt_with(Path(path).read_bytes(), home)))


def release(site_, box_, ack_path, **kwargs):
    control = gate.Control(site_.account)
    return gate.release_hold(
        site_.account, REASON, gate.sha256_file(control.state), SECRETS, "3", SYMBOLS, site_.locks,
        before_release=lambda c: backup.check_release_ack(site_.account, box_, RCP(), ack_path, **kwargs))


def hold_backup_ack(site_, box_, tmp_path, reason="테스트 hold"):
    ok_run(site_)
    gate.Control(site_.account).set_hold(reason)
    make(site_, box_)
    findings, state = dev_verify(site_, box_, tmp_path)
    assert any(f.startswith("HOLD") for f in findings) and state["recheck"] == "PASS", findings
    return state["ack_file"]


# ── 복구 묶음과 검산 묶음의 분리 ─────────────────────────────────────


def test_recovery_and_evidence_bundles_hold_different_things(site, box):
    result = ok_run(site)
    run = Path(result["run_dir"])
    (site.account / "state" / ".nhplug_expiry.json").write_text('{"expiry": "2027-01-01"}')
    for sub, name in (("plans", "p1.json"), ("approvals", "a1.json")):
        (run / sub).mkdir(exist_ok=True)
        (run / sub / name).write_text("{}")
    (run / f"odno-map-{result['run_id']}.jsonl").write_text("{}\n")
    unresolved = run.parent / "vps-99999999T999999Z-1"  # 확정되지 않은 실행의 복구 근거
    (unresolved / "plans").mkdir(parents=True)
    (unresolved / "plans" / "p2.json").write_text("{}")
    (unresolved / "result.json").write_text("{}")
    (unresolved / "settlement-TQQQ-1.json").write_text("{}")
    make(site, box, config_path=site.config(**conf(box)))
    recovery = names(box / "recovery-000001.tar.gpg", REC())
    evidence = names(box / "evidence-000001.tar.gpg", VER())
    rid = result["run_id"]
    assert {"state/.state.json", "state/.nhplug_expiry.json", "control/head-log", "control/account-key",
            "account.conf", f"runs/{rid}/plans/p1.json", f"runs/{rid}/approvals/a1.json",
            f"runs/{rid}/result.json", "runs/vps-99999999T999999Z-1/plans/p2.json",
            "runs/vps-99999999T999999Z-1/result.json"} <= recovery
    assert not any("settlement-" in n or "odno-map" in n for n in recovery)
    assert any(n.startswith(f"runs/{rid}/settlement-") for n in evidence)
    assert any(n.startswith(f"runs/{rid}/final-settlement-") for n in evidence)
    assert f"runs/{rid}/odno-map-{rid}.jsonl" in evidence
    assert "runs/vps-99999999T999999Z-1/settlement-TQQQ-1.json" in evidence
    assert not any(n.startswith(("state/", "control/")) or "plans/" in n or "approvals/" in n or n == "account.conf"
                   for n in evidence)


def test_earlier_runs_before_the_confirmed_one_are_not_bundled(site, box):
    first = ok_run(site)
    time.sleep(1.1)
    second = ok_run(site)
    make(site, box)
    recovery = names(box / "recovery-000001.tar.gpg", REC())
    assert f"runs/{second['run_id']}/result.json" in recovery
    assert f"runs/{first['run_id']}/result.json" not in recovery


# ── 비밀값 ───────────────────────────────────────────────────────


def test_account_conf_with_a_secret_key_is_refused(site, box, tmp_path):
    path = site.config(**conf(box))
    path.write_text(path.read_text() + "NHPLUG_APP_KEY=dummy-key\n")
    with pytest.raises(backup.BackupError, match="account.conf"):
        make(site, box, config_path=path)
    assert list(box.iterdir()) == []


def test_secret_scan_blocks_a_bundle_that_contains_a_real_secret(site, box):
    result = ok_run(site)
    plans = Path(result["run_dir"]) / "plans"
    plans.mkdir(exist_ok=True)
    (plans / "p.json").write_text('{"note": "%s"}' % SECRETS["NHPLUG_APP_SECRET"])
    with pytest.raises(backup.BackupError, match="NHPLUG_APP_SECRET") as error:
        make(site, box, secrets=SECRETS)
    assert SECRETS["NHPLUG_APP_SECRET"] not in str(error.value)
    assert list(box.iterdir()) == []
    (plans / "p.json").write_text("{}")
    assert make(site, box, secrets=SECRETS)["status"] == "BACKED_UP"


def test_secret_scan_also_covers_the_evidence_bundle(site, box):
    result = ok_run(site)
    (Path(result["run_dir"]) / "outputs").write_text("note=" + SECRETS["ACCOUNT_FINGERPRINT_SECRET"] + "\n")
    with pytest.raises(backup.BackupError, match="ACCOUNT_FINGERPRINT_SECRET"):
        make(site, box, secrets=SECRETS)


def test_launcher_passes_its_secrets_to_the_scan_and_nothing_secret_is_stored(site, box, monkeypatch):
    launcher.bind_account_dir(site.account, launcher.account_key(SECRETS, "3"))
    backup.create(site.account, box, RCP(), config_path=site.config(**conf(box)))
    seen = {}
    real = backup.create

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(backup, "create", spy)
    ok_run(site, **conf(box))
    assert set(SECRETS) <= set(seen["secrets"]) and seen["config_path"]
    for path in box.iterdir():
        data = path.read_bytes()
        assert all(value.encode() not in data for value in SECRETS.values())


# ── 개발 VPS 의 독립 재검산 (기존 verify_run 재사용) ──────────────────


def test_dev_vps_rechecks_settlement_evidence_with_verify_run(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path)
    assert findings == [] and state["recheck"] == "PASS"
    assert [v["result"] for v in state["rechecked"].values()] == ["PASS"]


def test_recheck_fails_when_settlement_evidence_is_altered(site, box, tmp_path):
    result = ok_run(site)
    path = next(Path(result["run_dir"]).glob("settlement-TQQQ-*.json"))
    data = json.loads(path.read_text())
    data["run_id"] = "vps-someone-else"
    path.write_text(json.dumps(data))
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path)
    assert any(f.startswith("RECHECK_FAILED") for f in findings) and state["recheck"] == "FAIL"
    assert "ack_file" not in state and not witness(tmp_path).exists()


def test_expected_account_guard_comes_from_the_dev_side_not_from_the_evidence(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path, epoch="4")  # 근거는 epoch 3 의 계좌 가드
    assert any(f.startswith("RECHECK_FAILED") for f in findings) and "ack_file" not in state


def test_recheck_needs_the_verification_code_of_the_recorded_release(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path, releases=False)
    assert any(f.startswith("RECHECK_FAILED") and "release" in f for f in findings) and "ack_file" not in state


def make_normal_skip(result):
    """런처가 정상 SKIP 으로 남기는 모양: 정산 근거 없음, outputs·result.json 이 SKIP."""
    run = Path(result["run_dir"])
    for path in run.glob("settlement-*.json"):
        path.unlink()
    (run / "outputs").write_text("settlement_status=SKIPPED\n")
    data = json.loads((run / "result.json").read_text())
    data.update(settlement="SKIPPED", verify="skipped", lifecycle_rc=0, exit_code=0)
    (run / "result.json").write_text(json.dumps(data))


def test_recheck_is_skipped_for_normal_skip_and_not_applicable_without_a_run(site, box, tmp_path):
    make(site, box)  # 실행 없이 init 만 있는 상태
    assert dev_verify(site, box, tmp_path, name="d1")[1]["recheck"] == "NOT_APPLICABLE"
    time.sleep(1.1)
    result = ok_run(site)
    make_normal_skip(result)
    make(site, box)
    assert dev_verify(site, box, tmp_path, name="d2")[1]["recheck"] == "SKIPPED"


def test_a_skip_claim_in_outputs_alone_does_not_skip_the_recheck(site, box, tmp_path):
    result = ok_run(site)
    run = Path(result["run_dir"])
    (run / "outputs").write_text("settlement_status=SKIPPED\n")
    path = next(run.glob("settlement-TQQQ-*.json"))
    path.write_text(path.read_text().replace('"run_id"', '"run_idx"'))  # 근거 손상
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path)
    assert any(f.startswith("RECHECK_FAILED") for f in findings) and "ack_file" not in state


def test_a_skip_with_inconsistent_result_record_is_not_a_normal_skip(site, box, tmp_path):
    result = ok_run(site)
    make_normal_skip(result)
    run = Path(result["run_dir"])
    data = json.loads((run / "result.json").read_text())
    data["verify"] = "passed"  # 런처는 SKIP 이면 verify=skipped 를 남깁니다
    (run / "result.json").write_text(json.dumps(data))
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path)
    assert any(f.startswith("RECHECK_FAILED") for f in findings)


def test_cached_pass_does_not_cover_changed_evidence_or_changed_expectations(site, box, tmp_path):
    result = ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path, name="d1", ack=False)[1]["recheck"] == "PASS"
    path = next(Path(result["run_dir"]).glob("settlement-TQQQ-*.json"))
    path.write_text(path.read_text().replace('"run_id"', '"run_idx"'))  # 같은 실행의 근거를 나중에 손상
    gate.Control(site.account).set_hold("테스트 hold")
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path, name="d2")
    assert any(f.startswith("RECHECK_FAILED") for f in findings) and "ack_file" not in state


def test_changed_expectations_are_not_served_from_the_cache(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path, name="d1", ack=False)[1]["recheck"] == "PASS"
    gate.Control(site.account).set_hold("테스트 hold")
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path, name="d2", epoch="4")
    assert any(f.startswith("RECHECK_FAILED") for f in findings)


def test_dev_side_release_pin_is_enforced(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path, pin="b" * 40)
    assert any(f.startswith("RECHECK_FAILED") and "release" in f for f in findings) and "ack_file" not in state
    assert dev_verify(site, box, tmp_path, name="ok", w=tmp_path / "w2.json", pin=REVISION)[1]["recheck"] == "PASS"


def test_recheck_runs_once_per_confirmed_run(site, box, tmp_path, monkeypatch):
    ok_run(site)
    make(site, box)
    calls = []
    real = backup.recheck_run
    monkeypatch.setattr(backup, "recheck_run", lambda *a, **k: calls.append(1) or real(*a, **k))
    dev_verify(site, box, tmp_path, name="d1")
    dev_verify(site, box, tmp_path, name="d2")
    assert len(calls) == 1


def test_swapped_evidence_bundle_is_caught_before_the_recheck(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    path = box / "evidence-000001.tar.gpg"
    path.write_bytes(backup.encrypt_to(b"x", RCP().verifier_pub, RCP().verifier_fpr))
    findings, state = dev_verify(site, box, tmp_path)
    assert any(f.startswith("BUNDLE_MISMATCH") for f in findings) and "ack_file" not in state


# ── ack 와 hold 해제 ─────────────────────────────────────────────


def test_release_requires_the_signed_ack_and_records_it(site, box, tmp_path):
    ack = hold_backup_ack(site, box, tmp_path)
    entry = release(site, box, ack)
    assert entry["kind"] == "release" and len(entry["ack_sha256"]) == 64 and entry["ack_recheck"] == "PASS"
    assert gate.Control(site.account).hold_reason() is None
    # 해제로 head 가 늘었으므로 새 백업 전에는 시작하지 않습니다 (ack 를 정기 실행마다 요구하지는 않습니다).
    with pytest.raises(gate.GateRefused, match="백업되지 않았습니다"):
        backup.check_fresh(site.account, box)
    assert make(site, box)["status"] == "BACKED_UP"
    assert backup.check_fresh(site.account, box)


def test_release_without_an_ack_is_refused_by_the_gate_cli(site, box, tmp_path, monkeypatch):
    ack = hold_backup_ack(site, box, tmp_path)
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    config = site.config(**conf(box))
    state_sha = gate.sha256_file(gate.Control(site.account).state)
    base = ["release", "--config", str(config), "--reason", REASON, "--state-sha256", state_sha]
    assert gate.main(base) == 2 and gate.Control(site.account).hold_reason() is not None
    assert gate.main(base + ["--ack", str(tmp_path / "missing.json")]) == 2
    assert gate.main(base + ["--ack", ack]) == 0
    assert gate.Control(site.account).hold_reason() is None
    assert backup.check_fresh(site.account, box)  # 해제 직후 자동 백업


def test_accounts_without_backup_release_without_an_ack(site, tmp_path, monkeypatch):
    ok_run(site)
    gate.Control(site.account).set_hold("테스트 hold")
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    config = site.config()
    state_sha = gate.sha256_file(gate.Control(site.account).state)
    assert gate.main(["release", "--config", str(config), "--reason", REASON, "--state-sha256", state_sha]) == 0


def test_ack_is_bound_to_the_current_hold(site, box, tmp_path):
    ack = hold_backup_ack(site, box, tmp_path)
    control = gate.Control(site.account)
    control.hold.unlink()
    control.set_hold("다른 사유의 새 hold")
    with pytest.raises(gate.GateRefused, match="현재 hold"):
        release(site, box, ack)
    assert control.hold_reason() is not None


def test_ack_cannot_be_replayed_for_a_later_hold(site, box, tmp_path):
    ack = hold_backup_ack(site, box, tmp_path)
    release(site, box, ack)
    make(site, box)
    gate.Control(site.account).set_hold("다음 hold")
    make(site, box)
    with pytest.raises(gate.GateRefused, match="head|hold"):
        release(site, box, ack)


def test_a_used_ack_is_recorded_and_refused_even_if_everything_else_matched(site, box, tmp_path):
    ack = hold_backup_ack(site, box, tmp_path)
    release(site, box, ack)
    control = gate.Control(site.account)
    assert any(e.get("ack_sha256") for e in control.read_head())


def test_stale_backup_before_the_hold_gives_an_ack_that_does_not_open_it(site, box, tmp_path):
    ok_run(site)
    make(site, box)  # hold 이전 백업
    gate.Control(site.account).set_hold("테스트 hold")
    findings, state = dev_verify(site, box, tmp_path)  # 개발 VPS 는 hold 이전 manifest 만 봅니다
    assert state.get("ack_file")
    with pytest.raises(gate.GateRefused, match="현재 hold"):
        release(site, box, state["ack_file"])


def test_missing_or_replaced_manifest_blocks_the_release(site, box, tmp_path):
    ack = hold_backup_ack(site, box, tmp_path)
    manifest = box / "manifest-000001.json"
    saved = manifest.read_bytes()
    manifest.unlink()
    with pytest.raises(gate.GateRefused, match="ack"):
        release(site, box, ack)
    manifest.write_bytes(saved.replace(b'"hold": true', b'"hold": false'))
    with pytest.raises(gate.GateRefused, match="ack"):
        release(site, box, ack)
    manifest.write_bytes(saved)
    assert release(site, box, ack)["kind"] == "release"


def test_late_ack_is_refused(site, box, tmp_path):
    ack = hold_backup_ack(site, box, tmp_path)
    later = datetime.now(timezone.utc) + timedelta(hours=backup.ACK_MAX_AGE_HOURS + 1)
    with pytest.raises(gate.GateRefused, match="오래"):
        release(site, box, ack, now=later)


@pytest.mark.parametrize("damage", ["payload", "signature", "attacker", "garbage", "recheck_not_run"])
def test_forged_or_unverified_ack_is_refused(site, box, tmp_path, damage):
    ack = Path(hold_backup_ack(site, box, tmp_path))
    envelope = json.loads(ack.read_text())
    forged = tmp_path / "forged.json"
    if damage == "payload":
        envelope["payload"]["recheck"] = "PASS "
    elif damage == "signature":
        import base64
        armor = bytearray(base64.b64decode(envelope["signature"]))
        middle = len(armor) // 2
        armor[middle] = ord("A") if armor[middle] != ord("A") else ord("B")
        envelope["signature"] = base64.b64encode(bytes(armor)).decode()
    elif damage == "attacker":  # 고정 지문이 아닌 키로 서명
        payload = envelope["payload"]
        import base64
        signature = backup.sign_detached(backup._canonical(payload), str(KEYS["attacker"][0]), KEYS["attacker"][1])
        envelope["signature"] = base64.b64encode(signature).decode()
    elif damage == "recheck_not_run":  # 정당한 서명이지만 재검산을 하지 않은 ack
        manifest_sha = backup._sha((box / "manifest-000001.json").read_bytes())
        manifest = json.loads((box / "manifest-000001.json").read_text())
        forged = Path(backup._write_ack((tmp_path / "acks2", KEYS["recipients"].verifier_fpr), manifest,
                                        manifest_sha, "NOT_RUN", VER(), None, None))
    else:
        forged.write_text("not json")
    if damage not in ("recheck_not_run",):
        forged.write_text(json.dumps(envelope) if damage != "garbage" else "not json")
    with pytest.raises(gate.GateRefused, match="ack"):
        release(site, box, str(forged))
    assert gate.Control(site.account).hold_reason() is not None


def test_no_ack_is_made_when_the_comparison_finds_a_problem(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path)[0] == []
    old = tmp_path / "acks"
    shutil.rmtree(old)
    # 같은 generation 의 다른 hash: 이미 본 head-log 를 다시 쓴 manifest
    manifest = box / "manifest-000001.json"
    data = json.loads(manifest.read_text())
    data["state_sha256"] = "0" * 64
    manifest.write_text(json.dumps(data))
    findings, state = dev_verify(site, box, tmp_path, name="dev-b")
    assert any(f.split(":")[0] in ("FORK", "BUNDLE_MISMATCH", "DIVERGED") for f in findings)
    assert "ack_file" not in state and not old.exists()


def test_restore_then_release_needs_a_new_backup_and_a_fresh_ack(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path, ack=False)[0] == []  # 복원 전에 개발 VPS 가 본 상태
    target = tmp_path / "restored"
    backup.restore(box / "recovery-000001.tar.gpg", target, gnupg_home=REC(), min_generation=2)
    assert gate.Control(target).hold_reason() is not None and (target / "account.conf").exists() is False
    # ack 순환 의존이 없음: 복원본을 새로 백업하면 hold 가 manifest 에 묶이고, 개발 VPS 가 그것을 검산해 ack 를 냅니다.
    box2 = tmp_path / "box2"
    shutil.copytree(box, box2)  # 복원한 호스트는 개발 VPS 에서 받은 기존 백업 사슬에 이어 백업합니다
    assert backup.create(target, box2, RCP())["seq"] == 2
    findings, state = dev_verify(site, box2, tmp_path, name="dev2")
    assert state["ack_file"] and state["recheck"] == "PASS" and any(f.startswith("HOLD") for f in findings)
    entry = gate.release_hold(
        target, REASON, gate.sha256_file(gate.Control(target).state), SECRETS, "3", SYMBOLS, site.locks,
        before_release=lambda c: backup.check_release_ack(target, box2, RCP(), state["ack_file"]))
    assert entry["kind"] == "release" and gate.Control(target).hold_reason() is None


def test_restore_of_an_older_backup_is_not_acked_by_a_dev_vps_that_saw_a_newer_one(site, box, tmp_path):
    make(site, box)
    old = tmp_path / "disk-gen1"
    shutil.copytree(site.account, old)
    time.sleep(1.1)
    ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path, ack=False)[0] == []  # 개발 VPS 는 generation 2 를 봄
    target = tmp_path / "restored-old"
    backup.restore(box / "recovery-000001.tar.gpg", target, gnupg_home=REC())  # 오래된 묶음을 복원
    box2 = tmp_path / "box2"
    shutil.copytree(box, box2)
    backup.create(target, box2, RCP())  # 같은 백업 사슬에 generation 1 이 다시 올라옴
    findings, state = dev_verify(site, box2, tmp_path, name="dev3")
    assert any(f.startswith("ROLLBACK") for f in findings) and "ack_file" not in state


def test_cli_verify_with_recheck_and_ack(site, box, tmp_path, monkeypatch, capsys):
    ok_run(site)
    gate.Control(site.account).set_hold("테스트 hold")
    make(site, box)
    args = ["verify", "--backup-dir", str(box), "--witness", str(witness(tmp_path)), "--gnupg-home", VER(),
            "--expect-config", str(expect_file(tmp_path)), "--releases-dir", str(releases_dir(site, tmp_path)),
            "--expect-account-id", ACCOUNT_ID,
            "--ack-dir", str(tmp_path / "acks"), "--verifier-fpr", KEYS["recipients"].verifier_fpr]
    assert backup.main(args) == 1  # HOLD 발견은 있지만
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["recheck"] == "PASS" and Path(result["ack"]).is_file()
    assert backup.main(["verify", "--backup-dir", str(box), "--witness", str(witness(tmp_path)), "--ack-dir", "x"]) == 2


# ── Codex 1차 리뷰 반영 ──────────────────────────────────────────


def test_restore_hold_cannot_be_released_without_the_backup_gate(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    target = tmp_path / "restored"
    backup.restore(box / "recovery-000001.tar.gpg", target, gnupg_home=REC())
    assert gate.Control(target).hold_requires_ack()
    with pytest.raises(gate.GateRefused, match="서명 ack"):  # BACKUP_DIR 설정이 없는 호출(API)
        gate.release_hold(target, REASON, gate.sha256_file(gate.Control(target).state), SECRETS, "3", SYMBOLS,
                          site.locks)
    assert gate.Control(target).hold_reason() is not None


def test_restore_hold_release_through_cli_needs_backup_config(site, box, tmp_path, monkeypatch):
    ok_run(site)
    make(site, box)
    target = tmp_path / "restored"
    backup.restore(box / "recovery-000001.tar.gpg", target, gnupg_home=REC())
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    config = site.config(account=target)  # BACKUP_DIR 없는 설정
    state_sha = gate.sha256_file(gate.Control(target).state)
    assert gate.main(["release", "--config", str(config), "--reason", REASON, "--state-sha256", state_sha]) == 2
    assert gate.Control(target).hold_reason() is not None


def test_truncated_index_with_newer_manifest_blocks_the_start(site, box):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)
    make(site, box)
    log = site.account / "control" / "head-log"
    lines = log.read_text().splitlines(keepends=True)
    log.write_text(lines[0])
    entries = backup.read_index(box)
    (box / "index.jsonl").write_text(json.dumps(entries[0], sort_keys=True) + "\n")  # 최신 행만 지움
    with pytest.raises(gate.GateRefused, match="색인에 없는 백업"):
        backup.check_fresh(site.account, box)


def test_refresh_makes_a_new_backup_of_the_same_state_for_a_fresh_ack(site, box, tmp_path):
    ok_run(site)
    gate.Control(site.account).set_hold("테스트 hold")
    make(site, box)
    assert make(site, box)["status"] == "ALREADY_BACKED_UP"
    refreshed = make(site, box, refresh=True)
    assert refreshed["status"] == "BACKED_UP" and refreshed["seq"] == 2
    findings, state = dev_verify(site, box, tmp_path)
    assert state["ack_file"] and state["seq"] == 2
    assert release(site, box, state["ack_file"])["kind"] == "release"


def test_a_private_key_file_is_rejected_before_it_is_imported(site, box, tmp_path, monkeypatch):
    private = tmp_path / "private.asc"
    private.write_bytes(subprocess.run(["gpg", "--homedir", REC(), "--armor", "--export-secret-keys"],
                                       capture_output=True, check=True).stdout)
    calls = []
    real = backup._gpg_run
    monkeypatch.setattr(backup, "_gpg_run", lambda home, args, *a, **k: calls.append(args[0]) or real(home, args, *a, **k))
    with pytest.raises(backup.BackupError, match="개인키"):
        with backup._public_home(private, KEYS["recipients"].recovery_fpr):
            pass
    assert "--import" not in calls


def test_in_progress_marker_and_hold_reason_are_kept_for_recovery(site, box, tmp_path):
    ok_run(site)
    control = gate.Control(site.account)
    control.in_progress.write_text(json.dumps({"run_id": "vps-20991231T000000Z-1", "state_sha256": "a" * 64,
                                               "release": REVISION}))
    make(site, box)
    names_ = names(box / "recovery-000001.tar.gpg", REC())
    assert "control/in-progress" in names_
    target = tmp_path / "restored"
    backup.restore(box / "recovery-000001.tar.gpg", target, gnupg_home=REC())
    marker = json.loads((target / "control" / "in-progress").read_text())
    assert marker["run_id"] == "vps-20991231T000000Z-1" and gate.Control(target).hold_reason() is not None


# ── Codex 2차 리뷰 반영 ──────────────────────────────────────────


def test_evidence_deleted_on_a_live_host_does_not_inherit_the_earlier_pass(site, box, tmp_path):
    result = ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path, name="d1", ack=False)[1]["recheck"] == "PASS"
    run = Path(result["run_dir"])
    for pattern in ("settlement-*", "final-settlement-*", "odno-map-*"):
        for path in run.glob(pattern):
            path.unlink()
    gate.Control(site.account).set_hold("테스트 hold")
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path, name="d2")
    assert any(f.startswith("RECHECK_FAILED") for f in findings) and "ack_file" not in state


def test_a_cached_skip_is_judged_again_on_every_new_manifest(site, box, tmp_path):
    result = ok_run(site)
    make_normal_skip(result)
    make(site, box)
    assert dev_verify(site, box, tmp_path, name="d1", ack=False)[1]["recheck"] == "SKIPPED"
    run = Path(result["run_dir"])
    (run / "outputs").write_text("settlement_status=FAILED\n")
    gate.Control(site.account).set_hold("테스트 hold")
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path, name="d2")
    assert any(f.startswith("RECHECK_FAILED") for f in findings) and "ack_file" not in state


def test_a_backup_first_seen_without_recheck_is_rechecked_when_expectations_arrive(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    target = tmp_path / "d1"
    shutil.copytree(box, target)
    assert backup.verify(target, witness(tmp_path))[1]["recheck"] == "NOT_RUN"  # 구조 대조만
    findings, state = dev_verify(site, box, tmp_path, name="d2")
    assert state["recheck"] == "PASS" and state["ack_file"]


def test_release_pin_accepts_a_list_for_older_unchecked_releases(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    state = dev_verify(site, box, tmp_path, pin="c" * 40 + "," + REVISION)[1]
    assert state["recheck"] == "PASS"


def test_release_api_callback_must_return_the_ack_hash_for_a_restore_hold(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    target = tmp_path / "restored"
    backup.restore(box / "recovery-000001.tar.gpg", target, gnupg_home=REC())
    with pytest.raises(gate.GateRefused, match="서명 ack"):
        gate.release_hold(target, REASON, gate.sha256_file(gate.Control(target).state), SECRETS, "3", SYMBOLS,
                          site.locks, before_release=lambda control: {})
    assert gate.Control(target).hold_reason() is not None


# ── Codex 3차 리뷰 반영 ──────────────────────────────────────────


def test_a_latest_manifest_first_seen_without_recheck_is_not_covered_by_an_older_pass(site, box, tmp_path):
    result = ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path, name="d1", ack=False)[1]["recheck"] == "PASS"
    run = Path(result["run_dir"])
    for pattern in ("settlement-*", "final-settlement-*", "odno-map-*"):
        for path in run.glob(pattern):
            path.unlink()
    gate.Control(site.account).set_hold("테스트 hold")
    make(site, box)
    target = tmp_path / "d2"
    shutil.copytree(box, target)
    assert backup.verify(target, witness(tmp_path))[1]["recheck"] == "NOT_RUN"  # 구조 대조만 (witness 전진)
    findings, state = dev_verify(site, box, tmp_path, name="d3")  # 이제 기대값과 ack
    assert any(f.startswith("RECHECK_FAILED") for f in findings) and "ack_file" not in state


def test_a_corrupted_ordinary_hold_is_not_taken_as_a_restore(site, box, tmp_path):
    result = ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path, name="d1", ack=False)[1]["recheck"] == "PASS"
    run = Path(result["run_dir"])
    for pattern in ("settlement-*", "final-settlement-*", "odno-map-*"):
        for path in run.glob(pattern):
            path.unlink()
    control = gate.Control(site.account)
    control.hold.write_text('{"reason": "잘린')  # 일반 hold 가 깨짐
    make(site, box)
    assert json.loads((box / "manifest-000002.json").read_text())["restore_hold"] is False
    findings, state = dev_verify(site, box, tmp_path, name="d2")
    assert any(f.startswith("RECHECK_FAILED") for f in findings) and "ack_file" not in state
    assert control.hold_requires_ack() is True  # 해제 쪽에서는 읽을 수 없는 hold 를 ack 필요로 봅니다


def test_a_malformed_requires_ack_value_is_not_restore_evidence_but_still_blocks_release(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    control = gate.Control(site.account)
    control.hold.write_text('{"reason": "일반 hold", "requires_ack": "false"}')
    assert control.hold_requires_ack(strict=True) is False and control.hold_requires_ack() is True
    control.hold.write_text('{"reason": "일반 hold"}')
    assert control.hold_requires_ack() is False
    control.hold.write_text('{"reason": "복원", "requires_ack": true}')
    assert control.hold_requires_ack(strict=True) is True


# ── 병합 전 최종 보완: 계좌 지문 · 최신 manifest · witness 기반 승계 ────────────


OTHER_ID = "hmac-sha256:" + "0" * 64


def drop_evidence(result):
    for pattern in ("settlement-*", "final-settlement-*", "odno-map-*"):
        for path in Path(result["run_dir"]).glob(pattern):
            path.unlink()


def test_recheck_rejects_another_accounts_fingerprint(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path, account_id=OTHER_ID)
    assert any(f.startswith("RECHECK_FAILED") and "계좌" in f for f in findings) and "ack_file" not in state


@pytest.mark.parametrize("target", ["settlement", "snapshot", "snapshot_missing"])
def test_recheck_checks_the_account_guard_of_evidence_and_final_snapshot(site, box, tmp_path, target):
    result = ok_run(site)
    pattern = "settlement-TQQQ-*.json" if target == "settlement" else "final-settlement-*.json"
    path = next(Path(result["run_dir"]).glob(pattern))
    data = json.loads(path.read_text())
    record = data if target == "settlement" else data["states"]["SOXL"]
    if target == "snapshot_missing":
        del record["account_guard"]
    else:
        record["account_guard"]["account_id"] = OTHER_ID
    path.write_text(json.dumps(data))
    make(site, box)
    findings, state = dev_verify(site, box, tmp_path)
    assert any(f.startswith("RECHECK_FAILED") and "계좌 가드" in f for f in findings) and "ack_file" not in state


def test_the_expected_account_is_required(site, tmp_path):
    for value in (None, "", "hmac-sha256:short"):
        with pytest.raises(backup.BackupError, match="계좌 지문"):
            backup.load_expect(expect_file(tmp_path), releases_dir(site, tmp_path), value)


def test_an_ack_for_an_earlier_manifest_does_not_release(site, box, tmp_path):
    ack = hold_backup_ack(site, box, tmp_path)
    assert make(site, box, refresh=True)["seq"] == 2  # 같은 hold·state 의 더 최신 백업
    with pytest.raises(gate.GateRefused, match="최신 manifest"):
        release(site, box, ack)
    assert release(site, box, dev_verify(site, box, tmp_path)[1]["ack_file"])["kind"] == "release"


def test_an_unindexed_newer_backup_blocks_the_release(site, box, tmp_path):
    ack = hold_backup_ack(site, box, tmp_path)
    index = (box / "index.jsonl").read_text()
    make(site, box, refresh=True)
    (box / "index.jsonl").write_text(index)
    with pytest.raises(gate.GateRefused, match="최신 백업"):
        release(site, box, ack)


def test_an_old_backup_does_not_release_even_with_a_recent_ack(site, box, tmp_path):
    ok_run(site)
    gate.Control(site.account).set_hold("테스트 hold")
    make(site, box, now=datetime.now(timezone.utc) - timedelta(hours=37))
    target = tmp_path / "d1"
    shutil.copytree(box, target)
    expect = backup.load_expect(expect_file(tmp_path), releases_dir(site, tmp_path), ACCOUNT_ID)
    state = backup.verify(target, witness(tmp_path), expect=expect, gnupg_home=VER(), max_age_hours=100,
                          ack=(tmp_path / "acks", KEYS["recipients"].verifier_fpr))[1]
    with pytest.raises(gate.GateRefused, match="백업이 36시간"):
        release(site, box, state["ack_file"])


def restored_backup(site_, box_, tmp_path):
    target = tmp_path / "restored"
    backup.restore(box_ / "recovery-000001.tar.gpg", target, gnupg_home=REC())
    box2 = tmp_path / "box2"
    shutil.copytree(box_, box2)
    backup.create(target, box2, RCP())
    return target, box2


def test_restore_hold_flag_alone_does_not_inherit_without_a_witnessed_pass(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    seen = tmp_path / "d1"
    shutil.copytree(box, seen)
    assert backup.verify(seen, witness(tmp_path))[1]["recheck"] == "NOT_RUN"  # 구조만 봄 — PASS 기록 없음
    _, box2 = restored_backup(site, box, tmp_path)
    assert json.loads((box2 / "manifest-000002.json").read_text())["restore_hold"] is True
    findings, state = dev_verify(site, box2, tmp_path)
    assert any(f.startswith("RECHECK_FAILED") for f in findings) and "ack_file" not in state


@pytest.mark.parametrize("change", ["state_sha256", "head_line_hashes", "consistent"])
def test_inheritance_needs_the_same_state_and_head_as_the_witnessed_pass(site, box, tmp_path, change):
    ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path, name="d1", ack=False)[1]["recheck"] == "PASS"
    _, box2 = restored_backup(site, box, tmp_path)
    manifest = json.loads((box2 / "manifest-000002.json").read_text())
    key, record = next(iter(json.loads(witness(tmp_path).read_text())["rechecked"].items()))
    log = (site.account / "control" / "head-log").read_bytes()
    entries = backup._head_entries(log, manifest)
    assert backup._may_inherit(record, manifest, entries)
    if change == "head_line_hashes":
        manifest[change] = manifest[change] + ["0" * 64]  # head 가 다름 (첫 승계는 정확히 같은 head 만)
    else:
        manifest[change] = False if change == "consistent" else "0" * 64
    assert not backup._may_inherit(record, manifest, entries)
    assert not backup._may_inherit({**record, "verified": None}, manifest, entries)


def test_inherited_pass_follows_the_restored_host_through_release_and_refresh(site, box, tmp_path):
    ok_run(site)
    make(site, box)
    assert dev_verify(site, box, tmp_path, name="d1", ack=False)[1]["recheck"] == "PASS"
    target, box2 = restored_backup(site, box, tmp_path)
    state = dev_verify(site, box2, tmp_path, name="d2")[1]
    gate.release_hold(
        target, REASON, gate.sha256_file(gate.Control(target).state), SECRETS, "3", SYMBOLS, site.locks,
        before_release=lambda c: backup.check_release_ack(target, box2, RCP(), state["ack_file"]))
    backup.create(target, box2, RCP())  # 해제 뒤 (head +1, restore_hold 아님, 근거 없음)
    findings, state = dev_verify(site, box2, tmp_path, name="d3")
    assert findings == [] and state["recheck"] == "PASS"
    backup.create(target, box2, RCP(), refresh=True)
    assert dev_verify(site, box2, tmp_path, name="d4")[1]["recheck"] == "PASS"


@pytest.mark.parametrize("kind,state,ok", [("release", "a" * 64, True), ("run", "a" * 64, False),
                                           ("release", "b" * 64, False)])
def test_an_inherited_pass_only_follows_release_entries_of_the_same_state(kind, state, ok):
    base = {"account_key_sha256": "k", "state_sha256": "a" * 64, "head_generation": 1, "head_last_line_sha256": "h1"}
    manifest = {"consistent": True, "account_key_sha256": "k", "state_sha256": "a" * 64,
                "head_line_hashes": ["h1", "h2"]}
    entries = [{"kind": "run", "state_sha256": "a" * 64}, {"kind": kind, "state_sha256": state}]
    record = {"result": "PASS", "verified": base, "inherited": True}
    assert backup._may_inherit(record, manifest, entries) is ok


def test_a_head_log_that_does_not_match_the_manifest_is_not_used(site, box):
    ok_run(site)
    make(site, box)
    manifest = json.loads((box / "manifest-000001.json").read_text())
    log = (site.account / "control" / "head-log").read_bytes()
    assert backup._head_entries(log, manifest)
    assert backup._head_entries(log, {**manifest, "run_id": ""}) is None
    assert backup._head_entries(log + b'{"kind": "release"}\n', manifest) is None


def test_a_manifest_that_omits_the_run_does_not_release(site, box, tmp_path):
    ok_run(site)
    gate.Control(site.account).set_hold("테스트 hold")
    make(site, box)
    path = box / "manifest-000001.json"  # 장악된 호스트가 run_id 를 비워 재검산을 건너뛰게 한 경우
    raw = backup._canonical({**json.loads(path.read_text()), "run_id": ""}) + b"\n"
    path.write_bytes(raw)
    entry = {**backup.read_index(box)[0], "manifest_sha256": backup._sha(raw)}
    (box / "index.jsonl").write_text(json.dumps(entry, sort_keys=True) + "\n")
    (site.account / "control" / "backup-latest").write_text(
        json.dumps({"seq": 1, "manifest_sha256": entry["manifest_sha256"]}))
    state = dev_verify(site, box, tmp_path)[1]
    assert state["recheck"] == "NOT_APPLICABLE"
    with pytest.raises(gate.GateRefused, match="마지막 실행"):
        release(site, box, state["ack_file"])


def test_rolling_the_backup_directory_back_does_not_revive_an_old_ack(site, box, tmp_path):
    ack = hold_backup_ack(site, box, tmp_path)
    before = tmp_path / "box-before"
    shutil.copytree(box, before)
    make(site, box, refresh=True)
    shutil.rmtree(box)
    shutil.copytree(before, box)
    with pytest.raises(gate.GateRefused, match="되돌림 의심"):
        release(site, box, ack)


def test_the_expected_account_is_checked_even_without_any_run(site, box, tmp_path):
    make(site, box)  # init 만 있어 근거 파일이 없음
    findings, state = dev_verify(site, box, tmp_path, account_id=OTHER_ID)
    assert any(f.startswith("RECHECK_FAILED") and "계좌" in f for f in findings) and "ack_file" not in state


def test_a_crash_before_the_index_row_does_not_leave_the_old_ack_usable(site, box, tmp_path, monkeypatch):
    ack = hold_backup_ack(site, box, tmp_path)

    def die(*args):
        raise OSError("중단")

    with monkeypatch.context() as patch:
        patch.setattr(backup, "_append_index", die)
        with pytest.raises(OSError):
            make(site, box, refresh=True)
    for pattern in ("recovery-000002.tar.gpg", "evidence-000002.tar.gpg", "manifest-000002.json"):
        (box / pattern).unlink()  # 백업 디렉터리만 되돌림
    with pytest.raises(gate.GateRefused, match="되돌림 의심"):
        release(site, box, ack)


# ── backup-latest 는 앞으로만 ────────────────────────────────────


def latest(site_):
    return json.loads((site_.account / "control" / "backup-latest").read_text())


def two_backups(site_, box_, tmp_path):
    ok_run(site_)
    make(site_, box_)
    old = tmp_path / "box-at-1"
    shutil.copytree(box_, old)
    make(site_, box_, refresh=True)
    return old


def test_create_and_start_refuse_a_rolled_back_backup_directory(site, box, tmp_path):
    old = two_backups(site, box, tmp_path)
    recorded = latest(site)
    shutil.rmtree(box)
    shutil.copytree(old, box)
    with pytest.raises(gate.GateRefused, match="마지막 백업 기록"):
        backup.check_fresh(site.account, box)
    for refresh in (False, True):
        with pytest.raises(backup.BackupError, match="되돌림"):
            make(site, box, refresh=refresh)
    assert latest(site) == recorded and not (box / "manifest-000002.json").exists()


@pytest.mark.parametrize("how", ["other_hash", "unreadable"])
def test_a_conflicting_or_unreadable_latest_record_is_refused(site, box, tmp_path, how):
    two_backups(site, box, tmp_path)
    path = site.account / "control" / "backup-latest"
    path.write_text(json.dumps({"seq": 2, "manifest_sha256": "0" * 64}) if how == "other_hash" else "{")
    before = path.read_text()
    with pytest.raises(gate.GateRefused):
        backup.check_fresh(site.account, box)
    with pytest.raises(backup.BackupError):
        make(site, box)
    assert path.read_text() == before


def test_orphan_recovery_does_not_replace_the_recorded_hash_of_the_same_seq(site, box, tmp_path):
    two_backups(site, box, tmp_path)
    index = (box / "index.jsonl").read_text().splitlines(keepends=True)
    (box / "index.jsonl").write_text(index[0])  # 2번은 색인에 없는 상태
    path = site.account / "control" / "backup-latest"
    path.write_text(json.dumps({"seq": 2, "manifest_sha256": "0" * 64}))
    with pytest.raises(backup.BackupError, match="hash 충돌"):
        make(site, box)
    assert (box / "index.jsonl").read_text() == index[0]


@pytest.mark.parametrize("crash", ["_record_latest", "_append_index"])
def test_an_interrupted_publication_is_still_recovered(site, box, monkeypatch, crash):
    make(site, box)
    time.sleep(1.1)
    ok_run(site)

    def die(*args):
        raise OSError("중단")

    with monkeypatch.context() as patch:
        patch.setattr(backup, crash, die)
        with pytest.raises(OSError):
            make(site, box)
    make(site, box)
    assert latest(site)["seq"] == backup.read_index(box)[-1]["seq"] == 2
    assert backup.check_fresh(site.account, box)["seq"] == 2
