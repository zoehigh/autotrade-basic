#!/usr/bin/env python3
"""NHPlug Demo 수동 초기 state CLI — 오프라인, 브로커 API·토큰·주문 기능 없음.

  generate        초기 state 를 만들어 새 파일로 저장 (이미 있으면 거부)
  validate        파일이 기대 초기 state 인지 검증 (읽기 전용)
  install         검증 + 운영자 확인 문구 대조 후 대상 경로에 no-clobber 설치
  verify-restored 복원한 파일이 기대 hash + 가드와 정확히 같은지 확인 (읽기 전용)
  check-symbols   입력 종목이 별도 제공한 운영 SYMBOLS 전체와 같은지 확인
  ack-text        설치 확인 문구를 계산해 출력 (비밀 아님: hash + namespace + 가드 요약)

필요한 환경변수: ACCOUNT_FINGERPRINT_SECRET, NHPLUG_ACCT_NO. epoch 는 --epoch 로 명시합니다.
.env 를 읽지 않으며 config/pipeline/broker 를 import 하지 않습니다. 계좌번호·비밀값은 출력하지 않습니다.
install 은 STATE_FILE(환경변수)이 지정돼 있으면 --target 이 같은 파일인지 확인합니다 (.env 의 STATE_FILE 선언은 거부).
절차: docs/nhplug-demo-account-rotation.md §3
"""
import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import nhplug_manual_state as ms  # noqa: E402
from state_path import StatePathError, require_state_file  # noqa: E402


def _parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(s, *, need_hash=False, need_digest=False):
        s.add_argument("--symbols", required=True, help="설정된 전체 종목, 예: TQQQ:NAS,SOXL:AMS (SYMBOLS 형식)")
        s.add_argument("--operational-symbols", required=True,
                       help="독립 확인한 운영 SYMBOLS 원문 (도구는 env/.env를 읽지 않음)")
        s.add_argument("--epoch", required=True, help="NHPLUG_STATE_EPOCH (1~99)")
        s.add_argument("--expected-sha256", required=need_hash)
        s.add_argument("--expected-guard-digest", required=need_digest,
                       help="운영자가 별도 계산한 기대 가드 요약(비밀 아님)")

    g = sub.add_parser("generate")
    common(g)
    g.add_argument("--out", required=True)
    v = sub.add_parser("validate")
    common(v, need_hash=True)
    v.add_argument("--file", required=True)
    i = sub.add_parser("install")
    common(i, need_hash=True, need_digest=True)
    i.add_argument("--source", required=True)
    i.add_argument("--target", required=True)
    i.add_argument("--ack", required=True, help="`ack-text` 가 출력한 확인 문구 전체")
    r = sub.add_parser("verify-restored")
    common(r, need_hash=True, need_digest=True)
    r.add_argument("--file", required=True)
    a = sub.add_parser("ack-text")
    common(a, need_hash=True)
    return p


def _check_digest(guard, expected_digest):
    if expected_digest is not None and ms.provenance_digest(guard) != expected_digest:
        raise ms.ManualStateError("기대 계좌 가드 요약이 현재 epoch/계좌 계산값과 다릅니다")


def run(argv, env):
    if argv and argv[0] == "check-symbols":
        sub = argparse.ArgumentParser(prog="check-symbols")
        sub.add_argument("--symbols", required=True)
        sub.add_argument("--operational", default="", help="운영 SYMBOLS (비면 NHPlug 기본값)")
        opts = sub.parse_args(argv[1:])
        symbols = ms.require_symbols_match_operational(opts.symbols, opts.operational)
        print(f"[종목 확인] 운영 SYMBOLS 전체와 일치: {symbols}")
        return 0
    args = _parser().parse_args(argv)
    # Both values are explicit; the operational list must be obtained independently by the operator.
    symbols = ms.require_symbols_match_operational(args.symbols, args.operational_symbols)
    guard = ms.expected_guard(env, args.epoch)
    _check_digest(guard, args.expected_guard_digest)
    digest = ms.provenance_digest(guard)
    if args.cmd == "generate":
        data, sha = ms.generate(symbols, guard)
        ms.write_new_file(args.out, data)
        print(f"[생성] namespace={guard['namespace']} symbols={symbols}")
        print(f"[생성] sha256={sha}")
        print(f"[생성] guard_digest={digest}")
        print("[생성] 주문·브로커 호출 없음. 운영 중 재초기화/재사용 금지(사람 절차).")
    elif args.cmd == "validate":
        data = ms.read_regular_file(args.file)
        ms.require_valid(data, symbols=symbols, guard=guard, expected_sha256=args.expected_sha256)
        print(f"[검증] 통과 sha256={ms.sha256_hex(data)} namespace={guard['namespace']}")
    elif args.cmd == "ack-text":
        print(ms.install_ack_text(guard, args.expected_sha256))
    elif args.cmd == "install":
        # STATE_FILE 을 지정한 환경에서는 봇이 읽는 파일에만 설치합니다.
        require_state_file(args.target, env)
        sha = ms.install_initial_state(
            args.source, args.target, symbols=symbols, guard=guard,
            expected_sha256=args.expected_sha256, ack=args.ack,
        )
        print(f"[설치] 완료 sha256={sha} namespace={guard['namespace']} (주문 없음)")
    elif args.cmd == "verify-restored":
        data = ms.read_regular_file(args.file)
        ms.require_valid(data, symbols=symbols, guard=guard, expected_sha256=args.expected_sha256)
        print(f"[복원 확인] hash+가드 일치 sha256={ms.sha256_hex(data)} — 운영 시작은 별도 승인")
    return 0


def main(argv=None, env=None):
    try:
        return run(list(sys.argv[1:] if argv is None else argv), os.environ if env is None else env)
    except ms.ManualStateError as error:
        print(f"[NHPlug 수동 초기화][실패] {error}")
        return 1
    except StatePathError as error:
        print(f"[NHPlug 수동 초기화][실패] {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
