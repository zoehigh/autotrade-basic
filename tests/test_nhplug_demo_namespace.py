"""NHPlug Demo 계좌 네임스페이스 분리 — mock/fixture E2E (외부 네트워크 없음).

검증 항목:
  1. 새 캐시 네임스페이스에서 옛 `state-nhplug-demo-` 접두사가 선택되지 않는다.
  2. 계좌 가드가 없는 레거시 state 는 T/워터마크를 조용히 채택하지 않는다.
  3. 다른 계좌의 state 파일에는 저장을 거부한다.
  4. 옛 Evidence/승인은 계좌 가드 대조에서 거부된다.
  5. 정산 리포트는 네임스페이스가 바뀌면 이전 발송 이력에 억제되지 않는다.
  6. 복구 워크플로는 옛 네임스페이스를 선택할 수 없다.

`RUN_BROKER_API_TESTS` 는 설정하지 않으며, conftest 의 소켓/HTTP 차단이 그대로 적용됩니다.
"""
import json
import sys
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
import settlement_report  # noqa: E402
import state  # noqa: E402
import trading_bot  # noqa: E402
import verify_run  # noqa: E402
from test_reverse_ledger_rewind import (  # noqa: E402
    ODNO as REWIND_ODNO,
    _soxl_after_bad_run,
    _tqqq,
)


def _fingerprint(account):
    return pipeline._account_fingerprint(account)


def _guard(account):
    return account_namespace.make_guard("nhplug", "demo", _fingerprint(account))


def _activate(monkeypatch, account="acct-A", epoch="2"):
    """config/identity 를 NHPlug Demo 로 고정합니다 (실제 HMAC 로직 재사용)."""
    fp = _fingerprint(account)
    monkeypatch.setattr(config, "BROKER", "nhplug")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", epoch)
    monkeypatch.setattr(
        pipeline,
        "_broker_identity",
        lambda: {
            "broker": "nhplug",
            "broker_mode": "demo",
            "account_id": fp,
            "account_display": "****A",
        },
    )
    return fp


def _write_state_file(path, records):
    path.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")


def _install_state(symbol="SOXL", **fields):
    """현재 활성 계좌/epoch 의 정상 state 를 파일로 직접 설치합니다 (수동 설치 모사).

    NHPlug Demo 는 required 정책이라 save_state 로 최초 파일/종목을 만들 수 없습니다.
    """
    record = state._state_record(fields)
    path = Path(state._STATE_FILE)
    records = json.loads(path.read_text()) if path.exists() else {}
    records[symbol] = record
    _write_state_file(path, records)


# ── 1. 캐시 키 네임스페이스 (config 기반 epoch) ─────────────────────
def test_cache_key_puts_namespace_before_broker_and_drops_old_restore_prefix(
    monkeypatch,
):
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "2")
    assert account_namespace.cache_key_for("nhplug", "demo", "123") == (
        "state-v2-nhplug-demo-123"
    )
    prefixes = account_namespace.restore_key_prefixes("nhplug", "demo")
    assert prefixes == ["state-v2-nhplug-demo-"]
    # 옛 접두사로는 새 키를 만들 수 없고, 복원 후보에도 없다.
    assert not any(p.startswith("state-nhplug-demo-") for p in prefixes)
    assert not account_namespace.cache_key_for("nhplug", "demo", "123").startswith(
        "state-nhplug-demo-"
    )
    # 다른 브로커/real 동작은 그대로.
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "4")
    assert account_namespace.cache_key_for("kis", "demo", "9") == "state-v4-kis-demo-9"
    assert account_namespace.restore_key_prefixes("kis", "demo") == ["state-v4-kis-demo-"]
    assert account_namespace.cache_key_for("nhplug", "real", "9") == (
        "state-nhplug-real-9"
    )


def test_epoch_2_and_3_cache_keys_and_restore_prefixes_are_isolated(monkeypatch):
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "2")
    key2 = account_namespace.cache_key_for("nhplug", "demo", "777")
    assert key2 == "state-v2-nhplug-demo-777"
    assert account_namespace.restore_key_prefixes("nhplug", "demo") == [
        "state-v2-nhplug-demo-"
    ]

    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "3")
    key3 = account_namespace.cache_key_for("nhplug", "demo", "777")
    assert key3 == "state-v3-nhplug-demo-777"
    assert account_namespace.restore_key_prefixes("nhplug", "demo") == [
        "state-v3-nhplug-demo-"
    ]
    # 서로의 키/접두사를 선택할 수 없다 (다른 epoch 캐시 복원 금지).
    assert key2 != key3
    assert not key3.startswith("state-v2-nhplug-demo-")
    assert not key2.startswith("state-v3-nhplug-demo-")
    # 다른 브로커/real 은 epoch 값과 무관하게 기존 키 그대로.
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "1")
    assert account_namespace.cache_key_for("kis", "demo", "777") == "state-v1-kis-demo-777"
    assert account_namespace.cache_key_for("nhplug", "real", "777") == (
        "state-nhplug-real-777"
    )
    assert account_namespace.restore_key_prefixes("nhplug", "real") == [
        "state-nhplug-real-"
    ]


