"""STATE_INIT_POLICY(PR-A) — required 정책의 자동 초기화·저장 우회 차단과 exempt/manual_only 회귀.

required 는 기본 활성화되지 않습니다(전 브로커 exempt). 이 파일은 monkeypatch 로만 required 를 켜서
계약을 검증하고, exempt 에서 동작·저장 바이트·canonical_state_hash 가 그대로인지 고정합니다.
"""
import json
import os
import sys
from pathlib import Path

import pytest

_repo_root = Path(__file__).resolve().parents[1]
for _p in (_repo_root, _repo_root / "src", _repo_root / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import config  # noqa: E402
import pipeline  # noqa: E402
import state as state_module  # noqa: E402
import state_policy  # noqa: E402
import trading_bot  # noqa: E402
from broker.base import ReadOnlyBroker  # noqa: E402

from test_pipeline_phases import _make_broker, _symbol_config, io  # noqa: E402,F401

FIXTURES = Path(__file__).parent / "fixtures"


def _sample():
    """정상 저장본의 입력 (골든 파일 생성 입력과 동일 — 값을 바꾸면 골든 불일치)."""
    return {
        "T": 3.5, "last_updated": "2026-10-20T11:14:03+00:00", "cycle_start_date": "2026-10-01",
        "effective_seed": 1000.0, "net_invested": 350.25, "net_invested_status": "valid",
        "last_processed_ordno": "A1", "additional_loc_odno": ["X"], "orders_meta": {"A1": {"k": 1}},
        "balance_mismatch": {}, "close_prices": [1.0, 2.0], "reverse_mode": {},
        "pending_order_intent": None, "pending_order_batch": None, "position_qty": 7,
        "sell_t_effects": {}, "settlement_ledger": {}, "last_settlement_id": "S1",
        "last_settlement_evidence": "E",
        "last_settlement_committed_at_utc": "2026-10-20T12:00:00+00:00",
        "settled_session": "2026-10-19", "execution_session": "2026-10-20", "settlement_report": {},
    }


def _set_namespace(monkeypatch, broker, mode):
    monkeypatch.setattr(config, "BROKER", broker, raising=False)
    monkeypatch.setattr(config, "BROKER_MODE", mode, raising=False)


def _make_required(monkeypatch, broker="ls", mode="demo"):
    _set_namespace(monkeypatch, broker, mode)
    monkeypatch.setitem(state_policy.STATE_INIT_POLICY, (broker, mode), state_policy.REQUIRED)


@pytest.fixture(autouse=True)
def _default_namespace(monkeypatch):
    _set_namespace(monkeypatch, "ls", "demo")


def _write_state(content):
    Path(state_module._STATE_FILE).write_text(
        content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
        encoding="utf-8",
    )


def _valid_record(**overrides):
    record = state_module._state_record(_sample())
    record.update(overrides)
    return record


# ── 정책 표 ─────────────────────────────────────────────────────────────────

def test_policy_defaults_and_special_cases():
    table = state_policy.STATE_INIT_POLICY
    assert set(table.values()) <= set(state_policy.VALID_POLICIES)
    assert state_policy.init_policy("kis", "demo") == state_policy.REQUIRED
    assert state_policy.init_policy("nhplug", "demo") == state_policy.REQUIRED
    assert state_policy.init_policy("nhplug", "real") == state_policy.EXEMPT
    assert state_policy.init_policy("kiwoom", "demo") == state_policy.MANUAL_ONLY
    assert state_policy.init_policy("meritz", "real") == state_policy.EXEMPT_LEGACY
    assert state_policy.init_policy(" KIS ", "Real") == state_policy.EXEMPT
    assert state_policy.init_policy("unknown", "x") == state_policy.EXEMPT


def test_invalid_policy_value_is_error_not_relaxation(monkeypatch):
    monkeypatch.setitem(state_policy.STATE_INIT_POLICY, ("kis", "demo"), "typo")
    with pytest.raises(ValueError):
        state_policy.init_policy("kis", "demo")


# ── 브로커별 정상 저장본 / 구버전 / 손상 (레코드 판정 계약) ─────────────────────

@pytest.mark.parametrize("broker,mode", sorted(state_policy.STATE_INIT_POLICY))
@pytest.mark.parametrize("with_guard", [False, True])
def test_normal_saved_records_pass_for_every_broker(monkeypatch, broker, mode, with_guard):
    """정상 저장본(가드 유무 모두)은 required 판정을 통과하고 저장→로드 왕복이 같습니다."""
    if (broker, mode) == ("kiwoom", "demo"):
        pytest.skip("Kiwoom Demo 는 manual_only — 기존 엄격 검증이 담당")
    _set_namespace(monkeypatch, broker, mode)
    guard = {"account_id": "acct", "namespace": "n"} if with_guard else {}
    monkeypatch.setattr(state_module, "_current_account_guard", lambda: guard)
    record = state_module._state_record(_sample())
    assert ("account_guard" in record) == with_guard
    assert state_module._record_problems_required(record) == []

    # 왕복: 파일에 쓴 정상 저장본을 required 로 로드해도 값이 그대로
    # (NHPlug Demo 는 epoch/계좌 지문이 필요한 네임스페이스 — 가드 검증은 기존 테스트가 담당)
    if state_module.account_namespace._base_namespace(broker, mode):
        return
    _write_state({"TQQQ": record})
    monkeypatch.setitem(state_policy.STATE_INIT_POLICY, (broker, mode), state_policy.REQUIRED)
    loaded = state_module.load_state("TQQQ")
    assert loaded["T"] == 3.5 and loaded["net_invested"] == 350.25
    assert "_state_unavailable" not in loaded


def test_legacy_record_without_net_invested_is_accepted_and_backfill_flag_kept(monkeypatch):
    _make_required(monkeypatch)
    record = _valid_record()
    del record["net_invested"]
    _write_state({"TQQQ": record})
    loaded = state_module.load_state("TQQQ")
    assert loaded["_net_invested_missing"] is True


def test_legacy_record_without_all_tolerated_fields_is_accepted(monkeypatch):
    _make_required(monkeypatch)
    record = _valid_record()
    for key in (
        "net_invested", "net_invested_status", "position_qty", "sell_t_effects", "settlement_ledger",
        "last_settlement_id", "last_settlement_evidence", "last_settlement_committed_at_utc",
        "settled_session", "execution_session", "settlement_report", "additional_loc_odno", "state_version",
    ):
        record.pop(key)
    assert state_module._record_problems_required(record) == []
    _write_state({"TQQQ": record})
    loaded = state_module.load_state("TQQQ")
    # net_invested_status 부재 → unresolved (신규 주문 보류 안전장치 유지)
    assert loaded["net_invested_status"] == "unresolved"
    assert loaded["_net_invested_missing"] is True


CORE_FIELDS = (
    "T", "effective_seed", "last_updated", "cycle_start_date", "last_processed_ordno",
    "orders_meta", "balance_mismatch", "reverse_mode", "close_prices",
    "pending_order_intent", "pending_order_batch",
)


@pytest.mark.parametrize("field", CORE_FIELDS)
def test_missing_core_field_is_refused_without_default_fill(monkeypatch, field):
    _make_required(monkeypatch)
    record = _valid_record()
    del record[field]
    _write_state({"TQQQ": record})
    with pytest.raises(state_module.StateInitRefused, match=f"{field} 누락"):
        state_module.load_state("TQQQ")


@pytest.mark.parametrize(
    "field,bad",
    [
        ("T", "3"), ("T", True), ("T", None), ("T", [1]),
        ("effective_seed", False), ("effective_seed", "1000"),
        ("last_updated", 5), ("cycle_start_date", None), ("last_processed_ordno", 1),
        ("orders_meta", []), ("balance_mismatch", "x"), ("reverse_mode", None),
        ("close_prices", {}), ("pending_order_intent", []), ("pending_order_batch", "x"),
        # 구버전 허용 필드: 부재는 정상이지만 존재하면 타입 검사
        ("net_invested", "1"), ("net_invested", True), ("net_invested_status", "bad"),
        ("position_qty", "7"), ("position_qty", True), ("additional_loc_odno", {}),
        ("sell_t_effects", []), ("settlement_ledger", []), ("settlement_report", []),
        ("last_settlement_id", 1), ("settled_session", 1), ("state_version", 2),
    ],
)
def test_wrong_type_is_refused(monkeypatch, field, bad):
    _make_required(monkeypatch)
    record = _valid_record()
    record[field] = bad
    _write_state({"TQQQ": record})
    with pytest.raises(state_module.StateInitRefused):
        state_module.load_state("TQQQ")


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_numbers_are_refused(monkeypatch, literal):
    _make_required(monkeypatch)
    text = json.dumps({"TQQQ": _valid_record()}).replace('"T": 3.5', f'"T": {literal}')
    _write_state(text)
    with pytest.raises(state_module.StateInitRefused):
        state_module.load_state("TQQQ")


def test_nested_non_finite_is_refused(monkeypatch):
    _make_required(monkeypatch)
    text = json.dumps({"TQQQ": _valid_record(close_prices=[1.0, 2.0])}).replace("[\n", "[").replace(
        '"close_prices": [1.0, 2.0]', '"close_prices": [1.0, NaN]'
    )
    _write_state(text)
    with pytest.raises(state_module.StateInitRefused, match="NaN"):
        state_module.load_state("TQQQ")


@pytest.mark.parametrize("record", [None, [], "x", 5])
def test_non_dict_record_is_refused(monkeypatch, record):
    _make_required(monkeypatch)
    _write_state({"TQQQ": record})
    with pytest.raises(state_module.StateInitRefused, match="객체가 아닙니다"):
        state_module.load_state("TQQQ")


def test_exempt_fills_defaults_for_missing_core_field_as_before(monkeypatch):
    """exempt 는 현행대로 누락 T 를 기본값으로 채웁니다 (required 만 거부)."""
    record = _valid_record()
    del record["T"]
    _write_state({"TQQQ": record})
    assert state_module.load_state("TQQQ")["T"] == 0.0


# ── A1a: 비 dict 최상위 분류 ────────────────────────────────────────────────

def test_a1a_list_without_symbol_keeps_blank_state_with_corrupt_label():
    _write_state([1, 2])
    loaded = state_module.load_state("TQQQ")
    assert loaded["_state_unavailable"] == "corrupt"
    expected = state_module._blank_state(loaded["account_guard"], "corrupt")
    assert loaded == expected
    assert loaded["net_invested_status"] == "valid", "A1b(unresolved 통일)는 이번 범위 제외"


@pytest.mark.parametrize("text", ["5", "null", "true", '"TQQQ"', '["TQQQ"]', "1.5"])
def test_a1a_other_non_dict_still_fails_closed(text):
    _write_state(text)
    with pytest.raises(RuntimeError, match="최상위가 객체가 아님"):
        state_module.load_state("TQQQ")


def test_blank_state_helper_matches_previous_literals():
    """리팩터링한 missing/symbol_missing 반환이 기존 리터럴과 동일합니다."""
    guard = {}
    for reason in ("missing", "symbol_missing"):
        blank = state_module._blank_state(guard, reason)
        assert blank == {
            "T": 0.0, "last_updated": "", "cycle_start_date": "", "effective_seed": 0.0,
            "net_invested": 0.0, "net_invested_status": "valid", "last_processed_ordno": "",
            "additional_loc_odno": [], "orders_meta": {}, "balance_mismatch": {},
            "state_version": "v2", "close_prices": [], "reverse_mode": {},
            "pending_order_intent": None, "pending_order_batch": None, "last_settlement_id": "",
            "last_settlement_evidence": "", "last_settlement_committed_at_utc": "",
            "account_guard": guard, "_state_unavailable": reason,
        }
    assert state_module.load_state("TQQQ")["_state_unavailable"] == "missing"
    _write_state({"SOXL": _valid_record()})
    assert state_module.load_state("TQQQ")["_state_unavailable"] == "symbol_missing"


# ── required: 자동 부트스트랩 차단 (브로커 호출 0건) ───────────────────────────

def _unavailable(kind):
    path = Path(state_module._STATE_FILE)
    if kind == "symbol_missing":
        _write_state({"SOXL": _valid_record()})
    elif kind == "corrupt":
        path.write_text("{broken", encoding="utf-8")
    else:
        assert not path.exists()
    loaded = state_module.load_state("TQQQ")
    assert loaded["_state_unavailable"] == kind
    return loaded


@pytest.mark.parametrize("kind", ["missing", "symbol_missing", "corrupt"])
@pytest.mark.parametrize("balance_qty,history", [(0, []), (10, [])], ids=["empty-account", "holding"])
@pytest.mark.usefixtures("pinned_market_clock")
@pytest.mark.market_clock("2026-10-26T09:30:00+00:00")
def test_required_settle_refuses_before_any_broker_query(io, monkeypatch, kind, balance_qty, history):
    _make_required(monkeypatch)
    broker = _make_broker(balance_qty=balance_qty, history=history)
    io["load"]("TQQQ", _unavailable(kind))
    with pytest.raises(state_module.StateInitRefused):
        pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())
    assert broker.get_balance.call_count == 0
    assert broker.get_order_history.call_count == 0
    assert io["saved"] == []


