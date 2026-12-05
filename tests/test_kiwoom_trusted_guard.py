"""Kiwoom Demo 신뢰 기대 가드(backup/verify/repair) + claim 저장소 메타데이터 — 합성 fixture 전용.

워크플로 step 의 `run` 스크립트를 임시 디렉터리에서 로컬 bash 로 실행합니다 (Actions/네트워크/
브로커/운영 state 없음). 모든 state·키는 이 파일 안의 합성 값입니다.
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import kiwoom_guard  # noqa: E402
import kiwoom_trusted_guard as tg  # noqa: E402
import pipeline  # noqa: E402
import state_bootstrap  # noqa: E402
import verify_run  # noqa: E402

WORKFLOWS = ROOT / ".github" / "workflows"
BASE_ENV = {
    "KIWOOM_STATE_EPOCH": "2",
    "ACCOUNT_FINGERPRINT_SECRET": "synthetic-secret",
    "KIWOOM_ACCOUNT_BINDING": "label-A",
}


def _wf(name):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _step(job, name, workflow="repair_reverse_ledger_rewind.yml"):
    return next(s for s in _wf(workflow)["jobs"][job]["steps"] if s.get("name") == name)


def _state_file(path, env=None, symbols=("TQQQ", "SOXL")):
    guard = tg.expected_guard(env or BASE_ENV)
    path.write_text(
        json.dumps({s: {"T": 1.0, "account_guard": guard} for s in symbols}), encoding="utf-8"
    )
    return guard


def _run(tmp_path, step, **env):
    """워크플로 step 의 run 스크립트를 로컬 bash 로 실행 (ops/src 는 심볼릭 링크)."""
    for name in ("ops", "src"):
        link = tmp_path / name
        if not link.exists():
            link.symlink_to(ROOT / name)
    out = tmp_path / "gh_output"
    out.touch()
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        env={"PATH": "/usr/bin:/bin", "GITHUB_OUTPUT": str(out), **env},
        cwd=str(tmp_path), capture_output=True, text=True, timeout=30,
    )
    outputs = dict(
        line.split("=", 1) for line in out.read_text().splitlines() if "=" in line
    )
    return result.returncode, result.stdout + result.stderr, outputs


# ── 기대 가드 계산 ─────────────────────────────────────────────────
def test_expected_guard_matches_pipeline_fingerprint_contract(monkeypatch):
    monkeypatch.setenv("ACCOUNT_FINGERPRINT_SECRET", BASE_ENV["ACCOUNT_FINGERPRINT_SECRET"])
    expected = tg.expected_guard(BASE_ENV)
    assert expected["account_id"] == pipeline._account_fingerprint("binding:label-A")
    assert expected["namespace"] == "v2-kiwoom-demo"


def test_expected_guard_requires_all_inputs_and_fallback_label():
    for key in BASE_ENV:
        env = {k: v for k, v in BASE_ENV.items() if k != key}
        with pytest.raises(tg.TrustedGuardError):
            tg.expected_guard(env)
    for bad in ("0", "01", "100", "x", " 2"):
        with pytest.raises(tg.TrustedGuardError):
            tg.expected_guard({**BASE_ENV, "KIWOOM_STATE_EPOCH": bad})
    env = {k: v for k, v in BASE_ENV.items() if k != "KIWOOM_ACCOUNT_BINDING"}
    fallback = tg.expected_guard({**env, "BROKER_ACCOUNT_BINDING": "label-A"})
    assert fallback == tg.expected_guard(BASE_ENV)


def test_key_renewal_does_not_change_expected_guard():
    # 앱키/시크릿은 입력이 아니다 — 바뀌어도 기대 가드는 같다. 라벨/epoch 만 바꾼다.
    assert tg.expected_guard({**BASE_ENV, "KIWOOM_APP_KEY": "x"}) == tg.expected_guard(BASE_ENV)
    assert tg.expected_guard({**BASE_ENV, "KIWOOM_ACCOUNT_BINDING": "label-B"}) != tg.expected_guard(BASE_ENV)
    assert tg.expected_guard({**BASE_ENV, "KIWOOM_STATE_EPOCH": "3"}) != tg.expected_guard(BASE_ENV)


# ── CLI ───────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "change",
    [{"KIWOOM_STATE_EPOCH": "3"}, {"KIWOOM_ACCOUNT_BINDING": "label-B"},
     {"ACCOUNT_FINGERPRINT_SECRET": "rotated"}],
)
def test_cli_check_state_rejects_changed_epoch_account_or_secret(tmp_path, change):
    f = tmp_path / ".state.json"
    _state_file(f)
    before = f.read_bytes()
    assert kiwoom_guard.main(["check-state", str(f)], env=BASE_ENV) == 0
    assert kiwoom_guard.main(["check-state", str(f)], env={**BASE_ENV, **change}) == 1
    assert f.read_bytes() == before


def test_cli_rejects_guardless_empty_and_unreadable_state(tmp_path):
    f = tmp_path / "s.json"
    for content in ('{"TQQQ": {"T": 1}}', "{}", "not json"):
        f.write_text(content)
        assert kiwoom_guard.main(["check-state", str(f)], env=BASE_ENV) == 1
    assert kiwoom_guard.main(["check-state", str(tmp_path / "missing")], env=BASE_ENV) == 1
    assert kiwoom_guard.main(["emit"], env={}) == 1  # 신뢰 설정 없음 = fail-closed


# ── verify_run: 신뢰 기대 가드와 정확히 비교 ──────────────────────────
def _evidence(tmp_path, guard):
    p = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    ev = {"run_id": "r1", "committed": True, "scope": "settlement_summary", "broker": "kiwoom",
          "broker_mode": "demo", "mode": "LIVE"}
    if guard is not None:
        ev["account_guard"] = guard
    p.write_text(json.dumps(ev), encoding="utf-8")
    return p


def _guard_problems(path, **kw):
    _, problems = verify_run.verify_evidence_file(
        path, "kiwoom", "LIVE", run_id="r1", broker_mode="demo", **kw
    )
    return [p for p in problems if "account_guard" in p or "신뢰 기대 가드" in p]


def test_verify_requires_independent_trusted_guard_and_exact_match(tmp_path, monkeypatch):
    for k in ("EXPECTED_KIWOOM_NAMESPACE", "EXPECTED_KIWOOM_ACCOUNT_FINGERPRINT", *BASE_ENV):
        monkeypatch.delenv(k, raising=False)
    trusted = tg.expected_guard(BASE_ENV)
    good = _evidence(tmp_path, trusted)
    # 신뢰 설정이 전혀 없으면 Evidence 가 스스로 일관돼도 통과하지 않는다 (존재만으로 불충분)
    assert any("신뢰 기대 가드" in p for p in _guard_problems(good))
    assert _guard_problems(good, trusted_guard=trusted) == []
    # Evidence 가 다른 계좌/epoch 의 (자기 일관적인) 가드를 가져도 거부
    other_acct = tg.expected_guard({**BASE_ENV, "KIWOOM_ACCOUNT_BINDING": "label-B"})
    other_epoch = tg.expected_guard({**BASE_ENV, "KIWOOM_STATE_EPOCH": "3"})
    for g in (other_acct, other_epoch, None, {}):
        assert _guard_problems(_evidence(tmp_path, g), trusted_guard=trusted)


def test_verify_job_env_path_uses_expected_inputs_not_evidence(tmp_path, monkeypatch):
    trusted = tg.expected_guard(BASE_ENV)
    monkeypatch.setenv("EXPECTED_KIWOOM_NAMESPACE", trusted["namespace"])
    monkeypatch.setenv("EXPECTED_KIWOOM_ACCOUNT_FINGERPRINT", trusted["account_id"])
    assert _guard_problems(_evidence(tmp_path, trusted)) == []
    other = tg.expected_guard({**BASE_ENV, "KIWOOM_ACCOUNT_BINDING": "label-B"})
    assert _guard_problems(_evidence(tmp_path, other))
    monkeypatch.delenv("EXPECTED_KIWOOM_ACCOUNT_FINGERPRINT")  # 반쪽 설정도 거부
    assert _guard_problems(_evidence(tmp_path, trusted))


def test_other_brokers_verify_guard_path_untouched(tmp_path):
    p = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    p.write_text(json.dumps({"run_id": "r1", "committed": True, "broker": "kis",
                             "broker_mode": "demo", "mode": "LIVE"}), encoding="utf-8")
    _, problems = verify_run.verify_evidence_file(p, "kis", "LIVE", run_id="r1", broker_mode="demo")
    assert not any("신뢰 기대 가드" in x or "account_guard" in x for x in problems)


# ── 워크플로 배선 ─────────────────────────────────────────────────
def test_trade_base_computes_trusted_guard_and_passes_to_verify():
    doc = _wf("trade_base.yml")
    job = doc["jobs"]["run-trade"]
    names = [s.get("name") for s in job["steps"]]
    i_guard = names.index("Kiwoom Demo 신뢰 기대 가드 계산")
    assert i_guard < names.index("state 캐시 복원")
    step = job["steps"][i_guard]
    assert step["if"] == "${{ inputs.broker == 'kiwoom' && inputs.broker_mode == 'demo' }}"
    assert "KIWOOM_APP" not in json.dumps(step["env"])  # 브로커 자격증명 아님
    call = doc["jobs"]["verify-settlement"]["with"]
    assert "kiwoom_guard_namespace" in call["expected_namespace"]
    assert "kiwoom_guard_fingerprint" in call["expected_account_fingerprint"]
    v = _wf("verify.yml")
    assert {"expected_namespace", "expected_account_fingerprint"} <= set(v[True]["workflow_call"]["inputs"])
    text = (WORKFLOWS / "verify.yml").read_text(encoding="utf-8")
    assert "EXPECTED_KIWOOM_ACCOUNT_FINGERPRINT: ${{ inputs.expected_account_fingerprint }}" in text


def test_backup_kiwoom_job_checks_epoch_before_restore_and_guard_before_encrypt(tmp_path):
    doc = _wf("backup_state.yml")
    job = doc["jobs"]["backup_kiwoom"]
    assert job["environment"] == "kiwoom-demo"
    names = [s.get("name") for s in job["steps"]]
    i_epoch = names.index("현재 epoch 와 캐시 키 대조 (복원 전)")
    i_restore = names.index("Restore the exact snapshot")
    i_enc = names.index("계좌 가드 대조 후 암호화 (state 값은 출력하지 않음)")
    assert i_epoch < i_restore < i_enc
    enc = job["steps"][i_enc]["run"]
    assert enc.index("kiwoom_guard.py check-state") < enc.index("gpg")
    assert "KIWOOM_APP" not in json.dumps(job)
    step = job["steps"][i_epoch]
    ok = {"KIWOOM_STATE_EPOCH": "2", "CACHE_KEY": "state-v2-kiwoom-demo-9"}
    assert _run(tmp_path, step, **ok)[0] == 0
    for env in (
        {**ok, "CACHE_KEY": "state-v3-kiwoom-demo-9"},   # 다른 epoch
        {**ok, "CACHE_KEY": "state-kiwoom-demo-9"},      # 옛 접두사
        {**ok, "KIWOOM_STATE_EPOCH": ""},
        {**ok, "KIWOOM_STATE_EPOCH": "02"},
    ):
        assert _run(tmp_path, step, **env)[0] != 0, env


def test_repair_bot_steps_get_fingerprint_inputs_only_for_kiwoom():
    text = (WORKFLOWS / "repair_reverse_ledger_rewind.yml").read_text(encoding="utf-8")
    for key in ("KIWOOM_ACCOUNT_BINDING", "BROKER_ACCOUNT_BINDING"):
        assert text.count(f"{key}: ${{{{ inputs.broker == 'kiwoom' && vars.{key} || '' }}}}") == 3
    assert text.count("ACCOUNT_FINGERPRINT_SECRET: ${{ inputs.broker == 'kiwoom' && secrets.ACCOUNT_FINGERPRINT_SECRET || '' }}") == 3
    assert "KIWOOM_APP_KEY" not in text and "KIWOOM_APP_SECRET" not in text


# ── repair E2E (실제 step 스크립트를 로컬 bash 로 실행) ──────────────
def _preview(tmp_path, env=None):
    return _run(tmp_path, _step("preview", "Kiwoom Demo 가드 대조 (출처 기록)"), **(env or BASE_ENV))


def test_repair_e2e_normal_flow(tmp_path):
    state = tmp_path / ".state.json"
    _state_file(state)
    rc, out, outputs = _preview(tmp_path)
    assert rc == 0, out
    assert len(outputs["state_sha"]) == 64 and len(outputs["digest"]) == 64
    pre = _step("apply", "Kiwoom Demo 기대 가드 재확인 (preview 출처, 복원 전)")
    post = _step("apply", "Kiwoom Demo 복원본 가드·출처 재검증 (복구 전)")
    bk = _step("backup", "Kiwoom Demo 복원본이 preview 검증본과 같은지 확인", "repair_reverse_ledger_rewind.yml")
    assert _run(tmp_path, pre, **BASE_ENV, PREVIEW_DIGEST=outputs["digest"])[0] == 0
    assert _run(tmp_path, post, **BASE_ENV, PREVIEW_SHA=outputs["state_sha"])[0] == 0
    assert _run(tmp_path, bk, PREVIEW_SHA=outputs["state_sha"])[0] == 0


@pytest.mark.parametrize(
    "change",
    [{"KIWOOM_STATE_EPOCH": "3"}, {"KIWOOM_ACCOUNT_BINDING": "label-B"},
     {"ACCOUNT_FINGERPRINT_SECRET": "rotated"}, {"KIWOOM_STATE_EPOCH": ""}],
)
def test_repair_e2e_epoch_or_account_changed_after_approval_fails_before_any_write(tmp_path, change):
    state = tmp_path / ".state.json"
    _state_file(state)
    _, _, outputs = _preview(tmp_path)
    before = state.read_bytes()
    changed = {**BASE_ENV, **change}
    pre = _step("apply", "Kiwoom Demo 기대 가드 재확인 (preview 출처, 복원 전)")
    rc, out, _ = _run(tmp_path, pre, **changed, PREVIEW_DIGEST=outputs["digest"])
    assert rc != 0, out
    # 복원본 대조(복구 전)도 같은 변경에서 실패하고, 어떤 단계도 state 를 쓰지 않는다
    post = _step("apply", "Kiwoom Demo 복원본 가드·출처 재검증 (복구 전)")
    assert _run(tmp_path, post, **changed, PREVIEW_SHA=outputs["state_sha"])[0] != 0
    assert state.read_bytes() == before


def test_repair_e2e_snapshot_swapped_after_preview_is_rejected(tmp_path):
    state = tmp_path / ".state.json"
    _state_file(state)
    _, _, outputs = _preview(tmp_path)
    _state_file(state, {**BASE_ENV, "KIWOOM_ACCOUNT_BINDING": "label-B"})  # 다른 계좌 스냅샷
    swapped = state.read_bytes()
    post = _step("apply", "Kiwoom Demo 복원본 가드·출처 재검증 (복구 전)")
    bk = _step("backup", "Kiwoom Demo 복원본이 preview 검증본과 같은지 확인", "repair_reverse_ledger_rewind.yml")
    assert _run(tmp_path, post, **BASE_ENV, PREVIEW_SHA=outputs["state_sha"])[0] != 0
    assert _run(tmp_path, bk, PREVIEW_SHA=outputs["state_sha"])[0] != 0
    assert state.read_bytes() == swapped


def test_repair_preview_refuses_state_with_other_account_guard(tmp_path):
    state = tmp_path / ".state.json"
    _state_file(state, {**BASE_ENV, "KIWOOM_ACCOUNT_BINDING": "label-B"})
    rc, out, outputs = _preview(tmp_path)
    assert rc != 0 and "state_sha" not in outputs


def test_repair_backup_and_apply_fail_without_preview_provenance(tmp_path):
    state = tmp_path / ".state.json"
    _state_file(state)
    pre = _step("apply", "Kiwoom Demo 기대 가드 재확인 (preview 출처, 복원 전)")
    post = _step("apply", "Kiwoom Demo 복원본 가드·출처 재검증 (복구 전)")
    bk = _step("backup", "Kiwoom Demo 복원본이 preview 검증본과 같은지 확인", "repair_reverse_ledger_rewind.yml")
    assert _run(tmp_path, pre, **BASE_ENV, PREVIEW_DIGEST="")[0] != 0
    assert _run(tmp_path, post, **BASE_ENV, PREVIEW_SHA="")[0] != 0
    assert _run(tmp_path, bk, PREVIEW_SHA="")[0] != 0


def test_non_kiwoom_repair_steps_are_conditioned_out():
    for job, name in (("preview", "Kiwoom Demo 가드 대조 (출처 기록)"),
                      ("apply", "Kiwoom Demo 기대 가드 재확인 (preview 출처, 복원 전)"),
                      ("apply", "Kiwoom Demo 복원본 가드·출처 재검증 (복구 전)"),
                      ("backup", "Kiwoom Demo 복원본이 preview 검증본과 같은지 확인")):
        assert _step(job, name)["if"] == "${{ inputs.broker == 'kiwoom' }}"


# ── claim 저장소: 진실한 메타데이터와 프로세스 간 동작 ───────────────
def test_claim_store_metadata_is_truthful(tmp_path):
    f = state_bootstrap.FileClaimStore(tmp_path)
    assert (f.production_backend, f.crash_durable, f.process_atomic) == (False, False, True)
    assert not hasattr(f, "durable")
    b = state_bootstrap.BlockedClaimStore()
    assert (b.production_backend, b.crash_durable, b.process_atomic) == (False, False, False)
    assert isinstance(state_bootstrap.get_claim_store(), state_bootstrap.BlockedClaimStore)


def test_non_production_store_requires_explicit_opt_in(tmp_path):
    f = state_bootstrap.FileClaimStore(tmp_path)
    try:
        with pytest.raises(state_bootstrap.BootstrapBlocked, match="allow_non_production"):
            state_bootstrap.set_claim_store(f)
        assert isinstance(state_bootstrap.get_claim_store(), state_bootstrap.BlockedClaimStore)
        state_bootstrap.set_claim_store(f, allow_non_production=True)
        assert state_bootstrap.get_claim_store() is f
    finally:
        state_bootstrap.set_claim_store(None)


_WORKER = r"""
import os, sys
sys.path.insert(0, os.environ["SRC"])
import state_bootstrap as sb, kiwoom_trusted_guard as tg
store = sb.FileClaimStore(os.environ["STORE_DIR"])
sb.set_claim_store(store, allow_non_production=True)
guard = tg.expected_guard(os.environ)
import account_namespace
try:
    sb.authorize_first_initialization(
        "TQQQ", "missing", broker="kiwoom", broker_mode="demo",
        account_id=guard["account_id"], run_id=os.environ["RUN_ID"])
    print("WON")
