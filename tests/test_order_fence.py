"""주문 fence 해제 판정 — 확인할 수 없으면 HOLD (저장·주문 없음).

브로커 호출은 전부 mock 입니다 (네트워크 없음).
"""
import sys
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_repo_root = Path(__file__).resolve().parents[1]
for _p in (_repo_root, _repo_root / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import pipeline
import pipeline_execute
import trading_bot
from broker.base import (
    Balance,
    BrokerError,
    DryBroker,
    FenceEvidence,
    OrderResult,
    ReadOnlyBroker,
)
from order_fence import collect_fence_evidence, evaluate_fence, fence_sessions
from test_pipeline_phases import (  # noqa: F401
    _approve,
    _base_state,
    _fixed_now,
    _make_broker,
    _symbol_config,
    io,
)

pytestmark = [
    pytest.mark.usefixtures("pinned_market_clock"),
    pytest.mark.market_clock("2026-10-26T09:30:00+00:00"),
]

NOW = datetime(2026, 10, 26, 9, 30, tzinfo=timezone.utc)  # 월요일 프리장, 직전 마감은 10-23(금)
SETTLED = "2026-10-23"


def _row(odno="1001", qty="10", ymd="20261023", side="매수", nccs="0"):
    return {
        "ord_dt": ymd,
        "ord_tmd": "100000",
        "ord_datetime_utc": f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}T14:00:00+00:00",
        "sll_buy_dvsn_cd_name": side,
        "ft_ord_qty": qty,
        "ft_ccld_qty": qty,
        "ft_ccld_unpr3": "50",
        "ft_ccld_amt3": str(float(qty) * 50),
        "nccs_qty": nccs,
        "odno": odno,
    }


def _intent(submitted="2026-10-23", **extra):
    return {"symbol": "TQQQ", "side": "BUY", "quantity": 1, "submitted_session": submitted, **extra}


def _fenced(**overrides):
    """첫 주문(1001)은 등록·체결, 다음 주문의 접수 여부를 모르는 상태."""
    state = {
        "cycle_start_date": "",
        "orders_meta": {"1001": {"submitted_session": "2026-10-23"}},
        "pending_order_intent": _intent(),
        "pending_order_batch": {"session": "2026-10-23", "orders": []},
    }
    state.update(overrides)
    return state


def _evidence(rows=None, **overrides):
    values = {"rows": [_row()] if rows is None else rows, "history_complete": True, "open_verified": True}
    values.update(overrides)
    return FenceEvidence(**values)


def _judge(state=None, evidence=None, live_qty=10, settled=SETTLED, now=NOW):
    return evaluate_fence(state or _fenced(), evidence or _evidence(), live_qty, settled, now)


# ── 판정 ──────────────────────────────────────────────────────────


def test_모두_확인되면_해제():
    assert _judge() == ""


@pytest.mark.parametrize(
    "kwargs, code",
    [
        ({"settled": "2026-10-22"}, "target_session_open"),
        # 대상 세션 당일 (애프터아워 종료 뒤라도 접수일 == 오늘이면 유지)
        ({"now": datetime(2026, 10, 24, 1, 0, tzinfo=timezone.utc)}, "target_session_open"),
        ({"live_qty": None}, "balance_unknown"),
        ({"live_qty": 11}, "qty_mismatch"),
        ({"evidence": _evidence(history_complete=False)}, "history_incomplete"),
        ({"evidence": _evidence(open_verified=False)}, "open_unverifiable"),
        ({"evidence": _evidence(open_rows=[_row(nccs="1")])}, "open_order"),
        ({"evidence": _evidence(open_rows=[{"nccs_qty": "1", "odno": "9"}])}, "open_order"),
        ({"evidence": _evidence([_row(), _row("9999", "1")]), "live_qty": 11}, "unregistered_fill"),
        ({"evidence": _evidence([_row(), _row("9999", "1", side="매도")]), "live_qty": 9}, "unregistered_fill"),
        ({"evidence": _evidence([_row(), _row("", "1")]), "live_qty": 11}, "unregistered_fill"),
        ({"evidence": _evidence([{**_row(), "ft_ccld_qty": ""}])}, "fill_unreadable"),
        ({"evidence": _evidence([{**_row(), "ft_ccld_qty": "nan"}])}, "fill_unreadable"),
        ({"evidence": _evidence([{"ft_ccld_qty": "1", "odno": "1001"}])}, "fill_unreadable"),
        ({"evidence": _evidence([{**_row(), "_qty_unverified": True}])}, "fill_unreadable"),
    ],
)
def test_하나라도_확인할_수_없으면_HOLD(kwargs, code):
    assert _judge(**kwargs) == code