def test_workflow_cache_key_uses_configured_epoch_and_no_legacy_restore_key():
    doc = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "trade_base.yml").read_text(encoding="utf-8")
    )
    steps = doc["jobs"]["run-trade"]["steps"]
    restore = next(s for s in steps if s.get("name") == "state 캐시 복원")
    save = next(s for s in steps if s.get("name") == "state 캐시 저장")
    for step in (restore, save):
        key = step["with"]["key"]
        assert "state-v{0}-nhplug-demo-{1}" in key
        assert "vars.NHPLUG_STATE_EPOCH" in key
        assert "inputs.broker == 'nhplug' && inputs.broker_mode == 'demo'" in key
        assert "state-v{0}-kis-demo-{1}" in key
        assert "vars.KIS_STATE_EPOCH" in key
        assert "format('state-{0}-{1}-{2}', inputs.broker, inputs.broker_mode" in key
    restore_keys = restore["with"]["restore-keys"]
    assert "state-v{0}-nhplug-demo-" in restore_keys
    assert "vars.NHPLUG_STATE_EPOCH" in restore_keys
    # 옛 접두사나 다른 epoch 접두사는 restore-keys 에 없다.
    assert "state-nhplug-demo-" not in restore_keys
    assert "state-v2-nhplug-demo-" not in restore_keys
    assert "state-v3-nhplug-demo-" not in restore_keys
    # 브로커 단순 치환(state-<broker>-<mode>-)이 NHPlug Demo 에 되살아나지 않는다.
    # 키 식의 **앞(primary)** 이 epoch 네임스페이스여야 하고, 브로커 치환은 fallback(||) 뒤에만 온다.
    key_expr = restore["with"]["key"]
    assert key_expr.index("inputs.broker == 'kis' && inputs.broker_mode == 'demo'") < key_expr.index(
        "format('state-{0}-{1}-{2}', inputs.broker, inputs.broker_mode"
    )
    assert key_expr.index("inputs.broker == 'nhplug' && inputs.broker_mode == 'demo'") < key_expr.index(
        "format('state-{0}-{1}-{2}', inputs.broker, inputs.broker_mode"
    )
    assert key_expr.index("state-v{0}-nhplug-demo-") < key_expr.index(
        "format('state-{0}-{1}-{2}'"
    )


def _run_workflow_step(tmp_path, step, **env):
    import subprocess

    github_output = tmp_path / "github-output"
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        env={"PATH": "/usr/bin:/bin", **env, "GITHUB_OUTPUT": str(github_output)},
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode, result.stdout + result.stderr


@pytest.mark.parametrize(
    "epoch",
    [None, "", " ", "0", "00", "01", "1.0", "100", "-2", "2x", "abc", " 2", "2 ", "\t2", "2\n"],
)
def test_workflow_epoch_validation_blocks_unset_or_invalid(tmp_path, epoch):
    doc = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "trade_base.yml").read_text(encoding="utf-8")
    )
    steps = doc["jobs"]["run-trade"]["steps"]
    validate = next(s for s in steps if s.get("name") == "NHPlug Demo state epoch 검증")
    restore_index = next(
        i for i, s in enumerate(steps) if s.get("name") == "state 캐시 복원"
    )
    assert steps.index(validate) < restore_index
    env = {} if epoch is None else {"NHPLUG_STATE_EPOCH": epoch}
    rc, out = _run_workflow_step(tmp_path, validate, **env)
    assert rc != 0, out
    assert "NHPLUG_STATE_EPOCH" in out


@pytest.mark.parametrize("epoch", ["1", "2", "3", "9", "10", "99"])
def test_workflow_epoch_validation_accepts_valid_values(tmp_path, epoch):
    doc = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "trade_base.yml").read_text(encoding="utf-8")
    )
    steps = doc["jobs"]["run-trade"]["steps"]
    validate = next(s for s in steps if s.get("name") == "NHPlug Demo state epoch 검증")
    rc, out = _run_workflow_step(tmp_path, validate, NHPLUG_STATE_EPOCH=epoch)
    assert rc == 0, out
    assert (tmp_path / "github-output").read_text(encoding="utf-8") == f"epoch={epoch}\n"