@pytest.mark.parametrize("kind", ["missing", "symbol_missing", "corrupt"])
@pytest.mark.usefixtures("pinned_market_clock")
@pytest.mark.market_clock("2026-10-26T09:30:00+00:00")
def test_exempt_settle_still_bootstraps_empty_account(io, kind):
    if (os.getenv("BROKER", "").lower(), os.getenv("BROKER_MODE", "").lower()) == ("kiwoom", "demo"):
        pytest.skip("Kiwoom Demo 실행 환경은 정기 경로 부트스트랩이 없습니다 (수동 전환 절차)")
    broker = _make_broker(balance_qty=0, history=[])
    io["load"]("TQQQ", _unavailable(kind))
    settled = pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())
    assert settled.halt_reason is None and settled.state["T"] == 0.0
    assert len(io["saved"]) == 1


def test_preflight_gate_refuses_under_required_and_is_noop_otherwise(monkeypatch):
    pipeline._authorize_namespaced_bootstrap("TQQQ", "missing", consume=False)  # exempt: no-op
    _make_required(monkeypatch)
    with pytest.raises(state_module.StateInitRefused):
        pipeline._authorize_namespaced_bootstrap("TQQQ", "missing", consume=False)


def test_required_gate_not_applied_to_manual_only_or_other_policies(monkeypatch):
    _set_namespace(monkeypatch, "kiwoom", "demo")
    assert state_module._is_required_policy() is False
    state_module.refuse_required_unavailable("TQQQ", "missing")  # no-op
    state_module._assert_no_mint_required({"TQQQ": {}})  # no-op


