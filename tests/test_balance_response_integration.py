"""FC-1 + FC-2a/b 통합: 어댑터가 BalanceResponseError 로 '확인 불가'를 알리면 어떤 단계도 0주로 진행하지 않는다."""
import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import pipeline  # noqa: E402
import pipeline_execute  # noqa: E402
import state as state_mod  # noqa: E402
import trading_bot  # noqa: E402
from broker.base import Balance, BalanceResponseError  # noqa: E402

from test_pipeline_phases import (  # noqa: E402,F401
    _base_state, _fixed_now, _make_broker, _make_plan, io,
)
from test_balance_fail_closed import _assert_not_ordered, _execute  # noqa: E402,F401
from test_repair_reinference_safety import _ok, _sha, repair  # noqa: E402,F401
from test_state_unavailable_bootstrap import _settle, _unavailable_state  # noqa: E402

pytestmark = [
    pytest.mark.usefixtures("pinned_market_clock"),
    pytest.mark.market_clock("2026-10-26T09:30:00+00:00"),
]

UNCONFIRMED = BalanceResponseError("잔고 응답을 확인할 수 없습니다")


def test_settle_holds_without_saving(io):
    broker = _make_broker(balance_qty=0, history=[])
    broker.get_balance.side_effect = UNCONFIRMED
    settled = _settle(io, _base_state(T=5.0, net_invested=1200.0, position_qty=100), broker)
    assert settled.halt_reason == "balance_unavailable"
    assert io["saved"] == []


@pytest.mark.parametrize("kind", ["missing", "symbol_missing", "corrupt"])
def test_bootstrap_is_blocked(io, kind, capsys, monkeypatch):
    import state_policy as _sp
    monkeypatch.setattr(_sp, "STATE_INIT_POLICY", {**_sp.STATE_INIT_POLICY, ("kis", "demo"): _sp.EXEMPT})
    broker = _make_broker(balance_qty=0, history=[])
    broker.get_balance.side_effect = UNCONFIRMED
    settled = _settle(io, _unavailable_state(kind), broker)
    assert settled.halt_reason == "balance_unavailable"
    assert io["saved"] == []
    assert "[초기 부트스트랩]" not in capsys.readouterr().out


def test_approve_does_not_pass(io, tmp_path):
    state = _base_state(position_qty=0)
    io["load"]("TQQQ", deepcopy(state))
    plan = _make_plan(state)
    pipeline.write_order_plan(plan, plans_dir=str(tmp_path))
    broker = _make_broker()
    broker.get_balance.side_effect = UNCONFIRMED
    with pytest.raises(BalanceResponseError):
        pipeline.approve_plan_file(
            plan.plan_id, approvals_dir=str(tmp_path), plans_dir=str(tmp_path),
            now=_fixed_now(), broker=broker,
        )


def test_execute_places_no_order_on_first_lookup(io, tmp_path):
    broker = _make_broker()
    broker.get_balance.side_effect = UNCONFIRMED
    path, run = _execute(io, tmp_path, _base_state(position_qty=0), broker)
    with pytest.raises(BalanceResponseError):
        run()
    _assert_not_ordered(broker, path)


def test_execute_places_no_order_when_recheck_is_unconfirmed(io, tmp_path):
    broker = _make_broker()
    broker.get_balance.side_effect = [None, UNCONFIRMED]
    path, run = _execute(io, tmp_path, _base_state(position_qty=0), broker)
    with pytest.raises(BalanceResponseError):
        run()
    _assert_not_ordered(broker, path)


def test_reinference_does_not_save(repair):
    repair["impl"]({"TQQQ": _ok(5.0), "SOXL": _ok(6.0)})
    repair["broker"].get_balance.side_effect = UNCONFIRMED
    before = _sha(repair["file"])
    with pytest.raises(SystemExit) as exc:
        trading_bot._repair_reinference()
    assert exc.value.code == 1
    assert _sha(repair["file"]) == before


def test_reconcile_only_does_not_save(repair):
    repair["broker"].get_balance.side_effect = UNCONFIRMED
    before = _sha(repair["file"])
    with pytest.raises(SystemExit) as exc:
        trading_bot._reverse_reconcile_only()
    assert exc.value.code == 1
    assert _sha(repair["file"]) == before


def test_verify_run_does_not_treat_unconfirmed_as_zero(monkeypatch, tmp_path):
    from test_balance_fail_closed import TestVerifyRunNoHolding

    def fail(sym, exch):
        raise UNCONFIRMED

    with pytest.raises(BalanceResponseError):
        TestVerifyRunNoHolding()._run(monkeypatch, tmp_path, fail)


def test_normal_no_holding_still_executes_after_adapter_change(io, tmp_path):
    """PR #50·FC-1 의 정상 무보유(None) 경로는 그대로 통과한다."""
    broker = _make_broker()
    broker.get_balance.return_value = None
    _path, run = _execute(io, tmp_path, _base_state(position_qty=0), broker)
    assert run()["outcome"] == "executed"


# ── 실제 어댑터 → 파이프라인 (가짜 브로커가 예외를 직접 던지는 대신 어댑터 응답 파싱을 통과시킴) ──
from test_balance_response_contract import CASES  # noqa: E402


def _wired_broker(case, payload):
    """어댑터의 실제 get_balance 를 쓰는 브로커(나머지 조회는 MagicMock)."""
    case.respond(payload)
    broker = _make_broker(balance_qty=0, history=[])
    broker.get_balance = case.broker.get_balance
    return broker


@pytest.mark.parametrize("make", CASES, ids=lambda c: c.name)
def test_adapter_structure_error_blocks_bootstrap_end_to_end(io, make, monkeypatch):
    import state_policy as _sp
    monkeypatch.setattr(_sp, "STATE_INIT_POLICY", {**_sp.STATE_INIT_POLICY, ("kis", "demo"): _sp.EXEMPT})
    case = make(monkeypatch)
    broker = _wired_broker(case, case.drop_block(case.wrap([])))
    settled = _settle(io, _unavailable_state("missing"), broker)
    assert settled.halt_reason == "balance_unavailable"
    assert io["saved"] == []


@pytest.mark.parametrize("make", CASES, ids=lambda c: c.name)
def test_adapter_confirmed_empty_allows_bootstrap_end_to_end(io, make, monkeypatch):
    import state_policy as _sp
    monkeypatch.setattr(_sp, "STATE_INIT_POLICY", {**_sp.STATE_INIT_POLICY, ("kis", "demo"): _sp.EXEMPT})
    case = make(monkeypatch)
    broker = _wired_broker(case, case.wrap([]))
    settled = _settle(io, _unavailable_state("missing"), broker)
    assert settled.halt_reason != "balance_unavailable"


@pytest.mark.parametrize("make", CASES, ids=lambda c: c.name)
def test_adapter_bad_quantity_blocks_execute_end_to_end(io, tmp_path, make, monkeypatch):
    case = make(monkeypatch)
    broker = _wired_broker(case, case.wrap([case.row("TQQQ", "abc", "50")]))
    path, run = _execute(io, tmp_path, _base_state(position_qty=0), broker)
    with pytest.raises(BalanceResponseError):
        run()
    _assert_not_ordered(broker, path)
