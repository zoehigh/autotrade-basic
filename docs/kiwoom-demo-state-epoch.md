# Kiwoom Demo state epoch · 신뢰 가드 · 첫 초기화 부트스트랩

NHPlug Demo 와 같은 `account_namespace` 계약을 Kiwoom Demo 에 적용합니다.
병합만으로는 활성화되지 않습니다 (`KIWOOM_STATE_EPOCH` 미설정 = fail-closed, 원장 백엔드 없음 = 초기화 차단).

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

## 수동 초기화 + 소모 기록 (Phase1B3) — Kiwoom Demo 에만 적용
**정기 DRY/LIVE 는 state 를 절대 만들지 않습니다.** 없음/손상/종목 누락/가드 불일치/레거시(표식 없음)/초기 스냅샷은
모두 중단입니다 (`pipeline._assert_kiwoom_regular_state`, `load_state` 직후, DRY·LIVE 공통).
이전의 `BOOTSTRAP_GRANT`+claim 자동 초기화는 제거되었고 `state_bootstrap` 은 항상 차단만 합니다.
새 계좌의 첫 state 는 **주문 없는 전용 수동 단계**(`ops/kiwoom_init_cli.py`, 코드 `src/kiwoom_manual_init.py`)로만 만듭니다.
REPAIR 에는 생성 경로를 추가하지 않았습니다. NHPlug Demo 와 다른 브로커는 불변.

### 단계와 원자적 소모
| 단계 | 실행 | 원장 기록 | 하는 일 |
|---|---|---|---|
| `init` | 쓰기 잡 A (`ops/kiwoom_init_cli.py init`) | `INIT_STARTED` | 서명된 승인 검증 → 기록(소모) → T=0 state 설치. 비공개 manifest 를 **기록 전에**, 성공 영수증(`started`)을 설치 검증 **후에** 생성 |
| `install` | 쓰기 잡 B(**새 러너**, `install`) | `INSTALLED` | `started` 영수증 + 복원 state 의 정확한 스냅샷 해시가 manifest·공개 커밋먼트와 같음을 증명 → 기록, 성공 후 `installed` 영수증 |
| 첫 핸드오프 | **전용 첫 SETTLE 호출**(`LIVE`+`RUN_PHASE=SETTLE`+`KIWOOM_FIRST_HANDOFF_MANIFEST`) | `HANDOFF_CONSUMED` | **같은 호출 안에서** `installed` 영수증·복원본 해시를 확인하고 소모 기록. 성공이 확인되면 **프로세스 메모리 안의** 능력으로 초기 state 를 채택하고 HANDED_OFF 표식을 달아 진행 결과와 함께 저장 |
- **핸드오프된 T=0 스냅샷은 어디에도 저장되지 않습니다.** 첫 호출이 진행(정산 커밋)하지 못하면 state 는 INITIAL 로 남고 원장은 이미 소모된 상태 → 정기 잡은 모두 거부, 수동 복구만 (환불 없음).
- 단계 이동은 **긍정적 영수증**으로만: 앞 호출이 성공 반환한 뒤에만 비공개로 기록(HMAC). 응답 유실/결과 불명(`AppendAmbiguous`, CLI 3)이면 이력에 기록이 보여도 영수증이 없어 다음 단계를 거부하며, 조회로 성공 재해석하지 않습니다.
- 초기 state: T=0, 보유/순투입/시드 0, 빈 원장·주문 메타, 리버스 비활성, fence 없음, 현재 `account_guard`(신뢰 설정에서 독립 계산한 기대 가드와 일치해야 함).
- **정기 잡 게이트(`adopt_regular_state`, 읽기 전용)** — state 를 채택하는 모든 지점(SETTLE, plan 승인 `_approve_plan_file`, `settled_from_state`,
  EXECUTE 의 `_reload_approved_plan`·`_skip_approved_plan`·`_execute_approved_plan`) 과 **매 `broker.place_order` 직전**에 적용됩니다.
  통과 조건: ① HANDED_OFF 표식(원장 HANDOFF_CONSUMED 해시·세대 ID 일치, 종목별 HMAC 증명) ② **진행된 내용**(`last_settlement_id`/`last_updated` 있음 또는 T/원장 등이 초기가 아님).
  **초기 내용은 표식이 유효해도 항상 거부**하므로 초기/핸드오프 스냅샷의 복원·이식·재생이 통하지 않습니다. 원장 읽기 실패도 중단.
  진행된 이전 state 로의 롤백은 일반 캐시 롤백 위험이며 별도 스냅샷 원장은 범위 밖입니다.
