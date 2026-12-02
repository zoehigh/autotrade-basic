"""NHPlug Demo 계좌 **예상** 만료 북키핑·사전 알림 (내부 추정, 거래 비차단).

배경
----
NHPlug 모의투자(demo) 계좌는 가입 후 약 3개월이 지나면 **예고 없이 삭제**되고
복구가 불가능합니다. 같은 APP KEY/SECRET 은 회전(계좌 교체) 후에도 유지되지만
`NHPLUG_ACCT_NO` 와 `NHPLUG_STATE_EPOCH` 는 바뀝니다.

이 모듈이 하는 일
-----------------
1. 계좌 지문(HMAC, `pipeline._account_fingerprint` 재사용)별로 **가입일**을
   기록하고 `가입일 + 3개월` 을 **내부 추정** 만료일로 계산합니다.
2. 추정 만료 14/7/1일 전 **정확히 그날** 기존 urgent 알림 경로로 **같은 계좌·
   같은 마일스톤 1회**만 알립니다 (영속 파일로 프로세스/스케줄러와 무관하게 중복 방지).
3. 읽기 전용 점검만 하며 **거래를 절대 막지 않습니다**. 실제 계좌 유효성은
   `N2ACCTINFO` 사전검증(`NHPlugBroker.validate_account`) 결과로만 판정하고,
   실제 삭제(IGW40018 계열)는 기존 `AccountFaultError` fail-closed 가 처리합니다.

저장 위치 (가장 침습적이지 않은 선택)
-------------------------------------
state 스키마/캐시/계좌 가드는 건드리지 않습니다. 대신 `.state.json` 과 **같은
디렉터리**에 `.nhplug_expiry.json` 을 둡니다(테스트에서는 conftest 가 격리한
state 경로를 따라가므로 저장소 파일을 건드리지 않음). 파일에는 계좌번호 원문이
아니라 HMAC 지문과 가입일/발송 마일스톤만 저장합니다. 경로는
`NHPLUG_EXPIRY_BOOKKEEPING_PATH` 로 재정의할 수 있습니다.

가입일 입력
-----------
운영자가 `NHPLUG_SIGNUP_DATE=YYYY-MM-DD` 를 설정하면 현재 계좌 지문에 연결해
기록합니다. 계좌 회전 시 새 가입일을 설정하면 새 지문 레코드가 생기고, 이전
지문 기록은 그대로 보존됩니다.
"""

from __future__ import annotations

import calendar
import json
import os
from datetime import date, datetime, timedelta, timezone

SIGNUP_DATE_ENV = "NHPLUG_SIGNUP_DATE"
BOOKKEEPING_PATH_ENV = "NHPLUG_EXPIRY_BOOKKEEPING_PATH"
DEFAULT_BOOKKEEPING_FILENAME = ".nhplug_expiry.json"

EXPIRY_MONTHS = 3
MILESTONES = (14, 7, 1)
ESTIMATE_LABEL = "내부 추정(공식 만료일 아님)"

_KST = timezone(timedelta(hours=9))
_ACCOUNT_ID_PREFIX = "hmac-sha256:"


def add_months(value: date, months: int) -> date:
    """달력 기준 개월 더하기 — 말일은 해당 월의 마지막 날로 보정합니다.

    ``2026-01-31`` + 3개월 → ``2026-04-30`` (4월 31일이 없음)
    ``2023-11-30`` + 3개월 → ``2024-02-29`` (윤년 2월)
    ``2024-11-30`` + 3개월 → ``2025-02-28`` (평년 2월)
    """
    total = value.month - 1 + int(months)
    year = value.year + total // 12
    month = total % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def expected_expiry(signup: date, months: int = EXPIRY_MONTHS) -> date:
    """가입일 기준 **내부 추정** 만료일 (공식 만료일이 아닙니다)."""
    return add_months(signup, months)


