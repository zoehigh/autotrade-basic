"""최초 정산의 `position_qty` 기록 — 수동 설치 state(`position_qty=0`) 첫 체결 후 APPROVE 차단 회귀.

가상 데이터·가짜 브로커만 사용합니다. state 파일은 conftest 가 임시 경로로 격리합니다.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_repo_root = Path(__file__).resolve().parents[1]
for _path in (_repo_root, _repo_root / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import config
import kis_manual_state
import kiwoom_manual_state
import nhplug_manual_state
import pipeline
import pipeline_execute
import state as state_module
import trading_bot
from broker.base import Balance, OrderResult, ReadOnlyBroker

from test_pipeline_phases import _fake_strategy, _make_broker, _symbol_config

pytestmark = [
    pytest.mark.usefixtures("pinned_market_clock"),
    pytest.mark.market_clock("2026-10-26T09:30:00+00:00"),
]

NOW = datetime(2026, 10, 26, 9, 30, tzinfo=timezone.utc)
MANUAL_STATES = {
    "kis": (kis_manual_state, "v1-kis-demo"),
    "kiwoom": (kiwoom_manual_state, "v2-kiwoom-demo"),
    "nhplug": (nhplug_manual_state, "v1-nhplug-demo"),
}


def _row(odno, qty, *, side="매수", ord_dt="20261023", utc="2026-10-22T19:16:32+00:00"):
    return {
        "odno": odno,
        "ord_dt": ord_dt,
        "ord_tmd": "041632",
        "ord_datetime_utc": utc,
        "sll_buy_dvsn_cd_name": side,
        "ft_ccld_qty": str(qty),
        "ft_ccld_unpr3": "50" if qty else "0",
        "ft_ccld_amt3": str(qty * 50),
        "nccs_qty": "0",
        "prcs_stat_name": "체결",
    }


def _meta(qty):
    return {
        "side": "BUY",
        "total_qty": qty,
        "t_target": 1.0,
        "processed_filled_qty": 0,
        "processed_filled_amount": 0.0,
    }


def _manual_record(kind="kis", **overrides):
    """각 브로커의 실제 생성기가 만드는 초기 레코드 (계좌 가드는 이 테스트 범위 밖이라 제거)."""
    module, namespace = MANUAL_STATES[kind]
    guard = {
        "namespace": namespace,
        "broker": kind,
        "broker_mode": "demo",
        "account_id": "hmac-sha256:" + "0" * 64,
    }
    record = module.build_initial_state(["TQQQ"], guard)["TQQQ"]
    record.pop("account_guard")
    record.update(overrides)
    return record


def _install(record):
    Path(state_module._STATE_FILE).write_text(json.dumps({"TQQQ": record}), encoding="utf-8")


def _saved():
    return json.loads(Path(state_module._STATE_FILE).read_text(encoding="utf-8"))["TQQQ"]


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUN_ID", "run-first")
    monkeypatch.setenv("RUN_PHASE", "EXECUTE")
    monkeypatch.setenv("RUN_LOCK_PATH", str(tmp_path / ".run.lock"))
    monkeypatch.delenv("RUN_LOCK_HELD", raising=False)
    monkeypatch.delenv("RUN_LOCK_FD", raising=False)
    monkeypatch.setenv("APPROVALS_DIR", str(tmp_path / "approvals"))
    monkeypatch.setenv("PLAN_DIR", str(tmp_path / "plans"))
    # 계좌 네임스페이스/가드 검증은 다른 테스트 범위입니다 (`config` 의 브로커를 네임스페이스 없는 값으로).
    monkeypatch.setattr(config, "BROKER", "mockbroker")
    monkeypatch.setattr(trading_bot, "load_state", state_module.load_state)
    monkeypatch.setattr(trading_bot, "save_state", state_module.save_state)
    monkeypatch.setattr(trading_bot, "notify", lambda message, urgent=False: None)
    monkeypatch.setattr(trading_bot, "무한매수법_V4", _fake_strategy)
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "LIVE")
    monkeypatch.setattr(trading_bot, "BROKER_MODE", "demo")
    monkeypatch.setattr(trading_bot, "BROKER", "mockbroker")


def _settle(broker):
    return pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())


def _approve(broker):
    """SETTLE 뒤 실제 PREVIEW → APPROVE 경로."""
    settled = trading_bot._settled_from_state(_symbol_config())
    plan = pipeline.build_order_plan(settled, ReadOnlyBroker(broker))
    pipeline.write_order_plan(plan)
    return pipeline.approve_plan_file(plan.plan_id, now=NOW, broker=ReadOnlyBroker(broker))


@pytest.mark.parametrize("kind", sorted(MANUAL_STATES))
def test_first_buy_settle_then_approve_and_execute(kind):
    _install(_manual_record(kind, orders_meta={"1001": _meta(7)}))
    broker = _make_broker(balance_qty=7, history=[_row("1001", 7)])
    broker.place_order.return_value = OrderResult(order_id="9001", order_time="180000", is_reservation=False)

    settled = _settle(broker)

    assert not settled.halt_reason
    assert _saved()["position_qty"] == 7
    assert _saved()["T"] == 1.0

    approval = _approve(broker)
    result = pipeline_execute.execute_approved_plan(broker, str(approval), now=NOW)

    assert broker.place_order.call_count == 1, result


def test_deferred_execution_session_fill_records_rewound_quantity():
    """현재 잔고(8)가 아니라 정산 대상 세션 수량(7)을 기록합니다."""
    _install(_manual_record(orders_meta={"1001": _meta(7), "1002": _meta(1)}))
    deferred = _row("1002", 1, ord_dt="20261026", utc="2026-10-26T08:00:00+00:00")
    broker = _make_broker(balance_qty=8, history=[_row("1001", 7), deferred])

    settled = _settle(broker)

    assert not settled.halt_reason
    assert _saved()["position_qty"] == 7
    _approve(broker)


def test_unknown_balance_holds_settle_and_keeps_state():
    _install(_manual_record(orders_meta={"1001": _meta(7)}))
    broker = _make_broker(history=[_row("1001", 7)])
    broker.get_balance.side_effect = RuntimeError("잔고 조회 실패")

    settled = _settle(broker)

    assert settled.halt_reason == "balance_unavailable"
    assert _saved() == _manual_record(orders_meta={"1001": _meta(7)})


@pytest.mark.parametrize("balance_qty", [None, 0, 10])
def test_unknown_or_mismatched_balance_keeps_existing_quantity(balance_qty):
    record = _manual_record(orders_meta={"1001": _meta(7)})
    record["position_qty"] = 3

    result = state_module.update_T_from_history(
        "TQQQ", record, [_row("1001", 7)], balance_qty=balance_qty
    )

    assert result["position_qty"] == 3


@pytest.mark.parametrize("before", [0, None])
def test_confirmed_no_holding_records_zero(before):
    record = _manual_record(position_qty=before)

    result = state_module.update_T_from_history("TQQQ", record, [], balance_qty=0)

    assert result["position_qty"] == 0


def test_unusable_fill_price_does_not_break_quantity_check():
    record = _manual_record(orders_meta={"1001": _meta(7), "1002": _meta(2)})
    sell = _row("1002", 2, side="매도", utc="2026-10-22T19:20:00+00:00")
    sell["ft_ccld_unpr3"] = "N/A"

    result = state_module.update_T_from_history(
        "TQQQ", record, [_row("1001", 7), sell], balance_qty=5
    )

    assert result["position_qty"] == 5


def test_mismatched_balance_still_blocks_settle():
    _install(_manual_record(orders_meta={"1001": _meta(7)}))
    broker = _make_broker(balance_qty=10, history=[_row("1001", 7)])

    with pytest.raises(RuntimeError, match="불일치"):
        _settle(broker)


@pytest.mark.parametrize("changed_qty", [0, 6, 8])
def test_quantity_change_after_settle_still_blocks_approve(changed_qty):
    _install(_manual_record(orders_meta={"1001": _meta(7)}))
    broker = _make_broker(balance_qty=7, history=[_row("1001", 7)])
    _settle(broker)
    broker.get_balance.return_value = Balance(quantity=changed_qty, avg_price=50.0)

    with pytest.raises(Exception, match="승인 후 새 체결/정산 변경"):
        _approve(broker)
