"""NHPlug Demo **예상** 만료 북키핑·사전 알림 테스트 (mock/fixture 전용).

`RUN_BROKER_API_TESTS`/`ALLOW_BROKER_ORDERS` 를 설정하지 않으며, 외부 네트워크·
토큰 발급·실주문을 전혀 사용하지 않습니다.
"""

from datetime import date, timedelta
from pathlib import Path
import re
import sys

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_SRC = _ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import nhplug_expiry
from nhplug_expiry import (
    BOOKKEEPING_PATH_ENV,
    SIGNUP_DATE_ENV,
    add_months,
    check_and_alert_expiry,
    due_milestones,
    expected_expiry,
    load_bookkeeping,
    parse_signup_date,
    select_catch_up_milestone,
    select_milestone,
)

_FP_A = "hmac-sha256:" + "a" * 64
_FP_B = "hmac-sha256:" + "b" * 64


def _run(
    tmp_path,
    *,
    today,
    account_id=_FP_A,
    notify=None,
    signup=None,
    delivered=True,
    broker="nhplug",
    broker_mode="demo",
    **kwargs,
):
    import os

    if signup is not None:
        os.environ[SIGNUP_DATE_ENV] = signup.isoformat()
    else:
        os.environ.pop(SIGNUP_DATE_ENV, None)
    messages = notify if notify is not None else []
    result = check_and_alert_expiry(
        today=today,
        broker=broker,
        broker_mode=broker_mode,
        account_id=account_id,
        notify_func=lambda message, urgent=False: (
            messages.append((message, urgent)),
            delivered,
        )[1],
        path=str(tmp_path / ".nhplug_expiry.json"),
        **kwargs,
    )
    return result, messages


def _read_bookkeeping(tmp_path):
    return load_bookkeeping(str(tmp_path / ".nhplug_expiry.json"))


@pytest.fixture(autouse=True)
def _clear_signup_env(monkeypatch):
    monkeypatch.delenv(SIGNUP_DATE_ENV, raising=False)
    # 실제 저장소 .env 값이 테스트에 새지 않도록 epoch/경로 override 를 비웁니다.
    monkeypatch.delenv("NHPLUG_STATE_EPOCH", raising=False)
    monkeypatch.delenv(BOOKKEEPING_PATH_ENV, raising=False)
    # trading_bot/config import 시 필수 시드 검증을 통과하도록 테스트용 값만 둡니다.
    monkeypatch.setenv("TQQQ_SEED", "8000")
    monkeypatch.setenv("SOXL_SEED", "8000")
    yield


# ── 1. 만료일 계산 경계 (월말/윤년) ────────────────────────────────

@pytest.mark.parametrize(
    "signup,expiry",
    [
        (date(2026, 1, 31), date(2026, 4, 30)),
        (date(2026, 5, 31), date(2026, 8, 31)),
        (date(2026, 8, 31), date(2026, 11, 30)),
        (date(2024, 2, 29), date(2024, 5, 29)),
        (date(2023, 11, 30), date(2024, 2, 29)),
        (date(2024, 11, 30), date(2025, 2, 28)),
        (date(2025, 12, 31), date(2026, 3, 31)),
    ],
)
def test_expected_expiry_three_calendar_months_with_month_end_clamp(signup, expiry):
    assert expected_expiry(signup) == expiry
    assert add_months(signup, 3) == expiry


@pytest.mark.parametrize("bad", ["2026-1-1", "2026-02-30", "", "2026/01/01", "not-a-date"])
def test_signup_date_parser_is_strict(bad):
    with pytest.raises(ValueError):
        parse_signup_date(bad)


# ── 2. 14/7/1일 트리거와 중복 방지 ─────────────────────────────────

