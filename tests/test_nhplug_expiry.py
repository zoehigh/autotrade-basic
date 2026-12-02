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
    SIGNUP_DATE_ENV,
    add_months,
    check_and_alert_expiry,
    expected_expiry,
    load_bookkeeping,
    parse_signup_date,
    select_milestone,
)

_FP_A = "hmac-sha256:" + "a" * 64
_FP_B = "hmac-sha256:" + "b" * 64


def _run(tmp_path, *, today, account_id=_FP_A, notify=None, signup=None, **kwargs):
    if signup is not None:
        import os

        os.environ[SIGNUP_DATE_ENV] = signup.isoformat()
    messages = notify if notify is not None else []
    result = check_and_alert_expiry(
        today=today,
        broker="nhplug",
        broker_mode="demo",
        account_id=account_id,
        notify_func=lambda message, urgent=False: messages.append((message, urgent)),
        path=str(tmp_path / ".nhplug_expiry.json"),
        **kwargs,
    )
    return result, messages


@pytest.fixture(autouse=True)
def _clear_signup_env(monkeypatch):
    monkeypatch.delenv(SIGNUP_DATE_ENV, raising=False)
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