# ── required: 저장 우회 차단 ────────────────────────────────────────────────

def test_required_save_cannot_create_file_or_symbol(monkeypatch):
    _make_required(monkeypatch)
    with pytest.raises(state_module.StateInitRefused, match="파일이 없어"):
        state_module.save_state("TQQQ", _sample())
    with pytest.raises(state_module.StateInitRefused, match="파일이 없어"):
        state_module.save_states({"TQQQ": _sample()})
    assert not Path(state_module._STATE_FILE).exists()

    _write_state({"SOXL": _valid_record()})
    before = Path(state_module._STATE_FILE).read_bytes()
    with pytest.raises(state_module.StateInitRefused, match="종목은 저장으로 만들 수 없습니다"):
        state_module.save_state("TQQQ", _sample())
    with pytest.raises(state_module.StateInitRefused):
        state_module.save_states({"TQQQ": _sample(), "SOXL": _sample()})
    assert Path(state_module._STATE_FILE).read_bytes() == before


def test_required_save_cannot_overwrite_damaged_record(monkeypatch):
    """손상 레코드를 정상 레코드로 덮어쓰면 조용한 재초기화이므로 거부합니다."""
    _make_required(monkeypatch)
    damaged = _valid_record()
    del damaged["T"]
    _write_state({"TQQQ": damaged})
    before = Path(state_module._STATE_FILE).read_bytes()
    with pytest.raises(state_module.StateInitRefused, match="덮어쓰기를 거부"):
        state_module.save_state("TQQQ", _sample())
    assert Path(state_module._STATE_FILE).read_bytes() == before


