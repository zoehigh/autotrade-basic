"""state 를 확인할 수 없을 때(파일 없음·종목 기록 없음·손상) LIVE SETTLE 의 첫 실행 부트스트랩 회귀 테스트.

정상 SKIP 은 봇을 실행하지 않으므로 state 누락을 그날 드러내지 않고, **다음 실행의 SETTLE**
이 브로커 보유·체결 이력으로 판정합니다 (`pipeline._settle_positions` 의 "첫 실행 부트스트랩").
신규 계좌와 기존 state 유실을 구분할 근거는 이 브로커 조회뿐이므로 현재 동작을 고정합니다.
정책 자체는 바꾸지 않습니다 (보유 0·체결 0 인 유실 state 도 신규로 보는 한계는 후속 과제).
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

import pipeline  # noqa: E402
import state as state_module  # noqa: E402
import trading_bot  # noqa: E402
from broker.base import ReadOnlyBroker  # noqa: E402

from test_pipeline_phases import _make_broker, _symbol_config, io  # noqa: E402,F401

# 시장 시계 고정: test_pipeline_phases 와 같은 2026-10-26 05:30 ET (정산 대상 2026-10-23).
pytestmark = [
    pytest.mark.usefixtures("pinned_market_clock"),
    pytest.mark.market_clock("2026-10-26T09:30:00+00:00"),
]


@pytest.fixture(autouse=True)
def _non_kiwoom_namespace(monkeypatch):
    """실행 환경(BROKER)과 무관하게 일반 브로커 경로를 고정합니다.

    Kiwoom Demo 는 정기 경로가 state 를 만들지 않아 부트스트랩이 항상 차단되므로(수동 전환 절차)
    이 파일이 고정하는 '보유·체결 0 이면 T=0 시작' 계약의 대상이 아닙니다.
    """
    import config

    monkeypatch.setattr(config, "BROKER", "kis", raising=False)
    monkeypatch.setattr(config, "BROKER_MODE", "demo", raising=False)


def _filled_buy():
    return {
        "odno": "B1",
        "ord_dt": "20261022",
        "ord_tmd": "040000",
        "ord_datetime_utc": "2026-10-22T19:00:00+00:00",
        "sll_buy_dvsn_cd_name": "매수",
        "ft_ccld_qty": "10",
        "ft_ccld_amt3": "500",
        "ft_ccld_unpr3": "50",
        "nccs_qty": "0",
        "prcs_stat_name": "체결",
    }


def _unavailable_state(kind):
    """실제 `state.load_state()` 가 돌려주는 state 를 만듭니다 (파일은 conftest 가 격리)."""
    path = Path(state_module._STATE_FILE)
    if kind == "missing":
        assert not path.exists()
    elif kind == "symbol_missing":
        path.write_text(json.dumps({"SOXL": {"T": 1.0}}), encoding="utf-8")
    elif kind == "corrupt":
        path.write_text("{broken", encoding="utf-8")
    loaded = state_module.load_state("TQQQ")
    assert loaded["_state_unavailable"] == kind
    assert loaded["T"] == 0.0
    return loaded


def _settle(io, loaded, broker):
    io["load"]("TQQQ", loaded)
    return pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config())


@pytest.mark.parametrize("kind", ["missing", "symbol_missing"])
def test_no_position_and_no_fills_bootstraps_as_first_run(io, capsys, kind):
    if (os.getenv("BROKER", "").lower(), os.getenv("BROKER_MODE", "").lower()) == ("kiwoom", "demo"):
        pytest.skip("Kiwoom Demo 는 정기 경로에서 첫 실행 부트스트랩을 하지 않습니다 (수동 전환 절차)")
    settled = _settle(io, _unavailable_state(kind), _make_broker(balance_qty=0, history=[]))

    assert settled.halt_reason is None
    assert settled.state["T"] == 0.0
    assert "[초기 부트스트랩] TQQQ 첫 실행 → T=0 LIVE 허용" in capsys.readouterr().out
    assert len(io["saved"]) == 1, "첫 실행 정산은 T=0 state 를 1회 저장합니다"


@pytest.mark.parametrize("kind", ["missing", "symbol_missing", "corrupt"])
@pytest.mark.parametrize(
    "balance_qty,history",
    [(10, []), (0, [_filled_buy()])],
    ids=["position", "fills"],
)
def test_position_or_fills_without_state_blocks_live(io, kind, balance_qty, history):
    """보유가 있거나 체결 이력이 있으면 유실 가능성이 있으므로 T=0 으로 시작하지 않습니다."""
    with pytest.raises(RuntimeError, match="상태 파일을 확인할 수 없어 LIVE 주문을 중단"):
        _settle(io, _unavailable_state(kind), _make_broker(balance_qty=balance_qty, history=history))
    assert io["saved"] == []


@pytest.mark.parametrize("kind", ["missing", "symbol_missing", "corrupt"])
@pytest.mark.parametrize(
    "failing,halt_reason",
    [("get_balance", "balance_unavailable"), ("get_order_history", "history_unavailable")],
)
def test_broker_query_failure_holds_without_bootstrap(io, capsys, kind, failing, halt_reason):
    """보유·이력을 확인하지 못하면 첫 실행으로 판단하지 않고 저장 없이 보류합니다."""
    broker = _make_broker(balance_qty=0, history=[])
    getattr(broker, failing).side_effect = TimeoutError("timeout")

    settled = _settle(io, _unavailable_state(kind), broker)

    assert settled.halt_reason == halt_reason
    assert io["saved"] == []
    assert "[초기 부트스트랩]" not in capsys.readouterr().out


def test_settle_phase_counts_blocked_bootstrap_as_failure(io, monkeypatch):
    """Actions 의 RUN_PHASE=SETTLE 경로: 차단된 부트스트랩은 실패로 집계돼 job 이 실패합니다."""
    io["load"]("TQQQ", _unavailable_state("missing"))
    monkeypatch.setattr(trading_bot, "SYMBOLS", [_symbol_config()])
    monkeypatch.setattr(trading_bot, "_notify_settlement_report", lambda entries: None)

    failures = trading_bot._dispatch_pipeline_phase("SETTLE", _make_broker(balance_qty=10, history=[]))

    assert failures == 1
    assert io["saved"] == []
