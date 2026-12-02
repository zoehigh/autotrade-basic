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
- 운영자는 새 계좌 가입 시 `NHPLUG_SIGNUP_DATE=YYYY-MM-DD` 를 설정합니다.
- 가입일/발송 마일스톤은 `.state.json` 과 같은 디렉터리의 `.nhplug_expiry.json`
  (git 미추적)에 저장됩니다. 경로를 바꾸려면 `NHPLUG_EXPIRY_BOOKKEEPING_PATH` 를
  설정하세요. 파일에는 계좌번호 원문이 아니라 HMAC 지문만 남습니다.
- 알림은 기존 urgent 알림 경로(`notify(..., urgent=True)`)로 나가며, 같은 계좌·같은
  마일스톤은 다시 보내지 않습니다. 알림 본문에는 계좌번호/토큰/URL 이 없습니다.
- 점검은 별도 cron 없이 `trading_bot._main_locked()` 시작 시 DRY/진단/VERIFY/LIVE
  모든 진입점에서 읽기 전용으로 실행됩니다. 스케줄러가 일부 실행을 건너뛰어도 다음
  실행에서 이어서 점검합니다.

## 1. 회전 전 백업·격리 (old state / Evidence)

1. 현재 epoch 와 계좌 지문을 기록합니다 (지문은 마스킹/짧은 가명으로만 공유).
2. `.state.json` 과 북키핑 파일을 저장소 밖(또는 git 미추적 `backup/`)으로 복사합니다.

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

1. **정적/모의 테스트** (네트워크 없음):

```bash
uv run pytest tests/test_nhplug_expiry.py tests/test_nhplug_account_guard.py tests/test_nhplug_demo_namespace.py -v
```

2. **읽기 전용 preflight** (실 API — 승인된 창에서만, 이 작업 지시에서는 실행 금지):

```bash
uv run python tests/test_broker_preflight.py --broker nhplug --symbol TQQQ
```

NHPLUG 는 취소 API 미구현이라 주문 단계는 비정상 주문 거부 확인으로 대체됩니다.
그래도 실제 API 호출이므로 운영 승인 없이 돌리지 마세요.

3. **첫 LIVE 사이클**: `trading_bot.py` 가 state/근거/주문보다 먼저 `N2ACCTINFO`
   사전검증을 수행합니다. 새 계좌가 `acct_type=03` 목록에 없거나 실전 계좌/불일치면
   `AccountFaultError` 로 fail-closed 중단됩니다. 이 실제 검증 결과만 계좌 유효성의
   근거로 삼습니다.

4. 회전 후 근거 검증:

```bash
uv run python ops/verify_run.py YYYYMMDD --expect-live
./ops/run_daily.sh   # 기존 스케줄러/런처 (새 cron 등록 없음)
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
