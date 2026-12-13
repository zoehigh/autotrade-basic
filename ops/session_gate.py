#!/usr/bin/env python3
"""Actions 실행 전 세션 게이트 — 봇을 실행하기 **전에** 주문/정산 가능 여부를 판정합니다.

읽기 전용입니다 (브로커 호출·state 저장 없음). 판정은 봇과 같은 XNYS 캘린더 함수
(`broker.market_utils`)를 씁니다. 표준출력에 `key=value` 줄을 냅니다:

    window=open|closed      주문 대상 세션에 주문할 수 있는지
    session=YYYY-MM-DD      주문 대상 거래일(ET)
    reason=...              판정 사유 (한 줄)
    wait_seconds=N          프리장 개장까지 예상 대기 (closed 면 0)
    settlement_due=true|false   직전 마감 세션의 애프터아워가 끝나 정산할 수 있는지
    settled_session=YYYY-MM-DD  그 직전 마감 세션
    state_hold=...          복원한 state 에 남은 보류 표식 (없으면 빈 값)
    state_status=...        복원한 state 의 존재 여부 (`state_status()` 참고, 표시 전용)
    state_warning=...       state_status 가 ok 가 아닐 때 정상 SKIP 에 붙일 경고 문구 (없으면 빈 값)

캘린더 오류·손상된 state 파일은 **0 이 아닌 종료코드**로 끝냅니다. 판정 불가를
SKIP 으로 바꾸면 장애가 정상으로 숨기 때문입니다.
"""
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from state_path import resolve_state_file  # noqa: E402
from broker.market_utils import (  # noqa: E402
    pre_market_wait_seconds,
    us_order_window,
    us_session_after_hours_end,
    us_session_in_progress,
    us_session_last_closed_date,
)

# SYMBOLS 가 비었을 때 봇(`config._parse_symbols`)이 쓰는 기본 종목입니다.
DEFAULT_SYMBOLS = ("TQQQ", "SOXL")

# 이전 실행이 남긴 보류 — 남아 있으면 "정상 SKIP" 으로 끝내지 않습니다.
HOLD_KEYS = ("pending_order_intent", "pending_order_batch", "balance_mismatch")


def state_hold(state_path, symbols=""):
    """state 파일의 보류 표식을 `SYMBOL:key` 목록 문자열로 돌려줍니다 (읽기 전용).

    파일이 없으면 판단할 대상이 없어 빈 문자열입니다. 파일이 있는데 읽을 수 없으면
    예외를 그대로 올립니다.

    Parameters:
        state_path: `.state.json` 경로.
        symbols: `SYMBOLS` 형식("TQQQ:NAS,SOXL:AMS"). 비면 파일의 모든 종목.
    """
    path = Path(state_path)
    if not path.exists():
        return ""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("state 파일 형식이 올바르지 않습니다 (객체가 아님)")
    wanted = {
        item.split(":")[0].strip().upper()
        for item in str(symbols or "").split(",")
        if item.strip()
    }
    holds = []
    for symbol, record in data.items():
        if wanted and str(symbol).upper() not in wanted:
            continue
        if not isinstance(record, dict):
            raise ValueError(f"state 파일의 {symbol} 기록이 손상됐습니다 (객체가 아님)")
        holds.extend(f"{symbol}:{key}" for key in HOLD_KEYS if record.get(key))
        # 전략의 신규 주문 보류 조건(strategy.py "net_invested 신뢰성 게이트")과 같습니다:
        # status 가 valid 가 아니고(누락 포함) 순투입금이 0 이하일 때만 보류입니다.
        if (
            record.get("net_invested_status") != "valid"
            and float(record.get("net_invested", 0.0) or 0.0) <= 0
        ):
            holds.append(f"{symbol}:net_invested_status")
    return ",".join(holds)


