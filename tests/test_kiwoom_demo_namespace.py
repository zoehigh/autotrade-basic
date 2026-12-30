"""Kiwoom Demo state epoch 네임스페이스 + 첫 초기화 부트스트랩 계약 — 오프라인 fixture.

외부 네트워크/브로커 API/운영 state·캐시는 쓰지 않습니다 (conftest 가 HTTP 를 차단하고
state 경로를 임시 디렉터리로 격리). 워크플로 스텝은 YAML 파싱과 로컬 bash 로만 검증합니다.
"""
import json
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import account_namespace  # noqa: E402
import kiwoom_manual_state  # noqa: E402
import config  # noqa: E402
import pipeline  # noqa: E402
import state  # noqa: E402
import trading_bot  # noqa: E402
import verify_run  # noqa: E402

WORKFLOWS = ROOT / ".github" / "workflows"
SECRET = "unit-test-fingerprint-secret"


def _workflow(name="trade_base.yml"):
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _steps():
    return _workflow()["jobs"]["run-trade"]["steps"]


def _step(name):
    return next(s for s in _steps() if s.get("name") == name)


def _run_step(tmp_path, step, **env):
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        env={"PATH": "/usr/bin:/bin", **env},
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode, result.stdout + result.stderr


def _fp(monkeypatch, binding="acct-A", secret=SECRET):
    monkeypatch.setenv("ACCOUNT_FINGERPRINT_SECRET", secret)
    monkeypatch.setenv("KIWOOM_ACCOUNT_BINDING", binding)
    return pipeline._account_fingerprint(f"binding:{binding}")


def _activate(monkeypatch, binding="acct-A", epoch="2"):
    """config 를 Kiwoom Demo 로 고정하고 실제 _broker_identity 경로를 쓴다."""
    monkeypatch.setattr(config, "BROKER", "kiwoom")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "KIWOOM_STATE_EPOCH", epoch)
    # _broker_identity 는 trading_bot 모듈의 BROKER/BROKER_MODE 를 읽습니다.
    monkeypatch.setattr(trading_bot, "BROKER", "kiwoom")
    monkeypatch.setattr(trading_bot, "BROKER_MODE", "demo")
    monkeypatch.setattr(
        config, "BROKER_CONFIG", {"app_key": "k1", "app_secret": "s1"}, raising=False
    )
    return _fp(monkeypatch, binding)


def _seed(epoch="2", binding="acct-A", symbols=("TQQQ", "SOXL")):
    """수동 전환 도구가 만드는 초기 state 를 격리된 state 경로에 둡니다 (정기 경로는 state 를 만들지 않음)."""
    guard = kiwoom_manual_state.guard_from_env(
        {"ACCOUNT_FINGERPRINT_SECRET": SECRET, "KIWOOM_ACCOUNT_BINDING": binding}, epoch
    )
    data, _ = kiwoom_manual_state.generate(list(symbols), guard)
    Path(state._STATE_FILE).write_bytes(data)


def _save_fields(symbol, **fields):
    """설치된 state 를 읽어 필드만 바꿔 저장 (기존 레코드는 가드가 있는 입력으로만 덮어쓸 수 있음)."""
    loaded = state.load_state(symbol)
    loaded.update(fields)
    state.save_state(symbol, loaded)


# ── 1. epoch 검증 / 캐시 키 ────────────────────────────────────────
BAD_EPOCHS = [None, "", " ", "0", "00", "01", "1.0", "100", "-2", "2x", "abc", " 2", "2 ", "2\n"]


def test_config_epoch_validation_matches_nhplug_rules():
    for raw in BAD_EPOCHS:
        with pytest.raises(ValueError, match="KIWOOM_STATE_EPOCH"):
            config.parse_kiwoom_state_epoch(raw)
    for raw in ("1", "2", "9", "10", "99"):
        assert config.parse_kiwoom_state_epoch(raw) == raw


def _config_import(tmp_path, **env):
    base = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(ROOT / "src"),
        "TQQQ_SEED": "1",
        "SOXL_SEED": "1",
    }
    base.update(env)
    return subprocess.run(
        [sys.executable, "-c", "import config; print(config.KIWOOM_STATE_EPOCH)"],
        env=base, cwd=str(tmp_path), capture_output=True, text=True, timeout=30,
    )


@pytest.mark.parametrize("epoch", [None, "", "0", "01", "100", "abc", " 2", "2 "])
def test_config_load_blocks_kiwoom_demo_without_valid_epoch(tmp_path, epoch):
    env = {"BROKER": "kiwoom", "BROKER_MODE": "demo"}
    if epoch is not None:
        env["KIWOOM_STATE_EPOCH"] = epoch
    result = _config_import(tmp_path, **env)
    assert result.returncode != 0
    assert "KIWOOM_STATE_EPOCH" in result.stdout + result.stderr


