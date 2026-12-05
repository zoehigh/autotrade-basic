# Kiwoom Demo state epoch · 첫 초기화 부트스트랩

NHPlug Demo 와 같은 `account_namespace` 계약을 Kiwoom Demo 에 적용합니다.
병합만으로는 활성화되지 않습니다 (`KIWOOM_STATE_EPOCH` 미설정 = fail-closed).

## 네임스페이스
- 캐시 키 `state-v<KIWOOM_STATE_EPOCH>-kiwoom-demo-<run_id>`, restore-keys 는 같은 epoch 접두사 하나뿐
  (옛 `state-kiwoom-demo-`·다른 epoch 폴백 없음). epoch 는 1~99, 코드에 하드코딩하지 않습니다.
- KIS/Kiwoom Real/NHPlug Real/Meritz 의 캐시 키·path(`.state.json` 단일)는 바뀌지 않습니다.
- state/Evidence/Plan/Approval 은 `account_guard`(namespace+broker/mode+HMAC 지문)가 없거나 다르면
  채택·저장을 거부합니다. REPAIR/BACKUP/verify 워크플로도 같은 epoch 만 허용합니다.
- 예상 만료 북키핑(`.nhplug_expiry.json`)은 NHPlug Demo 전용 별도 캐시 패밀리이며 Kiwoom 은 없습니다(변경 없음).

## 계좌 지문 (`pipeline._broker_identity`)
Kiwoom Demo 는 계좌번호가 없어 **`ACCOUNT_FINGERPRINT_SECRET` + `KIWOOM_ACCOUNT_BINDING`(또는
`BROKER_ACCOUNT_BINDING`) 라벨**로만 지문을 만듭니다. 자격증명 해시 폴백은 쓰지 않으므로:
- 같은 계좌의 앱키/시크릿 갱신 → 라벨 유지 → 지문 불변 (state 계속 사용).
- 새 계좌 → 새 라벨 + 새 epoch (운영자가 수동으로 함께 변경). 자동 bump/리셋 없음.
- DRY/LIVE 모두 비밀값·라벨 필수(없으면 중단) → 동일 지문.
- `ACCOUNT_FINGERPRINT_SECRET` 을 바꾸면 지문이 달라져 기존 state 는 거부됩니다(fail-closed). 회전하지 마세요.

## 첫 초기화 계약 (`src/state_bootstrap.py`)
캐시 miss 는 T=0 권한이 아닙니다. 첫 LIVE 주문 전에:
1. state `missing/symbol_missing` 만 대상 (`corrupt`·가드 불일치는 거부, 복구는 REPAIR).
2. 운영자가 서명한 `BOOTSTRAP_GRANT`(namespace·계좌 지문·종목·만료 바인딩, HMAC) 필요.
3. 캐시와 독립된 **내구성 claim 저장소**에서 `namespace/지문/종목` 키를 원자적 create-if-absent 로 소모.
   claim 은 첫 주문 이전. **소모된 claim 은 같은 run_id 라도 재진입 거부** (재실행·동시 프로세스·지연된
   브로커 이력으로 주문이 중복될 수 있고 내구성 멱등성 증명이 없음) — 크래시 후에는 수동 복구만.
   preflight 는 claim 을 소모하지 않고 점검만 합니다.
   게이트는 **Kiwoom Demo 에서만** 적용되며 NHPlug Demo 는 기존 규칙을 그대로 씁니다.
4. 저장소 미설정 시 기본 `BlockedClaimStore` 가 모든 초기화를 막습니다 = **활성화 하드 차단**.
   `FileClaimStore` 는 테스트/로컬 전용이며 운영 백엔드가 아닙니다.

## 활성화 전 운영자 선행 작업 (저장소 밖)
증거 디렉터리 `OPERATOR_SETUP.md` 참고: 내구성 claim 백엔드 어댑터 구현·승인, grant 발급 도구,
`KIWOOM_STATE_EPOCH`/`KIWOOM_ACCOUNT_BINDING`/`ACCOUNT_FINGERPRINT_SECRET`/`BOOTSTRAP_GRANT` 설정.