@pytest.mark.parametrize(
    "days_remaining,expected",
    [(15, None), (14, 14), (13, None), (8, None), (7, 7), (6, None),
     (2, None), (1, 1), (-1, None)],
)
def test_select_milestone_exact_day_boundaries(days_remaining, expected):
    milestone, _due = select_milestone(days_remaining, {})
    assert milestone == expected


def test_non_boundary_day_does_not_alias_another_milestone():
    # 경계일이 아니면 다른 마일스톤으로 대체 발송하지 않습니다.
    assert select_milestone(13, {}) == (None, [])
    assert select_milestone(6, {}) == (None, [])
    assert select_milestone(0, {}) == (None, [])


def test_same_account_same_milestone_is_not_repeated(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)
    day = expiry - timedelta(days=14)

    first, messages = _run(tmp_path, today=day, signup=signup)
    second, more = _run(tmp_path, today=day, signup=signup)

    assert first["status"] == "alerted"
    assert first["milestone"] == 14
    assert len(messages) == 1
    assert messages[0][1] is True  # urgent 경로
    assert second["status"] == "no_alert"
    assert more == []

    data = load_bookkeeping(str(tmp_path / ".nhplug_expiry.json"))
    record = data["accounts"][_FP_A]
    assert "14" in record["alerts_sent"]
    assert record["signup_date"] == signup.isoformat()


def test_14_7_1_each_fire_once_across_days(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)
    seen = []
    for days in (14, 7, 1):
        result, messages = _run(
            tmp_path, today=expiry - timedelta(days=days), signup=signup
        )
        assert result["status"] == "alerted"
        assert result["milestone"] == days
        seen.extend(messages)
    # 같은 실행을 한 번 더 반복해도 추가 알림 없음.
    repeat, extra = _run(tmp_path, today=expiry - timedelta(days=1), signup=signup)
    assert repeat["status"] == "no_alert"
    assert extra == []
    assert len(seen) == 3


def test_different_accounts_have_independent_dedupe(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)
    day = expiry - timedelta(days=14)

    first, messages_a = _run(tmp_path, today=day, account_id=_FP_A, signup=signup)
    second, messages_b = _run(tmp_path, today=day, account_id=_FP_B, signup=signup)

    assert first["status"] == "alerted"
    assert second["status"] == "alerted"
    assert len(messages_a) == 1
    assert len(messages_b) == 1
    data = load_bookkeeping(str(tmp_path / ".nhplug_expiry.json"))
    assert set(data["accounts"]) == {_FP_A, _FP_B}


def test_signup_date_bookkeeping_survives_without_env(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)

    stored, messages = _run(tmp_path, today=expiry - timedelta(days=30), signup=signup)
    assert stored["status"] == "no_alert"
    assert messages == []

    # 환경변수 없이 저장된 가입일로 이어서 계산합니다.
    result, messages = _run(tmp_path, today=expiry - timedelta(days=7))
    assert result["status"] == "alerted"
    assert result["milestone"] == 7
    assert len(messages) == 1
    assert result["expected_expiry"] == expiry


# ── 3. 알림 본문에 비밀/계좌번호 없음 ───────────────────────────────

def test_alert_message_has_no_secrets_or_raw_account(monkeypatch, tmp_path):
    raw_account = "12345678901"
    app_key = "APP_KEY_SHOULD_NOT_LEAK"
    app_secret = "APP_SECRET_SHOULD_NOT_LEAK"
    monkeypatch.setenv("NHPLUG_ACCT_NO", raw_account)
    monkeypatch.setenv("NHPLUG_APP_KEY", app_key)
    monkeypatch.setenv("NHPLUG_APP_SECRET", app_secret)

    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)
    result, messages = _run(
        tmp_path, today=expiry - timedelta(days=14), signup=signup
    )

    assert result["status"] == "alerted"
    message, urgent = messages[0]
    assert urgent is True
    for secret in (raw_account, app_key, app_secret, "https://", "token="):
        assert secret not in message
    # HMAC 지문 전체도 그대로 노출하지 않고 짧은 가명만 씁니다.
    assert _FP_A not in message
    assert "acct#" in message
    assert nhplug_expiry.ESTIMATE_LABEL in message
    assert "N2ACCTINFO" in message

    stored_text = (tmp_path / ".nhplug_expiry.json").read_text(encoding="utf-8")
    for secret in (raw_account, app_key, app_secret):
        assert secret not in stored_text