def test_config_epoch_validation_rejects_unset_empty_and_malformed():
    # 경계/내부 공백은 셸 정규식(^[1-9][0-9]?$)과 동일하게 **거부**합니다 (조용한 strip 금지).
    for raw in (
        None, "", " ", "0", "00", "01", "1.0", "100", "-2", "2x", "abc",
        " 2", "2 ", "\t2", "2\t", "2\n", " 2 ", "\n2\n",
    ):
        with pytest.raises(ValueError, match="NHPLUG_STATE_EPOCH"):
            config.parse_nhplug_state_epoch(raw)
    for raw in ("1", "2", "3", "9", "10", "99"):
        assert config.parse_nhplug_state_epoch(raw) == raw


@pytest.mark.parametrize("epoch", [None, "", "0", "01", "100", "abc", " 2", "2 "])
def test_config_load_blocks_incomplete_nhplug_demo_before_any_api(tmp_path, epoch):
    """BROKER=nhplug/BROKER_MODE=demo 에서 epoch 미설정/형식오류면 config 로드가 중단된다.

    이 테스트는 브로커 생성·API·캐시 이전 단계인 config import 만 실행합니다.
    (RUN_BROKER_API_TESTS 는 설정하지 않으며 외부 네트워크도 사용하지 않습니다.)
    """
    import os
    import subprocess

    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(ROOT / "src"),
        "BROKER": "nhplug",
        "BROKER_MODE": "demo",
        # config import 가 SYMBOLS 시드 검증까지 수행하므로 최소 설정을 둡니다.
        "TQQQ_SEED": "1",
        "SOXL_SEED": "1",
    }
    if epoch is not None:
        env["NHPLUG_STATE_EPOCH"] = epoch
    # .env 로더가 저장소 .env 를 읽지 않도록 작업 디렉터리를 비웁니다 (값 읽기 금지).
    result = subprocess.run(
        [sys.executable, "-c", "import config"],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "NHPLUG_STATE_EPOCH" in (result.stdout + result.stderr)


def test_config_load_accepts_complete_nhplug_demo_config(tmp_path):
    import subprocess

    env = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(ROOT / "src"),
        "BROKER": "nhplug",
        "BROKER_MODE": "demo",
        "NHPLUG_STATE_EPOCH": "3",
        "TQQQ_SEED": "1",
        "SOXL_SEED": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", "import config; print(config.NHPLUG_STATE_EPOCH)"],
        env=env,
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "3" in result.stdout


# ── 2. 레거시 state(가드 없음) 는 T 를 조용히 채택하지 않는다 ─────────
def test_legacy_state_without_account_guard_is_rejected(monkeypatch, tmp_path):
    _activate(monkeypatch)
    state_file = Path(state._STATE_FILE)
    _write_state_file(
        state_file,
        {
            "SOXL": {
                "T": 7.0,
                "last_updated": "2026-01-01T00:00:00+00:00",
                "last_processed_ordno": "111",
                "orders_meta": {"111": {"side": "BUY"}},
            }
        },
    )
    with pytest.raises(RuntimeError, match="account_guard|계좌 가드|계좌 분리"):
        state.load_state("SOXL")


def test_state_with_matching_guard_loads_normally(monkeypatch):
    fp = _activate(monkeypatch)
    _install_state(T=3.0)
    saved = json.loads(Path(state._STATE_FILE).read_text())
    assert saved["SOXL"]["account_guard"]["account_id"] == fp
    loaded = state.load_state("SOXL")
    assert loaded["T"] == 3.0
    assert loaded["account_guard"]["namespace"] == "v2-nhplug-demo"


# ── 3. 다른 계좌 state 파일에는 저장 거부 ───────────────────────────
def test_save_refuses_cross_account_state_file(monkeypatch, tmp_path):
    _activate(monkeypatch, "acct-A")
    _install_state(T=5.0)
    before = Path(state._STATE_FILE).read_bytes()

    _activate(monkeypatch, "acct-B")
    with pytest.raises(RuntimeError, match="다른 계좌/네임스페이스"):
        state.save_state("SOXL", {"T": 1.0})
    assert Path(state._STATE_FILE).read_bytes() == before


def _save_with(saver, symbol, payload):
    if saver == "save_state":
        state.save_state(symbol, payload)
    else:
        state.save_states({symbol: payload})


@pytest.mark.parametrize("saver", ["save_state", "save_states"])
def test_save_refuses_input_state_with_other_account_guard(monkeypatch, saver):
    """P1-1 역방향: 현재 B 인데 **입력 state_dict** 가 A 가드면 저장을 거부한다.

    기존 구현은 파일(디스크)만 검사하고 입력 가드는 현재 가드로 덮어써서,
    빈 파일/정상 파일 모두에서 다른 계좌의 가드가 조용히 세탁됐습니다.
    """
    _activate(monkeypatch, "acct-B")
    state_file = Path(state._STATE_FILE)

    # (1) 빈 파일 — 종목 레코드가 없는 상태에서 A 가드를 가진 입력
    assert not state_file.exists()
    with pytest.raises(RuntimeError, match="입력 state 의 계좌 가드"):
        _save_with(saver, "SOXL", {"T": 1.0, "account_guard": _guard("acct-A")})
    assert not state_file.exists()

    # (2) 정상 B 파일 — 현재 계좌와 같은 레코드가 있어도 A 가드 입력은 거부
    _install_state(T=2.0)
    before = state_file.read_bytes()
    with pytest.raises(RuntimeError, match="입력 state 의 계좌 가드"):
        _save_with(saver, "SOXL", {"T": 3.0, "account_guard": _guard("acct-A")})
    assert state_file.read_bytes() == before


@pytest.mark.parametrize("saver", ["save_state", "save_states"])
def test_save_refuses_guardless_overwrite_of_existing_record(monkeypatch, saver):
    """가드 없는 입력은 신규 초기화(레코드 없음)에서만 허용한다."""
    _activate(monkeypatch, "acct-A")
    _install_state(T=1.0)
    before = Path(state._STATE_FILE).read_bytes()
    with pytest.raises(RuntimeError, match="account_guard 가 없습니다"):
        _save_with(saver, "SOXL", {"T": 2.0})
    assert Path(state._STATE_FILE).read_bytes() == before


# ── P1-2. 현재 계좌 지문이 비면 채택 경로는 fail-closed ───────────────
def _activate_without_fingerprint(monkeypatch):
    monkeypatch.setattr(config, "BROKER", "nhplug")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "2")
    monkeypatch.setattr(
        pipeline,
        "_broker_identity",
        lambda: {
            "broker": "nhplug",
            "broker_mode": "demo",
            "account_id": "",
            "account_display": "",
        },
    )


