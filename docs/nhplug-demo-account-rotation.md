# NHPlug Demo 계좌 회전(rotation) 런북

> **핵심 구분**
> - **예상 만료일**은 가입일 + 3개월로 계산하는 **내부 추정**입니다. 공식 만료일이
>   아니며, 이 추정만으로 거래를 차단하지 않습니다. 오직 14/7/1일 전 알림에만 씁니다.
> - **실제 계좌 유효성**은 `N2ACCTINFO` 사전검증(`validate_account`) 결과로만
>   판정합니다. 실제 삭제(`IGW40018` 계열)는 기존 `AccountFaultError` fail-closed 가
>   거래를 중단합니다. 두 판정을 절대 섞지 마세요.

NHPlug 모의투자(demo) 계좌는 가입 후 약 3개월이 지나면 예고 없이 삭제되고 복구되지
않습니다. 같은 APP KEY/SECRET 은 회전 후에도 유지되지만 **`NHPLUG_ACCT_NO` 와
`NHPLUG_STATE_EPOCH` 는 반드시 바뀝니다**.

## 0. 사전 준비 — 예상 만료 알림

- 예상 만료일은 `src/nhplug_expiry.py` 가 계좌 HMAC 지문별 가입일로 계산합니다.
- 운영자는 새 계좌 가입 시 `NHPLUG_SIGNUP_DATE=YYYY-MM-DD` 를 설정합니다. 이 값은
  워크플로 env 로 봇에 전달됩니다. 값이 **없으면 저장된 가입일을 사용**하고, 둘 다
  없으면 경고만 출력하고 그 실행의 알림을 건너뜁니다. 값이 **형식에 맞지 않으면**
  경고만 출력하고 그 실행의 알림을 건너뜁니다 (거래·state·주문은 계속 진행).
- 가입일/발송 마일스톤은 `.state.json` 과 같은 디렉터리의 `.nhplug_expiry.json`
  (git 미추적)에 저장됩니다. 경로를 바꾸려면 `NHPLUG_EXPIRY_BOOKKEEPING_PATH` 를
  설정하세요. 파일에는 계좌번호 원문이 아니라 HMAC 지문만 남습니다.
