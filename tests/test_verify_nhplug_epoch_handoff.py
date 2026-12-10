"""NHPlug Demo 정산 검증 job 의 epoch 전달(handoff) — 합성 fixture 전용.

verify job 은 GitHub Environment 가 없어 `vars.NHPLUG_STATE_EPOCH` 가 비어 있으므로, 거래 job 이
검증한 epoch 를 workflow_call 입력으로만 받아야 합니다. 이 테스트는 (1) 워크플로 배선,
(2) verify 단계 입력 검증 셸 스크립트, (3) 검증기(verify_run)가 그 epoch 로 account_guard
네임스페이스를 대조하는지를 확인합니다. 브로커/네트워크/운영 state/Actions 는 쓰지 않으며
검증기는 별도 프로세스(환경변수 격리)에서 합성 Evidence 파일만 읽습니다.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

_VERIFY_SCRIPT = """
import json, os, sys
root = sys.argv[1]
sys.path[:0] = [root + "/src", root + "/ops"]
import verify_run
ok, problems = verify_run.verify_evidence_file(
    sys.argv[2], sys.argv[3], "LIVE", run_id="r1", broker_mode=sys.argv[4],
    trusted_nhplug_epoch=os.environ.get("NHPLUG_STATE_EPOCH", ""),
)
print("OK=" + json.dumps(ok))
print("PROBLEMS=" + json.dumps(problems, ensure_ascii=False))
"""


def _wf(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _step(doc, job, name):
    return next(s for s in doc["jobs"][job]["steps"] if s.get("name") == name)


def _evidence(tmp_path, *, broker, namespace=None):
    path = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    watermark = "2026-11-10T09:30:00+00:00"
    data = {
        "run_id": "r1", "committed": True, "scope": "settlement_summary",
        "broker": broker, "broker_mode": "demo", "mode": "LIVE",
        # 검증기가 요구하는 최소 중립 합성 Evidence (test_verify_start_t_guard._evidence 와 동일)
        "symbol": "TQQQ", "code_version": "abc123", "evidence_version": 2,
        "settlement_mode": "incremental",
        "balance_qty": 0, "basis_unknown": False, "pending_marker_odnos": [],
        "T_before": 5.0, "net_invested_before": 500.0,
        "T_after": 5.0, "net_invested_after": 500.0,
        "watermark_before": watermark, "last_processed_ordno_before": "OLD",
        "orders_meta_before": {}, "orders_meta_after": {}, "sell_t_effects_before": {},
        "ledger_before": {"start_T": 5.0, "entries": []},
        "ledger_after": {"start_T": 5.0, "next_seq": 1, "entries": []},
        "orders": [], "fills": [], "skipped_fills": [],
    }
    if namespace is not None:
        data["account_guard"] = {
            "namespace": namespace, "broker": broker, "broker_mode": "demo",
            "account_id": "hmac-sha256:synthetic",
        }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _verify(tmp_path, evidence, *, broker, epoch):
    """검증기를 verify job 과 같은 방식(BROKER/BROKER_MODE/NHPLUG_STATE_EPOCH env)으로 실행합니다."""
    env = {
        "PATH": "/usr/bin:/bin",
        "BROKER": broker,
        "BROKER_MODE": "demo",
        "NHPLUG_STATE_EPOCH": epoch,  # 빈 문자열도 '존재'하므로 .env 가 덮어쓰지 않습니다
    }
    result = subprocess.run(
        [sys.executable, "-I", "-c", _VERIFY_SCRIPT, str(ROOT), str(evidence), broker, "demo"],
        env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
    )
    ok = None
    problems = None
    for line in result.stdout.splitlines():
        if line.startswith("OK="):
            ok = json.loads(line[len("OK="):])
        elif line.startswith("PROBLEMS="):
            problems = json.loads(line[len("PROBLEMS="):])
    return result.returncode, ok, problems, result.stdout + result.stderr


def _guard_problems(problems):
    return [p for p in problems if "가드" in p or "네임스페이스" in p or "account_guard" in p]


# ── 워크플로 배선 ─────────────────────────────────────────────────
def test_trade_base_hands_validated_nhplug_epoch_to_verify():
    doc = _wf("trade_base.yml")
    step = _step(doc, "run-trade", "NHPlug Demo state epoch 검증")
    assert step["id"] == "nhplug_epoch"
    assert step["if"] == "${{ inputs.broker == 'nhplug' && inputs.broker_mode == 'demo' }}"
    run = step["run"]
    # 형식 검증(exit 1) 뒤에서만 출력합니다 — 검증 전에 쓰면 잘못된 값이 전달됩니다.
    assert run.index("exit 1") < run.index('echo "epoch=${epoch}" >> "$GITHUB_OUTPUT"')
    assert doc["jobs"]["run-trade"]["outputs"]["nhplug_state_epoch"] == (
        "${{ steps.nhplug_epoch.outputs.epoch }}"
    )
    call = doc["jobs"]["verify-settlement"]["with"]
    assert call["expected_nhplug_state_epoch"] == (
        "${{ needs.run-trade.outputs.nhplug_state_epoch }}"
    )


def test_verify_workflow_takes_epoch_only_from_input_without_new_access():
    doc = _wf("verify.yml")
    inputs = doc[True]["workflow_call"]["inputs"]
    assert inputs["expected_nhplug_state_epoch"]["required"] is False
    assert inputs["expected_nhplug_state_epoch"]["default"] == ""
    text = (WORKFLOWS / "verify.yml").read_text(encoding="utf-8")
    assert "NHPLUG_STATE_EPOCH: ${{ inputs.expected_nhplug_state_epoch }}" in text
    # verify job 은 vars 로 epoch 를 읽지 않고, environment/자격증명/API 권한을 추가하지 않는다.
    assert "vars.NHPLUG_STATE_EPOCH" not in text
    job = doc["jobs"]["verify"]
    assert "environment" not in job and "permissions" not in job
    assert set(doc[True]["workflow_call"]["secrets"]) == {
        "EVIDENCE_PASSPHRASE", "STATE_BACKUP_PASSPHRASE"
    }
    assert "NHPLUG_APP_KEY" not in text and "NHPLUG_ACCT_NO" not in text


def test_verify_epoch_check_runs_before_evidence_is_downloaded():
    doc = _wf("verify.yml")
    names = [s.get("name") for s in doc["jobs"]["verify"]["steps"]]
    check = "NHPlug Demo state epoch 입력 검증"
    assert names.index(check) < names.index("정산 근거 다운로드")
    step = _step(doc, "verify", check)
    assert step["if"] == "${{ inputs.broker == 'nhplug' && inputs.broker_mode == 'demo' }}"


def _run_epoch_check(tmp_path, epoch):
    step = _step(_wf("verify.yml"), "verify", "NHPlug Demo state epoch 입력 검증")
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        env={"PATH": "/usr/bin:/bin", "EXPECTED_NHPLUG_STATE_EPOCH": epoch},
        cwd=str(tmp_path), capture_output=True, text=True, timeout=30,
    )
    return result.returncode


@pytest.mark.parametrize("epoch", ["1", "2", "42", "99"])
def test_epoch_input_check_accepts_valid_epoch(tmp_path, epoch):
    assert _run_epoch_check(tmp_path, epoch) == 0


@pytest.mark.parametrize("epoch", ["", "0", "02", "100", "x", " 2", "2 ", "v2", "2\n3"])
def test_epoch_input_check_rejects_missing_or_malformed_epoch(tmp_path, epoch):
    assert _run_epoch_check(tmp_path, epoch) != 0


# ── 검증기: 전달된 epoch 로만 네임스페이스 대조 ───────────────────────
def test_nhplug_valid_epoch_handoff_accepts_matching_namespace(tmp_path):
    evidence = _evidence(tmp_path, broker="nhplug", namespace="v2-nhplug-demo")
    rc, ok, problems, out = _verify(tmp_path, evidence, broker="nhplug", epoch="2")
    assert rc == 0 and problems is not None, out
    assert ok is True, problems
    assert _guard_problems(problems) == []


def test_nhplug_namespace_mismatch_fails_closed_and_never_uses_evidence_epoch(tmp_path):
    # Evidence 가 다른 epoch(3)의 자기 일관적 가드를 가져도, 기대 epoch 는 전달값(2)뿐이다.
    evidence = _evidence(tmp_path, broker="nhplug", namespace="v3-nhplug-demo")
    rc, ok, problems, out = _verify(tmp_path, evidence, broker="nhplug", epoch="2")
    assert rc == 0 and problems is not None, out
    assert ok is False
    assert any("네임스페이스 불일치" in p and "v2-nhplug-demo" in p for p in problems)


def test_nhplug_guardless_evidence_is_rejected(tmp_path):
    evidence = _evidence(tmp_path, broker="nhplug", namespace=None)
    rc, ok, problems, out = _verify(tmp_path, evidence, broker="nhplug", epoch="2")
    assert rc == 0 and problems is not None, out
    assert ok is False
    assert any("account_guard" in p for p in problems)


@pytest.mark.parametrize("epoch", ["", "0", "02", "100", "x", " 2"])
def test_nhplug_missing_or_invalid_epoch_fails_closed(tmp_path, epoch):
    # Evidence 에 일관된 v2 가드가 있어도 epoch 가 없으면 Evidence 에서 추정하지 않고 실패한다.
    evidence = _evidence(tmp_path, broker="nhplug", namespace="v2-nhplug-demo")
    rc, ok, problems, out = _verify(tmp_path, evidence, broker="nhplug", epoch=epoch)
    assert rc == 0 and ok is False, out
    assert any("NHPLUG_STATE_EPOCH" in p for p in problems)


# ── 회귀: 다른 브로커 ────────────────────────────────────────────
def test_non_nhplug_broker_ignores_epoch_input(tmp_path):
    evidence = _evidence(tmp_path, broker="ls", namespace=None)
    rc, ok, problems, out = _verify(tmp_path, evidence, broker="ls", epoch="")
    assert rc == 0 and problems is not None, out
    assert _guard_problems(problems) == []


def test_non_nhplug_demo_trade_job_leaves_epoch_output_empty():
    # 출력은 NHPlug Demo 검증 단계(if 조건부)에서만 기록됩니다 — 그 외 브로커는 빈 값.
    doc = _wf("trade_base.yml")
    writers = [
        s for s in doc["jobs"]["run-trade"]["steps"]
        if 'echo "epoch=' in str(s.get("run", ""))
    ]
    assert [s["name"] for s in writers] == ["NHPlug Demo state epoch 검증"]
    assert writers[0]["if"] == "${{ inputs.broker == 'nhplug' && inputs.broker_mode == 'demo' }}"


def test_kiwoom_expected_guard_wiring_is_unchanged_and_independent_of_nhplug_epoch():
    doc = _wf("trade_base.yml")
    call = doc["jobs"]["verify-settlement"]["with"]
    assert call["expected_namespace"] == (
        "${{ needs.run-trade.outputs.kiwoom_guard_namespace || needs.run-trade.outputs.kis_guard_namespace }}"
    )
    assert call["expected_account_fingerprint"] == (
        "${{ needs.run-trade.outputs.kiwoom_guard_fingerprint || needs.run-trade.outputs.kis_guard_fingerprint }}"
    )
    text = (WORKFLOWS / "verify.yml").read_text(encoding="utf-8")
    assert "EXPECTED_KIWOOM_NAMESPACE: ${{ inputs.expected_namespace }}" in text
    assert "EXPECTED_KIWOOM_ACCOUNT_FINGERPRINT: ${{ inputs.expected_account_fingerprint }}" in text
