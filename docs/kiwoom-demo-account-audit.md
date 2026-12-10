# Kiwoom Demo 읽기 전용 계좌 감사 (최소 절차)

[수동 전환 문서](kiwoom-demo-manual-transition.md) 1단계(읽기 전용 계좌 확인)를 돕는 **조회 전용** 워크플로입니다.
승인된 사람이 수동 dispatch 할 때만 실행하며, 이 저장소의 테스트·작업은 실행하지 않았습니다.

## 사전 조건 (사용자 몫)

1. 사용자가 증권사 **화면에서 대상 모의 계좌번호를 직접 확인**합니다.
2. 확인한 계좌번호를 Environment `kiwoom-demo` 의 새 Secret `KIWOOM_AUDIT_EXPECTED_ACCOUNT` 로 **사용자가 직접 등록**합니다
   (이 작업·코드는 어떤 Secret 도 생성/변경하지 않습니다. 미등록이면 감사는 `expected_account_missing` 으로 실패).
3. 이 감사 결과와 무관하게 수동 전환의 **HOLD 결정은 필수**입니다. 감사 통과는 "초기화 적합"을 의미하지 않으며
   자동 통과 경로는 없습니다 (출력 `initialization_suitability=NOT_EVALUATED_HOLD_REQUIRED`, `decision=HOLD`).

## 실행

Actions → `Kiwoom Demo account audit (read-only)` → Run workflow (ref = `main`)

`mode` 기본값은 `full_account` 이며 기존 전체 감사 동작을 유지합니다. 종목별 응답 구조 확인은 `soxl_balance_probe`를 선택합니다. 이 모드는 고정 SOXL만 조회하며 임의 심볼 입력을 받지 않습니다. 전체 감사와 달리 날짜 입력은 사용하지 않습니다.

| 입력 | 설명 |
|---|---|
| `mode` | 선택. `full_account` (기본값) 또는 고정 `soxl_balance_probe` |
| `start_date` / `end_date` | `full_account`에서 **필수**. `YYYYMMDD` 또는 `YYYY-MM-DD`. 시작≤종료, **종료 = 현재 KST 날짜**, 시작 ≤ 현재 ET 날짜, 최대 31일. 기본값 없음 |

`full_account`에서는 두 날짜가 모두 필요합니다. `soxl_balance_probe`에서는 두 날짜를 무시하며, 종목 필터는 고정 요청 `{"stex_tp":"NY","stk_cd":"SOXL"}`입니다.

초기화 감사는 "지금" 미체결이 없음을 보여야 하므로 과거 날짜에서 끝나는 구간은 현재 상태를 증명하지 못해 거부합니다(`date_end_not_current_kst`).
선언한 `start..end` 의 **매 날짜**를 조회하므로 현재 KST·ET 날짜가 모두 포함됩니다.
- 공식 가이드는 `ord_dt` 를 KST 기준으로 설명하지만, 저장소 `adapter.py` 는 경험적으로 ET 기준으로 다룹니다. 어느 쪽이 맞는지 추정하지 않고 두 현재 날짜를 모두 조회하며, 출력 `coverage` 에 `kst_today`/`et_today`/`includes_*` 를 명시합니다. 전 계좌 완전성은 주장하지 않습니다(`all_account_completeness=NOT_ASSERTED`).
- 사용자는 **시작일을 신규 계좌 개설일 이전(같거나 이전)** 으로 지정해야 합니다. 개설일이 31일을 넘게 지났다면 단일 실행으로는 덮을 수 없어(상한 31일 + 종료=현재 KST) 이 도구만으로는 완전성을 입증하지 못합니다. 그 경우 구간을 나눠 별도로 확인하되 종료일이 현재가 아닌 구간은 이 도구가 거부하므로 사람이 화면으로 대조해야 합니다. 어느 경우든 **결정은 항상 HOLD** 입니다.

