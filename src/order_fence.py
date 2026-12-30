"""주문 fence 해제 판정.

fence(`pending_order_intent` / `pending_order_batch`)는 "접수됐는지 모르는 주문이 있을 수 있다"는 표식입니다.
자동 해제는 아래를 **전부** 확인한 경우에만 허용하고, 하나라도 확인할 수 없으면 HOLD 합니다.
  1. 주문 대상 세션이 확정되고, 정산 대상에 포함되며, 애프터아워까지 끝남
  2. 주문 이력 조회가 완전함 (브로커 어댑터가 명시)
  3. fence 이후의 미체결 주문이 없음이 확인됨
  4. fence 이후의 체결 중 봇이 등록하지 않은 주문이 없음
  5. 이력 순수량 == 실잔고
판정만 합니다 (브로커 호출·state 변경 없음).
"""
import math
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from broker.base import QTY_UNVERIFIED, FenceEvidence
from broker.market_utils import (
    resolve_real_kst_from_ord,
    us_session_after_hours_end,
    us_session_on_or_after,
)
from state import _order_us_session_date

# (state 키, 기록 안의 접수 세션 키)
_FENCE_RECORDS = (
    ("pending_order_intent", "submitted_session"),
    ("pending_order_batch", "session"),
)


def has_fence(state):
    return any(state.get(key) for key, _ in _FENCE_RECORDS)


def _parse_session(value):
    """"YYYY-MM-DD" 면 그대로, 아니면 None."""
    try:
        text = str(value)
        return text if date.fromisoformat(text).isoformat() == text else None
    except ValueError:
        return None


def fence_sessions(state):
    """(가장 이른 접수/대상 세션, 가장 늦은 대상 세션) — 확정할 수 없으면 None.

    `target_session` 이 없는 기존 fence 는 접수 세션 이상의 첫 XNYS 세션을 대상으로 봅니다.
    """
    starts, targets = [], []
    for key, session_key in _FENCE_RECORDS:
        record = state.get(key)
        if not record:
            continue
        if not isinstance(record, dict):
            return None
        submitted = _parse_session(record.get(session_key))
        if submitted is None:
            return None
        if "target_session" in record:
            target = _parse_session(record["target_session"])
            if target is None or us_session_on_or_after(target) != target:
                return None
        else:
            target = us_session_on_or_after(submitted)
            if target is None:
                return None
        starts.append(min(submitted, target))
        targets.append(target)
    if not starts:
        return None
    return min(starts), max(targets)


def history_days_for_fence(state, history_days, today):
    """fence 세션까지 덮도록 이력 조회 일수를 늘립니다."""
    sessions = fence_sessions(state)
    if not sessions:
        return history_days
    return max(history_days, (today - date.fromisoformat(sessions[0])).days + 5)


def collect_fence_evidence(broker, symbol, exchange, days, since, verbose=False):
    """브로커의 fence 근거를 가져옵니다. 지원하지 않는 객체는 "확인 불가" 근거가 됩니다."""
    fetch = getattr(broker, "get_fence_evidence", None)
    if callable(fetch):
        return fetch(symbol, exchange, days=days, since=since, verbose=verbose)
    rows = broker.get_order_history(symbol, exchange, days=days, verbose=verbose)
    return FenceEvidence(rows=rows, reason="브로커가 fence 근거 조회를 지원하지 않음")


def _filled_qty(row):
    """누적 체결수량. 읽을 수 없으면 None (0 으로 대체하지 않습니다)."""
    try:
        qty = float(str(row["ft_ccld_qty"]).replace(",", ""))
    except (KeyError, TypeError, ValueError):
        return None
    return qty if math.isfinite(qty) and qty >= 0 else None