def test_config_load_accepts_valid_epoch_and_other_modes_ignore_it(tmp_path):
    ok = _config_import(tmp_path, BROKER="kiwoom", BROKER_MODE="demo", KIWOOM_STATE_EPOCH="7")
    assert ok.returncode == 0 and ok.stdout.strip().endswith("7")
    # Real / 다른 브로커는 epoch 가 없거나 잘못돼도 영향 없음
    for env in (
        {"BROKER": "kiwoom", "BROKER_MODE": "real"},
        {"BROKER": "kis", "BROKER_MODE": "demo", "KIWOOM_STATE_EPOCH": "garbage"},
        {"BROKER": "meritz", "BROKER_MODE": "real"},
    ):
        env.setdefault("KIS_ACCOUNT_NO", "x")
        res = _config_import(tmp_path, **env)
        assert "KIWOOM_STATE_EPOCH" not in res.stderr, res.stderr


def test_cache_key_and_restore_prefix_are_epoch_scoped(monkeypatch):
    monkeypatch.setattr(config, "KIWOOM_STATE_EPOCH", "2")
    assert account_namespace.cache_key_for("kiwoom", "demo", "55") == "state-v2-kiwoom-demo-55"
    assert account_namespace.restore_key_prefixes("kiwoom", "demo") == ["state-v2-kiwoom-demo-"]
    monkeypatch.setattr(config, "KIWOOM_STATE_EPOCH", "3")
    assert account_namespace.restore_key_prefixes("kiwoom", "demo") == ["state-v3-kiwoom-demo-"]
    # 기존/다른 브로커 키는 불변
    assert account_namespace.cache_key_for("kiwoom", "real", "55") == "state-kiwoom-real-55"
    assert account_namespace.restore_key_prefixes("kiwoom", "real") == ["state-kiwoom-real-"]
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "4")
    assert account_namespace.cache_key_for("kis", "demo", "55") == "state-v4-kis-demo-55"
    assert account_namespace.restore_key_prefixes("kis", "demo") == ["state-v4-kis-demo-"]
    assert account_namespace.cache_key_for("meritz", "real", "55") == "state-meritz-real-55"


@pytest.mark.parametrize("epoch", [None, "", "0", "x"])
def test_missing_epoch_blocks_namespace_paths(monkeypatch, epoch):
    monkeypatch.setattr(config, "BROKER", "kiwoom")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "KIWOOM_STATE_EPOCH", epoch)
    for call in (
        lambda: account_namespace.cache_key_for("kiwoom", "demo", "1"),
        lambda: account_namespace.restore_key_prefixes("kiwoom", "demo"),
        account_namespace.current_namespace,
    ):
        with pytest.raises(RuntimeError, match="KIWOOM_STATE_EPOCH"):
            call()


def test_workflow_keys_restore_only_same_epoch_and_no_legacy():
    restore, save = _step("state 캐시 복원"), _step("state 캐시 저장")
    for step in (restore, save):
        key = step["with"]["key"]
        assert "format('state-v{0}-kiwoom-demo-{1}', vars.KIWOOM_STATE_EPOCH, github.run_id)" in key
        assert step["with"]["path"].strip() == ".state.json"
    rk = restore["with"]["restore-keys"]
    assert "format('state-v{0}-kiwoom-demo-', vars.KIWOOM_STATE_EPOCH)" in rk
    # Kiwoom Demo 분기에서 옛 접두사/다른 epoch 접두사가 나오지 않는다 (리터럴 epoch 없음)
    assert "state-kiwoom-demo-" not in rk and "state-v2-kiwoom" not in rk
    text = (WORKFLOWS / "trade_base.yml").read_text(encoding="utf-8")
    assert "state-v2-kiwoom" not in text


def test_workflow_epoch_step_precedes_restore_and_is_fail_closed(tmp_path):
    steps = _steps()
    validate = _step("Kiwoom Demo state epoch 검증")
    assert steps.index(validate) < steps.index(_step("state 캐시 복원"))
    assert validate["if"] == "${{ inputs.broker == 'kiwoom' && inputs.broker_mode == 'demo' }}"
    for epoch in BAD_EPOCHS:
        env = {} if epoch is None else {"KIWOOM_STATE_EPOCH": epoch}
        rc, out = _run_step(tmp_path, validate, **env)
        assert rc != 0 and "KIWOOM_STATE_EPOCH" in out, (epoch, out)
    for epoch in ("1", "2", "99"):
        assert _run_step(tmp_path, validate, KIWOOM_STATE_EPOCH=epoch)[0] == 0


