# VPS 런처 (NHPlug Demo, DRY 만)

설치·스케줄·계좌 이전 절차는 아직 없습니다. 이 디렉터리를 병합해도 어떤 것도 실행되지 않습니다.

```bash
<release>/.venv/bin/python <release>/ops/vps/launcher.py --config /절대경로/account.conf
```

## 준비물
- release: 커밋 1개를 푼 디렉터리 + `.venv`(`uv sync --frozen --no-dev`) + `REVISION`(40자리 SHA). `.env` 금지.
- `ACCOUNT_DIR/state/.state.json`: 기존 수동 설치 절차로 미리 둡니다. 없으면 시작하지 않습니다.
- `LOCK_DIR`: 모든 계좌가 공유하는 잠금 디렉터리.
- 비밀값은 프로세스 환경으로만 전달합니다. 설정 파일에는 `account.conf.sample` 의 항목만 씁니다.

## 동작
1. 설정·release·state·계좌를 확인합니다. 하나라도 어긋나면 봇을 시작하지 않습니다(종료코드 2).
2. 계좌 잠금을 잡고 `ACCOUNT_DIR/runs/<run_id>/` 를 새로 만듭니다.
3. Actions 와 같은 `ops/run_lifecycle.sh` 를 실행합니다.
4. 자격증명 없는 환경에서 최종 스냅샷과 정산 검산을 실행합니다.
5. `result.json` 을 남기고 요약을 알립니다. 종료코드 0 은 봇·스냅샷·검산이 모두 통과한 경우입니다.

## 아직 없는 것
- LIVE 실행(`LIVE_ENABLED = False`), 중단·과거 state 복원 차단(hold·head 확인)
- 백업·보존 기간, systemd unit
- 실행 디렉터리의 주문번호 원장(`odno-map-*.jsonl`)은 평문입니다. 암호화·보존은 백업 작업에서 다룹니다.