def test_추가매수_불명_주문이_체결됐으면_수량이_맞아도_HOLD():
    state = _fenced(pending_order_intent=_intent(is_additional=True, t_target=0.0))
    evidence = _evidence([_row(), _row("2002", "1")])
    assert _judge(state, evidence, live_qty=11) == "unregistered_fill"


def test_이전_세션의_미체결_잔량과_미등록_체결은_막지_않는다():
    old = _row("0001", "3", ymd="20261001", nccs="2")
    evidence = _evidence([old, _row()], open_rows=[old])
    assert _judge(evidence=evidence, live_qty=13) == ""


@pytest.mark.parametrize(
    "intent",
    [
        {"symbol": "TQQQ"},
        _intent("2026/10/23"),
        _intent(target_session=""),
        _intent(target_session="2026-10-24"),  # 토요일 — 세션이 아님
    ],
)
def test_대상_세션을_확정할_수_없으면_HOLD(intent):
    state = _fenced(pending_order_intent=intent, pending_order_batch=None)
    assert _judge(state) == "target_session_unknown"


def test_기존_fence_는_접수일_이후_첫_세션을_대상으로_한다():
    # 일요일(10-25) 저녁에 접수된 기존 fence → 대상은 월요일(10-26)
    state = _fenced(pending_order_intent=_intent("2026-10-25"), pending_order_batch=None)
    assert fence_sessions(state) == ("2026-10-25", "2026-10-26")
    assert _judge(state) == "target_session_open"


def test_예약주문은_대상_세션이_끝나야_해제한다():
    intent = _intent("2026-10-23", target_session="2026-10-26")
    state = _fenced(pending_order_intent=intent, pending_order_batch=None)
    assert _judge(state) == "target_session_open"
    later = datetime(2026, 10, 27, 9, 30, tzinfo=timezone.utc)
    assert _judge(state, settled="2026-10-26", now=later) == ""


def test_batch_만_남아도_같은_조건():
    state = _fenced(pending_order_intent=None)
    assert _judge(state) == ""
    assert _judge(state, _evidence([_row(), _row("2002", "1")]), live_qty=11) == "unregistered_fill"


@pytest.mark.parametrize(
    "meta, code",
    [
        ({"submitted_session": "2026-10-23"}, ""),
        ({"target_session": "2026-10-23", "submitted_session": "2026-10-22"}, ""),
        ({"submitted_session": "2026-10-16"}, "unregistered_fill"),  # 같은 번호의 이전 주문
        ({}, "unregistered_fill"),                                   # 세션을 대조할 수 없음
    ],
)
def test_주문번호가_같아도_세션이_다르면_등록된_주문이_아니다(meta, code):
    assert _judge(_fenced(orders_meta={"1001": meta})) == code


@pytest.mark.parametrize(
    "rows, live",
    [
        # 앞 매수 5주가 조회 구간에서 빠짐: FIFO 는 매도를 버려 10 주로 계산하지만 부호합은 5 주
        ([_row("1001", "5", "20261020", side="매도"), _row("1001", "10")], 10),
        ([_row("1001", "5", "20261020", side="매도")], 0),
        ([{**_row(), "sll_buy_dvsn_cd_name": ""}], 10),
    ],
)
def test_이력만으로_설명되지_않는_수량은_HOLD(rows, live):
    state = _fenced(orders_meta={"1001": {"submitted_session": "2026-10-23"}})
    old_sessions = [{**row, "odno": "old"} if row["ord_dt"] < "20261023" else row for row in rows]
    assert _judge(state, _evidence(old_sessions), live_qty=live) == "qty_mismatch"


def test_매수_뒤_매도는_순수량으로_대조한다():
    rows = [_row("old", "10", "20261020"), _row("old2", "4", "20261021", side="매도")]
    assert _judge(evidence=_evidence(rows), live_qty=6) == ""


