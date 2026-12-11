# KIS Demo 읽기 전용 일괄 대조 + FC-2 구조 증거 (1회 실행, 미실행)

새 KIS Demo 계좌의 첫 대조를 위한 **수동 1회** workflow 입니다. 이 문서·코드 추가만으로는 어떤 API/토큰 호출도 일어나지 않으며,
**실제 실행은 별도 승인**이 필요합니다. FC-2 구조 증거는 같은 실행에 합쳐져 있어 별도 FC-2 조회/실행은 없습니다.

- workflow: `.github/workflows/kis_demo_readonly_reconcile.yml` (`workflow_dispatch` 전용, Environment `kis-demo`, `main` ref 에서만)
- 진입점: `ops/kis_demo_readonly_reconcile.py` → `src/kis_readonly_reconcile.py` (기존 `kis_readonly_transport.py` 확장)
- 하지 않는 것: 주문·취소·정정, state/cache 읽기·쓰기·설치·복원, 거래 workflow 호출, schedule/repository_dispatch 연결, 전략 변경, 다른 브로커

## 조회 범위와 예산

| 순서 | 흐름 | 경로 / 모의 TR | 비고 |
|------|------|----------------|------|
| 0 | 토큰 | `POST /oauth2/tokenP` | 1회 |
| 1 | 잔고 NASD | `GET inquire-balance` / `VTTS3012R` | `TR_CRCY_CD=USD`, 최대 3페이지 |
| 2 | 잔고 AMEX | 〃 | 최대 3페이지 |
| 3 | 미체결 NASD | `GET inquire-nccs` / `VTTS3018R` | `OVRS_EXCG_CD=NASD`, `SORT_SQN=DS`, FK200/NK200, 최대 3페이지 |
| 4 | 미체결 AMEX | 〃 | `OVRS_EXCG_CD=AMEX`, 최대 3페이지 |
| 5 | 주문·체결내역 (체결+미체결 이력) | `GET inquire-ccnl` / `VTTS3035R` | 개설일~오늘(KST), `CCLD_NCCS_DVSN=00`, 최대 3페이지 |
| 6 | 체결기준현재잔고 | `GET inquire-present-balance` / `VTRP6504R` | output3 스키마만, 최대 3페이지 |

- **총 19회 상한 = 토큰 1 + GET 최대 18.** 정상 최대 사용량은 정확히 19회(토큰 + 흐름 6개 × 3페이지 = GET 18)이며 20번째 전송은 어떤 종류든 거부됩니다. 예산은 실제 `Session.send` 직전에 매번 소모하며(`ReconcileBudget`), 소진되면 더 보내지 않습니다.
- 페이지: 흐름당 최대 3. `tr_cont` F/M 일 때만 브로커가 준 `CTX_AREA_FK200/NK200`(현재잔고는 컨텍스트 키 없이 `tr_cont=N`)으로 이어가고, **D/E 가 명시된 경우만 종료로 확정**합니다. 헤더 부재·빈 값·알 수 없는 값·페이지 상한은 "조회 불가"이지 "보유/주문 없음"이 아닙니다.
- 재시도·리다이렉트·프록시 없음, 응답 64KiB 상한, 타임아웃 15초 이하, 전송 간격 1.1초 이상, Demo 호스트(`openapivts.koreainvestment.com:29443`) 고정.
- 전송 전 가드: 경로·TR·쿼리 키·값 전체가 흐름 명세와 정확히 같아야 하고 `CANO`/`ACNT_PRDT_CD`·앱키 헤더가 바인딩과 일치해야 합니다. 어긋나면 예산 소모·전송 전에 거부합니다.
- 한 흐름이라도 불완전(rt_cd 실패·구조 오류·비종결 등)하면 이후 흐름은 실행하지 않고 exit 2 입니다 (`flows_not_run` 기록).
- 미체결은 명시적 `inquire-nccs` 흐름(NASD, AMEX)으로 조회합니다. 공식 legacy `Sample01/kis_ovrseastk.py` 의 `get_overseas_inquire_nccs` 가 실전 `TTTS3018R` / 모의 `VTTS3018R` 를 명시하며 NASD/AMEX, `SORT_SQN=DS`, `CTX_AREA_FK200/NK200` 를 받습니다. 주문체결내역(`CCLD_NCCS_DVSN=00`, 모의 허용값; `PDNO=""`, `OVRS_EXCG_CD=""`, `SLL_BUY_DVSN=00`, 정렬 `DS`)은 체결+미체결 이력을 받는 **별도** 흐름이며 미체결 흐름의 대체가 아닙니다. 미체결·체결내역 행 수는 흐름별로만 기록하고 **합산하지 않습니다**(식별자를 출력/비교하지 않으므로 NASD(미국 전체 가능)/AMEX/이력 간 중복 제거 불가; `conclusions.open_orders.not_summed=true`). 체결내역 흐름에는 `nccs_qty`·`ft_ccld_qty` 값 분류별 행 수(positive/zero/absent/unparsable)만 추가로 기록합니다.

