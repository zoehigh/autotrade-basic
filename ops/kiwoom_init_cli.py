#!/usr/bin/env python3
"""Kiwoom Demo 수동 초기화 CLI — 전용 쓰기 단계 (브로커 API·주문 없음, 정기 실행과 별개).

  init MANIFEST      승인 소모(INIT_STARTED) + T=0 state 설치, 비공개 manifest 생성
  install MANIFEST   (새 러너) 복원 state 해시 증명 후 INSTALLED
  (첫 핸드오프는 CLI 가 아니라 전용 첫 SETTLE 호출이 같은 호출 안에서 소모합니다 —
   KIWOOM_FIRST_HANDOFF_MANIFEST 지정, docs/kiwoom-demo-state-epoch.md)
  sign KEY_FILE PAYLOAD_FILE   운영자 오프라인 승인 서명 (개인키 파일은 러너에 두지 않음)

종료 코드: 0 성공 / 1 차단(아무것도 소모 안 됐거나 수동 확인 필요) / 2 사용법 / 3 쓰기 결과 불명(재시도 금지).
원장 백엔드는 기본 BlockedLedger 라서, 별도 승인된 백엔드가 코드에 주입되기 전에는 모두 1 로 끝납니다.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def main(argv=None, env=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    env = os.environ if env is None else env
    cmd = argv[0] if argv else ""
    import kiwoom_init_ledger as lm
    import kiwoom_manual_init as mi

    if cmd == "sign" and len(argv) == 3:
        key = bytes.fromhex(Path(argv[1]).read_text(encoding="utf-8").strip())
        print(mi.sign_approval(key, json.loads(Path(argv[2]).read_text(encoding="utf-8"))))
        return 0
    if cmd not in ("init", "install") or len(argv) != 2:
        print("usage: kiwoom_init_cli.py init|install MANIFEST | sign KEY_FILE PAYLOAD_FILE")
        return 2
    try:
        import config

        ledger = lm.WritableLedger(lm.get_ledger())
        if cmd == "init":
            symbols = [c["symbol"] for c in config.SYMBOLS]
            mi.initialize(env, ledger, argv[1], symbols)
        else:
            mi.install(env, ledger, argv[1])
    except lm.AppendAmbiguous as error:
        print(f"[수동 초기화][불명] {error} — 재시도 금지, 원장 상태를 수동 확인하세요")
        return 3
    except (mi.InitBlocked, lm.LedgerError, OSError, RuntimeError, ValueError) as error:
        print(f"[수동 초기화][차단] {type(error).__name__}: {error}")
        return 1
    print(f"[수동 초기화] {cmd} 완료")
    return 0


if __name__ == "__main__":
    sys.exit(main())