def test_non_nhplug_demo_is_skipped(tmp_path):
    result = check_and_alert_expiry(
        today=date(2026, 1, 1),
        broker="kis",
        broker_mode="demo",
        account_id=_FP_A,
        path=str(tmp_path / ".nhplug_expiry.json"),
        notify_func=lambda *a, **k: None,
    )
    assert result["status"] == "skipped_non_nhplug_demo"


def test_raw_account_is_never_stored_as_fingerprint(tmp_path):
    result = check_and_alert_expiry(
        today=date(2026, 1, 1),
        broker="nhplug",
        broker_mode="demo",
        account_id="12345678901",
        path=str(tmp_path / ".nhplug_expiry.json"),
        notify_func=lambda *a, **k: None,
    )
    assert result["status"] == "no_fingerprint"
    assert not (tmp_path / ".nhplug_expiry.json").exists()


def test_expired_estimate_does_not_alert_or_block(tmp_path):
    signup = date(2026, 1, 1)
    result, messages = _run(
        tmp_path, today=expected_expiry(signup) + timedelta(days=3), signup=signup
    )
    assert result["status"] == "expired_estimate"
    assert messages == []


# ── 4. 스케줄러 일시정지/진단 경로에서도 점검 실행 ──────────────────

def test_diagnostic_early_return_still_runs_expiry_check(monkeypatch, tmp_path):
    import trading_bot
    import nhplug_expiry as expiry_module

    calls = []
    monkeypatch.setattr(
        expiry_module,
        "check_and_alert_expiry",
        lambda **kwargs: calls.append(kwargs) or {"status": "no_alert"},
    )
    # 진단 모드처럼 "처리됨(True)" 으로 조기 반환되는 경로를 재현합니다.
    monkeypatch.setattr(trading_bot, "_run_mode_dispatch", lambda: True)
    monkeypatch.setattr(trading_bot, "flush_odno_ledger", lambda *a, **k: None)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUN_LOCK_PATH", str(tmp_path / ".run.lock"))
    monkeypatch.delenv("RUN_LOCK_HELD", raising=False)
    monkeypatch.delenv("RUN_LOCK_FD", raising=False)

    trading_bot._main_locked()

    assert len(calls) == 1
    assert calls[0]["context"] == "startup"


def test_expiry_hook_failure_never_blocks_startup(monkeypatch, capsys):
    import trading_bot
    import nhplug_expiry as expiry_module

    def _boom(**_kwargs):
        raise RuntimeError("expiry check exploded")

    monkeypatch.setattr(expiry_module, "check_and_alert_expiry", _boom)
    # 예외를 밖으로 던지지 않아야 합니다.
    trading_bot._maybe_check_nhplug_expiry()
    out = capsys.readouterr().out
    assert "거래에는 영향 없음" in out
    assert "expiry check exploded" not in out


# ── 5. 회전 runbook 정확성 ─────────────────────────────────────────

_RUNBOOK = _ROOT / "docs" / "nhplug-demo-account-rotation.md"


def test_rotation_runbook_exists_and_covers_required_steps():
    text = _RUNBOOK.read_text(encoding="utf-8")
    for token in (
        "NHPLUG_STATE_EPOCH",
        "NHPLUG_ACCT_NO",
        "NHPLUG_SIGNUP_DATE",
        "N2ACCTINFO",
        "14/7/1",
        "내부 추정",
        "Evidence",
        "account_guard",
        "T",
        "rotation",
    ):
        assert token in text, f"runbook 에 {token!r} 설명이 없습니다"


