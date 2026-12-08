# Kiwoom Demo 수동 전환 (최소 절차) — 운영자 통제 모델

Kiwoom Demo 정기 실행(DRY/LIVE/PREVIEW/APPROVE/EXECUTE)은 **state 를 만들지 않습니다.**
없음(`missing`)·종목 누락(`symbol_missing`)·손상(`corrupt`)·가드 불일치는 모두 계획/승인/주문 **이전에** 거부됩니다.
새 state 는 이 문서의 **수동 절차**로만 설치합니다. 자동 부트스트랩(grant/claim)은 제거되었습니다.

## 무엇을 보증하고 무엇을 보증하지 않는가

| 기술이 강제하는 것 | 사람 절차로만 통제되는 것 (기술 보증 아님) |
|---|---|
| 초기 state 생성·검증·설치 도구에 broker/market_data/telegram/trading_bot/config(.env) import 와 주문 기능 없음 | **운영 중 재초기화·초기 state(genesis) 재사용 금지** — 기술적으로 완전히 탐지할 수 없음 |
| 초기 state 는 설정된 전체 종목·T=0·보유 0·순투입 0·빈 원장/주문/fence·비활성 리버스 | 같은 입력으로 **중복 생성**해도 같은 해시가 나옴(주문이 아님) — 중복 설치/재사용은 운영자 책임 |
| epoch/계좌 가드는 #39 `kiwoom_trusted_guard` 로 독립 계산, 다르면 거부 | 설치 확인 문구는 **절차적 확인**이지 1회용 암호학적 증명이 아님 |
| 설치는 대상이 있으면(심볼릭 링크·동시 경쟁 포함) 덮어쓰지 않음, 검증 실패 시 아무것도 만들지 않음 | 암호화·해시는 "최신/미사용"을 증명하지 않음 |
| 정기 경로·저장 경로는 state 를 mint 하지 않음 (DRY/LIVE 모두). 유효 JSON 이어도 필수 운영 필드 누락/타입 오류/NaN/중복 키가 있으면 기본값으로 채우지 않고 거부 (Kiwoom Demo 한정, 정상 진행 state 는 통과) | 캐시 퇴출 후의 **과거 이력은 도구가 알 수 없음** — 운영자가 승인한 **잔여 위험** |

## 절차 체크리스트

0. **동시 실행 중지**: 거래(trade_kiwoom_demo), repair, init/install, backup 워크플로가 모두 실행 중이 아님을 확인하고
   전환이 끝날 때까지 시작하지 않습니다. 이전 실행의 **불확실 상태**(주문 접수 불명, fence, 미정산)가 있으면
   재시도하기 전에 먼저 **정산/조정**합니다. 이 도구는 불확실한 주문을 자동 재시도하지 않습니다.
1. **읽기 전용 계좌 확인 (별도 승인)**: 계좌 신원·보유·미체결 주문·잔고를 읽기 전용으로 확인합니다. 이 저장소의 도구는
   API 를 호출하지 않으며, 이 확인은 별도로 승인받은 사람 절차입니다. 보유 0 · 미체결 0 일 때만 계속합니다
   (아니면 초기 state 가 틀립니다 — 중단).
2. **epoch/라벨 정리**: 새 계좌 = 새 `KIWOOM_ACCOUNT_BINDING` 라벨 + **새 epoch**. 이전에 쓴 epoch 를 재사용하지 않습니다.
   `ACCOUNT_FINGERPRINT_SECRET` 은 회전하지 않습니다. epoch/비밀값 관리는 운영자가 기록합니다.
3. **생성 확인 (`generate_only`, 기본)**: Actions `Kiwoom Demo manual state install` 을 `mode=generate_only`,
   `symbols` 만 입력해 실행합니다. `ACCOUNT_FINGERPRINT_SECRET` 은 Environment 밖으로 꺼내지 않습니다.
   main ref·전체 종목·epoch·같은 epoch 캐시 0건을 확인한 뒤 초기 state 를 임시로 만들어 검증하고 지웁니다.
   state·캐시·artifact 는 남기지 않습니다.
4. **재현성 확인과 값 검토**: 같은 실행의 새 러너가 다시 만들어 `sha256`·`guard_digest` 가 같을 때만
   `expected_sha256`·`expected_guard_digest`·`confirm` 문구를 요약에 출력합니다(비밀 아님).
   이것은 **실행 재현성 확인**이며 독립적인 코드 검증이 아닙니다 (같은 코드·같은 비밀값).
   잘못 설정한 계좌 라벨/epoch 는 잡지 못하므로 승인자가 Environment 변수를 직접 확인합니다.
5. **승인 + 비공개 기록**: 작업자≠승인자 승인. 비공개 기록에 아래를 묶어 남깁니다 (저장소/공개 로그 밖).
   - epoch · 계좌 라벨/가드 요약 · initial state sha256 · 설치 캐시 키(`state-vN-kiwoom-demo-<run_id>`)
   - 설치 workflow 의 run id + attempt · 새 러너 확인 결과 · 운영 시작 승인 · 복구 결정