def test_empty_current_fingerprint_blocks_state_and_evidence_adoption(
    monkeypatch, tmp_path
):
    """현재 지문이 비었을 때 타 계좌의 **유효한** 가드(지문 존재)를 채택하지 않는다."""
    _activate_without_fingerprint(monkeypatch)
    _write_state_file(
        Path(state._STATE_FILE),
        {
            "SOXL": {
                "T": 7.0,
                "last_updated": "2026-01-01T00:00:00+00:00",
                "last_processed_ordno": "111",
                "orders_meta": {"111": {"side": "BUY"}},
                "account_guard": _guard("acct-A"),
            }
        },
    )
    with pytest.raises(RuntimeError, match="지문|채택"):
        state.load_state("SOXL")
    # 저장도 지문 누락 상태에서는 fail-closed (빈 지문 가드를 새로 만들지 않음)
    with pytest.raises(RuntimeError, match="지문|저장"):
        state.save_state("SOXL", {"T": 1.0})

    monkeypatch.chdir(tmp_path)
    evidence_path = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    evidence_path.write_text(
        json.dumps(_evidence(account_guard=_guard("acct-A"))), encoding="utf-8"
    )
    assert pipeline.evidence_file_for_run("TQQQ", "run-1") == ""


# ── 4a. 옛 Evidence 는 계좌 가드 대조에서 거부 ───────────────────────
def _evidence(**overrides):
    ev = {
        "symbol": "TQQQ",
        "run_id": "run-1",
        "mode": "LIVE",
        "broker": "nhplug",
        "broker_mode": "demo",
        "committed": True,
        "scope": "settlement_summary",
        "evidence_version": 2,
    }
    ev.update(overrides)
    return ev


def test_old_evidence_without_guard_is_not_selected(monkeypatch, tmp_path):
    fp = _activate(monkeypatch)
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    path.write_text(json.dumps(_evidence()), encoding="utf-8")

    assert pipeline.evidence_file_for_run("TQQQ", "run-1") == ""
    assert pipeline.latest_evidence_run_id("TQQQ") == ""
    ok, problems = verify_run.verify_evidence_file(
        path, "nhplug", "LIVE", run_id="run-1", broker_mode="demo",
    )
    assert any("account_guard" in p for p in problems), problems

    path.write_text(
        json.dumps(_evidence(account_guard=_guard("acct-A"))), encoding="utf-8"
    )
    assert Path(pipeline.evidence_file_for_run("TQQQ", "run-1")).resolve() == path.resolve()
    ok, problems = verify_run.verify_evidence_file(
        path, "nhplug", "LIVE", run_id="run-1", broker_mode="demo",
    )
    assert not any("account_guard" in p for p in problems), problems
    assert fp  # identity was used to build the guard


