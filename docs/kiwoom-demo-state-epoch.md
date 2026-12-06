# Kiwoom Demo state epoch · 신뢰 가드 · 수동 전환

NHPlug Demo 와 같은 `account_namespace` 계약을 Kiwoom Demo 에 적용합니다.
병합만으로는 활성화되지 않습니다 (`KIWOOM_STATE_EPOCH` 미설정 = fail-closed, state 없음 = 정기 경로 거부 · 수동 전환 필요).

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
- 새 계좌 = 운영자가 **수동으로** 새 라벨 + 새 epoch 를 설정하고 수동 전환 절차로 새 state 를 설치합니다.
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

## 첫 초기화 — 자동 부트스트랩 제거, 수동 전환으로 대체
정기 실행(DRY/LIVE/PREVIEW/APPROVE/EXECUTE)은 Kiwoom Demo state 를 **만들지 않습니다.** `missing`/`symbol_missing`/
`corrupt`/가드 불일치는 계획·승인·주문 이전에 `state.load_state` 가 거부하고, 저장 경로(`save_state`/`save_states`)도
새 파일·새 종목 레코드를 만들지 않습니다. 이전의 `BOOTSTRAP_GRANT`/claim 저장소(`state_bootstrap`)는 제거되었습니다.
새 state 는 운영자 통제의 **수동 전환 절차**로만 설치합니다 → `docs/kiwoom-demo-manual-transition.md`
(오프라인 생성·검증 `src/kiwoom_manual_state.py`, CLI `ops/kiwoom_manual_transition.py`, 수동 dispatch 워크플로
`kiwoom_manual_state_install.yml`). 1회 소모/재생 방지는 기술 보증이 아니라 사람 절차이며, 운영 중 재초기화·초기 state 재사용
금지와 캐시 퇴출 후 과거 이력 부재는 운영자가 승인한 잔여 위험입니다. 다른 브로커(NHPlug Demo 포함)는 기존 규칙 그대로입니다.
