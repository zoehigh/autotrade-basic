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
2. 추정 만료 14/7/1일 전 기존 urgent 알림 경로로 **같은 계좌·같은 마일스톤 1회**만
   알립니다 (영속 파일로 프로세스/스케줄러와 무관하게 중복 방지).
   - 스케줄러가 경계일을 건너뛰면 다음 실행에서 **아직 보내지 않은 마일스톤 중
     가장 긴급한 1건만** catch-up 합니다 (1일 > 7일 > 14일).
   - 알림 발송이 성공한 뒤에만 발송 마일스톤을 기록합니다. 실패하면 기록하지 않아
     다음 실행에서 재시도합니다. 성공한 뒤에는 지나간 경계를 소급해 추가 발송하지
     않습니다.
   - **북키핑이 영속되지 않는 실행(DRY·VERIFY 등)에서는 알림을 보내지 않습니다.**
     발송은 `state 캐시 저장` 가드와 같은 모드 조건(LIVE/REPAIR)을 만족하는
     실행에서만 합니다. 저장되지 않는 실행에서 보내면 새 러너가 같은 알림을 다시
     보내기 때문입니다 (디버그 로그만 남김).
3. **읽기 전용 점검**만 하며 **거래를 절대 막지 않습니다**. 실제 계좌 유효성은
   `N2ACCTINFO` 사전검증(`NHPlugBroker.validate_account`) 결과로만 판정하고,
   실제 삭제(IGW40018 계열)는 기존 `AccountFaultError` fail-closed 가 처리합니다.
   NHPlug API 는 호출하지 않습니다. 현재 실행 브로커가 NHPlug Demo 가 아니어도
   (예: KIS/Kiwoom 일일 실행) 저장된 북키핑만으로 점검합니다 — NHPlug 슬롯이
   일시정지돼도 다른 브로커 실행이 만료 알림을 이어받습니다.

저장 위치 (가장 침습적이지 않은 선택)
-------------------------------------
state 스키마/캐시/계좌 가드는 건드리지 않습니다. 대신 `.state.json` 과 **같은
디렉터리**에 `.nhplug_expiry.json` 을 둡니다(테스트에서는 conftest 가 격리한
state 경로를 따라가므로 저장소 파일을 건드리지 않음). 파일에는 계좌번호 원문이
아니라 HMAC 지문과 가입일/발송 마일스톤만 저장합니다. 경로는
`NHPLUG_EXPIRY_BOOKKEEPING_PATH` 로 재정의할 수 있습니다.

이 파일은 `.state.json` 과 **같은 캐시 키(네임스페이스)** 의 restore/save path 목록에
함께 포함됩니다. 새 러너에서 캐시 miss 면 빈 기록으로 시작하고, 다른 네임스페이스
(옛 epoch/다른 계좌) 파일은 복원하지 않습니다.

