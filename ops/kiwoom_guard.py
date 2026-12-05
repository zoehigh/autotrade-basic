#!/usr/bin/env python3
"""Kiwoom Demo 신뢰 가드 CLI — 워크플로 전용 (브로커 API·자격증명 사용 없음).

  emit                   기대 가드를 계산해 GITHUB_OUTPUT 형식(key=value)으로 출력
  check-state FILE       state JSON 의 모든 종목 가드가 기대값과 같은지 검사 (다르면 exit 1)
  check-digest DIGEST    현재 기대 가드의 요약이 DIGEST(preview 에 묶인 값)와 같은지 검사

필요한 환경변수: KIWOOM_STATE_EPOCH, ACCOUNT_FINGERPRINT_SECRET, KIWOOM_ACCOUNT_BINDING
(없으면 BROKER_ACCOUNT_BINDING). 값은 출력하지 않습니다(지문 요약만).
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import kiwoom_trusted_guard as tg  # noqa: E402


def main(argv=None, env=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    try:
        expected = tg.expected_guard(env)
    except tg.TrustedGuardError as error:
        print(f"[Kiwoom 가드][실패] {error}")
        return 1
    cmd = argv[0] if argv else ""
    if cmd == "emit":
        print(f"namespace={expected['namespace']}")
        print(f"account_fingerprint={expected['account_id']}")
        print(f"digest={tg.provenance_digest(expected)}")
        return 0
    if cmd == "check-digest" and len(argv) == 2:
        if tg.provenance_digest(expected) != argv[1]:
            print("[Kiwoom 가드][실패] 현재 epoch/계좌 기대값이 preview 때와 다릅니다 — 승인 대기 중 변경됨")
            return 1
        print("[Kiwoom 가드] preview 출처와 현재 기대값 일치")
        return 0
    if cmd == "check-state" and len(argv) == 2:
        try:
            data = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            print(f"[Kiwoom 가드][실패] state 를 읽을 수 없습니다: {type(error).__name__}")
            return 1
        problems = tg.state_problems(data, expected)
        for p in problems:
            print(f"[Kiwoom 가드][실패] {p}")
        if problems:
            return 1
        print("[Kiwoom 가드] state 가드가 현재 기대 epoch/계좌와 일치")
        return 0
    print("usage: kiwoom_guard.py emit | check-state FILE | check-digest DIGEST")
    return 2


if __name__ == "__main__":
    sys.exit(main())