def test_required_save_refuses_non_dict_existing_file(monkeypatch):
    _make_required(monkeypatch)
    _write_state([1])
    with pytest.raises(Exception):
        state_module.save_state("TQQQ", _sample())
    assert json.loads(Path(state_module._STATE_FILE).read_text()) == [1]


def test_required_save_of_existing_valid_state_works(monkeypatch):
    """기존 유효 state 의 정상 저장(정산·REPAIR 저장 포함)은 영향이 없습니다."""
    _make_required(monkeypatch)
    _write_state({"TQQQ": _valid_record(), "SOXL": _valid_record()})
    updated = _sample()
    updated["T"] = 9.0
    state_module.save_state("TQQQ", updated)
    state_module.save_states({"SOXL": updated})
    loaded = state_module.load_state("TQQQ")
    assert loaded["T"] == 9.0


# ── required: REPAIR ────────────────────────────────────────────────────────

def test_required_repair_reinference_without_state_stops_before_broker(monkeypatch):
    _make_required(monkeypatch)
    monkeypatch.setattr(trading_bot, "SYMBOLS", [_symbol_config()])
    monkeypatch.setattr(config, "TRADE_MODE", "DRY", raising=False)

    def _boom():
        raise AssertionError("브로커 생성 전에 중단돼야 합니다")

    monkeypatch.setattr(trading_bot, "create_broker", _boom)
    with pytest.raises(state_module.StateInitRefused):
        trading_bot._repair_reinference()


