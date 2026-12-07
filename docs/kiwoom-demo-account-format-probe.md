# Kiwoom Demo 계좌번호 형식 프로브

최소 범위의 수동 dispatch 프로브입니다 (`kiwoom_demo_account_format_probe.yml`, main 전용, 입력 없음).

## 동작
- 모의 토큰 URL 1회 → 모의 `/api/dostk/acnt` `ka00001` 1회. 재시도·실전 폴백·리다이렉트·다른 TR 없음.
  전송 계층은 2단계 상태기계 허용목록으로 감싸 이 두 호출 외에는 네트워크 전에 차단합니다.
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