def test_dry_does_not_save_state_cache_and_save_guard_unchanged():
    save = _step("state 캐시 저장")
    cond = save["if"]
    assert "trade_mode == 'LIVE'" in cond and "trade_mode == 'REPAIR'" in cond
    assert "DRY" not in cond


def test_expiry_bookkeeping_family_stays_nhplug_demo_only():
    for name in ("예상 만료 북키핑 캐시 복원", "예상 만료 북키핑 캐시 저장"):
        step = _step(name)
        assert "inputs.broker == 'nhplug' && inputs.broker_mode == 'demo'" in step["if"]
        assert "kiwoom" not in step["if"]
        assert step["with"]["path"] == ".nhplug_expiry.json"
        assert "kiwoom" not in step["with"]["key"].lower()
    # 거래 state 캐시 path 에 만료 파일이 섞이지 않는다
    assert ".nhplug_expiry.json" not in _step("state 캐시 복원")["with"]["path"]
    # Kiwoom 용 만료 북키핑 소스/상태는 존재하지 않는다
    import nhplug_expiry
    assert not hasattr(nhplug_expiry, "KIWOOM_SIGNUP_DATE_ENV")


# ── 2. repair / backup / verify 워크플로 ───────────────────────────
def _repair_validate_step():
    doc = _workflow("repair_reverse_ledger_rewind.yml")
    return next(s for s in doc["jobs"]["preview"]["steps"] if s.get("name") == "입력 형식 검증")


def _repair_env(**env):
    base = {
        "MODE": "backup", "IN_BROKER": "kiwoom", "IN_FILE_SHA": "", "IN_EVIDENCE_RUN": "",
        "IN_RESTORE_KEY": "", "IN_ACTION": "", "IN_SYMBOL": "", "IN_GUARD_SYMBOL": "",
        "IN_HASH": "", "IN_GUARD_HASH": "", "IN_T": "", "IN_TARGET_UPDATED": "",
        "KIWOOM_STATE_EPOCH": "2", "NHPLUG_STATE_EPOCH": "2",
    }
    base.update(env)
    return base


def test_repair_workflow_accepts_only_configured_kiwoom_epoch(tmp_path):
    step = _repair_validate_step()
    assert _run_step(tmp_path, step, **_repair_env(IN_RESTORE_KEY="state-v2-kiwoom-demo-9"))[0] == 0
    for bad in ("state-kiwoom-demo-9", "state-v3-kiwoom-demo-9", "state-v2-nhplug-demo-9", "state-kis-demo-9"):
        assert _run_step(tmp_path, step, **_repair_env(IN_RESTORE_KEY=bad))[0] != 0, bad


def test_repair_workflow_epoch_validation_precedes_cache_access(tmp_path):
    doc = _workflow("repair_reverse_ledger_rewind.yml")
    for job in ("preview", "apply"):
        steps = doc["jobs"][job]["steps"]
        names = [s.get("name") for s in steps]
        assert "Kiwoom Demo state epoch 검증" in names
        validate = steps[names.index("Kiwoom Demo state epoch 검증")]
        first_cache = min(i for i, s in enumerate(steps) if "cache" in str(s.get("uses", "")) or "gh cache" in str(s.get("run", "")))
        assert steps.index(validate) < first_cache
        for epoch in ("", "0", "x", "100"):
            assert _run_step(tmp_path, validate, KIWOOM_STATE_EPOCH=epoch)[0] != 0


def test_repair_save_key_is_kiwoom_epoch_scoped():
    text = (WORKFLOWS / "repair_reverse_ledger_rewind.yml").read_text(encoding="utf-8")
    assert "format('state-v{0}-kiwoom-demo-{1}', vars.KIWOOM_STATE_EPOCH, github.run_id)" in text
    assert 'cache_prefix="state-v${KIWOOM_STATE_EPOCH}-kiwoom-demo-"' in text
    assert "state-v2-kiwoom" not in text


def test_backup_matrix_job_refuses_kiwoom_keys_and_keeps_nhplug_rules(tmp_path):
    doc = _workflow("backup_state.yml")
    step = next(s for s in doc["jobs"]["backup"]["steps"] if s.get("name") == "Refuse legacy cache namespace")
    for ok in ("state-v2-nhplug-demo-1", "state-v12-nhplug-demo-9"):
        assert _run_step(tmp_path, step, CACHE_KEY=ok)[0] == 0, ok
    for bad in ("state-kiwoom-demo-1", "state-v2-kiwoom-demo-1", "state-kis-demo-1"):
        assert _run_step(tmp_path, step, CACHE_KEY=bad)[0] != 0, bad