엔드포인트 계약은 로컬 `src/broker/kis/adapter.py`·`order_types.py` 와 [공식 KIS 샘플](https://github.com/koreainvestment/open-trading-api/blob/main/examples_user/overseas_stock/overseas_stock_functions.py)(`inquire_balance`, `inquire_ccnl`, `inquire_present_balance`)와 legacy `Sample01/kis_ovrseastk.py`(`get_overseas_inquire_nccs`)를 대조했습니다. 모의 전용 제약(ccnl 의 전체조회만 허용 등)은 샘플 docstring 기준이며 실제 응답으로는 아직 확인되지 않았습니다 — 첫 실행의 `rt_cd`/`msg_cd` 가 그 검증입니다.

## 결론 규칙 (현금·초기자본)

- **현금 결론은 항상 `CASH_UNVERIFIED`.** 공식 샘플은 모의에서 `inquire-present-balance` 의 output3 만 정상 동작한다고 하며 외화 평가 합계 성격입니다. 출금가능/주문가능 현금이 아니므로 그렇게 부르거나 계산에 쓰지 않습니다. 이 실행은 필드 **존재·JSON 타입·값 분류**만 기록하고 필드 의미는 확정하지 않습니다. 공식 문서로 정확한 필드 의미가 확립되기 전에는 바뀌지 않습니다.
- `inquire-psamount` 는 종목·주문가에 의존하므로 현금 근거로 쓰지 않습니다 (호출도 하지 않음).
- **초기자본 방법**: 세 값을 서로 추론하지 않습니다 — (a) 설정된 전략 시드(`{SYMBOL}_SEED`, 자본 상한/의도된 전략 예산), (b) 실제 초기 입금액, (c) 계좌 현금·평가금액. 출력의 `conclusions.initial_capital` 은 `configured_strategy_seed=NOT_READ_BY_THIS_RUN`, `actual_initial_deposit=UNVERIFIED`, `account_cash_or_equity=CASH_UNVERIFIED`, `cross_inference=FORBIDDEN` 으로 고정입니다. 실제 입금액은 사용자가 브로커 화면에서 별도 확인한 값을 사람이 기록하며, 시드 변수를 입금액으로, 입금액을 시드로 바꿔 쓰지 않습니다. 전략 코드·파라미터는 바꾸지 않습니다.

## 출력/artifact (비밀·금액·수량 없음)

stdout 과 artifact `kis-demo-readonly-reconcile-<run_id>`(보존 14일)에는 다음만 있습니다: HTTP/전송 결과, `rt_cd`·`msg_cd`(영숫자 16자 이하만, `msg_cd` 는 아래 기록 규칙), `msg1` 존재/타입/길이(본문 없음), output 존재·JSON 타입·행 수·필드명별 값 분류 건수, 연속조회 헤더·본문 키 분류, 페이지 수, 종료 확정 여부, 사용한 전송 수. 토큰·앱키·시크릿·계좌번호·주문번호·금액·수량·원문 요청/응답·지문은 출력하지 않으며, 직렬화 결과에 민감 문자열·지문·Bearer 문자열이나 6자리 이상 숫자열이 남으면 결과를 폐기하고 실패합니다. 예외 메시지는 고정 문구/예외 종류만 씁니다.

### `msg_cd` 기록 규칙

- 6자리 이상 연속 숫자가 없는 코드(영숫자_ 16자 이하)는 그대로 기록합니다.
- 6자리 이상 연속 숫자가 있고 확인 목록에 없는 코드는 원문 대신 고정값 `(long_digit_code)` 로 기록합니다. 이 때문에 결과를 폐기하지는 않습니다.
- 단, 민감 문자열(계좌번호·토큰·앱키 등)이 담긴 값은 바꾸지 않고 `sensitive_value` 로 결과 전체를 폐기합니다.
- `msg_cd` 는 기록용일 뿐이며 성공/실패는 `rt_cd` 와 응답 구조로만 판정합니다.
- 6자리 이상 숫자열 검사의 예외는 `flows[].pages[].msg_cd` 가 아래 확인 목록과 정확히 같은 경우뿐입니다(형식 기반 예외 없음). 분류를 거치지 않은 긴 숫자열 `msg_cd` 가 검사에 도달하면 `unsafe_response_code` 로 실패합니다.

원문 그대로 기록하는 것으로 확인한 코드 목록 (**전체 목록이 아닙니다**):

| 코드 | 출처 (KIS 공식 공개 샘플) |
|------|---------------------------|
| `EGW00123` | [`legacy/rest/current_price_samle.py`](https://github.com/koreainvestment/open-trading-api/blob/main/legacy/rest/current_price_samle.py) |
| `EGW00201` | [`backtester/kis_backtest/providers/kis/data.py`](https://github.com/koreainvestment/open-trading-api/blob/main/backtester/kis_backtest/providers/kis/data.py) |

두 코드는 연속 숫자가 5자리라 현재 6자리 규칙에는 원래 걸리지 않습니다. 목록은 숫자 규칙이 달라져도 이 값들을 원문으로 남기기 위한 명시입니다.

### 정화 실패 진단

위 검사에 걸리면 결과는 출력도 저장도 하지 않고, 아래 JSON 한 줄만 stdout 에 쓰고 `--out` 경로(같은 artifact, 새 파일 0600)에 저장한 뒤 exit 2 입니다. 진단 파일을 만들 수 없으면 고정 문구만 추가로 출력하고 역시 exit 2 이며 기존 파일은 덮어쓰지 않습니다.

| 키 | 값 |
|----|----|
| `diagnostic` | `sanitization_failure` (고정) |
| `failure` | `sensitive_value` / `account_fingerprint` / `bearer_token` / `unsafe_response_code` / `unsafe_field_name` / `long_digit_run` 중 처음 걸린 하나 |
| `stage` | `output_sanitization` (고정) |
| `send_attempts`, `get_attempts` | 예산 카운터 (`Session.send` 직전에 센 시도 수, 토큰 포함 / GET만) |
| `flows_run`, `flows_completed`, `pages_recorded` | 실행한 흐름 수, 완료한 흐름 수, 기록한 페이지 수 (전송 실패처럼 기록 전에 끊긴 시도는 페이지에 안 셈) |

원문 예외·`msg1`·응답 본문·계좌/주문번호·응답 코드 값·자격증명·지문은 담지 않습니다. 이 진단은 정화 실패에만 해당하며, 다른 실패는 기존대로 고정 문구를 출력합니다.

## Environment `kis-demo` 설정 (사용자 수행, 에이전트는 설정하지 않음)

Secrets (기존 거래 workflow 와 같은 이름 — **그대로 유지**, 값을 바꾸거나 출력하지 않음):

- `KIS_APP_KEY`, `KIS_APP_SECRET`, `KIS_ACCOUNT_NO`
- `ACCOUNT_FINGERPRINT_SECRET` — **보존**. 바꾸면 모든 계좌 지문과 state 가드가 달라집니다.

Variables:

- `KIS_STATE_EPOCH` = `1` (새 계좌 epoch. 거래 workflow 와 같은 값)
- `KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT` — 새 계좌의 기대 지문(`hmac-sha256:<64 hex>`). 계좌번호 자체와 **별도로** 설정하는 독립 확인값입니다.
- 전략 변수(`SYMBOLS`, `{SYMBOL}_SEED` 등)는 **이 작업에서 건드리지 않고 그대로 보존**합니다. 이 workflow 는 읽지도 않습니다.

`BROKER=kis`, `BROKER_MODE=demo`, `KIS_MODE=demo`, `ACNT_PRDT_CD=01` 은 workflow 에 고정되어 있어 변수 설정이 필요 없습니다.

### 지문 안전 계산

계좌번호·시크릿을 화면/로그에 노출하지 않고 계산합니다. 로컬 셸에서 값을 환경변수로만 주고(히스토리에 남지 않게 프롬프트 입력 사용) `ops/kis_guard.py emit` 을 실행하면 계좌 지문만 출력됩니다 (API·토큰 호출 없음, 계좌번호·시크릿 미출력):

```bash
read -rs KIS_ACCOUNT_NO; read -rs ACCOUNT_FINGERPRINT_SECRET; export KIS_ACCOUNT_NO ACCOUNT_FINGERPRINT_SECRET
KIS_STATE_EPOCH=1 python3 ops/kis_guard.py emit   # account_fingerprint=hmac-sha256:... 한 줄만 변수에 복사
unset KIS_ACCOUNT_NO ACCOUNT_FINGERPRINT_SECRET
```

출력의 `account_fingerprint=` 값이 `KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT` 입니다. 이 값은 실제 계좌와 HMAC 으로 묶이므로, **계좌 화면에서 사용자가 직접 확인한 새 계좌**의 번호로 계산해야 하며 workflow 는 실행 시 같은 계산 결과와 상수시간 비교해 다르면 토큰 발급 전에 중단합니다.

## 실행 입력과 승인 게이트

`workflow_dispatch` 입력 (모두 필수):

| 입력 | 값 |
|------|----|
| `confirm` | `I_AUTHORIZE_KIS_DEMO_READONLY_RECONCILE_ONE_SHOT` (이번 1회 실행 승인 문구) |
| `epoch` | `1` — Environment `KIS_STATE_EPOCH` 와 정확히 같아야 함 |
| `account_issue_date` | 사용자가 브로커 화면에서 확인한 새 계좌 개설일 `YYYY-MM-DD` (오늘 이전 366일 이내). 주문체결내역 조회 시작일로만 쓰임 |

fail-closed 조건(토큰 발급 전): `main` 이 아닌 ref, `workflow_dispatch` 가 아닌 이벤트, GitHub Actions 가 아닌 실행, 승인 문구·epoch·개설일 누락/불일치, `BROKER`≠kis, 모드≠demo, 계좌 지문 불일치/미설정, 앱 자격증명·계좌 누락. 이후 단계에서는 예산 소진, 엔드포인트·파라미터 불일치, 비정상 응답, 비종결 페이지, 과대 본문이 모두 실패 처리입니다.

## 실행 범위와 별도 승인

- 이 변경(코드·테스트·문서)의 병합과 **실제 workflow 실행은 서로 다른 승인**입니다. 병합 승인은 실행 승인이 아닙니다.
- 실행 승인 시 확인할 것: 대상 SHA, Environment 값 설정 완료(위 목록), `account_issue_date` 확인, 거래 workflow 가 해당 시간에 돌지 않음, 토큰 1회 + GET ≤18회·주문 없음 범위.
- 이 계획의 token/API 호출은 아직 한 번도 실행되지 않았습니다. 기존 암호화 백업과 Evidence 는 이 작업과 무관하며 변경하지 않습니다. 새 계좌 state 설치(`kis_demo_manual_state_install.yml`)는 이 결과를 검토·별도 승인한 뒤의 별개 단계입니다.
