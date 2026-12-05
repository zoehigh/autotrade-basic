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
import config  # noqa: E402
import pipeline  # noqa: E402
import state  # noqa: E402
import state_bootstrap  # noqa: E402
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
    assert account_namespace.cache_key_for("kis", "demo", "55") == "state-kis-demo-55"
    assert account_namespace.restore_key_prefixes("kis", "demo") == ["state-kis-demo-", "state-demo-"]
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
    state.save_state("TQQQ", {"T": 5.0})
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
    state.save_state("SOXL", {"T": 4.0, "pending_order_batch": {"id": "b1"}})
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
    state.save_state("TQQQ", {"T": 2.0})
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


# ── 5. 부트스트랩 계약 ─────────────────────────────────────────────
RUN = "1001"


@pytest.fixture
def boot(monkeypatch, tmp_path):
    fp = _activate(monkeypatch)
    store = state_bootstrap.FileClaimStore(tmp_path / "claims")
    state_bootstrap.set_claim_store(store, allow_non_production=True)
    monkeypatch.setenv("RUN_ID", RUN)
    yield {"fp": fp, "store": store, "mp": monkeypatch}
    state_bootstrap.set_claim_store(None)


def _grant(fp, **over):
    payload = {
        "namespace": "v2-kiwoom-demo", "account_id": fp, "symbols": ["TQQQ", "SOXL"],
        "grant_id": "g-1", "expires_at_utc": (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(),
    }
    payload.update(over)
    return state_bootstrap.sign_grant(payload)


def _authorize(symbol="TQQQ", unavailable="missing", run=RUN):
    return pipeline_authorize(symbol, unavailable, run)


def pipeline_authorize(symbol, unavailable, run):
    return state_bootstrap.authorize_first_initialization(
        symbol, unavailable, broker="kiwoom", broker_mode="demo",
        account_id=account_namespace.current_account_guard()["account_id"], run_id=run,
    )


def test_cache_miss_alone_never_authorizes_t0(boot):
    boot["mp"].delenv("BOOTSTRAP_GRANT", raising=False)
    with pytest.raises(state_bootstrap.BootstrapBlocked, match="grant"):
        _authorize()
    assert boot["store"].read(f"v2-kiwoom-demo/{boot['fp']}/TQQQ") is None


def test_default_store_hard_blocks_activation(monkeypatch):
    fp = _activate(monkeypatch)
    state_bootstrap.set_claim_store(None)
    monkeypatch.setenv("BOOTSTRAP_GRANT", _grant(fp))
    with pytest.raises(state_bootstrap.BootstrapBlocked, match="claim 저장소"):
        pipeline_authorize("TQQQ", "missing", RUN)


def test_authorized_first_initialization_consumes_claim_before_order(boot):
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    assert _authorize() is True
    claim = boot["store"].read(f"v2-kiwoom-demo/{boot['fp']}/TQQQ")
    assert claim["run_id"] == RUN and claim["grant_id"] == "g-1"


@pytest.mark.parametrize("unavailable", ["corrupt", "", None, "other"])
def test_corrupt_or_unknown_state_is_never_auto_initialized(boot, unavailable):
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    with pytest.raises(state_bootstrap.BootstrapBlocked, match="자동 초기화 대상"):
        _authorize(unavailable=unavailable)


@pytest.mark.parametrize(
    "override,msg",
    [
        ({"namespace": "v3-kiwoom-demo"}, "namespace"),
        ({"account_id": "hmac-sha256:other"}, "계좌 지문"),
        ({"symbols": ["SOXL"]}, "TQQQ"),
        ({"expires_at_utc": "2020-01-01T00:00:00+00:00"}, "만료"),
        ({"expires_at_utc": "2999-01-01T00:00:00"}, "만료 시각"),
        ({"grant_id": ""}, "만료"),
    ],
)
def test_grant_binding_checks(boot, override, msg):
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"], **override))
    with pytest.raises(state_bootstrap.BootstrapBlocked, match=msg):
        _authorize()


def test_tampered_or_malformed_grant_rejected(boot):
    good = json.loads(_grant(boot["fp"]))
    good["payload"]["symbols"] = ["TQQQ", "SOXL", "XYZ"]
    boot["mp"].setenv("BOOTSTRAP_GRANT", json.dumps(good))
    with pytest.raises(state_bootstrap.BootstrapBlocked, match="서명"):
        _authorize("XYZ")
    boot["mp"].setenv("BOOTSTRAP_GRANT", "not-json")
    with pytest.raises(state_bootstrap.BootstrapBlocked, match="형식"):
        _authorize()
    # 비밀값 교체 후에는 이전 grant 무효
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    boot["mp"].setenv("ACCOUNT_FINGERPRINT_SECRET", "rotated")
    with pytest.raises(state_bootstrap.BootstrapBlocked):
        _authorize()


def test_same_run_reentry_after_consumed_claim_fails_closed(boot):
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    assert _authorize() is True  # claim 후 첫 주문 전/후 크래시했다고 가정
    with pytest.raises(state_bootstrap.BootstrapBlocked, match="재진입하지"):
        _authorize()  # 같은 run_id·같은 grant 라도 재진입 금지 (수동 복구)


def test_preflight_check_does_not_consume_claim(boot):
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    pipeline._authorize_namespaced_bootstrap("TQQQ", "missing", consume=False)
    assert boot["store"].read(f"v2-kiwoom-demo/{boot['fp']}/TQQQ") is None
    pipeline._authorize_namespaced_bootstrap("TQQQ", "missing")  # 실제 소모 1회
    with pytest.raises(state_bootstrap.BootstrapBlocked):
        pipeline._authorize_namespaced_bootstrap("TQQQ", "missing", consume=False)


def test_thread_model_concurrent_same_run_has_single_winner(boot):  # 스레드 모델 — 실제 프로세스 테스트는 subprocess 버전
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    results, barrier = [], threading.Barrier(6)

    def worker():
        barrier.wait()
        try:
            results.append(pipeline_authorize("TQQQ", "missing", RUN))
        except state_bootstrap.BootstrapBlocked:
            results.append(None)

    ts = [threading.Thread(target=worker) for _ in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert results.count(True) == 1 and results.count(None) == 5


def test_nhplug_demo_is_not_gated_by_bootstrap(monkeypatch):
    state_bootstrap.set_claim_store(None)
    monkeypatch.delenv("BOOTSTRAP_GRANT", raising=False)
    monkeypatch.setattr(config, "BROKER", "nhplug")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "2")
    assert not state_bootstrap.is_gated("nhplug", "demo")
    assert pipeline._authorize_namespaced_bootstrap("TQQQ", "missing") is None
    assert pipeline._authorize_namespaced_bootstrap("TQQQ", "corrupt") is None
    assert state_bootstrap.authorize_first_initialization(
        "TQQQ", "missing", broker="nhplug", broker_mode="demo", account_id="", run_id=""
    ) is True


def test_lost_cache_after_claim_does_not_reinitialize_in_new_run(boot):
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    assert _authorize() is True
    # 캐시 유실(state 없음) 후 다른 run — 같은 grant 로도, 새 grant 로도 재초기화 불가
    with pytest.raises(state_bootstrap.BootstrapBlocked, match="이미 소모"):
        _authorize(run="1002")
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"], grant_id="g-2"))
    with pytest.raises(state_bootstrap.BootstrapBlocked, match="이미 소모"):
        _authorize(run="1002")
    with pytest.raises(state_bootstrap.BootstrapBlocked, match="이미 소모"):
        _authorize(run=RUN)  # 같은 run 이라도 거부


def test_claims_are_per_symbol_and_per_namespace(boot):
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    assert _authorize("TQQQ") is True
    assert _authorize("SOXL") is True
    # 다른 epoch 네임스페이스는 별도 claim (grant 도 새로 필요)
    _activate(boot["mp"], "acct-A", epoch="3")
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"], namespace="v3-kiwoom-demo"))
    assert pipeline_authorize("TQQQ", "missing", "2001") is True


def test_thread_model_concurrent_initialization_has_single_winner(boot):  # 스레드 모델 — 프로세스/크래시 내구성 증거 아님
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    results, barrier = [], threading.Barrier(8)

    def worker(i):
        barrier.wait()
        try:
            results.append(("ok", pipeline_authorize("TQQQ", "missing", f"run-{i}")))
        except state_bootstrap.BootstrapBlocked:
            results.append(("blocked", None))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(1 for r in results if r[0] == "ok") == 1
    assert sum(1 for r in results if r[0] == "blocked") == 7


def test_unreadable_claim_fails_closed(boot):
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    assert _authorize() is True
    for p in (Path(boot["store"].directory)).glob("*.claim.json"):
        p.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(state_bootstrap.BootstrapBlocked):
        _authorize()


def test_non_namespaced_brokers_keep_existing_bootstrap_rule(monkeypatch):
    state_bootstrap.set_claim_store(None)
    for broker, mode in (("kis", "demo"), ("kiwoom", "real"), ("meritz", "real"), ("nhplug", "real")):
        monkeypatch.setattr(config, "BROKER", broker)
        monkeypatch.setattr(config, "BROKER_MODE", mode)
        assert pipeline._authorize_namespaced_bootstrap("TQQQ", "missing") is None
    assert state_bootstrap.authorize_first_initialization(
        "TQQQ", "missing", broker="kis", broker_mode="demo", account_id="", run_id=""
    ) is True


def test_pipeline_bootstrap_hook_blocks_without_grant(boot):
    boot["mp"].delenv("BOOTSTRAP_GRANT", raising=False)
    with pytest.raises(state_bootstrap.BootstrapBlocked):
        pipeline._authorize_namespaced_bootstrap("TQQQ", "missing")
    boot["mp"].setenv("BOOTSTRAP_GRANT", _grant(boot["fp"]))
    pipeline._authorize_namespaced_bootstrap("TQQQ", "missing")


# ── 6. 전략/안전 임계값 불변 ────────────────────────────────────────
def test_strategy_calendar_and_price_safety_files_unchanged_vs_base():
    base = "7cedc1a9d4f148ca1532454588d2e1f182e62150"
    try:
        out = subprocess.run(
            ["git", "diff", "--name-only", base, "--", "src/strategy.py",
             "src/broker/market_utils.py", "src/broker/kiwoom", "src/market_data.py"],
            cwd=ROOT, capture_output=True, text=True, timeout=30, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pytest.skip("base commit 을 읽을 수 없습니다")
        return
    assert out == ""