- 가드는 두 겹입니다: job 수준 `if: github.ref == 'refs/heads/main'`(Environment·Secret 접근 전 job 건너뜀) + 첫 step 의 ref 확인.
- Environment 는 `kiwoom-demo`, Secret 은 `KIWOOM_APP_KEY`/`KIWOOM_APP_SECRET`/`KIWOOM_AUDIT_EXPECTED_ACCOUNT` 만 사용합니다.
- 로컬 실행은 지원하지 않습니다 (`GITHUB_REF=refs/heads/main` 이 아니면 스크립트가 거부).

## 호출 범위 (코드의 명시적 허용 목록, 공식 가이드 스키마 확인 완료)

토큰 발급 + 아래 TR. 도메인은 `https://mockapi.kiwoom.com` 고정(실전 폴백 없음), 재시도·리다이렉트 없음.
주문/취소 TR, state·캐시·원장·텔레그램·config·브로커 어댑터 import 는 없습니다.

토큰 발급은 운영 코드와 **같은** `src/broker/kiwoom/auth.py` `get_access_token` 을 호출합니다 (별도 토큰 구현 없음, `auth.py` 는 변경하지 않음).
그 호출 동안만 `auth.requests` 를 좁은 범위의 `requests.Session` 래퍼로 바꿔 고정 모의 토큰 URL 1회·리다이렉트 금지(3xx 는 `http_status_3xx` 로 거부, 후속 요청 0건)·
재시도/환경 프록시 없음·응답 4096바이트 상한을 강제하고, HTTP 상태와 안전한 숫자 `return_code` 만 진단으로 기록합니다.
래퍼는 모든 종료 경로에서 원복되고 메모리 토큰 캐시는 호출 전후에 비우므로(매 실행 새 프로세스에서 실제 인증) 캐시된 성공이 없습니다.
조회 TR(ka00001 포함 5개)은 운영과 **같은** `src/broker/kiwoom/session.py` `KiwoomSession.request_with_tr` 로만 보냅니다(`urllib` 등 별도 HTTP 클라이언트 없음, `session.py` 는 변경하지 않음).
`tr_registry.py` 에는 읽기 전용 조회용 `ka00001`(POST `/api/dostk/acnt`)·`ust21050`(POST `/api/us/acnt`) 두 항목만 추가했고 기존 매핑·전략·어댑터 동작은 그대로입니다.
감사/프로브는 그 세션의 `requests.Session` 만 좁은 범위 세션(리다이렉트 후속 요청 없음·재시도 없음·환경 프록시 없음·스트리밍)으로 교체합니다.
오류 응답 본문은 4096바이트까지만 읽고, 성공(200) 응답은 1 MiB 상한(`response_too_large`)이며 페이지 응답 헤더(`cont-yn`/`next-key`)는 그대로 사용합니다.
모의 서버 제한을 지키기 위해 토큰 응답 완료 후 첫 조회까지, 이후 모든 조회·페이지·TR 은 직전 응답 완료 후 최소 1.1초(`MIN_INTERVAL`) 간격을 둡니다(`Pacer`, 시계/sleep 주입 가능 — 테스트는 가짜 시계 사용).
워크플로는 `uv sync --frozen --no-dev` 로 잠금 파일의 의존성(requests)을 설치한 뒤
`uv run --frozen --no-dev --no-sync python -I` 로 실행합니다 (비밀값은 실행 step 에만 주입).

| TR | 경로 | 요청 | 검증하는 응답 필드 |
|---|---|---|---|
| `ka00001` | `/api/dostk/acnt` | 없음 | `acctNo` (10자리 숫자 1개) |
| `ust21070` 잔고 | `/api/us/acnt` | `stex_tp`,`stk_cd` 빈 값(전체) | 행마다 `stk_cd`, `qty`, `poss_qty` |
| `ust21110` 예수금 | `/api/us/acnt` | 없음 | `crnc_code=="USD"` 행 정확히 1개, `fc_entra`, `fc_ord_alowa` |
| `ust21150` 일별 주문체결 | `/api/us/acnt` | 날짜마다 `ord_dt`, `query_tp=1`, `slby_tp=0`, `stex_tp`/`stk_cd` 빈 값 | 행마다 `stk_cd`, `ord_qty`, `cntr_qty`, `ord_remnq` |
| `ust21050` 원장 미체결 | `/api/us/acnt` | 날짜마다 `ord_dt`, `slby_tp=0`, `stex_tp`/`stk_cd` 빈 값 (**기간 필드 없음**) | 행마다 `stk_cd`, `ord_qty`, `cntr_qty`, `ord_remnq` |

