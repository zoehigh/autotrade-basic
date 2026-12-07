# Kiwoom Demo 계좌번호 형식 프로브

최소 범위의 수동 dispatch 프로브입니다 (`kiwoom_demo_account_format_probe.yml`, main 전용, 입력 `mode`).

## 모드 (workflow 입력 `mode`)
- `token_only`(기본): 모의 토큰 발급 **최대 1회** 후 종료. ka00001·계좌 Secret(`KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE`) 미사용
  (해당 step env 에 주입하지 않음). 출력은 `TOKEN_ONLY_OK` / 실패 시 `FORMAT_PROBE_FAILED reason=… stage=token http_status=… return_code=…` 뿐입니다.
- `account`: 아래 기존 동작 그대로 (토큰 1회 + ka00001 1회). 실패 진단에 `stage=token|ka00001` 이 붙을 수 있습니다.
- 진단은 단계, HTTP 상태, 엄격 검증한 return_code(정수, bool 제외, 절대값 ≤ 999999, 아니면 `none`)만 냅니다.
  오류 본문은 4096바이트까지만 읽어 `return_code` 만 추출하며, 원문·`return_msg`·예외·토큰·자격증명은 출력하지 않습니다.
- 재시도·실전 폴백 없음. 실패해도 재호출하지 않습니다.
- 토큰은 감사와 동일하게 운영 `src/broker/kiwoom/auth.py` `get_access_token` 을 호출해 발급합니다 (중복 구현 없음, 매 실행 새 프로세스에서 실제 인증,
  메모리 캐시 호출 전후 비움, 리다이렉트는 `http_status_3xx` 로 거부). 자세한 내용은 `docs/kiwoom-demo-account-audit.md`.
  워크플로는 `uv sync --frozen --no-dev` 후 `uv run --frozen --no-dev --no-sync python -I` 로 실행합니다.

## 동작 (account 모드)
- 모의 토큰 URL 1회 → 모의 `/api/dostk/acnt` `ka00001` 1회. 재시도·실전 폴백·리다이렉트·다른 TR 없음.
  토큰은 래퍼가 고정 URL 1회만 허용하고, ka00001 은 감사 모듈의 공용 조회 경로(운영 `KiwoomSession.request_with_tr` + 좁은 범위 requests 세션, `urllib` 없음)로 `api-id=ka00001` 1회만 통과시키며 그 밖의 호출은 네트워크 전에 차단합니다.
  토큰 응답 완료 후 최소 1.1초 뒤에 ka00001 을 전송합니다(`token_only` 는 토큰 1회뿐이라 대기 없음).
- `return_code` 는 정수 0 이어야 하고, `acctNo` 는 ASCII 숫자 정확히 10자리 문자열이어야 합니다 (정규화·패딩 없음).
- 실제 앞 8자리와 기대값을 메모리에서 `hmac.compare_digest` 로 비교합니다.
- 성공 출력은 JSON 한 줄뿐: `length`, `numeric`, `suffix2`, `prefix_match`.
- 불일치·형식 오류는 끝자리를 포함해 계좌 문자를 출력하지 않고 고정 코드만 냅니다
  (형식 오류는 길이·숫자 여부 불리언만 부가). 원본 HTTP/헤더/예외/응답/토큰/계좌/기대값은 출력하지 않습니다.
- artifact·파일 쓰기·state·캐시 접근 없음. 권한은 `contents: read`, checkout 은 `persist-credentials: false`.

## Secret 등록
Environment `kiwoom-demo` 에 `KIWOOM_APP_KEY`, `KIWOOM_APP_SECRET`, `KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE` 를 둡니다.
`KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE` 는 **ASCII 숫자 정확히 8자리를 직접 등록**합니다
(공백·하이픈 없음, 앞자리 0 보존). 전체 계좌번호가 아니며 `KIWOOM_AUDIT_EXPECTED_ACCOUNT`(감사용) 대체물도 아닙니다.
등록 값이 8자리 ASCII 숫자가 아니면 토큰 요청 전에 실패합니다.

## 판단
- 이 프로브 단독으로는 전체 계좌 소유를 증명하지 못합니다 (앞 8자리 일치 + 형식 확인뿐). 결정은 **HOLD** 입니다.
- 병합, Secret 등록, Actions 실행, 실제 API 호출은 각각 별도 승인이 필요합니다.