def state_status(state_path, symbols=""):
    """복원한 state 파일에 설정 종목 기록이 있는지 돌려줍니다 (읽기 전용, 표시 전용).

    - `ok`                       : 파일이 있고 설정 종목 기록이 모두 있음
    - `missing_file`             : 파일이 없음 (캐시 미복원 — 신규 계좌·새 epoch 의 첫 실행이거나 유실)
    - `missing_symbols:A,B`      : 파일은 있으나 설정 종목 기록이 없음
      (SYMBOLS 가 비면 봇과 같은 기본 종목 TQQQ·SOXL 로 확인합니다)

    신규 계좌와 유실을 구분할 근거가 없으므로 이 값만으로 실패시키지 않습니다. 손상된
    파일은 여기서도 예외를 올리고, 손상된 종목 레코드는 먼저 실행되는 `state_hold()` 가
    예외로 막습니다 (Fail-Closed 유지).
    """
    path = Path(state_path)
    if not path.exists():
        return "missing_file"
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("state 파일 형식이 올바르지 않습니다 (객체가 아님)")
    wanted = [
        item.split(":")[0].strip().upper()
        for item in str(symbols or "").split(",")
        if item.strip()
    ]
    if not wanted:
        wanted = list(DEFAULT_SYMBOLS)
    # 봇의 `state.load_state()` 와 같게 종목 키를 **그대로**(대소문자 구분) 비교합니다.
    present = set(data)
    missing = [
        symbol for symbol in dict.fromkeys(wanted)
        if symbol not in present
    ]
    if not missing:
        return "ok"
    # 표시용 값이므로 종목 코드에 쓰이는 문자만 남깁니다.
    safe = ["".join(ch for ch in symbol if ch.isalnum() or ch in "._-") for symbol in missing]
    return "missing_symbols:" + ",".join(safe)


def state_warning(status, broker="", broker_mode=""):
    """`state_status()` 값을 사람이 읽는 경고 문구로 바꿉니다 (`ok` 면 빈 문자열).

    봇을 실행하지 않는 정상 SKIP 에서만 씁니다. 신규 계좌·새 epoch 의 첫 실행과 기존
    state 유실을 구분할 근거가 없으므로 유실로 단정하지 않습니다. 단, Kiwoom Demo 는 정기
    실행이 state 를 만들지 않아(수동 전환 절차로만 설치) 첫 실행 부트스트랩이 없으므로
    state 가 없으면 다음 실행이 중단된다고 안내합니다 (여전히 SKIP 은 실패로 바꾸지 않음).
    """
    if status == "ok":
        return ""
    if status == "missing_file":
        detail = "state 파일이 복원되지 않았습니다(캐시 없음)"
    elif status.startswith("missing_symbols:"):
        detail = f"state 에 설정 종목 기록이 없습니다({status.split(':', 1)[1]})"
    else:
        detail = "state 존재 여부를 확인하지 못했습니다"
    if (str(broker).strip().lower(), str(broker_mode).strip().lower()) == ("kiwoom", "demo"):
        return (
            f"{detail} — Kiwoom Demo 는 정기 실행이 state 를 만들지 않으므로(수동 전환 절차로만 설치) "
            "다음 실행이 중단됩니다. state 설치와 KIWOOM_STATE_EPOCH 를 확인하세요."
        )
    return (
        f"{detail} — 신규 계좌·새 epoch 의 첫 실행이면 정상이고, 기존 계좌라면 state 유실일 수 "
        "있습니다. 봇을 실행하지 않아 이번에는 확인하지 못했으며, 다음 실행에서 봇이 브로커 "
        "보유·체결 이력으로 확인합니다."
    )


def evaluate(now_utc=None, state_path=".state.json", symbols="", broker="", broker_mode=""):
    """게이트 판정 결과를 dict 로 돌려줍니다."""
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    window = us_order_window(now_utc)
    wait_seconds = 0
    if window.is_open and us_session_in_progress(now_utc) is None:
        now_kst = now_utc.astimezone(ZoneInfo("Asia/Seoul"))
        et_dst = now_utc.astimezone(ZoneInfo("America/New_York")).dst()
        wait_seconds = int(pre_market_wait_seconds(now_kst, bool(et_dst)))
    settled_session = us_session_last_closed_date(now_utc)
    if not settled_session:
        raise RuntimeError("직전 마감 세션을 계산할 수 없습니다 (XNYS 캘린더)")
    due = us_session_after_hours_end(settled_session, now_utc)
    result = {
        "window": "open" if window.is_open else "closed",
        "session": window.session,
        "reason": window.reason,
        "wait_seconds": str(wait_seconds),
        "settlement_due": "true" if due else "false",
        "settled_session": settled_session,
        "state_hold": state_hold(state_path, symbols),
    }
    status = state_status(state_path, symbols)
    result["state_status"] = status
    result["state_warning"] = state_warning(status, broker, broker_mode)
    return result


def main():
    try:
        result = evaluate(
            state_path=resolve_state_file(".state.json"),
            symbols=os.getenv("SYMBOLS", ""),
            broker=os.getenv("BROKER", ""),
            broker_mode=os.getenv("BROKER_MODE", ""),
        )
    except Exception as error:
        print(f"[세션 게이트] 판정 실패: {type(error).__name__}: {error}", file=sys.stderr)
        return 1
    for key, value in result.items():
        print(f"{key}={' '.join(str(value).split())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
