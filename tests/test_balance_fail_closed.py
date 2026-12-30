"""FC-1: get_balance() 소비자 쪽 Fail-Closed 회귀 테스트.

계약: None 은 "해당 종목 보유 없음"(0주), 조회 실패는 예외입니다.
어댑터가 불완전 응답을 None/0주로 돌려주는 문제(FC-2)는 이 파일의 범위가 아닙니다.
"""
import sys
import types
from copy import deepcopy
from pathlib import Path

import pytest

_repo_root = Path(__file__).resolve().parents[1]
for _p in (_repo_root, _repo_root / "src", _repo_root / "tests", _repo_root / "ops"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import pipeline  # noqa: E402
import pipeline_execute  # noqa: E402
import state as state_mod  # noqa: E402
import trading_bot  # noqa: E402
import verify_run  # noqa: E402
from broker.base import Balance  # noqa: E402

from test_pipeline_phases import (  # noqa: E402,F401
    _approve,
    _base_state,
    _bot_order_meta,
    _deferred_fill,
    _fixed_now,
    _make_broker,
    io,
)
from test_repair_reinference_safety import _ok, _sha, repair  # noqa: E402,F401

pytestmark = [
    pytest.mark.usefixtures("pinned_market_clock"),
    pytest.mark.market_clock("2026-10-26T09:30:00+00:00"),
]


def _execute(io, tmp_path, state, broker):
    state, _plan, path = _approve(tmp_path, state=state)
    io["load"]("TQQQ", deepcopy(state))
    return path, lambda: pipeline_execute.execute_approved_plan(
        broker, str(path), now=_fixed_now()
    )


def _assert_not_ordered(broker, path):
    assert broker.place_order.call_count == 0
    assert pipeline.load_approval(str(path))["consumed"] is False


class TestReconciliationNoneBalance:
    def test_held_state_with_none_balance_blocks(self, io):
        state = _base_state(T=5.0, net_invested=1200.0, position_qty=100)
        with pytest.raises(trading_bot.SymbolScopedError):
            pipeline.assert_reconciliation_current("TQQQ", state, [], None)

    def test_stored_quantity_is_compared_without_watermark(self, io):
        state = _base_state(position_qty=100, last_updated="")
        with pytest.raises(trading_bot.SymbolScopedError):
            pipeline.assert_reconciliation_current("TQQQ", state, [], None)

    @pytest.mark.parametrize("position_qty", [0, None])
    def test_flat_state_with_none_balance_passes(self, io, position_qty):
        state = _base_state(position_qty=position_qty)
        pipeline.assert_reconciliation_current("TQQQ", state, [], None)

    def test_balance_without_quantity_blocks(self, io):
        with pytest.raises(trading_bot.SymbolScopedError, match="확인할 수 없어"):
            pipeline.assert_reconciliation_current(
                "TQQQ", _base_state(), [], Balance(quantity=None, avg_price=0.0)
            )


class TestExecute:
    def test_held_state_with_none_balance_places_no_order(self, io, tmp_path):
        broker = _make_broker()
        broker.get_balance.return_value = None
        path, run = _execute(
            io, tmp_path, _base_state(T=5.0, net_invested=1200.0, position_qty=100), broker
        )
        with pytest.raises(trading_bot.SymbolScopedError):
            run()
        _assert_not_ordered(broker, path)

    def test_normal_no_holding_executes(self, io, tmp_path):
        broker = _make_broker()
        broker.get_balance.return_value = None
        _path, run = _execute(io, tmp_path, _base_state(position_qty=0), broker)
        assert run()["outcome"] == "executed"

    def test_balance_failure_places_no_order(self, io, tmp_path):
        broker = _make_broker()
        broker.get_balance.side_effect = TimeoutError("timeout")
        path, run = _execute(io, tmp_path, _base_state(position_qty=0), broker)
        with pytest.raises(TimeoutError):
            run()
        _assert_not_ordered(broker, path)

    def test_deferred_full_sale_with_none_balance_is_explained(self, io, tmp_path):
        """실행 세션 전량매도로 보유 0주(None)가 된 것은 조회 실패가 아닙니다."""
        state = _base_state(position_qty=1, orders_meta=_bot_order_meta("DEF1", side="SELL"))
        broker = _make_broker(history=[_deferred_fill(side="매도")])
        broker.get_balance.return_value = None
        pipeline._assert_reconciliation_with_deferred(
            "TQQQ", state, broker.get_order_history(), None, context="EXECUTE"
        )

    def test_rebuild_uses_the_verified_snapshot(self, io, tmp_path, monkeypatch):
        seen = []

        def strategy(broker, **kwargs):
            seen.append(broker.get_balance("TQQQ", "NAS"))
            from test_pipeline_phases import _fake_strategy

            return _fake_strategy(broker, **kwargs)

        monkeypatch.setattr(trading_bot, "무한매수법_V4", strategy)
        verified = Balance(quantity=0, avg_price=0.0)
        broker = _make_broker()
        broker.get_balance.side_effect = [verified, Balance(quantity=0, avg_price=0.0)]
        _path, run = _execute(io, tmp_path, _base_state(position_qty=0), broker)

        assert run()["outcome"] == "executed"
        assert len(seen) == 1 and seen[0] is verified
        assert broker.get_balance.call_count == 2  # 검증 1회 + 실행 직전 재확인 1회

    @pytest.mark.parametrize(
        "latest,error",
        [
            (Balance(quantity=3, avg_price=50.0), RuntimeError),
            (TimeoutError("timeout"), TimeoutError),
        ],
        ids=["changed", "recheck-failed"],
    )
    def test_pre_order_recheck_stops_execution(self, io, tmp_path, latest, error):
        broker = _make_broker()
        broker.get_balance.side_effect = [None, latest]
        path, run = _execute(io, tmp_path, _base_state(position_qty=0), broker)
        with pytest.raises(error):
            run()
        _assert_not_ordered(broker, path)

    def test_recheck_runs_after_cancel_confirm(self, io, tmp_path, monkeypatch):
        """취소 확인 중 체결로 잔고가 줄면(리버스 매도 부분 체결) 주문 전에 중단해야 한다."""
        order = []
        broker = _make_broker()
        broker.get_balance.side_effect = [
            Balance(quantity=10, avg_price=50.0),
            Balance(quantity=7, avg_price=50.0),
        ]
        orig = pipeline_execute.confirm_open_orders_cancelled
        monkeypatch.setattr(
            pipeline_execute,
            "confirm_open_orders_cancelled",
            lambda *a, **k: order.append("cancel") or orig(*a, **k),
        )
        path, run = _execute(io, tmp_path, _base_state(position_qty=10), broker)
        with pytest.raises(RuntimeError, match="바뀌었습니다"):
            run()
        assert order == ["cancel"]
        _assert_not_ordered(broker, path)

    def test_avg_price_change_below_cent_blocks(self, io, tmp_path):
        broker = _make_broker()
        broker.get_balance.side_effect = [
            Balance(quantity=10, avg_price=99.999),
            Balance(quantity=10, avg_price=100.001),
        ]
        path, run = _execute(io, tmp_path, _base_state(position_qty=10), broker)
        with pytest.raises(RuntimeError, match="바뀌었습니다"):
            run()
        _assert_not_ordered(broker, path)


class TestBootstrap:
    @pytest.mark.parametrize("quantity,allowed", [(0, True), (None, False)])
    def test_only_confirmed_zero_bootstraps(self, io, monkeypatch, quantity, allowed):
        from test_state_unavailable_bootstrap import _settle, _unavailable_state

        monkeypatch.setattr(pipeline, "_authorize_namespaced_bootstrap", lambda *a, **k: None)
        # EXEMPT 정책을 명시적으로 적용하여 auto-init 허용 (state policy 격리)
        import state_policy as _sp
        monkeypatch.setattr(_sp, "STATE_INIT_POLICY", {**_sp.STATE_INIT_POLICY, ("kis", "demo"): _sp.EXEMPT})
        broker = _make_broker()
        broker.get_balance.return_value = Balance(quantity=quantity, avg_price=0.0)
        settled = _settle(io, _unavailable_state("missing"), broker)
        assert (settled.halt_reason == "balance_unavailable") is not allowed
        if not allowed:
            assert io["saved"] == []


class TestRepairDoesNotSaveWithoutBalance:
    def test_reinference(self, repair):
        repair["impl"]({"TQQQ": _ok(5.0), "SOXL": _ok(6.0)})
        repair["broker"].get_balance.side_effect = [
            Balance(quantity=10, avg_price=50.0),
            TimeoutError("timeout"),
        ]
        before = _sha(repair["file"])
        with pytest.raises(SystemExit) as exc:
            trading_bot._repair_reinference()
        assert exc.value.code == 1
        assert _sha(repair["file"]) == before

    def test_reconcile_only_all_failed(self, repair):
        repair["broker"].get_balance.side_effect = TimeoutError("timeout")
        before = _sha(repair["file"])
        with pytest.raises(SystemExit) as exc:
            trading_bot._reverse_reconcile_only()
        assert exc.value.code == 1
        assert _sha(repair["file"]) == before

    def test_reconcile_only_saves_only_confirmed_symbol(self, repair):
        repair["impl"]({"SOXL": _ok(6.0)})
        repair["broker"].get_balance.side_effect = [TimeoutError("timeout"), None]
        with pytest.raises(SystemExit):
            trading_bot._reverse_reconcile_only()
        assert state_mod.load_state("TQQQ")["T"] == repair["original"]["TQQQ"]["T"]
        assert state_mod.load_state("SOXL")["T"] == 6.0

    def test_reconcile_only_failed_symbol_record_and_others_untouched(self, repair):
        """실패 종목·비대상 종목 레코드는 파일에서 문자 그대로 동일하고, 성공 종목만 바뀐다."""
        import json
        repair["impl"]({"SOXL": _ok(6.0)})
        repair["broker"].get_balance.side_effect = [TimeoutError("timeout"), None]
        before = json.load(open(repair["file"], encoding="utf-8"))
        with pytest.raises(SystemExit) as exc:
            trading_bot._reverse_reconcile_only()
        assert exc.value.code == 1
        after = json.load(open(repair["file"], encoding="utf-8"))
        assert set(after) == set(before)  # 최상위 공통 메타/종목 키 집합 불변
        assert after["TQQQ"] == before["TQQQ"]  # 실패 종목 불변
        assert after["QLD"] == before["QLD"]  # 비대상 종목 불변
        assert after["SOXL"]["T"] == 6.0 and after["SOXL"] != before["SOXL"]
        # 성공 종목의 변경이 다른 종목의 원장 필드로 새지 않았다
        assert after["SOXL"].get("last_updated") != before["TQQQ"].get("last_updated")


class TestVerifyRunNoHolding:
    def _run(self, monkeypatch, tmp_path, get_balance):
        logs = tmp_path / "logs"
        logs.mkdir()
        (logs / "run-20260101-000000-mode=LIVE.log").write_text("[launcher] exit=0\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            verify_run,
            "MeritzBroker",
            lambda *a, **k: types.SimpleNamespace(
                get_balance=get_balance,
                get_order_history=lambda sym, exch, days=5: [],
            ),
        )
        monkeypatch.setattr(
            verify_run,
            "load_state",
            lambda sym: {"T": 0.0, "net_invested": 0.0,
                         "net_invested_status": "valid", "orders_meta": {}},
        )
        monkeypatch.setattr(sys, "argv", ["verify_run.py", "20260101"])
        verify_run.main()

    def test_none_balance_is_zero_holding(self, monkeypatch, tmp_path, capsys):
        with pytest.raises(SystemExit):
            self._run(monkeypatch, tmp_path, lambda sym, exch: None)
        out = capsys.readouterr().out
        assert "TQQQ 매도 합계 0주 ≤ 보유 0주" in out
        assert "SOXL 매도 합계 0주 ≤ 보유 0주" in out

    def test_balance_failure_is_not_zero_holding(self, monkeypatch, tmp_path):
        def fail(sym, exch):
            raise TimeoutError("timeout")

        with pytest.raises(TimeoutError):
            self._run(monkeypatch, tmp_path, fail)


class TestPreflightFirstRun:
    """LIVE preflight 부트스트랩 조건: 확인된 0주 + 이력 0건만 허용."""

    def test_confirmed_zero_and_no_fills_allowed(self):
        import trading_bot
        assert trading_bot._is_confirmed_first_run(0, 0) is True

    def test_unconfirmed_quantity_blocked(self):
        import trading_bot
        assert trading_bot._is_confirmed_first_run(None, 0) is False

    def test_holding_or_fills_blocked(self):
        import trading_bot
        assert trading_bot._is_confirmed_first_run(5, 0) is False
        assert trading_bot._is_confirmed_first_run(0, 1) is False


def test_reconcile_only_는_fence_가_남은_종목을_저장하지_않는다(repair, monkeypatch):
    real_load = trading_bot.load_state

    def load(symbol):
        state = real_load(symbol)
        if symbol == "TQQQ":
            state["pending_order_intent"] = {"submitted_session": "2026-10-23"}
        return state

    monkeypatch.setattr(trading_bot, "load_state", load)
    repair["impl"]({"SOXL": _ok(6.0)})
    repair["broker"].get_balance.side_effect = [None]
    with pytest.raises(SystemExit):
        trading_bot._reverse_reconcile_only()
    assert state_mod.load_state("TQQQ")["T"] == repair["original"]["TQQQ"]["T"]
    assert state_mod.load_state("SOXL")["T"] == 6.0