- 세대 ID 는 운영자 승인에 들어 있는 무작위 값입니다 (지문 비밀값·인증키·run ID 와 무관).
- **승인 서명은 운영자 Ed25519 개인키**(러너에 없음), 러너는 공개키(`KIWOOM_INIT_APPROVER_PUBKEY`)로 검증만 하고
  계좌 지문(HMAC 비밀값)은 별개 체계입니다. 승인은 원장 genesis 핀·ledger_id·namespace·계좌 지문 커밋먼트(`scope_salt`)·종목·만료에 묶입니다.
- 원장 1개 = 초기화 1회: 같은 승인/다른 승인 모두 재초기화 불가 (환불/재초기화 없음). 새 계좌·새 epoch = 새 원장 + 새 genesis 핀.
- 쓰기는 한 번만 시도하고 재시도하지 않습니다. 복구는 **별도 승인된 수동 절차**만 (코드 경로 없음).
- 환경변수: `KIWOOM_INIT_APPROVER_PUBKEY`, `KIWOOM_INIT_APPROVAL`, `KIWOOM_INIT_LEDGER_GENESIS`(공개 값), `KIWOOM_FIRST_HANDOFF_MANIFEST`(경로 요청일 뿐 — 능력은 소모 성공 시에만 생김).
  보호 설정이 검증됐다고 선언하는 변수는 **없습니다**.

### 공개 원장 (`src/kiwoom_init_ledger.py`)
공개 기록에는 **무작위 ID · salt 커밋먼트 · 이력 링크(prev/hash)** 만 있습니다 (화이트리스트 필드, 지문/계좌/키/잔고/전략/승인/salt 없음).
검증은 핀된 genesis 부터 전체 이력(링크·해시·순서·필드·세대 일관성)을 매번 다시 합니다. 기록마다 호출별 새 nonce.
| 백엔드 | production_backend | 용도 |
|---|---|---|
| `BlockedLedger` | False | **기본 — 전부 거부(활성화 하드 차단)** |
| `LocalFileLedger` | False | 테스트/로컬 모델 전용 (O_EXCL, 같은 호스트) |
| `GitRefLedger` | False | git ref 비강제 push CAS 어댑터 — **구현만, 운영 비활성** (로컬 bare 저장소로만 오프라인 검증). 읽은 커밋 OID 를 1회용 토큰으로 보관해 정확한 부모로 쓰고 쓰기 전 원격 head 재확인, 읽을 때 선형(부모≤1)·트리(`entry.json` 만) 검사 |
`set_ledger()` 는 `allow_non_production=True` 없이는 비운영 백엔드를 주입하지 않으며, 이 저장소에는 `production_backend=True` 인 백엔드가 없습니다.

### 실제 백엔드 활성화 조건 (이 저장소 밖, 별도 승인 후 코드 변경으로만)
(a) 전용 ref(`refs/heads/kiwoom-init-ledger/*` 또는 `refs/kiwoom-init/*`) 만 쓰기 허용하고 main/develop/다른 브랜치·태그 쓰기를
**실제 권한으로 거부**하며 force push·삭제·ref 재작성 차단(보호 규칙), (b) init/handoff 쓰기 잡만 쓰기 자격을 갖고 정기 잡은 읽기 전용 자격,
(c) 위 보호와 권한을 **실제 E2E**(허용 ref 쓰기 성공 + main/타 브랜치 쓰기 거부 + 비강제 CAS 경쟁 단일 승자 + 삭제/force 거부)로 확인,
(d) 원장 genesis 생성과 핀 기록은 운영자가 따로 수행, (e) E2E 증거를 승인한 뒤에야 어댑터의 `production_backend` 를 코드로 바꾸는 별도 PR.
환경변수 토글만으로 (a)~(c) 를 주장할 수 없습니다. 쓰기 잡용 워크플로(전용 Environment·최소 권한)도 이 저장소에는 없습니다.

### 잔여 위험/한계
- force 로 **앞선 유효 접두 이력으로 롤백**된 원장은 새로 읽으면 유효해 보여 코드로 구별 불가 → force/삭제 차단 보호가 활성화 필수 조건입니다.
- 첫 SETTLE 호출이 LIVE 에서 state 저장(정산 커밋)까지 가는지는 오프라인에서 게이트까지만 검증했습니다 (못 가면 안전하게 멈추고 수동 복구).
- 로컬 manifest/영수증 재사용 금지(O_EXCL)는 같은 디렉터리 안에서만 막습니다. 다른 러너에서의 재시도는 원장 이력 상태 머신과 승인 만료로 막습니다.
- `HANDED_OFF` 표식은 지문 비밀값 HMAC 증명입니다 (비밀값 보유자는 위조 가능). 계좌 라벨이 실제 계좌 신원을 증명하지 않는다는 한계는 그대로입니다.
- 초기 state 가 정기 첫 실행의 정산 경로(`last_settlement_id` 없음 등)에서 어떻게 동작하는지는 이 오프라인 구현에서 게이트까지만 검증했습니다.