# ── 4b. 옛 승인/계획은 계좌 가드 대조에서 거부 ───────────────────────
def _make_plan(monkeypatch, now):
    from datetime import datetime, timezone

    plan = pipeline.OrderPlan(
        plan_id="",
        symbol="TQQQ",
        exchange="NAS",
        session="",
        orders=[{"side": "BUY", "qty": 1, "price": 10.0, "symbol": "TQQQ"}],
        state_hash="",
        plan_hash="",
        settlement_run_id="run-1",
        created_at_utc="",
        expires_at_utc="",
    )
    pipeline._prepare_plan_identity(plan, now=now)
    return plan


def test_old_approval_without_guard_is_rejected(monkeypatch):
    _activate(monkeypatch, "acct-A")
    now = pipeline._tb().datetime(2026, 1, 5, 12, 0, tzinfo=pipeline.timezone.utc)
    plan = _make_plan(monkeypatch, now)
    approval = plan.to_approval()
    assert approval["account_guard"]["namespace"] == "v2-nhplug-demo"

    legacy = dict(approval)
    legacy.pop("account_guard")
    problems = pipeline.verify_approval(legacy, {"execution_session": plan.session})
    assert any("account_guard" in p for p in problems), problems


def test_approval_from_other_account_is_rejected(monkeypatch):
    _activate(monkeypatch, "acct-A")
    now = pipeline._tb().datetime(2026, 1, 5, 12, 0, tzinfo=pipeline.timezone.utc)
    plan = _make_plan(monkeypatch, now)
    approval = plan.to_approval()

    _activate(monkeypatch, "acct-B")
    problems = pipeline.verify_approval(approval, {"execution_session": plan.session})
    assert any("계좌 지문 불일치" in p for p in problems), problems


# ── 4c. epoch 변경: 같은 계좌라도 이전 epoch state/Evidence/plan/approval 거부 ──
def test_cross_epoch_state_is_rejected_even_with_same_account(monkeypatch):
    _activate(monkeypatch, "acct-A", epoch="2")
    _install_state(T=5.0)
    before = Path(state._STATE_FILE).read_bytes()

    _activate(monkeypatch, "acct-A", epoch="3")
    with pytest.raises(RuntimeError, match="네임스페이스 불일치"):
        state.load_state("SOXL")
    with pytest.raises(RuntimeError, match="다른 계좌/네임스페이스"):
        state.save_state("SOXL", {"T": 1.0})
    assert Path(state._STATE_FILE).read_bytes() == before


def test_cross_epoch_evidence_plan_and_approval_are_rejected(monkeypatch, tmp_path):
    fp = _activate(monkeypatch, "acct-A", epoch="2")
    monkeypatch.chdir(tmp_path)
    evidence_path = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    evidence_path.write_text(
        json.dumps(_evidence(account_guard=_guard("acct-A"))), encoding="utf-8"
    )
    assert Path(pipeline.evidence_file_for_run("TQQQ", "run-1")).resolve() == (
        evidence_path.resolve()
    )

    now = pipeline._tb().datetime(2026, 1, 5, 12, 0, tzinfo=pipeline.timezone.utc)
    plan = _make_plan(monkeypatch, now)
    assert plan.account_guard["namespace"] == "v2-nhplug-demo"
    approval = plan.to_approval()

    _activate(monkeypatch, "acct-A", epoch="3")
    assert pipeline.evidence_file_for_run("TQQQ", "run-1") == ""
    assert pipeline.latest_evidence_run_id("TQQQ") == ""

    problems = pipeline.verify_approval(approval, {"execution_session": plan.session})
    assert any("네임스페이스 불일치" in p for p in problems), problems

    # plan 파일에 묶인 가드도 epoch 가 다르면 채택 경로에서 거부된다.
    plan_problems = account_namespace.guard_problems_adopt(
        plan.account_guard,
        broker="nhplug",
        broker_mode="demo",
        expected_account_id=fp,
    )
    assert any("네임스페이스 불일치" in p for p in plan_problems), plan_problems


def test_other_broker_and_nhplug_real_guard_paths_are_unchanged(monkeypatch):
    fp = _fingerprint("acct-A")
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "2")
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "1")
    assert account_namespace.make_guard("kis", "demo", fp)["account_id"] == fp
    assert account_namespace.make_guard("kis", "real", fp) == {}
    assert account_namespace.make_guard("nhplug", "real", fp) == {}
    assert account_namespace.guard_problems(None, broker="kis", broker_mode="demo")
    assert account_namespace.guard_problems(
        None, broker="nhplug", broker_mode="real"
    ) == []
    assert account_namespace.namespace_for("kis", "demo") == "v1-kis-demo"
    assert account_namespace.namespace_for("nhplug", "real") == ""


