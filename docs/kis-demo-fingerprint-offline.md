# KIS Demo 계좌 지문 오프라인 계산

새 KIS Demo 계좌의 `KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT` 값을 만들기 위한 **수동** workflow 입니다.
`ACCOUNT_FINGERPRINT_SECRET` 값을 로컬로 꺼내지 않고 GitHub 러너 안에서 계산합니다.

- workflow: `.github/workflows/kis_demo_fingerprint_offline.yml` (`workflow_dispatch` 전용, `main` ref 에서만, Environment `kis-demo`)
- 계산: 기존 `ops/kis_guard.py emit` (HMAC-SHA256, 표준 라이브러리만)
- 하지 않는 것: 브로커 API·토큰 호출, state/cache 접근, 주문, 전략 실행, artifact 업로드, 변수·비밀값 자동 변경

러너가 저장소를 checkout 하는 통신 외에, 계산 단계는 네트워크를 쓰지 않습니다.

## 필요한 설정 (Environment `kis-demo`)

| 종류 | 이름 | 비고 |
|------|------|------|
| Secret (임시) | `KIS_FINGERPRINT_ACCOUNT_NO_TMP` | 새 Demo 계좌번호. 작업 후 삭제 |
| Secret (기존) | `ACCOUNT_FINGERPRINT_SECRET` | **보존** — 바꾸거나 다시 입력하지 않습니다 |
| Variable (기존) | `KIS_STATE_EPOCH` | 새 계좌 epoch (1~99) |

## 절차 (사용자 수행)

어떤 값도 채팅·이슈·PR 에 붙여 넣지 않습니다.

1. 새 Demo 계좌번호를 계좌 화면에서 **직접, 독립적으로** 확인해 Environment Secret `KIS_FINGERPRINT_ACCOUNT_NO_TMP` 에 넣습니다.
   Secret `KIS_ACCOUNT_NO` 에 넣는 것과 **완전히 같은 형식**이어야 합니다 (하이픈 하나만 달라도 지문이 달라집니다. 앞뒤 공백은 무시).
2. Actions → **KIS Demo account fingerprint (offline)** → Run workflow → 브랜치 `main` 으로 수동 실행합니다. 입력값은 없습니다.
3. 실행 요약(Summary)의 `hmac-sha256:<64 hex>` 한 줄만 복사해 Environment Variable `KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT` 에 넣습니다.
   workflow 는 이 변수를 자동으로 갱신하지 않습니다.
4. 임시 Secret `KIS_FINGERPRINT_ACCOUNT_NO_TMP` 를 **삭제**합니다. 실행이 실패했거나 중단한 경우에도 삭제합니다.
   `ACCOUNT_FINGERPRINT_SECRET` 은 삭제하거나 바꾸지 않습니다.

실패하면 로그에는 일반 오류 문구만 남습니다. 위 표의 설정 이름과 값 존재 여부를 확인하세요.

## 주의

- 지문은 1단계에서 넣은 번호로 계산됩니다. 잘못된 계좌번호를 넣어도 workflow 는 알 수 없으므로 번호 확인이 유일한 독립 확인입니다.
- workflow 안의 `main` ref 검사는 이 파일에 대한 것입니다. 다른 브랜치에서 workflow 파일 자체를 고쳐 실행하는 것을 막으려면
  Environment `kis-demo` 의 deployment branch 제한이 필요합니다 (이 작업은 설정을 바꾸지 않습니다).
- 이 지문 계산은 조회 실행 승인이 아닙니다. 읽기 전용 대조는 `docs/kis-demo-readonly-reconcile.md` 의 별도 승인 게이트를 따릅니다.