가입일 입력
-----------
운영자가 `NHPLUG_SIGNUP_DATE=YYYY-MM-DD` 를 설정하면 현재 계좌 지문에 연결해
기록합니다. 계좌 회전 시 새 가입일을 설정하면 새 지문 레코드가 생기고, 이전
지문 기록은 그대로 보존됩니다. 값이 **없으면 저장된 가입일을 사용**하고, 저장된
값도 없으면 경고만 출력하고 알림을 건너뜁니다. 값이 **형식에 맞지 않으면**
경고만 출력하고 그 실행의 알림을 건너뜁니다 (거래·state·주문에는 영향 없음).
다른 브로커 실행에서는 env 값으로 레코드를 갱신하지 않고 **저장된 값만** 씁니다.
"""

from __future__ import annotations

import calendar
import json
import os
import re
from datetime import date, datetime, timedelta, timezone

from state_path import StatePathError

SIGNUP_DATE_ENV = "NHPLUG_SIGNUP_DATE"
BOOKKEEPING_PATH_ENV = "NHPLUG_EXPIRY_BOOKKEEPING_PATH"
DEFAULT_BOOKKEEPING_FILENAME = ".nhplug_expiry.json"

EXPIRY_MONTHS = 3
MILESTONES = (14, 7, 1)
ESTIMATE_LABEL = "내부 추정(공식 만료일 아님)"

_KST = timezone(timedelta(hours=9))
_ACCOUNT_ID_PREFIX = "hmac-sha256:"
_EPOCH_RE = re.compile(r"^[1-9][0-9]?$")
_RECORD_KEY_RE = re.compile(r"^v([1-9][0-9]?):(.*)$")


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
    except StatePathError:
        raise  # 잘못된 STATE_FILE 은 프로젝트 루트로 대체하지 않습니다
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


def _configured_epoch() -> str:
    """현재 설정된 NHPlug Demo epoch (형식이 아니면 빈 문자열).

    만료 알림은 거래를 막지 않아야 하므로 epoch 형식 오류를 예외로 올리지
    않습니다. 다만 잘못된 epoch 로 다른 네임스페이스 기록을 섞지 않도록
    형식이 맞을 때만 사용합니다.
    """
    raw = os.getenv("NHPLUG_STATE_EPOCH", "").strip()
    if not raw:
        try:
            import config

            raw = str(getattr(config, "NHPLUG_STATE_EPOCH", "") or "").strip()
        except Exception:  # pragma: no cover - 설정 로드 실패 시 epoch 없음
            raw = ""
    return raw if _EPOCH_RE.fullmatch(raw) else ""


def _record_key(account_id: str, epoch: str) -> str:
    """계좌/epoch 별 북키핑 레코드 키 (계좌번호 원문 아님)."""
    return f"v{epoch}:{account_id}" if epoch else account_id


def _record_account_id(key, record) -> str:
    value = str(record.get("account_id") or "").strip()
    if value:
        return value
    text = str(key)
    match = _RECORD_KEY_RE.match(text)
    candidate = match.group(2) if match else text
    return candidate if candidate.startswith(_ACCOUNT_ID_PREFIX) else ""


def _record_epoch(key, record) -> str:
    value = str(record.get("epoch") or "").strip()
    if value:
        return value
    match = _RECORD_KEY_RE.match(str(key))
    return match.group(1) if match else ""


def _iter_account_records(data: dict, epoch: str):
    """현재 epoch 의 계좌 레코드만 순회합니다 (레거시 epoch 없는 레코드는 포함).

    같은 계좌에 레거시(epoch 없음)와 현재 epoch 레코드가 함께 있으면 현재 epoch
    레코드만 사용합니다 — 같은 계좌·마일스톤 알림이 두 번 나가지 않게 합니다.
    """
    accounts = data.get("accounts")
    if not isinstance(accounts, dict):
        return
    selected = {}
    for key, record in accounts.items():
        if not isinstance(record, dict):
            continue
        account_id = _record_account_id(key, record)
        if not account_id.startswith(_ACCOUNT_ID_PREFIX):
            continue
        record_epoch = _record_epoch(key, record)
        if epoch:
            # 이전 버전에서 만든 epoch 없는 레코드는 현재 epoch 로 이어서 씁니다.
            if record_epoch not in ("", epoch):
                continue
        elif record_epoch:
            # 현재 epoch 를 알 수 없을 때 다른 epoch 기록을 섞지 않습니다.
            continue
        current = selected.get(account_id)
        if current is None or (record_epoch and not current[3]):
            selected[account_id] = (key, record, account_id, record_epoch)
    for key, record, account_id, _record_epoch_value in selected.values():
        yield key, record, account_id


def _get_or_create_record(accounts: dict, account_id: str, epoch: str) -> dict:
    key = _record_key(account_id, epoch)
    record = accounts.get(key)
    if not isinstance(record, dict):
        # 이전 버전(계좌 지문만 키로 사용)에서 만든 레코드를 새 epoch 키로 옮깁니다.
        legacy = accounts.get(account_id)
        if epoch and isinstance(legacy, dict) and not _record_epoch(account_id, legacy):
            record = legacy
            accounts[key] = record
            accounts.pop(account_id, None)
        else:
            record = {}
            accounts[key] = record
    record["account_id"] = account_id
    if epoch:
        record["epoch"] = epoch
    if not isinstance(record.get("alerts_sent"), dict):
        record["alerts_sent"] = {}
    return record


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


def due_milestones(days_remaining: int) -> list[int]:
    """오늘 기준으로 경계일이 지난(=이미 도래한) 마일스톤 목록.

    예: D-5 이면 D-14/D-7 경계가 모두 지났으므로 ``[14, 7]``.
    예상 만료일이 지난 뒤에는 새 알림을 만들지 않습니다(기존 동작 유지).
    """
    if days_remaining < 0:
        return []
    return [milestone for milestone in MILESTONES if days_remaining <= milestone]


def select_catch_up_milestone(days_remaining: int, alerts_sent=None):
    """이번 실행에서 보낼 **가장 긴급한 미발송 마일스톤 1건**을 고릅니다.

    - 경계일을 놓쳤으면 이미 도래한 마일스톤 중 아직 보내지 않은 것을 대상으로 합니다.
    - 여러 개면 가장 긴급한 것 하나만 고릅니다 (1일 > 7일 > 14일).
    - 더 긴급한 마일스톤을 이미 보냈다면, 그보다 덜 긴급한 지나간 경계는 소급해
      보내지 않습니다 (스킵된 경계에 대한 소급 알림은 단일 catch-up 을 넘지 않음).
    - 예상 만료일이 지났거나 보낼 것이 없으면 None.
    """
    sent = alerts_sent if isinstance(alerts_sent, dict) else {}
    due = due_milestones(days_remaining)
    if not due:
        return None
    unrecorded = [milestone for milestone in due if str(milestone) not in sent]
    if not unrecorded:
        return None
    sent_due = [milestone for milestone in due if str(milestone) in sent]
    # 이미 보낸 가장 긴급한 마일스톤보다 덜 긴급한(숫자가 큰) 경계는 소급하지 않습니다.
    watermark = min(sent_due) if sent_due else None
    candidates = [
        milestone
        for milestone in unrecorded
        if watermark is None or milestone <= watermark
    ]
    if not candidates:
        return None
    return min(candidates)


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


def _evaluate_account_record(
    *,
    record: dict,
    account_id: str,
    today: date,
    notify_func,
    data: dict,
    target_path: str,
    context: str,
    persist: bool,
) -> dict:
    """한 계좌 레코드의 마일스톤을 평가하고, 성공한 경우에만 발송을 기록합니다.

    ``persist`` 가 False 면(DRY·VERIFY 등 북키핑이 저장되지 않는 실행) 알림을
    보내지 않고 발송 마일스톤도 기록하지 않습니다 — 새 러너에서 같은 알림이
    다시 나가는 것을 막습니다.
    """
    stored_signup = str(record.get("signup_date") or "").strip()
    try:
        signup = parse_signup_date(stored_signup)
    except ValueError:
        print(
            f"[NHPLUG 만료] 저장된 가입일 형식이 올바르지 않아 알림을 건너뜁니다 "
            f"— {SIGNUP_DATE_ENV} 를 YYYY-MM-DD 로 다시 설정하세요 "
            "(거래에는 영향 없음)"
        )
        return {"status": "invalid_signup_date", "account_id": account_id}

    expiry = expected_expiry(signup)
    days_remaining = (expiry - today).days
    alerts_sent = record.get("alerts_sent")
    if not isinstance(alerts_sent, dict):
        alerts_sent = {}
        record["alerts_sent"] = alerts_sent

    if days_remaining < 0:
        return {
            "status": "expired_estimate",
            "days_remaining": days_remaining,
            "expected_expiry": expiry,
            "account_id": account_id,
        }

    milestone = select_catch_up_milestone(days_remaining, alerts_sent)
    if milestone is None:
        return {
            "status": "no_alert",
            "days_remaining": days_remaining,
            "expected_expiry": expiry,
            "account_id": account_id,
        }

    message = format_alert_message(
        milestone=milestone,
        days_remaining=days_remaining,
        expiry=expiry,
        signup=signup,
        account_id=account_id,
    )

    if not persist:
        # 이 실행은 북키핑을 저장하지 않으므로 알림을 보내지 않습니다. 보내면
        # 다음 새 러너(빈 캐시)가 같은 마일스톤을 다시 알리게 됩니다.
        print(
            f"[NHPLUG 만료][debug] 이 실행은 북키핑을 저장하지 않아 "
            f"D-{milestone} 알림 발송을 생략합니다 (DRY/VERIFY 등 비영속 실행)"
        )
        return {
            "status": "not_persisted",
            "milestone": milestone,
            "days_remaining": days_remaining,
            "expected_expiry": expiry,
            "account_id": account_id,
            "context": context,
        }

    try:
        sender = notify_func
        if sender is None:
            from notifier import notify as sender
        delivered = sender(message, urgent=True)
    except Exception as error:  # noqa: BLE001 - 알림 실패가 거래를 막으면 안 됨
        # 예외 문자열에는 URL/토큰이 섞일 수 있으므로 타입 이름만 남깁니다.
        print(
            f"[NHPLUG 만료] urgent 알림 발송 실패 ({type(error).__name__}) "
            "— 다음 실행에서 재시도합니다 (거래에는 영향 없음)"
        )
        return {
            "status": "notify_failed",
            "milestone": milestone,
            "days_remaining": days_remaining,
            "expected_expiry": expiry,
            "message": message,
            "context": context,
        }

    if not delivered:
        print(
            "[NHPLUG 만료] urgent 알림이 전송되지 않았습니다 "
            "— 다음 실행에서 재시도합니다 (거래에는 영향 없음)"
        )
        return {
            "status": "notify_failed",
            "milestone": milestone,
            "days_remaining": days_remaining,
            "expected_expiry": expiry,
            "message": message,
            "context": context,
        }

    # 발송이 **성공한 뒤에만** 마일스톤을 기록합니다. 실패 시 기록하지 않아
    # 다음 실행에서 같은(또는 더 긴급한) 마일스톤을 재시도합니다.
    alerts_sent[str(milestone)] = datetime.now(timezone.utc).isoformat()
    recorded = True
    try:
        save_bookkeeping(data, target_path)
    except OSError as error:
        recorded = False
        print(
            f"[NHPLUG 만료] 북키핑 저장 실패 ({type(error).__name__}) "
            "— 다음 실행에서 중복 알림이 발생할 수 있습니다 (거래에는 영향 없음)"
        )

    return {
        "status": "alerted",
        "milestone": milestone,
        "days_remaining": days_remaining,
        "expected_expiry": expiry,
        "message": message,
        "context": context,
        "recorded": recorded,
    }


def check_and_alert_expiry(
    *,
    today: date | None = None,
    broker=None,
    broker_mode=None,
    account_id=None,
    notify_func=None,
    path=None,
    context: str = "",
    persist: bool = True,
) -> dict:
    """예상 만료 점검·알림을 수행합니다 (읽기 전용, 거래 비차단).

    ``persist`` 가 False 면(DRY·VERIFY 등 북키핑이 저장되지 않는 실행) 알림을
    보내지 않고 발송 마일스톤도 기록하지 않습니다. 저장 여부 판단은 호출자
    (`trading_bot._maybe_check_nhplug_expiry`)가 state 캐시 저장 가드와 같은
    모드 조건으로 넘깁니다.

    현재 실행 브로커가 NHPlug Demo 면 현재 계좌 레코드를 갱신·평가합니다.
    그 외 브로커(예: KIS/Kiwoom 일일 실행)에서는 **저장된 북키핑 레코드만**
    읽어 평가합니다 — NHPlug API/계좌 조회 없이 동작하므로 NHPlug 슬롯이
    일시정지돼도 다른 브로커 실행이 알림을 이어받습니다.

    Returns:
        dict: 상태 요약. ``status`` 는 ``skipped_non_nhplug_demo`` /
        ``no_fingerprint`` / ``no_signup_date`` / ``invalid_signup_date`` /
        ``no_alert`` / ``not_persisted`` / ``alerted`` / ``notify_failed`` /
        ``expired_estimate`` 중 하나. 다른 브로커에서 평가한 레코드가 있으면
        ``evaluated_accounts`` 가 함께 옵니다.
    """
    broker_name, normalized_mode = _normalize_broker_mode(broker, broker_mode)
    is_current_nhplug_demo = broker_name == "nhplug" and normalized_mode == "demo"
    target_path = path or _default_bookkeeping_path()
    today = today or _today_kst()
    epoch = _configured_epoch()
    data = load_bookkeeping(target_path)
    accounts = data.setdefault("accounts", {})

    if not is_current_nhplug_demo:
        results = [
            _evaluate_account_record(
                record=record,
                account_id=rec_account_id,
                today=today,
                notify_func=notify_func,
                data=data,
                target_path=target_path,
                context=context,
                persist=persist,
            )
            for _key, record, rec_account_id in _iter_account_records(data, epoch)
        ]
        if not results:
            return {"status": "skipped_non_nhplug_demo"}
        for result in results:
            result.setdefault("evaluated_accounts", len(results))
        alerted = [r for r in results if r.get("status") == "alerted"]
        if alerted:
            return alerted[0]
        failed = [r for r in results if r.get("status") == "notify_failed"]
        if failed:
            return failed[0]
        suppressed = [r for r in results if r.get("status") == "not_persisted"]
        if suppressed:
            return {**suppressed[0], "evaluated_accounts": len(results)}
        return {"status": "no_alert", "evaluated_accounts": len(results)}

    if account_id is None:
        account_id = _current_account_id()
    account_id = str(account_id or "").strip()
    # 원문 계좌번호를 실수로 저장하지 않도록 HMAC 지문만 받습니다.
    if not account_id.startswith(_ACCOUNT_ID_PREFIX):
        return {"status": "no_fingerprint"}

    record = _get_or_create_record(accounts, account_id, epoch)

    signup_raw = os.getenv(SIGNUP_DATE_ENV, "").strip()
    changed = False
    if signup_raw:
        try:
            signup = parse_signup_date(signup_raw)
        except ValueError:
            print(
                f"[NHPLUG 만료] {SIGNUP_DATE_ENV} 형식 오류 — 이번 실행은 예상 "
                "만료 알림을 건너뜁니다 (거래에는 영향 없음)"
            )
            return {"status": "invalid_signup_date"}
        if record.get("signup_date") != signup.isoformat():
            record["signup_date"] = signup.isoformat()
            changed = True
    else:
        stored = str(record.get("signup_date") or "").strip()
        if not stored:
            print(
                f"[NHPLUG 만료] {SIGNUP_DATE_ENV} 가 없고 저장된 가입일도 없어 "
                "예상 만료 알림을 건너뜁니다 (거래에는 영향 없음)"
            )
            return {"status": "no_signup_date"}

    if changed and persist:
        try:
            save_bookkeeping(data, target_path)
        except OSError as error:
            print(
                f"[NHPLUG 만료] 북키핑 저장 실패 ({type(error).__name__}) "
                "— 다음 실행에서 다시 시도합니다 (거래에는 영향 없음)"
            )

    return _evaluate_account_record(
        record=record,
        account_id=account_id,
        today=today,
        notify_func=notify_func,
        data=data,
        target_path=target_path,
        context=context,
        persist=persist,
    )