def test_rotation_runbook_matches_signup_and_persistence_behavior():
    text = _RUNBOOK.read_text(encoding="utf-8")
    # unset → 저장된 값 사용, 형식 오류 → 그 실행만 skip (구현과 일치).
    assert "저장된 가입일을 사용" in text
    assert "형식에 맞지 않으면" in text
    # 다른 브로커는 env 로 갱신하지 않고 저장된 값만 사용.
    assert "저장된 값만" in text
    # DRY/VERIFY 등 비영속 실행은 알림을 보내지 않음.
    assert "DRY·VERIFY" in text
    assert "알림을 보내지 않고" in text


def test_rotation_runbook_command_paths_exist():
    text = _RUNBOOK.read_text(encoding="utf-8")
    # 문서가 참조하는 저장소 내 스크립트/테스트 경로는 실제로 존재해야 합니다.
    referenced = set(
        re.findall(r"\b((?:ops|scripts|tests|src)/[\w./-]+\.(?:py|sh))\b", text)
    )
    assert referenced, "runbook 이 실행/검증 명령 경로를 전혀 참조하지 않습니다"
    missing = sorted(path for path in referenced if not (_ROOT / path).exists())
    assert missing == [], f"runbook 이 존재하지 않는 경로를 참조합니다: {missing}"
    # 핵심 진입점/러너도 실제 파일이어야 합니다.
    for path in ("trading_bot.py", "ops/verify_run.py", "ops/run_daily.sh"):
        assert (_ROOT / path).exists()


# ── 6. catch-up / 재시도 / 계좌·epoch 분리 (P2 ops-integration) ─────

@pytest.mark.parametrize(
    "days_remaining,expected",
    [
        (15, []), (14, [14]), (13, [14]), (8, [14]), (7, [14, 7]),
        (6, [14, 7]), (2, [14, 7]), (1, [14, 7, 1]), (0, [14, 7, 1]),
        (-1, []),
    ],
)
def test_due_milestones_include_missed_boundaries(days_remaining, expected):
    assert due_milestones(days_remaining) == expected


@pytest.mark.parametrize(
    "days_remaining,sent,expected",
    [
        (15, {}, None),
        (14, {}, 14),
        (13, {}, 14),
        (7, {}, 7),
        (5, {}, 7),
        (5, {"14": "sent"}, 7),
        (5, {"7": "sent"}, None),
        (5, {"14": "sent", "7": "sent"}, None),
        (1, {}, 1),
        (1, {"14": "sent"}, 1),
        (1, {"14": "sent", "7": "sent"}, 1),
        (0, {}, 1),
        (-1, {}, None),
    ],
)
def test_select_catch_up_single_most_urgent(days_remaining, sent, expected):
    assert select_catch_up_milestone(days_remaining, sent) == expected


def test_restored_bookkeeping_file_persists_signup_across_fresh_runner(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)
    first_runner = tmp_path / "runner-1"
    first_runner.mkdir()

    # 1) NHPlug 실행이 가입일만 기록하고(아직 경계 아님) 파일을 남깁니다.
    stored, messages = _run(
        first_runner, today=expiry - timedelta(days=30), signup=signup
    )
    assert stored["status"] == "no_alert"
    assert messages == []
    bookkeeping = first_runner / ".nhplug_expiry.json"
    assert bookkeeping.exists()

    # 2) 새 러너(빈 디렉터리)가 캐시에서 북키핑 파일만 복원한 상황을 재현합니다.
    second_runner = tmp_path / "runner-2"
    second_runner.mkdir()
    (second_runner / ".nhplug_expiry.json").write_bytes(bookkeeping.read_bytes())

    result, messages = _run(second_runner, today=expiry - timedelta(days=7))
    assert result["status"] == "alerted"
    assert result["milestone"] == 7
    assert len(messages) == 1

    # 3) 복원할 파일이 전혀 없으면(캐시 miss) 빈 기록에서 fail-soft 로 시작합니다.
    fresh = tmp_path / "runner-3"
    fresh.mkdir()
    missed, missed_messages = _run(fresh, today=expiry - timedelta(days=7))
    assert missed["status"] == "no_signup_date"
    assert missed_messages == []