def test_missing_epoch_blocks_guard_and_cache_paths(monkeypatch):
    monkeypatch.setattr(config, "BROKER", "nhplug")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "")
    with pytest.raises(RuntimeError, match="NHPLUG_STATE_EPOCH"):
        account_namespace.cache_key_for("nhplug", "demo", "1")
    with pytest.raises(RuntimeError, match="NHPLUG_STATE_EPOCH"):
        account_namespace.make_guard("nhplug", "demo", "fingerprint")
    # 다른 브로커/real 경로는 epoch 가 없어도 그대로 동작한다.
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "1")
    assert account_namespace.cache_key_for("kis", "demo", "1") == "state-v1-kis-demo-1"
    assert account_namespace.make_guard("nhplug", "real", "fingerprint") == {}


# ── 5. 네임스페이스가 바뀌면 정산 리포트가 억제되지 않는다 ───────────
def test_settlement_report_not_suppressed_across_namespace(monkeypatch):
    fp = _fingerprint("acct-A")
    old_id = settlement_report.report_id("nhplug", fp, "SOXL", "2026-01-02")
    new_id = settlement_report.report_id(
        "nhplug", fp, "SOXL", "2026-01-02", namespace="v2-nhplug-demo"
    )
    assert old_id != new_id

    store = {
        "sent": {
            old_id: {
                "at": "2026-01-02T00:00:00Z",
                "delta_hash": "d" * 16,
                "state_hash": "s" * 16,
            }
        }
    }
    report = settlement_report.SymbolReport(
        symbol="SOXL", committed=True, report_id=new_id
    )
    report.buy_qty = 1
    report.buy_amount = 10.0
    assert settlement_report.sent_entry(store, report) is None
    assert settlement_report.report_already_sent(store, report) is False

    built_old = settlement_report.build_symbol_report(
        None,
        symbol="SOXL",
        committed=False,
        broker="nhplug",
        account_fingerprint=fp,
        settled_session="2026-01-02",
        namespace="",
        now=pipeline._tb().datetime(2026, 1, 2, tzinfo=pipeline.timezone.utc),
    )
    built_new = settlement_report.build_symbol_report(
        None,
        symbol="SOXL",
        committed=False,
        broker="nhplug",
        account_fingerprint=fp,
        settled_session="2026-01-02",
        namespace="v2-nhplug-demo",
        now=pipeline._tb().datetime(2026, 1, 2, tzinfo=pipeline.timezone.utc),
    )
    assert built_old.report_id != built_new.report_id


# ── 6. 복구 워크플로는 옛 네임스페이스를 선택할 수 없다 ───────────────
def _repair_workflow():
    return yaml.safe_load(
        (
            ROOT / ".github" / "workflows" / "repair_reverse_ledger_rewind.yml"
        ).read_text(encoding="utf-8")
    )