def test_verify_workflow_passes_kiwoom_epoch():
    text = (WORKFLOWS / "verify.yml").read_text(encoding="utf-8")
    assert "KIWOOM_STATE_EPOCH: ${{ vars.KIWOOM_STATE_EPOCH }}" in text


# ── 3. state 채택/저장 가드 ────────────────────────────────────────
def _write_state(records):
    Path(state._STATE_FILE).write_text(json.dumps(records), encoding="utf-8")


def test_guardless_legacy_state_rejected_on_load_and_save(monkeypatch):
    _activate(monkeypatch)
    _write_state({"TQQQ": {"T": 33.8663, "last_updated": "2026-12-04T00:00:00+00:00",
                           "orders_meta": {"1": {"side": "BUY"}}, "reverse_mode": {"active": True}}})
    before = Path(state._STATE_FILE).read_bytes()
    with pytest.raises(RuntimeError, match="계좌 가드|계좌 분리"):
        state.load_state("TQQQ")
    with pytest.raises(RuntimeError):
        state.save_state("TQQQ", {"T": 1.0})
    assert Path(state._STATE_FILE).read_bytes() == before


def test_cross_epoch_and_cross_account_rejected_on_load_and_save(monkeypatch):
    _activate(monkeypatch, "acct-A", epoch="2")
    _seed()
    _save_fields("TQQQ", T=5.0)
    before = Path(state._STATE_FILE).read_bytes()
    assert state.load_state("TQQQ")["T"] == 5.0

    _activate(monkeypatch, "acct-A", epoch="3")
    with pytest.raises(RuntimeError, match="네임스페이스 불일치"):
        state.load_state("TQQQ")
    with pytest.raises(RuntimeError, match="다른 계좌/네임스페이스"):
        state.save_state("TQQQ", {"T": 1.0})

    _activate(monkeypatch, "acct-B", epoch="2")
    with pytest.raises(RuntimeError, match="계좌 지문 불일치"):
        state.load_state("TQQQ")
    with pytest.raises(RuntimeError, match="다른 계좌/네임스페이스"):
        state.save_state("TQQQ", {"T": 1.0})
    assert Path(state._STATE_FILE).read_bytes() == before


def test_save_refuses_when_fingerprint_unavailable(monkeypatch):
    _activate(monkeypatch)
    monkeypatch.delenv("ACCOUNT_FINGERPRINT_SECRET")
    with pytest.raises(RuntimeError, match="ACCOUNT_FINGERPRINT_SECRET"):
        state.save_state("TQQQ", {"T": 1.0})
    with pytest.raises(RuntimeError, match="ACCOUNT_FINGERPRINT_SECRET"):
        state.load_state("TQQQ")


def _evidence(**kw):
    ev = {"run_id": "run-1", "committed": True, "scope": "settlement_summary", "broker": "kiwoom",
          "broker_mode": "demo", "mode": "LIVE"}
    ev.update(kw)
    return ev


def test_old_evidence_plan_approval_rejected(monkeypatch, tmp_path):
    fp = _activate(monkeypatch, "acct-A", epoch="2")
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    path.write_text(json.dumps(_evidence()), encoding="utf-8")  # 가드 없음
    assert pipeline.evidence_file_for_run("TQQQ", "run-1") == ""
    ok, problems = verify_run.verify_evidence_file(path, "kiwoom", "LIVE", run_id="run-1", broker_mode="demo")
    assert any("account_guard" in p for p in problems), problems

    guard = account_namespace.make_guard("kiwoom", "demo", fp)
    path.write_text(json.dumps(_evidence(account_guard=guard)), encoding="utf-8")
    assert Path(pipeline.evidence_file_for_run("TQQQ", "run-1")).resolve() == path.resolve()

    now = pipeline._tb().datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)
    plan = pipeline.OrderPlan(
        plan_id="", symbol="TQQQ", exchange="NAS", session="",
        orders=[{"side": "BUY", "qty": 1, "price": 10.0, "symbol": "TQQQ"}],
        state_hash="", plan_hash="", settlement_run_id="run-1",
        created_at_utc="", expires_at_utc="",
    )
    pipeline._prepare_plan_identity(plan, now=now)
    assert plan.account_guard["namespace"] == "v2-kiwoom-demo"
    approval = plan.to_approval()
    ctx = {"execution_session": plan.session}
    legacy = dict(approval)
    legacy.pop("account_guard")
    assert any("account_guard" in p for p in pipeline.verify_approval(legacy, ctx))

    _activate(monkeypatch, "acct-B", epoch="2")  # 다른 계좌
    assert pipeline.evidence_file_for_run("TQQQ", "run-1") == ""
    assert any("계좌 지문 불일치" in p for p in pipeline.verify_approval(approval, ctx))
    _activate(monkeypatch, "acct-A", epoch="3")  # 다른 epoch
    assert pipeline.evidence_file_for_run("TQQQ", "run-1") == ""
    assert any("네임스페이스 불일치" in p for p in pipeline.verify_approval(approval, ctx))
    assert any(
        "네임스페이스 불일치" in p
        for p in account_namespace.guard_problems_adopt(
            plan.account_guard, broker="kiwoom", broker_mode="demo", expected_account_id=fp
        )
    )