def parse_signup_date(value) -> date:
    """``YYYY-MM-DD`` 가입일을 엄격하게 파싱합니다 (형식 오류는 ValueError)."""
    text = "" if value is None else str(value).strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError as error:
        raise ValueError(
            f"{SIGNUP_DATE_ENV} 형식 오류 — YYYY-MM-DD 형식이어야 합니다"
        ) from error
    # strptime 은 '2026-1-1' 도 받으므로 표기 형식을 다시 확인합니다.
    if parsed.isoformat() != text:
        raise ValueError(
            f"{SIGNUP_DATE_ENV} 형식 오류 — YYYY-MM-DD 형식이어야 합니다"
        )
    return parsed


def _today_kst() -> date:
    return datetime.now(_KST).date()


def _default_bookkeeping_path() -> str:
    """`.state.json` 과 같은 디렉터리의 북키핑 파일 경로.

    테스트에서는 conftest 가 `state._STATE_FILE` 을 임시 경로로 바꾸므로
    저장소 파일을 건드리지 않습니다.
    """
    override = os.getenv(BOOKKEEPING_PATH_ENV, "").strip()
    if override:
        return override
    state_file = ""
    try:
        import state as state_module

        state_file = str(getattr(state_module, "_STATE_FILE", "") or "")
    except Exception:  # pragma: no cover - state 로드 실패 시 프로젝트 루트 fallback
        state_file = ""
    if state_file:
        directory = os.path.dirname(os.path.abspath(state_file))
    else:  # pragma: no cover - 정상 실행에서는 state 모듈을 항상 읽을 수 있음
        directory = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    return os.path.join(directory, DEFAULT_BOOKKEEPING_FILENAME)


def _empty_bookkeeping() -> dict:
    return {"version": 1, "accounts": {}}


def load_bookkeeping(path=None) -> dict:
    """북키핑 파일을 읽습니다. 없거나 깨졌으면 빈 구조를 돌려줍니다."""
    target = path or _default_bookkeeping_path()
    try:
        with open(target, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return _empty_bookkeeping()
    except (OSError, json.JSONDecodeError) as error:
        print(
            f"[NHPLUG 만료] 북키핑 파일을 읽을 수 없습니다 "
            f"({type(error).__name__}) — 빈 기록으로 계속합니다"
        )
        return _empty_bookkeeping()
    if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
        return _empty_bookkeeping()
    data.setdefault("version", 1)
    return data


def save_bookkeeping(data: dict, path=None) -> None:
    """북키핑 파일을 원자적으로 저장합니다 (원문 계좌번호 없음)."""
    target = path or _default_bookkeeping_path()
    temp = target + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temp, target)


def _normalize_broker_mode(broker=None, broker_mode=None):
    if broker is None or broker_mode is None:
        try:
            import config

            broker = config.BROKER if broker is None else broker
            broker_mode = config.BROKER_MODE if broker_mode is None else broker_mode
        except Exception:  # pragma: no cover - 설정 로드 실패 시 점검 생략
            return "", ""
    return str(broker or "").strip().lower(), str(broker_mode or "").strip().lower()


def _current_account_id():
    """현재 계좌의 HMAC 지문 — 승인/state 와 같은 `pipeline` 계산을 재사용합니다."""
    from pipeline import _broker_identity

    return str(((_broker_identity() or {}).get("account_id")) or "").strip()


def _display_ref(account_id: str) -> str:
    """알림용 짧은 가명 — 계좌번호/전체 지문을 노출하지 않습니다."""
    digest = account_id.split(":", 1)[-1]
    return f"acct#{digest[:10]}" if digest else "acct#(미상)"


def select_milestone(days_remaining: int, alerts_sent=None):
    """이번 실행에서 보낼 마일스톤과, 함께 소진 처리할 마일스톤 목록.

    - 정확히 14/7/1일 전일 때만 해당 마일스톤 알림을 보냅니다.
    - 이미 보낸 같은 마일스톤은 다시 보내지 않습니다 (계좌별 영속 dedupe).
    - 예상 만료일이 지났거나(days_remaining < 0) 경계일이 아니면 알림 없음.
    """
    sent = alerts_sent if isinstance(alerts_sent, dict) else {}
    if days_remaining not in MILESTONES or str(days_remaining) in sent:
        return None, []
    return days_remaining, [days_remaining]


