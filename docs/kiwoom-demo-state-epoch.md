# Kiwoom Demo state epoch · 신뢰 가드 · 첫 초기화 부트스트랩

NHPlug Demo 와 같은 `account_namespace` 계약을 Kiwoom Demo 에 적용합니다.
병합만으로는 활성화되지 않습니다 (`KIWOOM_STATE_EPOCH` 미설정 = fail-closed, claim 저장소 없음 = 초기화 차단).

## 네임스페이스
- 캐시 키 `state-v<KIWOOM_STATE_EPOCH>-kiwoom-demo-<run_id>`, restore-keys 는 같은 epoch 접두사 하나뿐
  (옛 `state-kiwoom-demo-`·다른 epoch 폴백 없음). epoch 는 1~99, 코드에 하드코딩하지 않습니다.
- KIS/Kiwoom Real/NHPlug/Meritz 의 캐시 키·path(`.state.json` 단일)는 바뀌지 않습니다.
- state/Evidence/Plan/Approval 은 `account_guard`(namespace+broker/mode+HMAC 지문)가 없거나 다르면
  채택·저장을 거부합니다.
- 예상 만료 북키핑(`.nhplug_expiry.json`)은 NHPlug Demo 전용 별도 캐시 패밀리이며 Kiwoom 은 없습니다(변경 없음).

## 계좌 지문 (`pipeline._broker_identity`)
Kiwoom Demo 는 계좌번호가 없어 **`ACCOUNT_FINGERPRINT_SECRET` + `KIWOOM_ACCOUNT_BINDING`(또는
`BROKER_ACCOUNT_BINDING`) 라벨**로만 지문을 만듭니다(HMAC `binding:<라벨>`). 자격증명 해시 폴백은 쓰지 않습니다.
- 앱키/시크릿 갱신은 지문·epoch 를 바꾸지 않습니다 (입력이 아님) — epoch 자동 bump/리셋 없음.
- 새 계좌 = 운영자가 **수동으로** 새 라벨 + 새 epoch + 새 grant 를 설정합니다.
- **라벨은 운영자가 정하는 값이며 실제 브로커 계좌 신원을 증명하지 않습니다**(API 조회 없음). 잘못된 라벨을
  붙이면 가드는 통과합니다 — 새 계좌 연결 시 읽기 전용 잔고 확인(핸드오프 C-1)로 사람이 대조해야 합니다.
- DRY/LIVE 모두 비밀값·라벨 필수(없으면 중단) → 동일 지문. `ACCOUNT_FINGERPRINT_SECRET` 을 바꾸면 지문이
  달라져 기존 state 는 거부됩니다(fail-closed). 회전하지 마세요.

## 현재 epoch/계좌 신뢰 가드 (backup · verify · repair)
검증 대상(스냅샷/Evidence)의 가드는 "존재"가 아니라 **독립적으로 계산한 기대값과 정확히 일치**해야 합니다.
기대값 = `src/kiwoom_trusted_guard.py` 가 현재 `KIWOOM_STATE_EPOCH` + 라벨 + 지문 비밀값에서 계산
(스냅샷/Evidence 에서 도출하지 않음). 브로커 자격증명은 필요 없습니다. 워크플로 CLI: `ops/kiwoom_guard.py`.
- **backup_state.yml** (`backup_kiwoom` 잡, `kiwoom-demo` Environment): 복원 **전에** 키가 현재 epoch 형식인지
  대조 → 복원 → 암호화 **전에** 모든 종목 가드를 기대값과 대조. 기존 매트릭스 잡은 Kiwoom 키를 거부합니다.
- **trade_base → verify.yml**: 거래 잡이 기대 namespace/지문(비밀 아님)을 계산해 verify 로 전달하고,
  `ops/verify_run.py` 는 이를 Evidence 가드와 정확히 비교합니다(없으면 검증 불가). 다른 브로커는 불변.
- **repair_reverse_ledger_rewind.yml** (Kiwoom 만): preview 가 복원본의 가드를 기대값과 대조하고 복원본 SHA 와
  기대 가드 요약을 출력 → backup 은 같은 SHA 일 때만 암호화 → apply 는 복원 **전에** 현재 변수/시크릿에서 새로
  계산한 요약을 preview 값과 대조하고, 복원 후 SHA·가드를 다시 확인한 뒤에만 복구합니다. 승인 대기 중
  epoch/라벨/비밀값이 바뀌면 쓰기 전에 실패합니다. 봇 단계에는 지문 비밀값/라벨만 주입합니다.
- 한계: 이 비교는 **현재 설정된** epoch/라벨과의 일치만 증명합니다. 워크플로 실행 자체는 이 저장소의
  오프라인 fixture 로 검증했고 실제 Actions 에서는 실행하지 않았습니다.

## 첫 초기화 계약 (`src/state_bootstrap.py`) — Kiwoom Demo 에만 적용 (NHPlug Demo 는 기존 규칙)
캐시 miss 는 T=0 권한이 아닙니다. 첫 LIVE 주문 전에:
1. state `missing/symbol_missing` 만 대상 (`corrupt`·가드 불일치는 거부, 복구는 REPAIR).
2. 운영자가 서명한 `BOOTSTRAP_GRANT`(namespace·계좌 지문·종목·만료 바인딩, HMAC) 필요.
3. 캐시와 독립된 claim 저장소에서 `namespace/지문/종목` 키를 원자적 create-if-absent 로 소모. claim 은 첫 주문 이전.
   **소모된 claim 은 같은 run_id 라도 재진입 거부** (재실행·동시 프로세스·지연된 브로커 이력으로 주문이
   중복될 수 있고 내구성 멱등성 증명이 없음) — 크래시 후에는 수동 복구만. preflight 는 소모하지 않고 점검만 합니다.
4. 기본 `BlockedClaimStore` 가 모든 초기화를 막습니다 = **활성화 하드 차단**. 이 저장소에는 운영 백엔드가 없습니다.

### claim 저장소 구분 (정직한 메타데이터)
| 저장소 | production_backend | crash_durable | process_atomic | 용도 |
|---|---|---|---|---|
| `BlockedClaimStore` | False | False | False | 기본 — 전부 거부 |
| `FileClaimStore` | False | False | True | **테스트/로컬 모델 전용** (O_EXCL, 같은 호스트 프로세스 간 원자성만) |
스레드 테스트는 프로세스/크래시 내구성의 증거가 아닙니다. 프로세스 간 동시성은 subprocess 테스트로 확인합니다.
비운영 저장소는 `set_claim_store(..., allow_non_production=True)` 없이는 주입되지 않습니다.

### 운영 백엔드 적합성 (저장소 밖에서 운영자가 충족·승인)
(a) 원자적 create-if-absent(경쟁 시 승자 1개), (b) 러너·Actions 캐시·아티팩트와 독립한 내구성(삭제/만료 없음),
(c) 쓰기 후 읽기 일관성, (d) 접근 통제·감사 기록, (e) 저장소 어댑터가 위 FileClaimStore 와 같은 오프라인
적합성 케이스(단일 승자, 소모 후 재진입 거부, 손상 기록 fail-closed)를 통과. 설정 절차는 증거 디렉터리
`OPERATOR_SETUP.md` 에 있으며 이 저장소는 그 설정을 하지 않습니다.