def test_repair_pending_state_is_not_adopted_after_epoch_or_account_change(monkeypatch):
    _activate(monkeypatch, "acct-A", epoch="2")
    _seed()
    _save_fields("SOXL", T=4.0, pending_order_batch={"id": "b1"})
    for binding, epoch in (("acct-A", "3"), ("acct-B", "2")):
        _activate(monkeypatch, binding, epoch=epoch)
        with pytest.raises(RuntimeError):
            state.load_state("SOXL")


# ── 4. 지문 계약 (키 갱신 vs 새 계좌) ──────────────────────────────
def test_fingerprint_requires_secret_and_binding_in_dry_and_live(monkeypatch):
    _activate(monkeypatch)
    for mode in ("DRY", "LIVE"):
        monkeypatch.setattr(trading_bot, "TRADE_MODE", mode)
        assert pipeline._broker_identity()["account_id"].startswith("hmac-sha256:")
        monkeypatch.delenv("ACCOUNT_FINGERPRINT_SECRET")
        with pytest.raises(RuntimeError, match="ACCOUNT_FINGERPRINT_SECRET"):
            pipeline._broker_identity()
        monkeypatch.setenv("ACCOUNT_FINGERPRINT_SECRET", SECRET)
        monkeypatch.delenv("KIWOOM_ACCOUNT_BINDING")
        with pytest.raises(RuntimeError, match="계좌 바인딩"):
            pipeline._broker_identity()
        monkeypatch.setenv("KIWOOM_ACCOUNT_BINDING", "acct-A")


def test_same_fingerprint_for_dry_and_live(monkeypatch):
    _activate(monkeypatch)
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "DRY")
    dry = pipeline._broker_identity()["account_id"]
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "LIVE")
    assert pipeline._broker_identity()["account_id"] == dry


def test_key_renewal_keeps_fingerprint_new_account_changes_it(monkeypatch):
    _activate(monkeypatch, "acct-A")
    before = pipeline._broker_identity()["account_id"]
    monkeypatch.setattr(config, "BROKER_CONFIG", {"app_key": "NEW", "app_secret": "NEW2"}, raising=False)
    assert pipeline._broker_identity()["account_id"] == before  # 같은 계좌, 키 갱신
    monkeypatch.setenv("KIWOOM_ACCOUNT_BINDING", "acct-B")
    assert pipeline._broker_identity()["account_id"] != before  # 새 계좌 = 새 라벨
    # 비밀값 변경은 지문을 바꾼다 → 가드 불일치로 fail-closed (자동 epoch bump/리셋 없음)
    _activate(monkeypatch, "acct-A")
    _seed()
    _save_fields("TQQQ", T=2.0)
    monkeypatch.setenv("ACCOUNT_FINGERPRINT_SECRET", "rotated-secret")
    with pytest.raises(RuntimeError, match="계좌 지문 불일치"):
        state.load_state("TQQQ")


def test_other_brokers_identity_order_unchanged(monkeypatch):
    # 계좌번호 우선 → 명시 바인딩 → 자격증명 해시 순서는 비-Kiwoom-Demo 에서 그대로.
    monkeypatch.setenv("ACCOUNT_FINGERPRINT_SECRET", SECRET)
    monkeypatch.setattr(config, "BROKER", "kiwoom")
    monkeypatch.setattr(config, "BROKER_MODE", "real")
    monkeypatch.setattr(config, "BROKER_CONFIG", {"app_key": "a", "app_secret": "b"}, raising=False)
    monkeypatch.delenv("KIWOOM_ACCOUNT_BINDING", raising=False)
    monkeypatch.setattr(trading_bot, "BROKER", "kiwoom", raising=False)
    monkeypatch.setattr(trading_bot, "BROKER_MODE", "real", raising=False)
    ident = pipeline._broker_identity()
    assert ident["account_id"].startswith("hmac-sha256:")
    assert account_namespace.current_account_guard() == {}