def test_notify_failure_is_not_recorded_and_retries_until_success(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)
    day = expiry - timedelta(days=14)

    failed, failed_messages = _run(
        tmp_path, today=day, signup=signup, delivered=False
    )
    assert failed["status"] == "notify_failed"
    assert failed["milestone"] == 14
    assert len(failed_messages) == 1
    record = _read_bookkeeping(tmp_path)["accounts"][_FP_A]
    assert "14" not in record["alerts_sent"]

    retried, retried_messages = _run(tmp_path, today=day, delivered=True)
    assert retried["status"] == "alerted"
    assert retried["milestone"] == 14
    assert len(retried_messages) == 1
    record = _read_bookkeeping(tmp_path)["accounts"][_FP_A]
    assert "14" in record["alerts_sent"]

    # 성공 뒤에는 같은 계좌·같은 마일스톤을 다시 보내지 않습니다.
    duplicate, duplicate_messages = _run(tmp_path, today=day, delivered=True)
    assert duplicate["status"] == "no_alert"
    assert duplicate_messages == []


def test_milestone_catch_up_after_paused_scheduler_sends_one_alert(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)

    # D-5: D-14/D-7 경계를 모두 놓쳤지만 가장 긴급한 D-7 하나만 보냅니다.
    first, messages = _run(tmp_path, today=expiry - timedelta(days=5), signup=signup)
    assert first["status"] == "alerted"
    assert first["milestone"] == 7
    assert len(messages) == 1
    record = _read_bookkeeping(tmp_path)["accounts"][_FP_A]
    assert "7" in record["alerts_sent"]
    assert "14" not in record["alerts_sent"]

    # 다음 실행에서도 지나간 D-14 를 소급 발송하지 않습니다.
    second, second_messages = _run(tmp_path, today=expiry - timedelta(days=4))
    assert second["status"] == "no_alert"
    assert second_messages == []
    assert "14" not in _read_bookkeeping(tmp_path)["accounts"][_FP_A]["alerts_sent"]

    # D-1 경계에서는 D-14/D-7 을 건너뛰고 가장 긴급한 D-1 만 보냅니다.
    third, third_messages = _run(tmp_path, today=expiry - timedelta(days=1))
    assert third["status"] == "alerted"
    assert third["milestone"] == 1
    assert len(third_messages) == 1


def test_account_and_epoch_records_are_separated(tmp_path, monkeypatch):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)
    day = expiry - timedelta(days=14)

    monkeypatch.setenv("NHPLUG_STATE_EPOCH", "2")
    first, first_messages = _run(tmp_path, today=day, account_id=_FP_A, signup=signup)
    assert first["status"] == "alerted"

    # 같은 계좌라도 epoch 가 다르면 별도 레코드/알림입니다.
    monkeypatch.setenv("NHPLUG_STATE_EPOCH", "3")
    second, second_messages = _run(tmp_path, today=day, account_id=_FP_A, signup=signup)
    assert second["status"] == "alerted"
    assert len(first_messages) == 1 and len(second_messages) == 1

    # 같은 epoch 의 다른 계좌도 독립적입니다.
    third, third_messages = _run(tmp_path, today=day, account_id=_FP_B, signup=signup)
    assert third["status"] == "alerted"
    assert len(third_messages) == 1

    accounts = _read_bookkeeping(tmp_path)["accounts"]
    assert f"v2:{_FP_A}" in accounts
    assert f"v3:{_FP_A}" in accounts
    assert f"v3:{_FP_B}" in accounts
    assert accounts[f"v2:{_FP_A}"]["epoch"] == "2"
    assert accounts[f"v3:{_FP_A}"]["epoch"] == "3"


