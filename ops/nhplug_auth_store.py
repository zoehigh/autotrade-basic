#!/usr/bin/env python3
"""NH LIFECYCLE 인증 임시 저장소 CLI — `ops/run_lifecycle.sh` 전용 (브로커 API·토큰 발급 없음).

  init  --base DIR --key KEY   lifecycle 전용 디렉터리를 한 번만 만들고 **경로만** 표준출력에 냅니다.
  close PATH                   디렉터리를 지웁니다 (terminal close 성공 시에만 claim 도 지움) (이미 없으면 종료코드 0).

토큰·키·시크릿은 출력하지 않습니다. 실패는 종료코드 1 + 사유(비밀값 없음)를 표준오류로 냅니다.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from broker.nhplug.auth_store import NHPlugAuthStoreError, close_store, init_store  # noqa: E402


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("--base", required=True)
    init.add_argument("--key", required=True)
    close = sub.add_parser("close")
    close.add_argument("path")
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            print(init_store(args.base, args.key))
        else:
            close_store(args.path)
    except NHPlugAuthStoreError as error:
        print(f"[NHPLUG 인증 저장소] {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"[NHPLUG 인증 저장소] 파일 시스템 오류 ({type(error).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