# ── 5. 자동 부트스트랩 제거 (수동 전환으로 대체) ─────────────────────
def test_kiwoom_demo_has_no_automatic_bootstrap_hook(monkeypatch):
    _activate(monkeypatch)
    for reason in ("missing", "symbol_missing", "corrupt"):
        with pytest.raises(RuntimeError, match="수동 전환"):
            pipeline._authorize_namespaced_bootstrap("TQQQ", reason)
        with pytest.raises(RuntimeError, match="수동 전환"):
            pipeline._authorize_namespaced_bootstrap("TQQQ", reason, consume=False)
    assert not (ROOT / "src" / "state_bootstrap.py").exists()


def test_non_required_brokers_keep_existing_bootstrap_rule(monkeypatch):
    for broker, mode in (("kis", "real"), ("kiwoom", "real"), ("meritz", "real"), ("nhplug", "real"), ("nhplug", "demo")):
        monkeypatch.setattr(config, "BROKER", broker)
        monkeypatch.setattr(config, "BROKER_MODE", mode)
        assert pipeline._authorize_namespaced_bootstrap("TQQQ", "missing") is None


# ── 6. 전략/안전 임계값 불변 ────────────────────────────────────────
_BASE_SHA = "7cedc1a9d4f148ca1532454588d2e1f182e62150"
# 1단계(main 병합분): 이미 main 에 승인·병합된 Kiwoom 변경. 이 커밋 대비 변경은 PR 이 아니라 main 이력이다.
_MAIN_SHA = "0053a57c4ad075fe420e629ab4cc2ee8011ad3df"
# main 병합분이 바꿀 수 있는 파일(그 외 보호 파일은 _BASE_SHA 와 같아야 한다)
_MAIN_APPROVED_FILES = {"src/broker/kiwoom/adapter.py", "src/broker/kiwoom/tr_registry.py"}
# main 병합분 어댑터 메서드: 잔고(FC-2a/b)·이력 fail-closed 변경
_MAIN_APPROVED_ADAPTER_METHODS = {
    "get_balance", "get_order_history", "_require_history_rows", "_order_history_error_kind",
    "_is_confirmed_no_history_error", "_normalize_ust21150_item",
}
# 2단계(PR #69 승인분): fence 근거 조회만. main 병합분과 섞지 않는다.
_PR69_APPROVED_ADAPTER_METHODS = {"get_fence_evidence", "_fetch_unfilled_rows"}
_PR69_APPROVED_MARKET_UTILS_FUNCS = {"us_session_on_or_after"}
_REGISTRY_PATH = "src/broker/kiwoom/tr_registry.py"
# 사용자 승인된 읽기 전용 조회 매핑 (감사/프로브 전용). 이 둘 외의 추가·변경은 허용하지 않는다.
_APPROVED_READONLY_TRS = {"ka00001": ("POST", "/api/dostk/acnt"), "ust21050": ("POST", "/api/us/acnt")}