def test_other_broker_run_alerts_from_bookkeeping_without_nhplug_api(
    tmp_path, monkeypatch
):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)

    # NHPlug 실행이 가입일을 기록합니다 (경계 전이라 알림 없음).
    seeded, seeded_messages = _run(
        tmp_path, today=expiry - timedelta(days=30), signup=signup
    )
    assert seeded["status"] == "no_alert"
    assert seeded_messages == []

    def _forbidden():
        raise AssertionError("다른 브로커 실행에서 NHPlug 계좌 조회를 호출했습니다")

    monkeypatch.setattr(nhplug_expiry, "_current_account_id", _forbidden)

    # KIS 일일 실행이 NHPlug 북키핑만 읽어 D-7 알림을 보냅니다.
    result, messages = _run(
        tmp_path,
        today=expiry - timedelta(days=7),
        broker="kis",
        broker_mode="demo",
        account_id=None,
    )
    assert result["status"] == "alerted"
    assert result["milestone"] == 7
    assert result["evaluated_accounts"] == 1
    assert len(messages) == 1

    # 같은 날 다른 브로커가 다시 실행해도 중복 알림은 없습니다.
    again, again_messages = _run(
        tmp_path,
        today=expiry - timedelta(days=7),
        broker="kiwoom",
        broker_mode="real",
        account_id=None,
    )
    assert again["status"] == "no_alert"
    assert again_messages == []


def test_other_broker_does_not_mix_foreign_epoch_records(tmp_path, monkeypatch):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)
    day = expiry - timedelta(days=7)

    monkeypatch.setenv("NHPLUG_STATE_EPOCH", "2")
    seeded, _ = _run(tmp_path, today=expiry - timedelta(days=30), signup=signup)
    assert seeded["status"] == "no_alert"

    # 현재 epoch 가 3 이면 epoch 2 북키핑 레코드는 평가하지 않습니다.
    monkeypatch.setenv("NHPLUG_STATE_EPOCH", "3")
    result, messages = _run(
        tmp_path, today=day, broker="kis", broker_mode="demo", account_id=None
    )
    assert result["status"] == "skipped_non_nhplug_demo"
    assert messages == []


@pytest.mark.parametrize("persist", [True, False])
def test_malformed_signup_date_warns_and_skips_alerts_without_blocking(
    tmp_path, monkeypatch, capsys, persist
):
    monkeypatch.setenv(SIGNUP_DATE_ENV, "2026-13-40-SECRET")
    result = check_and_alert_expiry(
        today=date(2026, 1, 1),
        broker="nhplug",
        broker_mode="demo",
        account_id=_FP_A,
        notify_func=lambda *a, **k: True,
        path=str(tmp_path / ".nhplug_expiry.json"),
        persist=persist,
    )
    assert result["status"] == "invalid_signup_date"
    out = capsys.readouterr().out
    assert "2026-13-40-SECRET" not in out
    assert "거래에는 영향 없음" in out
    # 형식 오류는 알림/북키핑 기록 없이 이번 실행만 건너뜁니다.
    assert not (tmp_path / ".nhplug_expiry.json").exists()


def test_notify_exception_is_not_recorded_and_secret_not_logged(
    tmp_path, monkeypatch, capsys
):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)

    def _boom(_message, urgent=False):
        raise RuntimeError("token=SUPER_SECRET_URL")

    monkeypatch.setenv(SIGNUP_DATE_ENV, signup.isoformat())
    result = check_and_alert_expiry(
        today=expiry - timedelta(days=14),
        broker="nhplug",
        broker_mode="demo",
        account_id=_FP_A,
        notify_func=_boom,
        path=str(tmp_path / ".nhplug_expiry.json"),
    )
    assert result["status"] == "notify_failed"
    assert "14" not in _read_bookkeeping(tmp_path)["accounts"][_FP_A]["alerts_sent"]
    captured = capsys.readouterr()
    assert "SUPER_SECRET_URL" not in captured.out
    assert "SUPER_SECRET_URL" not in captured.err