- **거래 state 와 예상 만료 북키핑은 서로 다른 캐시 패밀리입니다 (PR #37).**
  두 파일이 한 캐시에 있으면 actions/cache 의 version(path 목록 해시)이 달라져 서로
  miss 가 나므로 경로와 키를 분리했습니다.

  | 구분 | path | 캐시 키 | restore-keys |
  |------|------|---------|--------------|
  | 거래 state | `.state.json` (단일) | `state-v<epoch>-nhplug-demo-<run_id>` | `state-v<epoch>-nhplug-demo-` |
  | 예상 만료 북키핑 | `.nhplug_expiry.json` | `expiry-v<epoch>-nhplug-demo-<run_id>` | `expiry-v<epoch>-nhplug-demo-` |

  북키핑 캐시는 NHPlug Demo 에서만 복원·저장하고 저장 조건은 state 캐시 가드와 같습니다
  (LIVE/REPAIR). 새 러너에서 캐시 miss 면 빈 기록으로 시작하고, 다른 네임스페이스(옛
  epoch/다른 계좌)의 파일은 복원하지 않습니다. **북키핑이 miss 여도 거래 state 에는
  영향이 없고, 거래 state 가 miss 여도 북키핑 판정에 영향이 없습니다.** 반대로 새 epoch 의
  거래 state 를 설치해도 북키핑 캐시는 만들어지지 않습니다(첫 LIVE 실행이 만듭니다).
- 알림은 기존 urgent 알림 경로(`notify(..., urgent=True)`)로 나가며, 같은 계좌·같은
  마일스톤은 **발송 성공 후에만** 기록되어 다시 보내지 않습니다. 발송 실패 시 기록을
  남기지 않아 다음 실행에서 가장 긴급한 미발송 마일스톤으로 재시도합니다. 알림
  본문에는 계좌번호/토큰/URL 이 없습니다.
- 알림 발송(과 발송 마일스톤 기록)은 북키핑이 실제로 영속되는 실행에서만 합니다
  (`state 캐시 저장` 가드와 같은 모드 조건: LIVE/REPAIR). **DRY·VERIFY 등 저장되지
  않는 실행은 알림을 보내지 않고 디버그 로그만 남깁니다** — 새 러너에서 같은 알림이
  다시 나가는 것을 막습니다.
- 경계일을 놓쳤으면 다음 실행에서 이미 도래한 마일스톤 중 **가장 긴급한 1건만**
  catch-up 합니다 (1일 > 7일 > 14일). 더 긴급한 알림을 보낸 뒤에는 지나간 경계를
  소급해 추가 발송하지 않습니다 — 스킵된 경계에 대한 소급 알림은 이 단일
  catch-up 을 넘지 않습니다.
- 점검은 별도 cron 없이 `trading_bot._main_locked()` 시작 시 DRY/진단/VERIFY/LIVE
  모든 진입점에서 읽기 전용으로 실행됩니다. **현재 실행 브로커가 NHPlug Demo 가
  아니어도**(KIS/Kiwoom 일일 실행) 저장된 북키핑만으로 점검합니다 — 이때는
  `NHPLUG_SIGNUP_DATE` env 로 레코드를 갱신하지 않고 **저장된 값만** 씁니다. NHPlug
  API/계좌 조회 없이 동작하므로 NHPlug 슬롯이 일시정지돼도 다른 브로커가 알림을
  이어받습니다.
  그래서 새 스케줄러/cron 을 추가할 필요가 없습니다. 스케줄러가 일부 실행을
  건너뛰어도 다음 실행에서 이어서 점검합니다.

## 1. 회전 전 백업·격리 (old state / Evidence)

1. 현재 epoch 와 계좌 지문을 기록합니다 (지문은 마스킹/짧은 가명으로만 공유).
2. `.state.json` 과 북키핑 파일을 저장소 밖(또는 git 미추적 `backup/`)으로 복사합니다.
   (Actions 에서는 두 파일이 **서로 다른 캐시**(`state-v…` / `expiry-v…`)이므로 각각 복원해 백업합니다.)

```bash
mkdir -p backup
cp .state.json "backup/.state.json.pre-epoch-${NHPLUG_STATE_EPOCH}"
cp .nhplug_expiry.json "backup/.nhplug_expiry.json.pre-epoch-${NHPLUG_STATE_EPOCH}" 2>/dev/null || true
```

3. **옛 state/Evidence 를 새 epoch 로 복사하지 않습니다.** epoch 는 캐시 키와
   `account_guard.namespace` 에 들어가므로, 새 epoch 에서는 옛 키/근거가 자동으로
   채택되지 않습니다. 수동으로 파일을 섞으면 계좌 가드가 거부합니다.

## 2. 새 계좌 연결 — epoch bump

GitHub Environment(또는 로컬 `.env`)에서 다음을 **함께** 바꿉니다.

| 변수 | 변경 |
|------|------|
| `NHPLUG_ACCT_NO` | 새 demo 계좌번호 |
| `NHPLUG_STATE_EPOCH` | 기존 +1 (예: `2` → `3`, 1~99) |
| `NHPLUG_SIGNUP_DATE` | 새 계좌 가입일 `YYYY-MM-DD` |
| `NHPLUG_APP_KEY` / `NHPLUG_APP_SECRET` | **유지** (회전 후에도 동일) |

`NHPLUG_STATE_EPOCH` 가 없거나 형식이 틀리면 NHPlug demo 는 브로커/캐시/API 를
건드리기 전에 fail-closed 로 중단합니다. epoch 를 생략한 채 계좌만 바꾸지 마세요.

## 3. 새 계좌 검증 순서

각 단계는 **별도 승인 경계**입니다. 앞 단계의 승인이 다음 단계를 승인하지 않습니다
(작업자≠승인자, 승인 기록은 저장소 밖 비공개 기록).

1. **정적/모의 테스트** (네트워크 없음):

```bash
uv run pytest tests/test_nhplug_expiry.py tests/test_nhplug_account_guard.py tests/test_nhplug_demo_namespace.py tests/test_nhplug_manual_transition.py -v
```

2. **읽기 전용 조회 (별도 승인)**: 계좌 신원·보유·미체결 주문·예수금을 **조회만** 하는
   사람 절차입니다(예: NH 앱/HTS 화면 확인, 또는 승인된 조회 전용 도구). 주문 API 를
   호출하지 않으며 상태를 바꾸지 않습니다. 보유 0 · 미체결 0 일 때만 3단계로 갑니다.
   이 저장소의 수동 초기화 도구(3단계)는 API 를 호출하지 않으므로 이 확인을 대신하지
   않습니다.

3. **수동 초기 state 설치 (별도 승인, 오프라인)** — 새 epoch(예: 3 → `v3-nhplug-demo`)
   의 첫 거래 state 를 사람이 통제해 만듭니다.
   - 도구: `src/nhplug_manual_state.py` + CLI `ops/nhplug_manual_transition.py`
     (`generate` · `validate` · `ack-text` · `install` · `verify-restored` · `check-symbols`).
     config/.env·브로커 클라이언트·API/토큰/주문·trading_bot 을 import 하지 않고,
     실제 state/캐시를 읽지 않습니다. 필요한 환경변수는 `ACCOUNT_FINGERPRINT_SECRET`,
     `NHPLUG_ACCT_NO` 뿐이며 epoch 는 `--epoch` 로 명시합니다(`.env` 를 읽지 않음).
   - 내용: 설정된 **전체 종목**만 허용합니다. `generate`·`validate`·`ack-text`·`install`·
     `verify-restored` 는 `--symbols` 와 별도로 확인한 `--operational-symbols` 를 모두 요구하고,
     두 값의 종목+거래소 쌍 전체가 일치하지 않으면 중단합니다. 도구는 config/.env 를 읽지 않으므로
     운영자는 승인된 운영 설정의 실제 `SYMBOLS` 원문(미설정 시 기본값
     `TQQQ:NAS,SOXL:AMS`)을 독립 확인해 두 인자에 전달해야 합니다. 축약 목록은 생성 전에 거부됩니다.
     통과 시 T=0 · 보유 0 · 순투입 0 · 빈 `orders_meta`/pending/정산 원장/
     주문 원장 · 비활성 리버스로 만듭니다. `effective_seed=0.0` 이므로 시드·분할수·추가매수
     단계는 기존 환경변수(`{SYMBOL}_SEED` 등) 설정이 그대로 쓰이고 도구는 바꾸지 않습니다.
   - 가드: `account_guard` = `v<epoch>-nhplug-demo` + `nhplug`/`demo` + HMAC 지문
     (`pipeline._account_fingerprint` 와 같은 계약: 키=`ACCOUNT_FINGERPRINT_SECRET`,
     메시지=`NHPLUG_ACCT_NO`). 모든 종목 레코드의 가드 4필드가 기대값과 정확히 같아야
     하며, 같은 계약임은 `tests/test_nhplug_manual_transition.py` 가 pipeline/
     account_namespace 와 대조합니다.
   - 순서: ① 운영 설정에서 전체 `SYMBOLS` 를 독립 확인하고 이를 `--operational-symbols` 에 전달해
     `generate` 로 임시 파일 생성 → sha256·`guard_digest` 확인 ② 승인자가 epoch·계좌번호
     설정(Environment)을 직접 대조하고 `expected_sha256`·`expected_guard_digest`·확인 문구
     (`ack-text`)를 승인 ③ **별도 승인 후** `install` (대상이 있으면 심볼릭 링크·경쟁 포함
     **덮어쓰지 않음**, 검증 실패 시 아무것도 만들지 않음) ④ `verify-restored` 로 설치/복원
     파일의 hash + 가드 재확인.
   - 오프라인 CLI 자체는 주문·브로커 호출이 없고 **캐시를 저장하지 않습니다.** Actions
     설치 경로는 `.github/workflows/nhplug_manual_state_install.yml` 이며, 다음의 수동
     절차를 따른다.
     1. `workflow_dispatch` 에서 `mode=generate_only` 를 선택하고 실제 운영 `SYMBOLS` 전체와
        `NHPLUG_STATE_EPOCH` 을 입력한다. 워크플로는 `main` ref 및 `nhplug-demo` Environment,
        입력과 Environment 설정 일치, 실제 운영 종목 전체 일치, state/expiry 양쪽 epoch cache
        부재를 확인한다. 결과는 SHA-256·guard digest·확인 문구를 제시하며 state/cache/artifact 를
        남기지 않는다. 이 모드는 같은 코드·Environment 설정으로 재현성을 확인할 뿐 계좌/예수금
        유효성 또는 운영 승인을 대신하지 않는다.
     2. 승인자는 계좌 귀속, 전체 보유·주문 대조, 시드 충당 및 현금 기준, 실제 운영 `SYMBOLS`,
        epoch와 출력 hash/guard를 독립적으로 확인한다. `generate_only` 결과만으로 설치하지 않는다.
     3. 별도 명시 승인을 받은 경우에만 새 `workflow_dispatch` 에서 `mode=install` 을 선택하고
        승인된 SHA-256, guard digest, epoch, 전체 종목 및 정확한 확인 문구를 입력한다. install 은
        재생성·승인값 대조, 계좌 HMAC 가드, no-clobber, state/expiry cache 부재를 재확인한다.
        암호화 백업의 복호화 왕복·바이트·SHA 검증 후에만 `.state.json` 단일 경로를
        `state-v<epoch>-nhplug-demo-<run_id>` 키로 저장하고, 별도 fresh runner 에서 exact key hit,
        hash 및 guard 를 확인한다. expiry 북키핑 cache 는 읽기 전용 부재 조회만 하며 복원·저장·삭제하지 않는다.
     4. install 전체는 `trade-nhplug-auth` concurrency(NH Demo/Real 거래·복구 공통)로 거래 및 다른 설치와 직렬화된다.
        캐시 목록 조회는 페이지·`total_count` 완전성을 확인하지만 원자적 snapshot 은 아니므로,
        운영자는 설치 중 다른 cache writer/거래 dispatch 가 없도록 통제해야 한다. 어떤 단계든
        조회 불가·권한 오류·기존 cache·입력 불일치면 fail-closed 한다. 캐시 저장 후 fresh-runner
        확인이 실패해도 자동 재시도·삭제·덮어쓰기는 하지 않는다.
     5. PR 병합 및 `generate_only` 결과는 실제 state 설치나 거래 승인이 아니다. `install` dispatch,
        운영 state/cache 사용, 이후 DRY/LIVE/VERIFY 및 스케줄 재개는 각각 별도 승인을 요구한다.
        실제 GitHub Actions cache E2E 가 필요하면 운영 Environment/자격증명/운영 cache 를 사용하지
        않는 synthetic probe 를 별도 격리 저장소 또는 승인된 `probe-` namespace 에서 실행하고,
        단일 save → fresh-runner exact restore → SHA/바이트 대조만 검증한다. 이 probe 도 설치 workflow
        전체의 운영 E2E 나 계좌 유효성 증명은 아니다.
   - 보증하지 않는 것(사람 절차): **운영 중 재초기화·초기 state 재사용 금지**(진행된 사이클을
     T=0 으로 되돌립니다), 이전 이력(캐시 퇴출 후 과거) 인지. 확인 문구는 절차적 확인이며 1회용
     암호학적 증명이 아닙니다. 복구 수단으로 쓰지 말고, 기존 사이클이 있으면 아래 5절/복구
     절차를 쓰세요.

4. **주문 거부 프로브 preflight** (실 API — 별도 승인된 창에서만, 이 작업 지시에서는
   실행 금지): 이름은 "probe"지만 2단계의 **읽기 전용 조회와 다릅니다**. NHPLUG 는 취소
   API 가 없어 preflight 가 `place_order()` 의 주문 거부 경로를 실제로 호출합니다. 주문이
   체결되는 경로는 아니지만 **실제 주문 API 호출**이므로 읽기 전용 확인으로 취급하거나 운영
   승인 없이 돌리지 마세요.

```bash
uv run python tests/test_broker_preflight.py --broker nhplug --symbol TQQQ
```

5. **첫 LIVE 사이클 (실행 단계 — 검증 아님, 별도 승인)**: `trading_bot.py` 가
   state/근거/주문보다 먼저 `N2ACCTINFO` 사전검증을 수행합니다. 새 계좌가 `acct_type=03`
   목록에 없거나 실전 계좌/불일치면 `AccountFaultError` 로 fail-closed 중단됩니다. 이 실제
   검증 결과만 **계좌 유효성**의 근거로 삼습니다. 수동 초기화·예상 만료일은 계좌 유효성의
   근거가 아닙니다. 이 단계는 검증이 아니라 실제 실행입니다.

6. 회전 후 근거 검증 (아래 `ops/verify_run.py` 만 검증 단계):

```bash
uv run python ops/verify_run.py YYYYMMDD --expect-live
```

7. 기존 스케줄러/런처 실행 (검증이 아니라 **실행 단계**):

```bash
./ops/run_daily.sh   # 기존 스케줄러/런처 실행 (새 cron 등록 없음)
```

## 4. 계좌 지문(fingerprint) 연속성

- 계좌 지문은 `pipeline._account_fingerprint()` 의 HMAC-SHA256 입니다. 원문 계좌번호는
  저장/출력하지 않습니다.
- 지문은 **계좌번호 + `ACCOUNT_FINGERPRINT_SECRET`** 에서 나옵니다. 회전하면 새 계좌
  번호 때문에 지문이 바뀌는 것이 정상이며, `.nhplug_expiry.json` 에는 계좌별 레코드가
  따로 쌓입니다.
- `ACCOUNT_FINGERPRINT_SECRET` 은 회전 때 바꾸지 마세요. 바꾸면 같은 계좌도 지문이
  달라져 북키핑/승인/state 가드 연속성이 끊깁니다.
- `account_guard` 는 namespace + broker/mode + HMAC 지문을 함께 묶습니다. 새 epoch 에서
  옛 계좌 가드를 가진 state/Evidence/승인은 채택되지 않습니다 (fail-closed).

## 5. 전략 성과 연속성 — T/history 와 Evidence 분리

- **자동 이전 금지**: 새 epoch 는 새 state 네임스페이스입니다. 옛 `T`, `orders_meta`,
  워터마크, 리버스 상태를 새 계좌로 자동 승계하지 않습니다.
- **기본 권장**: 새 계좌에서 새 사이클(T=0)로 시작하고, 옛 사이클 성과는 옛 epoch 의
  Evidence/state 백업으로만 보존합니다.
- **명시적 T 연속이 필요한 경우**: 새 계좌의 보유/이력이 0임을 확인한 뒤, 로컬에서만
  `TRADE_MODE=REPAIR` + `{SYMBOL}_FORCE_T=<값>` 으로 T 를 주입합니다 (Actions REPAIR 는
  차단됨). `orders_meta`/워터마크/리버스 상태는 새 계좌 이력 기준으로 새로 쌓습니다.
  실행 전 state 백업, 브로커 체결 이력 대조, 작업자≠승인자 승인을 지키세요.
- **Evidence 혼합 금지**: 옛 epoch 의 `settlement-*.json`, `odno-map-*.jsonl`, state 를
  새 epoch 디렉터리/캐시로 복사하거나 합치지 않습니다. 성과 리포트는 epoch 별로
  따로 집계하며, 서로 다른 epoch 의 Evidence 를 이어 붙여 한 사이클처럼 계산하지
  않습니다.
- 예상 만료 추정치는 전략/T/성과 계산에 절대 사용하지 않습니다 (알림 전용).