def _validate_step(tmp_path, **env):
    import subprocess

    doc = _repair_workflow()
    step = next(
        s
        for s in doc["jobs"]["preview"]["steps"]
        if s.get("name") == "입력 형식 검증"
    )
    base = {
        "IN_BROKER": "nhplug",
        "IN_RESTORE_KEY": "state-v2-nhplug-demo-1",
        "MODE": "backup",
        "IN_FILE_SHA": "",
        "IN_HASH": "",
        "IN_GUARD_HASH": "",
        "IN_SYMBOL": "",
        "IN_GUARD_SYMBOL": "",
        "IN_T": "",
        "IN_TARGET_UPDATED": "",
        "IN_EVIDENCE_RUN": "",
        "NHPLUG_STATE_EPOCH": "2",
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        env={"PATH": "/usr/bin:/bin", **base, **env},
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode, result.stdout + result.stderr


def test_repair_workflow_refuses_old_namespace(tmp_path):
    rc, out = _validate_step(tmp_path, IN_RESTORE_KEY="state-nhplug-demo-1")
    assert rc != 0
    assert "옛 캐시 네임스페이스" in out
    assert _validate_step(tmp_path, IN_RESTORE_KEY="state-v2-nhplug-demo-1")[0] == 0

    text = (
        ROOT / ".github" / "workflows" / "repair_reverse_ledger_rewind.yml"
    ).read_text(encoding="utf-8")
    # epoch 리터럴(v2 등)을 하드코딩하지 않고 설정값(vars)에서 파생합니다.
    assert 'cache_prefix="state-v${NHPLUG_STATE_EPOCH}-nhplug-demo-"' in text
    assert "format('state-v{0}-nhplug-demo-{1}', vars.NHPLUG_STATE_EPOCH, github.run_id)" in text
    assert "state-v2-nhplug-demo" not in text
    assert "NHPLUG_STATE_EPOCH: ${{ vars.NHPLUG_STATE_EPOCH }}" in text


@pytest.mark.parametrize(
    "epoch,allowed,blocked",
    [
        ("2", "state-v2-nhplug-demo-1", "state-v3-nhplug-demo-1"),
        ("3", "state-v3-nhplug-demo-1", "state-v2-nhplug-demo-1"),
    ],
)
def test_repair_workflow_targets_only_configured_epoch(tmp_path, epoch, allowed, blocked):
    """epoch 2/3 REPAIR 대상이 서로 분리된다 — 설정 epoch 의 캐시만 복원 대상으로 인정한다."""
    assert _validate_step(
        tmp_path, NHPLUG_STATE_EPOCH=epoch, IN_RESTORE_KEY=allowed
    )[0] == 0
    rc, out = _validate_step(
        tmp_path, NHPLUG_STATE_EPOCH=epoch, IN_RESTORE_KEY=blocked
    )
    assert rc != 0 and "restore_key 형식" in out
    # 옛 네임스페이스는 epoch 와 무관하게 거부.
    assert _validate_step(
        tmp_path, NHPLUG_STATE_EPOCH=epoch, IN_RESTORE_KEY="state-nhplug-demo-1"
    )[0] != 0


@pytest.mark.parametrize("epoch", [None, "", " ", "0", "01", "100", "2x", " 2", "2 "])
def test_repair_workflow_epoch_validation_is_fail_closed(tmp_path, epoch):
    doc = _repair_workflow()
    step = next(
        s for s in doc["jobs"]["preview"]["steps"]
        if s.get("name") == "NHPlug Demo state epoch 검증"
    )
    env = {} if epoch is None else {"NHPLUG_STATE_EPOCH": epoch}
    rc, out = _run_workflow_step(tmp_path, step, **env)
    assert rc != 0, (epoch, out)
    assert "NHPLUG_STATE_EPOCH" in out
    assert _run_workflow_step(tmp_path, step, NHPLUG_STATE_EPOCH="2")[0] == 0


def test_repair_workflow_epoch_validation_precedes_cache_access():
    """epoch 미설정/형식 오류는 캐시 목록 조회·복원 **전에** 중단된다 (preview/apply)."""
    doc = _repair_workflow()
    preview = doc["jobs"]["preview"]["steps"]
    names = [s.get("name", "") for s in preview]
    epoch_idx = names.index("NHPlug Demo state epoch 검증")
    latest_idx = next(i for i, n in enumerate(names) if "최신 캐시인지 확인" in n)
    restore_idx = next(
        i for i, s in enumerate(preview)
        if str(s.get("uses", "")).startswith("actions/cache/restore")
    )
    assert epoch_idx < latest_idx < restore_idx

    apply_names = [s.get("name", "") for s in doc["jobs"]["apply"]["steps"]]
    apply_epoch = apply_names.index("NHPlug Demo state epoch 검증")
    apply_latest = next(i for i, n in enumerate(apply_names) if "최신 캐시인지" in n)
    assert apply_epoch < apply_latest


def test_repair_workflow_non_namespaced_paths_unchanged_and_kis_fails_closed(tmp_path):
    """타 브로커/Real 동작은 유지하고, KIS Demo unguarded state 복원은 차단한다."""
    doc = _repair_workflow()
    epoch_steps = [
        s for job in doc["jobs"].values() for s in job["steps"]
        if s.get("name") == "NHPlug Demo state epoch 검증"
    ]
    assert epoch_steps and all(
        s.get("if") == "${{ inputs.broker == 'nhplug' }}" for s in epoch_steps
    )
    text = (
        ROOT / ".github" / "workflows" / "repair_reverse_ledger_rewind.yml"
    ).read_text(encoding="utf-8")
    # 비-NHPlug 저장 키는 기존 형식 그대로 (epoch 미사용).
    assert "format('state-{0}-demo-{1}', inputs.broker, github.run_id)" in text
    # KIS Demo 는 guard 검증 구현 전까지 이 복구 경로에서 fail-closed 한다.
    step = next(
        s for s in doc["jobs"]["preview"]["steps"] if s.get("name") == "입력 형식 검증"
    )
    rc, out = _run_workflow_step(
        tmp_path, step, IN_BROKER="kis", IN_RESTORE_KEY="state-kis-demo-1", MODE="backup",
        IN_FILE_SHA="", IN_EVIDENCE_RUN="",
    )
    assert rc != 0 and "account_guard" in out


def test_backup_workflow_accepts_epoch_namespace_and_rejects_legacy(tmp_path):
    text = (ROOT / ".github" / "workflows" / "backup_state.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    step = next(
        s for s in doc["jobs"]["backup"]["steps"]
        if s.get("name") == "Refuse legacy cache namespace"
    )
    for epoch in ("2", "3", "99"):
        assert _run_workflow_step(
            tmp_path, step, CACHE_KEY=f"state-v{epoch}-nhplug-demo-123"
        )[0] == 0
    rc, out = _run_workflow_step(
        tmp_path, step, CACHE_KEY="state-nhplug-demo-123"
    )
    assert rc != 0
    assert "옛 캐시 네임스페이스" in out
    # epoch 리터럴을 하드코딩하지 않고 임의 epoch 네임스페이스를 일반형으로 검사합니다.
    assert "state-v2-nhplug-demo" not in text
    assert "state-v[1-9]-nhplug-demo-[0-9]*" in text


# ── P2-a. REPAIR 경로(미리보기/적용)도 같은 계좌 지문 가드로 검증 ───────
def _repair_env(monkeypatch, *, apply=False):
    """운영과 같은 지문(=현재 identity 로 만든 가드)을 전제로 CAS 입력을 만든다.

    비밀값을 읽지 않고 `_activate` 의 monkeypatch 지문을 그대로 씁니다. state 파일에는
    같은 지문의 account_guard 가 들어 있으므로 load/save 채택 경로가 실제 운영과 같습니다.
    """
    base = {
        "REPAIR_REWIND_SYMBOL": "SOXL",
        "REPAIR_REWIND_ODNO": REWIND_ODNO,
        "REPAIR_REWIND_EXPECT_HASH": state.canonical_state_hash(state.load_state("SOXL")),
        "REPAIR_REWIND_EXPECT_T": "14.4375",
        "REPAIR_REWIND_GUARD_SYMBOL": "TQQQ",
        "REPAIR_REWIND_GUARD_HASH": state.canonical_state_hash(state.load_state("TQQQ")),
    }
    if apply:
        base["REPAIR_REWIND_APPLY"] = "true"
    else:
        monkeypatch.delenv("REPAIR_REWIND_APPLY", raising=False)
    for key, value in base.items():
        monkeypatch.setenv(key, value)


@pytest.mark.parametrize("epoch", ["2", "3"])
def test_repair_rewind_preview_and_apply_with_matching_guard(monkeypatch, epoch):
    fp = _activate(monkeypatch, "acct-A", epoch=epoch)
    guard = _guard("acct-A")
    _write_state_file(
        Path(state._STATE_FILE),
        {
            "SOXL": {**_soxl_after_bad_run(), "account_guard": guard},
            "TQQQ": {**_tqqq(), "account_guard": guard},
        },
    )
    loaded = state.load_state("SOXL")
    assert loaded["account_guard"]["account_id"] == fp
    assert loaded["account_guard"]["namespace"] == f"v{epoch}-nhplug-demo"

    # 미리보기: 저장하지 않고 가드도 그대로
    _repair_env(monkeypatch, apply=False)
    before = state.canonical_state_hash(state.load_state("SOXL"))
    trading_bot._reverse_ledger_rewind()
    assert state.canonical_state_hash(state.load_state("SOXL")) == before

    # 적용: 대상 종목만 바뀌고 계좌 가드/가드 종목은 불변
    tqqq_before = state.canonical_state_hash(state.load_state("TQQQ"))
    _repair_env(monkeypatch, apply=True)
    trading_bot._reverse_ledger_rewind()
    after = state.load_state("SOXL")
    assert after["T"] == 19.25
    assert after["account_guard"]["account_id"] == fp
    assert state.canonical_state_hash(state.load_state("TQQQ")) == tqqq_before


def test_direct_verify_without_explicit_epoch_keeps_config_based_guard(
    monkeypatch, tmp_path
):
    """파이프라인 최종 게이트 경로: 명시 epoch 없이도 config epoch 로 가드를 대조한다."""
    _activate(monkeypatch, epoch="2")
    path = tmp_path / "settlement-TQQQ-20260101T000000Z.json"
    kwargs = dict(run_id="run-1", broker_mode="demo")

    path.write_text(json.dumps(_evidence(account_guard=_guard("acct-A"))), encoding="utf-8")
    ok, problems = verify_run.verify_evidence_file(path, "nhplug", "LIVE", **kwargs)
    assert not any("account_guard" in p or "NHPLUG_STATE_EPOCH" in p for p in problems), problems

    # config epoch(2) 와 다른 namespace 의 가드는 여전히 거부
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "3")
    ok, problems = verify_run.verify_evidence_file(path, "nhplug", "LIVE", **kwargs)
    assert any("네임스페이스 불일치" in p for p in problems), problems
    assert not any("NHPLUG_STATE_EPOCH" in p for p in problems), problems