def test_KST_자정을_넘긴_매수_매도는_실제_순서로_더한다():
    """ord_dt=미국 영업일, ord_tmd=KST: 23:00 매수 뒤 01:00 매도는 문자열로는 뒤집혀 보입니다."""
    buy = {**_row("old", "10", "20261020"), "ord_tmd": "230000", "ord_datetime_utc": "2026-10-20T14:00:00+00:00"}
    sell = {**_row("old2", "4", "20261020", side="매도"), "ord_tmd": "010000",
            "ord_datetime_utc": "2026-10-19T16:00:00+00:00"}
    assert _judge(evidence=_evidence([sell, buy]), live_qty=6) == ""


@pytest.mark.parametrize(
    "broken",
    [
        {"ord_tmd": "", "ord_datetime_utc": None},          # 체결 시각 없음
        {"ord_tmd": ""},
        {"ord_tmd": "256100"},                              # 존재하지 않는 시각
        {"ord_tmd": "93000"},
        {"ord_datetime_utc": None},
        {"ord_datetime_utc": "not-a-time"},
        {"ord_datetime_utc": "2026-10-23T14:00:00"},        # 시간대 없음
        {"_ord_dt_is_kst_date": True, "ord_datetime_utc": None},
    ],
)
def test_체결_시각이_없거나_유효하지_않으면_HOLD(broken):
    state = _fenced(orders_meta={"1001": {"submitted_session": "2026-10-23"}})
    assert _judge(state, _evidence([_row()]), live_qty=10) == ""
    assert _judge(state, _evidence([{**_row(), **broken}]), live_qty=10) == "fill_unreadable"


def test_KST_일자_이력은_소수_초까지_순서를_구분한다():
    """Toss: 같은 초의 매수 뒤 매도. 주문번호 순으로는 매도가 앞섭니다."""
    def toss(odno, qty, fraction, side):
        return {**_row(odno, qty, "20261020", side=side), "_ord_dt_is_kst_date": True,
                "ord_datetime_utc": f"2026-10-20T14:00:00.{fraction}+00:00"}

    rows = [toss("a-sell", "4", "900000", "매도"), toss("b-buy", "10", "100000", "매수")]
    assert _judge(evidence=_evidence(rows), live_qty=6) == ""


# ── 기본값·래퍼 ───────────────────────────────────────────────────


def test_지원하지_않는_브로커는_확인_불가():
    from broker.base import Broker

    broker = MagicMock()
    broker.get_order_history.return_value = [_row()]
    evidence = Broker.get_fence_evidence(broker, "TQQQ", "NAS", days=30)
    assert (evidence.history_complete, evidence.open_verified) == (False, False)

    plain = type("Plain", (), {"get_order_history": lambda self, *a, **k: [_row()]})()
    evidence = collect_fence_evidence(plain, "TQQQ", "NAS", 30, "2026-10-23")
    assert (evidence.history_complete, evidence.open_verified) == (False, False)


@pytest.mark.parametrize("wrapper", [DryBroker, ReadOnlyBroker])
def test_래퍼는_근거를_그대로_전달(wrapper):
    real = MagicMock()
    real.get_fence_evidence.return_value = _evidence()
    result = wrapper(real).get_fence_evidence("TQQQ", "NAS", days=40, since="2026-10-23")
    assert result is real.get_fence_evidence.return_value
    real.get_fence_evidence.assert_called_once_with(
        "TQQQ", "NAS", days=40, since="2026-10-23", verbose=False
    )


# ── SETTLE 연결: 저장 전 차단 ─────────────────────────────────────


def _settle_broker(evidence, balance_qty=10):
    broker = _make_broker(balance_qty=balance_qty, history=list(evidence.rows))
    broker.get_fence_evidence.return_value = evidence
    return broker


def _fenced_state(**overrides):
    meta = {
        "1001": {
            "side": "BUY", "total_qty": 10, "t_target": 1.0, "is_additional": False,
            "processed_filled_qty": 10, "processed_filled_amount": 500.0, "fill_marker_version": 1,
        }
    }
    values = {
        "T": 1.0, "net_invested": 500.0, "position_qty": 10, "orders_meta": meta,
        "pending_order_intent": _intent(),
        "pending_order_batch": {"session": "2026-10-23", "orders": []},
    }
    values.update(overrides)
    return _base_state(**values)


