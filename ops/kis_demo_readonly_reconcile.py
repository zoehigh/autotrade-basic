#!/usr/bin/env python3
"""KIS Demo 읽기 전용 일괄 대조 + FC-2 구조 증거 (GitHub Actions workflow_dispatch 전용, 1회 실행).

`--execute` 와 정확한 승인 문구가 없으면 자격증명을 읽기 전에 종료합니다. .env 를 읽지 않고, state/cache 를
읽거나 쓰지 않으며, 주문·취소 경로가 없습니다. 출력은 구조 사실뿐(토큰·계좌·주문번호·금액·수량·원문 없음).
Actions 가 아니거나 main ref·workflow_dispatch 가 아니면 실행하지 않습니다.
"""
from __future__ import annotations

import argparse
import datetime
import hmac
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import kis_manual_state  # noqa: E402
from kis_balance_probe import ProbeError  # noqa: E402
from kis_readonly_reconcile import (  # noqa: E402
    RECONCILE_ACK,
    KISDemoReconcileClient,
    SanitizationError,
)

MAX_LOOKBACK_DAYS = 366
_ISO_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="토큰 1회 + 읽기 전용 조회 실행을 명시적으로 승인")
    parser.add_argument("--approval", default="", help="이번 실행 승인 문구; 비밀값이 아님")
    parser.add_argument("--issue-date", default="", help="사용자가 확인한 새 Demo 계좌 개설일 YYYY-MM-DD")
    parser.add_argument("--epoch", default="", help="Environment KIS_STATE_EPOCH 와 같아야 하는 epoch")
    parser.add_argument("--out", default="", help="구조 결과 JSON 을 새 파일로 저장할 경로 (없으면 stdout 만)")
    return parser


def kst_today():
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=9))).date()


def require_actions_context(env):
    if (
        env.get("GITHUB_ACTIONS") != "true"
        or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or env.get("GITHUB_REF") != "refs/heads/main"
    ):
        raise ProbeError("main ref 의 workflow_dispatch(GitHub Actions)에서만 실행할 수 있습니다")


def resolve_dates(issue_date, today):
    if not _ISO_DATE.fullmatch(issue_date or ""):
        raise ProbeError("계좌 개설일은 YYYY-MM-DD 형식이어야 합니다")
    try:
        start = datetime.date.fromisoformat(issue_date)
    except ValueError:
        raise ProbeError("계좌 개설일이 유효한 날짜가 아닙니다") from None
    if start > today or (today - start).days > MAX_LOOKBACK_DAYS:
        raise ProbeError(f"계좌 개설일은 오늘 이전 {MAX_LOOKBACK_DAYS}일 이내여야 합니다")
    return start.strftime("%Y%m%d"), today.strftime("%Y%m%d")


def build_client(env, *, approval, issue_date, epoch, today):
    """모드·epoch·계좌 지문 게이트를 엄격히 확인합니다 (config 임포트·.env 로딩 없음)."""
    require_actions_context(env)
    if str(env.get("BROKER") or "").strip().lower() != "kis":
        raise ProbeError("BROKER=kis 가 명시되지 않았습니다")
    mode = str(env.get("BROKER_MODE") or "").strip().lower()
    if mode != "demo" or str(env.get("KIS_MODE") or "demo").strip().lower() != "demo":
        raise ProbeError("BROKER_MODE/KIS_MODE=demo 가 명시되지 않았습니다")
    configured_epoch = str(env.get("KIS_STATE_EPOCH") or "")
    if not epoch or epoch != configured_epoch:
        raise ProbeError("입력 epoch 가 Environment KIS_STATE_EPOCH 와 다릅니다")
    try:
        guard = kis_manual_state.expected_guard(env, configured_epoch)
    except kis_manual_state.ManualStateError:
        raise ProbeError("KIS Demo epoch/계좌 지문 환경을 검증할 수 없습니다") from None
    expected = str(env.get("KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT") or "")
    if not expected or not hmac.compare_digest(guard["account_id"], expected):
        raise ProbeError("독립 설정된 Demo 계좌 지문과 일치하지 않습니다")
    start, end = resolve_dates(issue_date, today)
    return KISDemoReconcileClient(
        mode=mode,
        approval=approval,
        account_no=env.get("KIS_ACCOUNT_NO"),
        acnt_prdt_cd=env.get("ACNT_PRDT_CD", "01"),
        app_key=env.get("KIS_APP_KEY"),
        app_secret=env.get("KIS_APP_SECRET"),
        fingerprint_secret=env.get("ACCOUNT_FINGERPRINT_SECRET"),
        expected_account_fingerprint=expected,
        issue_date=start,
        end_date=end,
    )


def _write_new(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


def _report_sanitization_failure(diagnostic, out):
    """폐기한 결과 대신 건수 진단만 출력·저장합니다. 저장에 실패해도 실패 종료는 같습니다."""
    text = json.dumps(diagnostic, sort_keys=True, separators=(",", ":"))
    print(text)
    if out:
        try:
            _write_new(out, text + "\n")
        except OSError:
            print("[KIS Demo 대조][실패] 진단 파일을 새로 만들 수 없습니다")


def main(argv=None, env=None, today=None):
    args = _parser().parse_args(argv)
    # 승인 전에는 자격증명을 읽지 않고 Session 도 만들지 않습니다.
    if not args.execute or args.approval != RECONCILE_ACK:
        print("[KIS Demo 대조][차단] --execute 와 이번 실행 승인 문구가 필요합니다")
        return 2
    source = os.environ if env is None else env
    client = None
    try:
        client = build_client(
            source, approval=args.approval, issue_date=args.issue_date, epoch=args.epoch,
            today=today or kst_today(),
        )
        result = client.reconcile()
        text = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if args.out:
            _write_new(args.out, text + "\n")
        print(text)
        return 0 if result["overall"] == "complete" else 2
    except SanitizationError as error:
        _report_sanitization_failure(error.diagnostic, args.out)
        return 2
    except ProbeError as error:
        print(f"[KIS Demo 대조][실패] {error}")
        return 2
    except OSError:
        print("[KIS Demo 대조][실패] 결과 파일을 새로 만들 수 없습니다")
        return 2
    finally:
        if client is not None:
            client.close()


if __name__ == "__main__":
    raise SystemExit(main())