# ── 6b. 비영속 실행(DRY/VERIFY) 알림·기록 생략 ─────────────────────

def test_non_persistent_run_does_not_send_or_record(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)

    result, messages = _run(
        tmp_path,
        today=expiry - timedelta(days=14),
        signup=signup,
        persist=False,
    )

    assert result["status"] == "not_persisted"
    assert result["milestone"] == 14
    assert messages == []
    assert not (tmp_path / ".nhplug_expiry.json").exists()


def test_persistent_run_sends_and_records(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)

    result, messages = _run(
        tmp_path,
        today=expiry - timedelta(days=14),
        signup=signup,
        persist=True,
    )

    assert result["status"] == "alerted"
    assert len(messages) == 1
    record = _read_bookkeeping(tmp_path)["accounts"][_FP_A]
    assert "14" in record["alerts_sent"]


def test_non_persistent_run_does_not_record_milestone_on_existing_bookkeeping(
    tmp_path,
):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)

    # 영속 실행이 가입일만 먼저 기록해 둡니다 (경계 전이라 알림 없음).
    seeded, seeded_messages = _run(
        tmp_path, today=expiry - timedelta(days=30), signup=signup
    )
    assert seeded["status"] == "no_alert"
    assert seeded_messages == []

    # 비영속 실행은 경계일이어도 알림을 보내거나 마일스톤을 기록하지 않습니다.
    result, messages = _run(
        tmp_path, today=expiry - timedelta(days=14), persist=False
    )
    assert result["status"] == "not_persisted"
    assert messages == []
    record = _read_bookkeeping(tmp_path)["accounts"][_FP_A]
    assert "14" not in record["alerts_sent"]


def test_other_broker_non_persistent_run_does_not_send(tmp_path):
    signup = date(2026, 1, 1)
    expiry = expected_expiry(signup)

    seeded, _ = _run(tmp_path, today=expiry - timedelta(days=30), signup=signup)
    assert seeded["status"] == "no_alert"

    result, messages = _run(
        tmp_path,
        today=expiry - timedelta(days=7),
        broker="kis",
        broker_mode="demo",
        account_id=None,
        persist=False,
    )
    assert result["status"] == "not_persisted"
    assert messages == []
    record = _read_bookkeeping(tmp_path)["accounts"][_FP_A]
    assert "7" not in record["alerts_sent"]


@pytest.mark.parametrize(
    "mode,phase,expected",
    [
        ("LIVE", "", True),
        ("LIVE", "SETTLE", True),
        ("LIVE", "EXECUTE", True),
        ("LIVE", "VERIFY", False),
        ("REPAIR", "", True),
        ("REPAIR", "VERIFY", False),
        ("DRY", "", False),
        ("DRY", "SETTLE", False),
        ("BOGUS", "", False),
        ("", "", False),
    ],
)
def test_bookkeeping_persistence_matches_cache_save_guard(
    monkeypatch, mode, phase, expected
):
    import trading_bot

    monkeypatch.setattr(trading_bot, "TRADE_MODE", mode)
    monkeypatch.setenv("RUN_PHASE", phase)
    assert trading_bot._nhplug_expiry_bookkeeping_persisted() is expected


def test_expiry_hook_passes_persistence_flag(monkeypatch):
    import nhplug_expiry as expiry_module
    import trading_bot

    captured = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return {"status": "no_alert"}

    monkeypatch.setattr(expiry_module, "check_and_alert_expiry", _capture)
    monkeypatch.setenv("RUN_PHASE", "")

    monkeypatch.setattr(trading_bot, "TRADE_MODE", "DRY")
    trading_bot._maybe_check_nhplug_expiry()
    assert captured["persist"] is False

    captured.clear()
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "LIVE")
    trading_bot._maybe_check_nhplug_expiry()
    assert captured["persist"] is True


