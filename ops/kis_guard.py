#!/usr/bin/env python3
"""KIS Demo 신뢰 가드 CLI — 워크플로 전용 (브로커 API·자격증명 사용 없음).

  emit    기대 가드를 계산해 GITHUB_OUTPUT 형식(key=value)으로 출력 (namespace, account_fingerprint, digest)

필요한 환경변수: KIS_STATE_EPOCH, ACCOUNT_FINGERPRINT_SECRET, KIS_ACCOUNT_NO. 계좌번호·비밀값은 출력하지 않습니다.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import kis_trusted_guard as tg  # noqa: E402


def main(argv=None, env=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    try:
        expected = tg.expected_guard(env)
    except tg.TrustedGuardError as error:
        print(f"[KIS 가드][실패] {error}")
        return 1
    if argv == ["emit"]:
        print(f"namespace={expected['namespace']}")
        print(f"account_fingerprint={expected['account_id']}")
        print(f"digest={tg.provenance_digest(expected)}")
        return 0
    print("usage: kis_guard.py emit")
    return 2


if __name__ == "__main__":
    sys.exit(main())