`soxl_balance_probe`의 호출 예산은 최대 3회입니다: 토큰 1회, `ka00001` 계좌 바인딩 확인 1회, `ust21070` SOXL 잔고 1회. 재시도는 없고 첫 continuation 헤더만 읽습니다. `cont-yn=Y`이면 후속 페이지를 호출하지 않고 불완전으로 종료합니다.

수량 필드는 `Decimal` 로 검증하며 유한한 0 이상 숫자여야 합니다(NaN/inf/음수/빈 값/누락/지수 표기(`1e-999` 등)/float = 실패). float 반올림으로 0 이 되는 값을 허용하지 않고 값은 출력하지 않습니다.
잔고는 `qty`(결제기준) 또는 `poss_qty`(보유) 중 하나라도 0 보다 크면 비0 으로 집계합니다(불일치가 빈 계좌를 뜻하지 않음).

## 계좌 소유 확인 (fail closed)

`ka00001` 은 토큰 직후 **첫 TR** 로 호출하며, `acctNo` 를 `KIWOOM_AUDIT_EXPECTED_ACCOUNT` 와 메모리에서 정확히·상수시간(`hmac.compare_digest`)으로 비교합니다.
불일치·복수/모호(쉼표 구분 등 10자리 숫자 1개가 아님)·누락이면 **이후 TR 을 한 번도 호출하지 않고** 실패합니다. 계좌번호·해시는 출력하지 않습니다.

## 판정 (fail closed)

다음은 모두 즉시 실패(`AUDIT_FAILED reason=<고정 코드>`, exit 1)입니다: 인증 실패, HTTP ≠ 200(리다이렉트 포함), JSON/객체 아님,
`return_code` 누락·비정수·**0 이 아닌 모든 값(501724 '자료 없음' 포함, 예외 없음)**, `result_list` 누락·형식 오류, 필수 업무 필드 누락·형식 오류,
`cont-yn` ≠ Y/N, `cont-yn=Y` 인데 `next-key` 없음·반복, 50페이지 초과, 날짜 형식/범위(종료일≠현재 KST 날짜, 시작>ET 오늘, 31일 초과) 오류.
행이 없는 날은 `return_code=0` 과 빈 `result_list` 로 응답할 때만 성공입니다.

## 출력

`AUDIT_OK {json}` — 조회 구간(`coverage`), TR별 행·페이지 **개수**, 보유/예수금의 **0·비0 불리언**,
날짜별 미체결 커버리지(`days_queried`, `days_with_rows`, `unfilled_rows`, `days_with_unfilled`), `pagination_complete`, 소유 일치 상태, `decision=HOLD` 만 포함합니다.
원본 응답·토큰·자격증명·계좌번호·종목/수량/금액은 출력하지 않습니다.

SOXL 프로브는 HTTP 상태, `return_code`, 결과 리스트 키/타입/행 수, 필드명 및 숫자 표기 형식, continuation 상태만 출력합니다. 행의 실제 코드·수량·평단 값, 원문 JSON, 응답 본문은 출력·저장하지 않습니다. `return_code`가 0이 아니면(501724 포함) 실패이며 정상 무보유로 취급하지 않습니다. 이 프로브는 계좌 감사나 거래 승인 용도가 아닙니다.

## 한계

- 공식 가이드에서 확인한 스키마 기준이며 실서버 응답은 미검증입니다. 어긋나면 fail closed 로 실패하므로 첫 실행 결과로 보정이 필요할 수 있습니다.
- 모의 서버는 초당 1회 제한이라 구간이 길수록 오래 걸립니다 (직전 응답 완료 후 최소 1.1초 간격).
