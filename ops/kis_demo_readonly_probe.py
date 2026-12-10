#!/usr/bin/env python3
"""KIS Demo NASD/AMEX read-only balance probe (no .env loading, no output files).

This command is deliberately inert without both --execute and the exact --approval phrase.
Credentials are read only from process environment and are never printed or persisted. It only
prints the scrubbed structural record returned by kis_balance_probe.
"""
from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import kis_manual_state  # noqa: E402
from kis_balance_probe import ProbeError  # noqa: E402
from kis_readonly_transport import KISDemoReadOnlyClient, TOKEN_ACK  # noqa: E402


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="토큰 1회와 NASD/AMEX 잔고 읽기 실행을 명시적으로 승인")
    parser.add_argument("--approval", default="", help="이번 실행 승인 문구; 비밀값이 아님")
    return parser


def build_client(env, *, approval):
    """Resolve strict mode/account gates without importing config or loading .env."""
    if str(env.get("BROKER") or "").strip().lower() != "kis":
        raise ProbeError("BROKER=kis 가 명시되지 않았습니다")
    mode = str(env.get("BROKER_MODE") or env.get("KIS_MODE") or "").strip().lower()
    if mode != "demo":
        raise ProbeError("BROKER_MODE/KIS_MODE=demo 가 명시되지 않았습니다")
    epoch = str(env.get("KIS_STATE_EPOCH") or "")
    try:
        guard = kis_manual_state.expected_guard(env, epoch)
    except kis_manual_state.ManualStateError:
        raise ProbeError("KIS Demo epoch/계좌 지문 환경을 검증할 수 없습니다") from None
    expected = str(env.get("KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT") or "")
    if not expected or not hmac.compare_digest(guard["account_id"], expected):
        raise ProbeError("독립 설정된 Demo 계좌 지문과 일치하지 않습니다")
    return KISDemoReadOnlyClient(
        mode=mode,
        approval=approval,
        account_no=env.get("KIS_ACCOUNT_NO"),
        acnt_prdt_cd=env.get("ACNT_PRDT_CD", "01"),
        app_key=env.get("KIS_APP_KEY"),
        app_secret=env.get("KIS_APP_SECRET"),
        fingerprint_secret=env.get("ACCOUNT_FINGERPRINT_SECRET"),
        expected_account_fingerprint=expected,
    )


def main(argv=None, env=None):
    args = _parser().parse_args(argv)
    # Fail before reading credentials or creating a Session unless the invocation is explicit.
    if not args.execute or args.approval != TOKEN_ACK:
        print("[KIS Demo 읽기 전용][차단] --execute 와 이번 실행 승인 문구가 필요합니다")
        return 2
    source = os.environ if env is None else env
    client = None
    try:
        client = build_client(source, approval=args.approval)
        result = client.probe(exchanges=("NASD", "AMEX"))
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 0 if all(item.get("status") == "complete" for item in result["exchanges"]) else 2
    except ProbeError as error:
        print(f"[KIS Demo 읽기 전용][실패] {error}")
        return 2
    finally:
        if client is not None:
            client.close()


if __name__ == "__main__":
    raise SystemExit(main())