# ── 7. 워크플로 env/cache wiring 정적 검증 (실제 캐시 조작 없음) ─────

def test_workflow_wires_signup_date_and_bookkeeping_cache_paths():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(
        (_ROOT / ".github" / "workflows" / "trade_base.yml").read_text(encoding="utf-8")
    )
    steps = doc["jobs"]["run-trade"]["steps"]
    bot = next(s for s in steps if s.get("name") == "자동매매 봇 실행")
    assert bot["env"]["NHPLUG_SIGNUP_DATE"] == "${{ vars.NHPLUG_SIGNUP_DATE }}"
    # 같은 vars 패턴(NHPLUG_STATE_EPOCH)과 나란히 전달됩니다.
    assert bot["env"]["NHPLUG_STATE_EPOCH"] == "${{ vars.NHPLUG_STATE_EPOCH }}"

    names = [s.get("name") for s in steps]
    cleanup = "예상 만료 북키핑 초기화 (캐시 복원 전)"
    assert cleanup in names
    # stale 작업 디렉터리 파일이 복원된 것처럼 쓰이지 않도록 복원 앞에서 정리합니다.
    assert names.index(cleanup) < names.index("state 캐시 복원")

    restore = next(s for s in steps if s.get("name") == "state 캐시 복원")
    save = next(s for s in steps if s.get("name") == "state 캐시 저장")
    # 거래 state 캐시는 actions/cache version 충돌 방지를 위해 단일 .state.json 만 씁니다.
    for step in (restore, save):
        assert step["with"]["path"] == ".state.json"
        # 같은 네임스페이스 키 가족을 씁니다.
        assert "state-v{0}-nhplug-demo-{1}" in step["with"]["key"]
        assert "vars.NHPLUG_STATE_EPOCH" in step["with"]["key"]

    # 예상 만료 북키핑은 별도 캐시 패밀리(.nhplug_expiry.json + expiry-* 키)로만 다룹니다.
    expiry_restore = next(s for s in steps if s.get("name") == "예상 만료 북키핑 캐시 복원")
    expiry_save = next(s for s in steps if s.get("name") == "예상 만료 북키핑 캐시 저장")
    for step in (expiry_restore, expiry_save):
        assert step["with"]["path"] == ".nhplug_expiry.json"
        assert step["with"]["key"].startswith(
            "expiry-v${{ vars.NHPLUG_STATE_EPOCH }}-nhplug-demo-"
        )
        assert "inputs.broker == 'nhplug' && inputs.broker_mode == 'demo'" in step["if"]

    # restore-keys 도 같은 epoch 네임스페이스만 사용합니다 (foreign namespace 금지).
    restore_keys = restore["with"]["restore-keys"]
    assert "state-v{0}-nhplug-demo-" in restore_keys
    assert "state-nhplug-demo-" not in restore_keys
    # 거래 state 복원이 예상 만료 캐시 패밀리를 매칭하지 않습니다.
    assert "expiry-" not in restore_keys


def test_account_namespace_key_family_matches_workflow(monkeypatch):
    import account_namespace
    import config

    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "3")
    assert account_namespace.cache_key_for("nhplug", "demo", "99") == (
        "state-v3-nhplug-demo-99"
    )
    assert account_namespace.restore_key_prefixes("nhplug", "demo") == [
        "state-v3-nhplug-demo-"
    ]
    # KIS Demo has its own account epoch; real and other brokers retain old formats.
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "1")
    assert account_namespace.cache_key_for("kis", "demo", "99") == "state-v1-kis-demo-99"
    assert account_namespace.cache_key_for("nhplug", "real", "99") == (
        "state-nhplug-real-99"
    )