def format_alert_message(*, milestone: int, days_remaining: int, expiry: date,
                         signup: date, account_id: str) -> str:
    """urgent 알림 본문 — 계좌번호/토큰/URL 없이 지문 가명만 포함합니다."""
    return (
        "⏳ NHPLUG Demo 계좌 예상 만료 알림\n"
        f"- 예상 만료일: {expiry.isoformat()} "
        f"(D-{days_remaining}, 마일스톤 D-{milestone})\n"
        f"- 가입일: {signup.isoformat()}\n"
        f"- 계좌 참조: {_display_ref(account_id)}\n"
        f"- 구분: {ESTIMATE_LABEL} — 실제 계좌 유효성은 N2ACCTINFO 사전검증 "
        "결과로만 판단합니다.\n"
        "- 이 알림은 거래를 차단하지 않습니다. 만료 전 계좌 회전 절차를 "
        "확인하세요 (docs/nhplug-demo-account-rotation.md)."
    )


def check_and_alert_expiry(
    *,
    today: date | None = None,
    broker=None,
    broker_mode=None,
    account_id=None,
    notify_func=None,
    path=None,
    context: str = "",
) -> dict:
    """예상 만료 점검·알림을 수행합니다 (읽기 전용, 거래 비차단).

    Returns:
        dict: 상태 요약. ``status`` 는 ``skipped_non_nhplug_demo`` /
        ``no_fingerprint`` / ``no_signup_date`` / ``no_alert`` / ``alerted`` /
        ``expired_estimate`` 중 하나.
    """
    broker_name, normalized_mode = _normalize_broker_mode(broker, broker_mode)
    if not (broker_name == "nhplug" and normalized_mode == "demo"):
        return {"status": "skipped_non_nhplug_demo"}

    if account_id is None:
        account_id = _current_account_id()
    account_id = str(account_id or "").strip()
    # 원문 계좌번호를 실수로 저장하지 않도록 HMAC 지문만 받습니다.
    if not account_id.startswith(_ACCOUNT_ID_PREFIX):
        return {"status": "no_fingerprint"}

    target_path = path or _default_bookkeeping_path()
    today = today or _today_kst()
    data = load_bookkeeping(target_path)
    accounts = data.setdefault("accounts", {})
    record = accounts.get(account_id)
    if not isinstance(record, dict):
        record = {}
        accounts[account_id] = record
    if not isinstance(record.get("alerts_sent"), dict):
        record["alerts_sent"] = {}

    signup_raw = os.getenv(SIGNUP_DATE_ENV, "").strip()
    changed = False
    if signup_raw:
        signup = parse_signup_date(signup_raw)
        if record.get("signup_date") != signup.isoformat():
            record["signup_date"] = signup.isoformat()
            changed = True
    else:
        stored = str(record.get("signup_date") or "").strip()
        if not stored:
            if changed:
                save_bookkeeping(data, target_path)
            return {"status": "no_signup_date"}
        signup = parse_signup_date(stored)

    expiry = expected_expiry(signup)
    days_remaining = (expiry - today).days
    milestone, due = select_milestone(days_remaining, record["alerts_sent"])

    if milestone is None:
        if changed:
            save_bookkeeping(data, target_path)
        return {
            "status": "expired_estimate" if days_remaining < 0 else "no_alert",
            "days_remaining": days_remaining,
            "expected_expiry": expiry,
        }

    message = format_alert_message(
        milestone=milestone,
        days_remaining=days_remaining,
        expiry=expiry,
        signup=signup,
        account_id=account_id,
    )

    # 알림 발송 전에 소진 표시를 저장해, 발송 실패/재실행에도 중복 알림을 막습니다.
    stamp = datetime.now(timezone.utc).isoformat()
    for item in due:
        record["alerts_sent"][str(item)] = stamp
    save_bookkeeping(data, target_path)

    if notify_func is None:
        from notifier import notify as notify_func
    notify_func(message, urgent=True)

    return {
        "status": "alerted",
        "milestone": milestone,
        "days_remaining": days_remaining,
        "expected_expiry": expiry,
        "message": message,
        "context": context,
    }