except sb.BootstrapBlocked:
    print("BLOCKED")
"""


def test_subprocess_same_run_concurrency_has_single_winner(tmp_path):
    """실제 별도 프로세스 8개가 같은 run_id·같은 grant 로 동시에 초기화 시도 — 승자 1개."""
    guard = tg.expected_guard(BASE_ENV)
    env = {
        "PATH": "/usr/bin:/bin", "SRC": str(ROOT / "src"), "STORE_DIR": str(tmp_path / "claims"),
        "BROKER": "kiwoom", "BROKER_MODE": "demo", "TQQQ_SEED": "1", "SOXL_SEED": "1",
        "RUN_ID": "same-run", "HOME": str(tmp_path), "PYTHON_DOTENV_DISABLED": "1",
        "PYTHONPATH": str(ROOT / "src"), **BASE_ENV,
    }
    os.environ["ACCOUNT_FINGERPRINT_SECRET"] = BASE_ENV["ACCOUNT_FINGERPRINT_SECRET"]
    try:
        env["BOOTSTRAP_GRANT"] = state_bootstrap.sign_grant({
            "namespace": guard["namespace"], "account_id": guard["account_id"],
            "symbols": ["TQQQ"], "grant_id": "g-sub",
            "expires_at_utc": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        })
    finally:
        del os.environ["ACCOUNT_FINGERPRINT_SECRET"]
    procs = [
        subprocess.Popen([sys.executable, "-c", _WORKER], env=env, cwd=str(tmp_path),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(8)
    ]
    outs = [p.communicate(timeout=60) for p in procs]
    assert all(p.returncode == 0 for p in procs), outs
    results = [o[0].strip().splitlines()[-1] for o in outs]
    assert results.count("WON") == 1 and results.count("BLOCKED") == 7, results
    # 소모된 claim 은 새 프로세스(같은 run)도 막는다
    again = subprocess.run([sys.executable, "-c", _WORKER], env=env, cwd=str(tmp_path),
                           capture_output=True, text=True, timeout=60)
    assert again.stdout.strip().splitlines()[-1] == "BLOCKED"