6. **설치 (별도 승인)**: 같은 워크플로를 `mode=install` 로 실행합니다 (입력: symbols, 승인한 expected_sha256,
   expected_guard_digest, confirm). install 은 (a) 같은 epoch 캐시가 **0건**임을 캐시 API 로 확인 — 서비스 오류·
   해석 불가는 실패, (b) 오프라인과 같은 코드로 생성·검증·no-clobber 설치, (c) gpg 암호화 + 복호화 왕복 +
   바이트·해시 비교(실패 시 이후 단계 없음), (d) 정확한 키로 캐시 저장, (e) 암호화본만 artifact 업로드합니다.
   워크플로는 캐시에 접근하기 **전에** (두 잡 모두) ① 실행 ref 가 운영 ref(`refs/heads/main`)인지, ② 입력 종목이 운영
   `vars.SYMBOLS`(비어 있으면 Kiwoom 기본값 `TQQQ:NAS,SOXL:NYS`) **전체와 정확히 같은지**(부분집합·초과·거래소 불일치 거부,
   `config` 와 같은 정규화 규칙)를 확인하고 아니면 실패합니다. feature ref 에서 만든 캐시와 그 ref 의 새 러너 확인은
   운영 거래의 증거가 아닙니다. 비공개 암호화 기록(`install-record-kiwoom-demo.gpg`)에 ref·코드 SHA·run id/attempt·epoch·
   initial hash·가드 요약·캐시 키가 들어갑니다 (평문은 업로드/출력하지 않음).
   **이 저장소의 작업/테스트는 이 워크플로를 실행하지 않았습니다.**
   - 로컬 설치가 필요하면 `install` 서브커맨드를 같은 인자로 사용합니다 (기존 파일 거부).
   - 기존 state 가 있는 상태에서의 덮어쓰기 방지는 "새 러너에 파일이 없음"에 의존하지 않고 위 캐시 0건 확인에 의존합니다.
     (캐시가 퇴출된 뒤의 과거는 알 수 없음 → 잔여 위험.)
7. **새 러너 확인**: 워크플로의 `confirm` 잡이 **새 러너**에서 정확한 키(restore-keys 없음, miss 면 실패)로 복원하고
   hash + 계좌 가드를 확인합니다. 통과 전에는 거래를 승인하지 않습니다.
8. **init 종료**: 설치 결과를 비공개 기록에 남기고 init 작업을 닫습니다. artifact 는 만료(7일)되므로 **독립 보관**
   (저장소 밖 안전한 곳에 암호화본 + sha256)을 반드시 별도로 합니다. 암호화·해시는 "최신/미사용"을 증명하지 않습니다.
9. **운영 시작 (별도 승인)**: 위가 모두 끝난 뒤 별도 승인으로만 정기 거래를 켭니다. 첫 SETTLE/DRY 로 state 채택을 확인하고
   LIVE 는 그 다음입니다.

## 모의계좌 갱신 시

1. 정기 실행을 끄고 진행 중 실행·미정산이 없는지 확인한 뒤 기존 state 를 백업합니다.
2. API 키 두 개 갱신, **epoch 증가**, `KIWOOM_ACCOUNT_BINDING` 갱신. 지문 비밀값은 유지합니다.
3. 전체 계좌 대조([감사 문서](kiwoom-demo-account-audit.md))를 실행합니다. 인증도 여기서 확인되므로
   토큰/계좌 프로브는 장애 진단용입니다. 예수금은 사용자가 앱에서 확인합니다.
4. `generate_only` → 승인 → `install` → DRY → Demo LIVE (각 단계 별도 승인).

현재 전체 대조는 `KIWOOM_AUDIT_EXPECTED_ACCOUNT` 에 **10자리**가 필요합니다. 앱에 표시되는 8자리 기준 대조는
후속 유지보수 과제이며 아직 구현되지 않았습니다. 그때까지는 [형식 프로브](kiwoom-demo-account-format-probe.md)로
뒤 2자리를 확인합니다.

## 금지·주의

- **운영 중 재초기화 금지, 초기 state(genesis) 재사용 금지** (사람 절차). 거래가 시작된 뒤 같은 initial hash 를 다시 설치하면
  진행된 사이클을 T=0 으로 되돌립니다. 기술적으로 이를 항상 탐지할 수 없습니다.
- 기존 repair rewind 로 genesis 를 만들지 않습니다. `TRADE_MODE=REPAIR`/`STATE_*_ONLY` 로 새 state 를 만들 수 없습니다
  (저장 경로가 Kiwoom Demo 에서 새 파일/종목을 거부).
- **복구**: 캐시 유실·손상 시 `조정된 현재 운영 스냅샷`(독립 보관 백업 + 브로커 이력 대조)으로 복구합니다.
  **초기 state 로 자동 복귀하지 않습니다** (이 도구/워크플로를 복구 수단으로 쓰지 않음). 원인을 모르거나 주문이 불확실하면
  재시도 전에 조정을 먼저 합니다.
- 새 종목을 `SYMBOLS` 에 추가하면 `symbol_missing` 으로 거부됩니다 — 이 절차를 새 epoch 로 다시 수행해야 합니다
  (기존 사이클이 있으면 이 절차를 쓰지 않고 별도 승인된 복구 절차).
- 실시간 라이브 승인/실행기 모델은 없습니다. 이 절차는 주문을 만들거나 보내지 않습니다.

## 도구

| 파일 | 역할 |
|---|---|
| `src/kiwoom_manual_state.py` | 순수 생성/검증/설치 (stdlib + `kiwoom_trusted_guard` 만) |
| `ops/kiwoom_manual_transition.py` | CLI: `generate` · `validate` · `ack-text` · `install` · `verify-restored` |
| `.github/workflows/kiwoom_manual_state_install.yml` | 수동 dispatch 전용: 생성 확인(`generate_only`)·캐시 설치(`install`) (권한 최소, 브로커 비밀 없음) |

테스트: `tests/test_kiwoom_manual_transition.py` (기술 요건), 이 문서 체크리스트는 사람 절차이며 기술 테스트로 대체되지 않습니다.
