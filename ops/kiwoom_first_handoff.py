#!/usr/bin/env python3
"""Kiwoom Demo **전용 첫 핸드오프 진입점** — 초기 스냅샷 소모 + 같은 프로세스의 첫 SETTLE.

  kiwoom_first_handoff.py MANIFEST

정기 파이프라인(DRY/일반 SETTLE/persist=False)은 원장에 쓰지 않습니다. 쓰기는 이 진입점만 하며,
`consume_first_handoff` 가 성공 반환을 확인한 경우에만 **이 프로세스 메모리 안에** 능력이 생기고
같은 프로세스의 `trading_bot.main()` 첫 SETTLE 이 종목당 1회 채택합니다 (환경변수/파일/캐시로 전달 불가).
TRADE_MODE=LIVE 이고 RUN_PHASE=SETTLE 이 아니면 소모 전에 중단합니다.
첫 SETTLE 이 정산을 커밋·저장하지 못하면 state 는 INITIAL 로 남고 원장은 소모된 채라 이후 모든 잡이 거부합니다
(별도 승인된 수동 복구만). 종료 코드: 0/그 외 = trading_bot 결과, 1 = 차단, 3 = 쓰기 결과 불명(재시도 금지).
원장 백엔드는 기본 BlockedLedger 라서 별도 승인된 백엔드가 코드에 주입되기 전에는 항상 1 로 끝납니다.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def main(argv=None, env=None, run_pipeline=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    if len(argv) != 1:
        print("usage: kiwoom_first_handoff.py MANIFEST")
        return 2
    if str(env.get("TRADE_MODE", "")).strip().upper() != "LIVE" or str(env.get("RUN_PHASE", "")).strip().upper() != "SETTLE":
        print("[첫 핸드오프][차단] TRADE_MODE=LIVE 및 RUN_PHASE=SETTLE 에서만 실행합니다 (소모 전 중단)")
        return 1
    import kiwoom_init_ledger as lm
    import kiwoom_manual_init as mi

    try:
        import config  # noqa: F401  (state/namespace 설정 로드)

        mi.consume_first_handoff(env, argv[0])
    except lm.AppendAmbiguous as error:
        print(f"[첫 핸드오프][불명] {error} — 재시도 금지, 원장 상태를 수동 확인하세요")
        return 3
    except (mi.InitBlocked, lm.LedgerError, OSError, RuntimeError, ValueError) as error:
        print(f"[첫 핸드오프][차단] {type(error).__name__}: {error}")
        return 1
    if run_pipeline is None:
        import trading_bot

        run_pipeline = trading_bot.main
    return run_pipeline()


if __name__ == "__main__":
    sys.exit(main())