def test_required_repair_reinference_with_existing_valid_state_reaches_broker(monkeypatch):
    _make_required(monkeypatch)
    _write_state({"TQQQ": _valid_record()})
    monkeypatch.setattr(trading_bot, "SYMBOLS", [_symbol_config()])
    monkeypatch.setattr(config, "TRADE_MODE", "DRY", raising=False)

    class _Reached(Exception):
        pass

    def _create():
        raise _Reached()

    monkeypatch.setattr(trading_bot, "create_broker", _create)
    with pytest.raises(_Reached):
        trading_bot._repair_reinference()


def test_required_repair_with_invalid_record_is_blocked(monkeypatch):
    """D-A: required 에서 invalid_record 의 REPAIR 는 로드 단계에서 차단됩니다."""
    _make_required(monkeypatch)
    damaged = _valid_record()
    del damaged["orders_meta"]
    _write_state({"TQQQ": damaged})
    monkeypatch.setattr(trading_bot, "SYMBOLS", [_symbol_config()])
    monkeypatch.setattr(config, "TRADE_MODE", "DRY", raising=False)
    monkeypatch.setattr(trading_bot, "create_broker", lambda: pytest.fail("broker 생성 금지"))
    with pytest.raises(state_module.StateInitRefused):
        trading_bot._repair_reinference()


# ── exempt: 저장 바이트·canonical_state_hash 불변 ───────────────────────────

def test_exempt_save_bytes_match_golden_from_unmodified_main():
    """골든 파일은 변경 전 main(1ce1efe) 코드로 생성했습니다 — 저장 형식 불변."""
    state_module.save_state("TQQQ", _sample())
    actual = Path(state_module._STATE_FILE).read_text(encoding="utf-8")
    assert actual == (FIXTURES / "state_exempt_golden.json").read_text(encoding="utf-8")
    loaded = state_module.load_state("TQQQ")
    assert (
        state_module.canonical_state_hash(loaded)
        == "7d24eeb08041690cc67df005f72ce1771bbbb3c53bb49800ab22ba36b49b0758"
    )


@pytest.mark.parametrize("broker,mode", [("kis", "real"), ("ls", "real"), ("toss", "real"), ("meritz", "real")])
def test_required_save_produces_identical_bytes_as_exempt(monkeypatch, broker, mode):
    """required 는 저장 형식을 바꾸지 않습니다 (가드 없는 브로커)."""
    _set_namespace(monkeypatch, broker, mode)
    state_module.save_state("TQQQ", _sample())  # exempt 로 생성
    exempt_bytes = Path(state_module._STATE_FILE).read_bytes()
    monkeypatch.setitem(state_policy.STATE_INIT_POLICY, (broker, mode), state_policy.REQUIRED)
    state_module.save_state("TQQQ", _sample())
    assert Path(state_module._STATE_FILE).read_bytes() == exempt_bytes


# ── NHPlug Demo: 코드 상수 정책이 required (monkeypatch 없이) ───────────────────

@pytest.mark.parametrize("kind", ["missing", "symbol_missing", "corrupt"])
@pytest.mark.parametrize("balance_qty,history", [(0, []), (10, [])], ids=["empty-account", "holding"])
@pytest.mark.usefixtures("pinned_market_clock")
@pytest.mark.market_clock("2026-10-26T09:30:00+00:00")
def test_nhplug_demo_live_settle_refuses_unavailable_state_before_broker(
    io, monkeypatch, kind, balance_qty, history
):
    """NHPlug Demo LIVE: state 없음/종목 누락/손상이면 보유·이력 0 이어도 브로커 조회 전에 거부합니다."""
    _set_namespace(monkeypatch, "nhplug", "demo")
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "LIVE")
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "1", raising=False)  # 합성 epoch
    broker = _make_broker(balance_qty=balance_qty, history=history)
    io["load"]("TQQQ", _unavailable(kind))
    with pytest.raises(state_module.StateInitRefused):
        pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())
    assert broker.get_balance.call_count == 0
    assert broker.get_order_history.call_count == 0
    assert io["saved"] == []


def test_nhplug_real_and_other_brokers_policy_unchanged():
    for key in [("nhplug", "real"), ("kis", "real"), ("ls", "demo"), ("toss", "demo")]:
        assert state_policy.init_policy(*key) == state_policy.EXEMPT
    assert state_policy.init_policy("kis", "demo") == state_policy.REQUIRED
