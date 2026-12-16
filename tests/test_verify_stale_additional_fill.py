"""VERIFY 오탐: 이전 세션에서 이미 반영된 체결이 워터마크 위에 남아 '새 체결'로 집계되던 문제.

배경(NHPlug Demo run 49638210261): 추가매수(T 불변) 체결은 `last_processed_ordno` 를 정상매수
odno 로 남겨 워터마크 위에 있는 것처럼 보였고, VERIFY 가 오늘 승인 계획에 속하지 않는 체결로
판정해 실패시켰습니다. 처리 마커가 체결수량·금액을 모두 덮는 등록 주문만 제외합니다.
"""
import sys
from pathlib import Path

import pytest

_repo_root = Path(__file__).resolve().parents[1]
for _p in (_repo_root, _repo_root / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import pipeline  # noqa: E402

WATERMARK = "2026-12-14T19:10:00+00:00"


def _row(odno, qty, amount, dt=WATERMARK, side="매수", ord_dt=None):
    return {
        "odno": odno, "ord_datetime_utc": dt, "ord_dt": ord_dt or dt[:10].replace("-", ""), "ft_ccld_qty": str(qty),
        "ft_ccld_amt3": str(amount), "sll_buy_dvsn_cd_name": side, "ft_ord_qty": str(qty),
    }


def _meta(qty, amount, **extra):
    meta = {
        "side": "BUY", "total_qty": 5, "t_target": 0.0, "is_additional": True,
        "processed_filled_qty": qty, "processed_filled_amount": amount,
        "fill_marker_version": 1, "submitted_session": "2026-12-14",
    }
    meta.update(extra)
    return meta


def _state(**metas):
    return {"last_updated": WATERMARK, "last_processed_ordno": "100", "orders_meta": dict(metas)}


# 워터마크와 같은 시각이고 odno 가 last_processed_ordno 보다 큼 → 예전에는 '새 체결'
STALE = _row("200", 3, 30.0)


def test_applied_additional_fill_above_watermark_is_not_new():
    assert pipeline._history_new_fill_odnos(_state(**{"200": _meta(3, 30.0)}), [STALE]) == set()


@pytest.mark.parametrize("meta, reason", [
    (None, "미등록 체결"),
    (_meta(2, 20.0), "추가 부분체결(수량 증가)"),
    (_meta(3, 25.0), "금액 정정(누적금액이 반영분보다 큼)"),
    (_meta(0, 0.0), "아직 반영되지 않은 신규 등록"),
    (_meta("x", 30.0), "마커 수량 무효"),
    (_meta(True, 30.0), "마커 수량 bool"),
    (_meta(-1, 30.0), "마커 수량 음수"),
    (_meta(3.5, 30.0), "마커 수량 소수"),
    (_meta(3, None), "금액 마커 None"),
    (_meta(3, "x"), "금액 마커 무효"),
    (_meta(3, float("nan")), "금액 마커 NaN"),
    (_meta(3, True), "금액 마커 bool"),
    (_meta(3, 30.0, reverse_action="sell"), "리버스 주문은 별도 관리"),
])
def test_everything_else_stays_new(meta, reason):
    state = _state(**({"200": meta} if meta is not None else {}))
    assert "200" in pipeline._history_new_fill_odnos(state, [STALE]), reason


@pytest.mark.parametrize("override, reason", [
    ({"submitted_session": ""}, "제출 세션 누락(레거시 메타)"),
    ({"submitted_session": "garbage"}, "제출 세션 형식 이상"),
    ({"submitted_session": "2026-12-15"}, "제출 세션이 행과 다름"),
])
def test_session_must_be_explicit_and_equal(override, reason):
    state = _state(**{"200": _meta(3, 30.0, **override)})
    assert "200" in pipeline._history_new_fill_odnos(state, [STALE]), reason


def test_reused_odno_on_another_day_with_smaller_fill_is_new():
    """번호가 재사용돼 다음 날 같은 번호로 더 작은 체결이 오면 이전 반영분으로 가리면 안 됩니다."""
    other_day = _row("200", 1, 10.0, dt="2026-12-15T19:10:00+00:00")
    new = pipeline._history_new_fill_odnos(_state(**{"200": _meta(3, 30.0)}), [other_day])
    assert "200" in new


def test_missing_amount_marker_stays_new():
    meta = _meta(3, 30.0)
    del meta["processed_filled_amount"]
    assert "200" in pipeline._history_new_fill_odnos(_state(**{"200": meta}), [STALE])


def test_unconfirmed_fill_amount_stays_new():
    row = _row("200", 3, 0)  # 금액 미확정
    assert "200" in pipeline._history_new_fill_odnos(_state(**{"200": _meta(3, 30.0)}), [row])


@pytest.mark.parametrize("qty, amount, reason", [
    (3, 29.0, "누적금액 감소"),
    (2, 30.0, "누적수량 감소"),
    (3, 30.02, "금액 허용오차 초과 증가"),
    (4, 30.0, "수량 증가"),
    ("3.5", 30.0, "비정수 체결수량"),
    ("abc", 30.0, "해석 불가 체결수량"),
    ("nan", 30.0, "NaN 체결수량"),
    ("inf", 30.0, "무한 체결수량"),
    (3, "inf", "무한 체결금액"),
])
def test_only_exact_match_is_never_applied_otherwise(qty, amount, reason):
    """반영분과 일치하지 않는 행은 어떤 경우에도 '반영됨'으로 가려지지 않습니다."""
    row = dict(STALE, ft_ccld_qty=str(qty), ft_ccld_amt3=str(amount))
    assert not pipeline._fill_already_applied(_state(**{"200": _meta(3, 30.0)}), "200", row), reason


@pytest.mark.parametrize("qty, amount, reason", [
    (3, 29.0, "누적금액 감소"),
    (2, 30.0, "누적수량 감소"),
    (3, 30.02, "금액 허용오차 초과 증가"),
    (4, 30.0, "수량 증가"),
    ("3.5", 30.0, "비정수 체결수량(절삭 금지)"),
    (3, "inf", "무한 체결금액"),
])
def test_mismatched_fill_stays_new(qty, amount, reason):
    row = dict(STALE, ft_ccld_qty=str(qty), ft_ccld_amt3=str(amount))
    assert "200" in pipeline._history_new_fill_odnos(_state(**{"200": _meta(3, 30.0)}), [row]), reason


@pytest.mark.parametrize("qty", ["abc", "nan", "-3"])
def test_unparseable_quantity_is_skipped_as_before(qty):
    """해석 불가·비양수 수량은 기존대로 체결 0 으로 보아 집계하지 않습니다(반영 제외와 무관)."""
    row = dict(STALE, ft_ccld_qty=qty)
    assert pipeline._history_new_fill_odnos(_state(**{"200": _meta(3, 30.0)}), [row]) == set()


def test_infinite_quantity_fails_closed_as_before():
    """무한 수량은 기존대로 예외로 VERIFY 를 중단합니다(통과로 가려지지 않음)."""
    row = dict(STALE, ft_ccld_qty="inf")
    with pytest.raises(OverflowError):
        pipeline._history_new_fill_odnos(_state(**{"200": _meta(3, 30.0)}), [row])


def test_amount_within_tolerance_is_applied():
    row = dict(STALE, ft_ccld_amt3="30.005")
    assert pipeline._history_new_fill_odnos(_state(**{"200": _meta(3, 30.0)}), [row]) == set()


def test_todays_fill_and_unregistered_manual_fill_are_both_reported():
    state = _state(**{"200": _meta(3, 30.0), "300": _meta(0, 0.0)})
    rows = [STALE, _row("300", 4, 40.0, dt="2026-12-15T19:10:00+00:00"),
            _row("999", 1, 10.0, dt="2026-12-15T19:10:00+00:00")]
    assert pipeline._history_new_fill_odnos(state, rows) == {"300", "999"}


def test_other_row_of_same_odno_does_not_hide_a_new_fill():
    """같은 번호의 다른 행(재사용 번호)이 있으면 이 행은 반영분과 같다고 단정하지 않습니다."""
    later = _row("200", 5, 50.0, dt="2026-12-15T19:10:00+00:00")
    new = pipeline._history_new_fill_odnos(_state(**{"200": _meta(3, 30.0)}), [STALE, later])
    assert "200" in new


# ── 실제 assert_reconciliation_current 호출 ─────────────────────

import trading_bot  # noqa: E402
from broker.base import Balance  # noqa: E402


def _full_state():
    return {
        "T": 2.0, "net_invested": 510.36, "last_updated": WATERMARK, "last_processed_ordno": "100",
        "cycle_start_date": "2026-12-01", "effective_seed": 5000.0, "net_invested_status": "valid",
        "state_version": "v2", "position_qty": 5,
        "orders_meta": {
            # 전 세션 추가매수: 반영 완료, odno 가 워터마크 odno 보다 큼
            "200": _meta(3, 30.0),
            # 오늘 승인 계획의 정상매수 (등록 직후, 미반영)
            "300": {
                "side": "BUY", "total_qty": 4, "t_target": 0.5, "is_additional": False,
                "processed_filled_qty": 0, "processed_filled_amount": 0.0, "fill_marker_version": 1,
                "plan_id": "P1", "plan_order_index": 1, "submitted_session": "2026-12-15",
            },
        },
    }


TODAY = "2026-12-15T19:10:00+00:00"


def _check(rows, held=9, allowed=("300",)):
    pipeline.assert_reconciliation_current(
        "SOXL", _full_state(), rows, Balance(quantity=held, avg_price=10.0),
        allowed_fill_odnos=set(allowed),
    )


def test_real_check_passes_for_applied_stale_fill_plus_todays_plan_fill():
    _check([STALE, _row("300", 4, 40.0, dt=TODAY)])


def test_real_check_still_rejects_unregistered_fill():
    with pytest.raises(trading_bot.SymbolScopedError):
        _check([STALE, _row("300", 4, 40.0, dt=TODAY), _row("999", 2, 20.0, dt=TODAY)], held=11)


def test_real_check_rejects_stale_fill_that_grew():
    grown = _row("200", 5, 50.0)  # 반영분(3주·$30)보다 커짐 = 추가 부분체결
    with pytest.raises(trading_bot.SymbolScopedError):
        _check([grown, _row("300", 4, 40.0, dt=TODAY)])


def test_real_check_rejects_stale_fill_with_unconfirmed_amount():
    with pytest.raises(trading_bot.SymbolScopedError):
        _check([_row("200", 3, 0), _row("300", 4, 40.0, dt=TODAY)])