def _processed_row():
    return _row("1001", "10", ymd="20261019")


@pytest.mark.parametrize(
    "evidence, balance",
    [
        (_evidence([_processed_row()], history_complete=False), 10),
        (_evidence([_processed_row()], open_verified=False), 10),
        (_evidence([_processed_row()], open_rows=[_row(nccs="1")]), 10),
        (_evidence([_processed_row(), _row("2002", "1")]), 11),
        (_evidence([_processed_row()]), 9),
    ],
)
def test_LIVE_HOLD_는_저장도_T_변경도_없다(io, evidence, balance):
    state = _fenced_state()
    io["load"]("TQQQ", deepcopy(state))
    broker = _settle_broker(evidence, balance)

    settled = pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())

    assert settled.halt_reason == "order_fence_unverified"
    assert io["saved"] == []
    assert settled.state["T"] == state["T"]
    assert settled.state["net_invested"] == state["net_invested"]
    assert settled.state["pending_order_intent"] == state["pending_order_intent"]
    assert broker.place_order.call_count == 0
    assert any("fence" in message for message in io["notifications"])


def test_근거가_충분하면_해제하고_1회_저장(io):
    io["load"]("TQQQ", _fenced_state())
    broker = _settle_broker(_evidence([_processed_row()]))

    settled = pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())

    assert settled.halt_reason is None
    assert len(io["saved"]) == 1
    assert io["saved"][0]["pending_order_intent"] is None
    assert io["saved"][0]["pending_order_batch"] is None
    broker.get_order_history.assert_not_called()  # 판정과 정산이 같은 조회를 씁니다


def test_fence_가_없으면_기존_조회_경로(io):
    io["load"]("TQQQ", _fenced_state(pending_order_intent=None, pending_order_batch=None))
    broker = _settle_broker(_evidence([_processed_row()]))

    settled = pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())

    assert settled.halt_reason is None
    broker.get_fence_evidence.assert_not_called()
    broker.get_order_history.assert_called()


def test_DRY_는_경고만_하고_저장하지_않는다(io, monkeypatch, capsys):
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "DRY")
    io["load"]("TQQQ", _fenced_state())
    broker = _settle_broker(_evidence([_processed_row()], open_verified=False))

    settled = pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())

    assert settled.halt_reason is None
    assert io["saved"] == []
    assert "open_unverifiable" in capsys.readouterr().out


def test_근거_조회_실패는_이력_보류(io):
    io["load"]("TQQQ", _fenced_state())
    broker = _settle_broker(_evidence())
    broker.get_fence_evidence.side_effect = BrokerError("이력 연속조회 실패")

    settled = pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())

    assert settled.halt_reason == "history_unavailable"
    assert io["saved"] == []


# ── 주문 시 fence 기록 ─────────────────────────────────────────────


def test_불확실_주문의_fence_에_대상_세션과_계획_정보를_남긴다(io, tmp_path):
    state, plan, path = _approve(tmp_path)
    io["load"]("TQQQ", deepcopy(state))
    broker = _make_broker()
    broker.place_order.side_effect = RuntimeError("read timeout")

    with pytest.raises(trading_bot.SymbolScopedError):
        pipeline_execute.execute_approved_plan(broker, str(path), now=_fixed_now())

    fenced = next(s for s in io["saved"] if s.get("pending_order_intent"))
    for record in (fenced["pending_order_intent"], fenced["pending_order_batch"]):
        assert record["target_session"] == plan.session
        assert record["plan_id"] == plan.plan_id
    for record in (fenced["pending_order_intent"], fenced["pending_order_batch"]["orders"][0]):
        assert (record["t_target"], record["is_additional"], record["plan_order_index"]) == (1.0, False, 1)


def test_접수된_주문_메타에도_대상_세션을_남긴다(io, tmp_path):
    state, plan, path = _approve(tmp_path)
    io["load"]("TQQQ", deepcopy(state))
    broker = _make_broker()
    broker.place_order.return_value = OrderResult("1001", "20261026093000", False)

    pipeline_execute.execute_approved_plan(broker, str(path), now=_fixed_now())

    assert io["saved"][-1]["orders_meta"]["1001"]["target_session"] == plan.session