def _registry_without_approved(source: str) -> str:
    """_REGISTRY 딕셔너리에서 승인된 두 항목(키·값이 정확히 일치)을 각각 1개씩 제거한 모듈 AST 덤프를 반환.
    항목이 없거나 값이 다르거나 중복이면 AssertionError. 나머지 코드(주석 제외)는 AST 로 그대로 비교된다."""
    import ast
    tree = ast.parse(source)
    target = next(n for n in tree.body if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", "") == "_REGISTRY")
    d = target.value
    assert isinstance(d, ast.Dict)
    kept_keys, kept_vals, found = [], [], {}
    for k, v in zip(d.keys, d.values):
        key = k.value if isinstance(k, ast.Constant) else None
        if key in _APPROVED_READONLY_TRS:
            assert key not in found, f"중복 항목: {key}"
            assert (isinstance(v, ast.Call) and getattr(v.func, "id", "") == "TrEndpoint" and not v.keywords
                    and tuple(a.value for a in v.args if isinstance(a, ast.Constant))
                    == _APPROVED_READONLY_TRS[key] and len(v.args) == 2), f"승인되지 않은 값: {key}"
            found[key] = True
            continue
        kept_keys.append(k)
        kept_vals.append(v)
    assert set(found) == set(_APPROVED_READONLY_TRS), "승인된 매핑이 없습니다"
    d.keys, d.values = kept_keys, kept_vals
    return ast.dump(tree)


def _assert_registry_only_approved_additions(base_source: str, current_source: str) -> None:
    import ast
    assert _registry_without_approved(current_source) == ast.dump(ast.parse(base_source)), \
        "tr_registry.py 가 승인된 두 매핑 외에 변경되었습니다"


_ADAPTER_PATH = "src/broker/kiwoom/adapter.py"


def _adapter_ast_without_get_balance(source: str, excluded=frozenset({"get_balance"})) -> str:
    """import 와 excluded 메서드를 제외한 어댑터 AST 지문 (그 외 코드 변경 탐지)."""
    import ast
    tree = ast.parse(source)
    tree.body = [n for n in tree.body if not isinstance(n, (ast.Import, ast.ImportFrom))]
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "KiwoomBroker":
            node.body = [n for n in node.body
                         if not (isinstance(n, ast.FunctionDef) and n.name in excluded)]
    return ast.dump(tree)


def test_adapter_guard_detects_changes_outside_get_balance():
    base = "import a\nclass KiwoomBroker:\n    def get_balance(self):\n        return 1\n    def place_order(self):\n        return 2\n"
    ok = base.replace("return 1", "return 99").replace("import a", "import a\nimport b")
    bad = base.replace("return 2", "return 3")
    assert _adapter_ast_without_get_balance(base) == _adapter_ast_without_get_balance(ok)
    assert _adapter_ast_without_get_balance(base) != _adapter_ast_without_get_balance(bad)


_MARKET_UTILS_PATH = "src/broker/market_utils.py"


def _market_utils_ast_without_approved(source: str) -> str:
    """승인된 함수와 import 를 제외한 시각 유틸 AST 지문 (그 외 변경 탐지)."""
    import ast
    tree = ast.parse(source)
    tree.body = [n for n in tree.body
                 if not isinstance(n, (ast.Import, ast.ImportFrom))
                 and not (isinstance(n, ast.FunctionDef) and n.name in _PR69_APPROVED_MARKET_UTILS_FUNCS)]
    return ast.dump(tree)


def test_market_utils_guard_detects_changes_outside_approved_functions():
    base = "def a():\n    return 1\n"
    ok = base + "def us_session_on_or_after(d):\n    return d\n"
    bad = base.replace("return 1", "return 2")
    assert _market_utils_ast_without_approved(base) == _market_utils_ast_without_approved(ok)
    assert _market_utils_ast_without_approved(base) != _market_utils_ast_without_approved(bad)


def test_adapter_guard_separates_main_and_pr69_approvals():
    """main 병합분 메서드와 PR #69 승인 메서드는 서로의 허용 목록으로 통과하지 않는다."""
    src = ("class KiwoomBroker:\n    def get_balance(self):\n        return 1\n"
           "    def get_fence_evidence(self):\n        return 1\n    def place_order(self):\n        return 1\n")
    pr_only = src.replace("def get_fence_evidence(self):\n        return 1", "def get_fence_evidence(self):\n        return 2")
    main_only = src.replace("def get_balance(self):\n        return 1", "def get_balance(self):\n        return 2")
    order = src.replace("def place_order(self):\n        return 1", "def place_order(self):\n        return 2")
    main_ex, pr_ex = _MAIN_APPROVED_ADAPTER_METHODS, _PR69_APPROVED_ADAPTER_METHODS
    f = _adapter_ast_without_get_balance
    assert f(src, main_ex) == f(main_only, main_ex)                 # main 병합분 변경은 main 목록으로 허용
    assert f(src, main_ex) != f(pr_only, main_ex)                   # PR 메서드 변경은 main 목록으로 허용 안 됨
    assert f(src, pr_ex) == f(pr_only, pr_ex)
    assert f(src, pr_ex) != f(main_only, pr_ex)                     # main 메서드 변경은 PR 목록으로 허용 안 됨
    assert f(src, main_ex | pr_ex) != f(order, main_ex | pr_ex)     # 주문 코드 변경은 둘 다 불허


def test_strategy_calendar_and_price_safety_files_unchanged_vs_base():
    try:
        out = subprocess.run(
            ["git", "diff", "--name-only", _BASE_SHA, "--", "src/strategy.py",
             "src/broker/market_utils.py", "src/broker/kiwoom", "src/market_data.py"],
            cwd=ROOT, capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
        base_registry = subprocess.run(
            ["git", "show", f"{_BASE_SHA}:{_REGISTRY_PATH}"],
            cwd=ROOT, capture_output=True, text=True, timeout=30, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("base commit 을 읽을 수 없습니다")
        return
    changed = set(out.split()) if out else set()
    # 보호 대상 전체(전략·캘린더·시세·Kiwoom·시각 유틸)는 _BASE_SHA 대비 아래 승인된 파일 외에는 같아야 한다.
    assert changed <= {_REGISTRY_PATH, _ADAPTER_PATH, _MARKET_UTILS_PATH}, changed

    def _git_show(sha, path):
        return subprocess.run(["git", "show", f"{sha}:{path}"], cwd=ROOT, capture_output=True,
                              text=True, timeout=30, check=True).stdout

    # 1단계: main 병합분(_BASE_SHA → _MAIN_SHA)은 승인된 두 파일·승인된 어댑터 메서드만 바꿀 수 있다.
    main_changed = set(subprocess.run(
        ["git", "diff", "--name-only", _BASE_SHA, _MAIN_SHA, "--", "src/strategy.py",
         "src/broker/market_utils.py", "src/broker/kiwoom", "src/market_data.py"],
        cwd=ROOT, capture_output=True, text=True, timeout=30, check=True).stdout.split())
    assert main_changed <= _MAIN_APPROVED_FILES, main_changed
    assert _adapter_ast_without_get_balance(_git_show(_BASE_SHA, _ADAPTER_PATH), _MAIN_APPROVED_ADAPTER_METHODS) == \
        _adapter_ast_without_get_balance(_git_show(_MAIN_SHA, _ADAPTER_PATH), _MAIN_APPROVED_ADAPTER_METHODS), \
        "main 병합분이 승인된 메서드 외 어댑터 코드를 바꿨습니다"
    # 2단계: PR #69 승인분(_MAIN_SHA → 현재). 어댑터는 fence 근거 조회 두 메서드, 시각 유틸은 한 함수만.
    if _ADAPTER_PATH in changed:
        pr_excluded = _MAIN_APPROVED_ADAPTER_METHODS | _PR69_APPROVED_ADAPTER_METHODS
        assert _adapter_ast_without_get_balance(_git_show(_MAIN_SHA, _ADAPTER_PATH), pr_excluded) == \
            _adapter_ast_without_get_balance((ROOT / _ADAPTER_PATH).read_text(), pr_excluded), \
            "kiwoom/adapter.py 가 승인된 메서드 외 코드까지 변경되었습니다"
        # main 병합분 메서드는 PR 에서 main 과 같아야 한다 (PR 이 main 승인분을 다시 바꾸지 않음)
        assert _adapter_ast_without_get_balance(_git_show(_MAIN_SHA, _ADAPTER_PATH), _PR69_APPROVED_ADAPTER_METHODS) == \
            _adapter_ast_without_get_balance((ROOT / _ADAPTER_PATH).read_text(), _PR69_APPROVED_ADAPTER_METHODS), \
            "PR 이 main 병합분 어댑터 메서드를 변경했습니다"
    if _MARKET_UTILS_PATH in changed:
        assert _market_utils_ast_without_approved(_git_show(_MAIN_SHA, _MARKET_UTILS_PATH)) == \
            _market_utils_ast_without_approved((ROOT / _MARKET_UTILS_PATH).read_text()), \
            "market_utils.py 가 승인된 함수 외 코드까지 변경되었습니다"
    if _REGISTRY_PATH in changed:                        # 레지스트리는 승인된 읽기 전용 두 항목 추가만 허용
        _assert_registry_only_approved_additions(base_registry, (ROOT / _REGISTRY_PATH).read_text())


def _registry_source():
    return (ROOT / _REGISTRY_PATH).read_text()


def test_registry_guard_accepts_current_and_rejects_mutations():
    cur = _registry_source()
    base_like = cur.replace('    "ka00001": TrEndpoint("POST", "/api/dostk/acnt"),  # 계좌번호 목록\n', "") \
                   .replace('    "ust21050": TrEndpoint("POST", "/api/us/acnt"),    # 원장 미체결\n', "")
    assert "ka00001" not in base_like and "ust21050" not in base_like
    _assert_registry_only_approved_additions(base_like, cur)              # 정상: 승인된 두 항목만 추가
    mutations = {
        "기존 매핑 변경": cur.replace('"ust21070": TrEndpoint("POST", "/api/us/acnt")', '"ust21070": TrEndpoint("POST", "/api/us/ordr")'),
        "주문 경로 추가 항목": cur.replace('    "usa06012":', '    "ust20009": TrEndpoint("POST", "/api/us/ordr"),\n    "usa06012":'),
        "승인 항목 값 변경": cur.replace('"ust21050": TrEndpoint("POST", "/api/us/acnt")', '"ust21050": TrEndpoint("POST", "/api/us/ordr")'),
        "승인 항목 누락": cur.replace('    "ka00001": TrEndpoint("POST", "/api/dostk/acnt"),  # 계좌번호 목록\n', ""),
        "함수 로직 변경": cur.replace("ep = _REGISTRY.get(tr_id)", "ep = _REGISTRY.get(tr_id.lower())"),
        "기존 항목 삭제": cur.replace('    "ust21110": TrEndpoint("POST", "/api/us/acnt"),   # 예수금\n', ""),
    }
    for name, mutated in mutations.items():
        assert mutated != cur, name
        with pytest.raises(AssertionError):
            _assert_registry_only_approved_additions(base_like, mutated)