def _fill_time(row):
    """체결 행의 시각(timezone 있음). 없거나 유효하지 않으면 None (00:00 으로 채우지 않습니다).

    Toss 처럼 `ord_dt` 가 KST 일자인 행은 `ord_datetime_utc` 를 그대로 써 소수 초를 보존합니다.
    KIS/키움 계열은 `ord_datetime_utc` 가 KST 자정을 넘기면 순서가 뒤집히므로 실제 시각을 복원합니다.
    """
    try:
        stamp = datetime.fromisoformat(str(row.get("ord_datetime_utc")))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    if row.get("_ord_dt_is_kst_date"):
        return stamp
    ord_tmd = str(row.get("ord_tmd", ""))
    if not re.fullmatch(r"\d{6}", ord_tmd):
        return None
    return resolve_real_kst_from_ord(str(row.get("ord_dt", "")), ord_tmd)


def _row_session(row):
    ymd = _order_us_session_date(row)
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}" if ymd else None


def _is_registered_fill(state, odno, session):
    """체결이 봇이 등록한 **그 주문**인지. 주문번호는 재사용될 수 있어 세션까지 맞아야 합니다."""
    meta = (state.get("orders_meta") or {}).get(odno)
    if not isinstance(meta, dict):
        return False
    target = _parse_session(meta.get("target_session"))
    if target is None:
        submitted = _parse_session(meta.get("submitted_session"))
        target = us_session_on_or_after(submitted) if submitted else None
    return target == session


def _history_net_qty(rows, cycle_start_date):
    """체결을 시간순으로 더한 순수량. 이력만으로 설명되지 않으면 None.

    `compute_position_from_history()`(FIFO) 는 짝이 없는 매도를 버리므로, 앞 매수가 빠진 이력도 잔고와
    맞아 보일 수 있습니다. 여기서는 보유가 음수가 되는 순간이 있으면 확인 불가로 봅니다.
    """
    ymd = str(cycle_start_date or "").replace("-", "")
    fills = [
        row for row in rows
        if _filled_qty(row) and (not ymd or str(row.get("ord_dt", "")) >= ymd)
    ]
    keys = [_fill_time(row) for row in fills]
    if None in keys:
        return None
    net = 0.0
    for _, row in sorted(zip(keys, fills), key=lambda pair: (pair[0], str(pair[1].get("odno", "")))):
        sign = {"매수": 1, "매도": -1}.get(row.get("sll_buy_dvsn_cd_name"))
        if sign is None:
            return None
        net += sign * _filled_qty(row)
        if net < 0:
            return None
    return net


def evaluate_fence(state, evidence, live_qty, settled_session, now):
    """fence 를 해제해도 되는지 판정합니다.

    Parameters:
        state: fence 가 남아 있는 종목 state.
        evidence: `FenceEvidence` — 실행 세션 체결을 잘라내기 **전**의 이력.
        live_qty: 실잔고 수량 (조회 실패면 None).
        settled_session: 이번 정산 대상 세션 "YYYY-MM-DD".
        now: 기준 시각 (timezone 있는 datetime).

    Returns:
        str: 해제 가능하면 "", 아니면 HOLD 사유 코드.
    """
    sessions = fence_sessions(state)
    if not sessions:
        return "target_session_unknown"
    start, target = sessions
    today = now.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    if start >= today or target > settled_session or not us_session_after_hours_end(target, now):
        return "target_session_open"
    if live_qty is None:
        return "balance_unknown"
    if not evidence.history_complete:
        return "history_incomplete"
    if not evidence.open_verified:
        return "open_unverifiable"

    # 대상 세션 이전의 당일 주문은 이미 만료됐으므로 fence 이후 것만 봅니다.
    for row in evidence.open_rows:
        session = _row_session(row)
        if session is None or session >= start:
            return "open_order"

    for row in evidence.rows:
        if row.get(QTY_UNVERIFIED):
            session = _row_session(row)
            if session is None or session >= start:
                return "fill_unreadable"
        qty = _filled_qty(row)
        if qty is None:
            return "fill_unreadable"
        if qty == 0:
            continue
        session = _row_session(row)
        if session is None or _fill_time(row) is None:
            return "fill_unreadable"
        if session >= start and not _is_registered_fill(state, str(row.get("odno") or ""), session):
            return "unregistered_fill"

    if _history_net_qty(evidence.rows, state.get("cycle_start_date", "")) != float(live_qty):
        return "qty_mismatch"
    return ""
