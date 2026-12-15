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


def _row(odno, qty, amount, dt=WATERMARK, side="매수"):
    return {
        "odno": odno, "ord_datetime_utc": dt, "ft_ccld_qty": str(qty),
        "ft_ccld_amt3": str(amount), "sll_buy_dvsn_cd_name": side, "ft_ord_qty": str(qty),
    }


def _meta(qty, amount, **extra):
    meta = {
        "side": "BUY", "total_qty": 5, "t_target": 0.0, "is_additional": True,
        "processed_filled_qty": qty, "processed_filled_amount": amount,
        "fill_marker_version": 1,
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


def test_missing_amount_marker_stays_new():
    meta = _meta(3, 30.0)
    del meta["processed_filled_amount"]
    assert "200" in pipeline._history_new_fill_odnos(_state(**{"200": meta}), [STALE])


def test_unconfirmed_fill_amount_stays_new():
    row = _row("200", 3, 0)  # 금액 미확정
    assert "200" in pipeline._history_new_fill_odnos(_state(**{"200": _meta(3, 30.0)}), [row])


def test_amount_lower_than_marker_is_still_applied():
    """누적금액이 반영분보다 작게 돌아와도(역행) 새 체결이 아닙니다 — 정산이 차감하지 않습니다."""
    row = _row("200", 3, 29.0)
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


# ── assert_reconciliation_current 수준 ──────────────────────────


def _full_state(extra_meta=None):
    metas = {
        # 전 세션 추가매수: 이미 반영됨, odno 가 워터마크 odno 보다 큼
        "200": {**_meta(3, 30.0), "submitted_session": "2026-12-14"},
        # 오늘 승인 계획의 정상매수
        "300": {
            "side": "BUY", "total_qty": 4, "t_target": 0.5, "is_additional": False,
            "processed_filled_qty": 0, "processed_filled_amount": 0.0, "fill_marker_version": 1,
            "plan_id": "P1", "plan_order_index": 1, "submitted_session": "2026-12-15",
        },
    }
    metas.update(extra_meta or {})
    return {
        "T": 2.0, "net_invested": 510.36, "last_updated": WATERMARK, "last_processed_ordno": "100",
        "position_qty": None, "orders_meta": metas, "state_version": "v2",
    }


def _history(include_manual=False):
    rows = [STALE, _row("300", 4, 40.0, dt="2026-12-15T19:10:00+00:00")]
    if include_manual:
        rows.append(_row("999", 2, 20.0, dt="2026-12-15T19:10:00+00:00"))
    return rows


def test_verify_passes_when_only_todays_plan_order_and_applied_fill_exist():
    state = _full_state()
    # 워터마크 이전 상태에서 오늘 체결이 반영될 뿐, 전 세션 체결은 이미 반영됨
    allowed = {"300"}
    new = pipeline._history_new_fill_odnos(state, _history())
    assert new - allowed == set()


def test_verify_still_flags_unregistered_fill_next_to_applied_one():
    state = _full_state()
    assert pipeline._history_new_fill_odnos(state, _history(include_manual=True)) - {"300"} == {"999"}
