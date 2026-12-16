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
- 보존 기간·주기 일정, systemd unit, 백업 복사본 전송 수단
- 실행 디렉터리의 주문번호 원장(`odno-map-*.jsonl`)은 평문입니다. 백업 묶음 안에서는 복구용 키로 암호화됩니다.

## 실행 게이트 (gate.py)
`ACCOUNT_DIR/control/` 의 `head-log`(추가 전용, 줄마다 이전 줄의 sha256), `in-progress`, `hold`.
- **시작 전**: hold 없음 → in-progress 없음 → head-log 사슬 정상 → state sha256 이 마지막 head 와 같음 → state 의 모든 종목 기록이 기대 계좌 가드(epoch·계좌 지문)와 같음. 미확정 실행·사슬 이상·state 불일치는 hold 로 남기고 시작하지 않습니다 (계좌 가드 불일치는 거부만).
- **확정**: 정상 종료 + 최종 스냅샷 + 검산 통과 + 미해결 fence 없음일 때만 head 를 갱신합니다. 정산 시도 전에 멈춘 `NOT_STARTED`(state 불변, lifecycle 출력이 온전하고 `state_may_change=false`·구체적 거부 사유가 있을 때만)는 head 를 늘리지 않고 표식만 치웁니다. 출력이 없거나 잘리면 hold. 사유는 lifecycle 이 남기는 고정 문구(세션 게이트 판정 실패·출력 오류·프리장 대기 예산 초과)와 정확히 같을 때만 믿고, 가변 접미사가 붙는 `보류 상태 잔존: …` 은 잘림을 구별할 수 없어 hold 합니다.
- **순서**: `result.json` 영속화(fsync) → head 확정/hold → `in-progress` 제거. 어느 지점에서 죽어도 `in-progress` 가 남아 다음 시작이 막히고, 마지막 확정 실행(head-log 의 마지막 항목이 `run` 일 때)의 `result.json` 이 없거나 손상되면 시작 전에 hold 합니다. 사람이 `release` 한 뒤(마지막 항목이 `release`)에는 그 해제 사유가 대사 결과이므로 이전 실행의 result.json 을 다시 요구하지 않습니다. 중단·timeout·signal·재부팅·검산 실패·완료 여부 불명은 head 를 갱신하지 않고 **hold**.
- **도구**: `gate.py init`(첫 head, 사람이 state 확인 뒤), `status`, `release --reason … --state-sha256 …`(브로커 대사 뒤 사람이 해제, 현재 state sha256 을 직접 입력). release 는 **계좌 잠금(LOCK_DIR)과 ACCOUNT_DIR 잠금(`control/gate.lock`)**을 잡고(실행 중이면 거부), 자격증명이 그 디렉터리의 계좌(`control/account-key`)인지·계좌 가드·미해결 fence(`pending_order_intent`·`pending_order_batch`·`balance_mismatch`)가 없는지 확인한 뒤에만 풉니다.
- hold 는 자동으로 풀리지 않고, state 를 원래대로 돌려도 풀리지 않습니다. 해제 항목(release)도 head-log 에 남습니다.
- **한계**: state 와 head-log 가 함께 과거로 되돌려지면 이 호스트에서는 알 수 없습니다 (백업 manifest 대조는 백업 작업). 마지막 줄만 바꾸는 변조도 외부 증인이 필요합니다. 해제 전 SETTLE 을 실행하지 마세요 (미등록 체결이 T 에 반영될 수 있음).
- LIVE 는 여전히 거부합니다.


## 백업·복원·독립 대조 (backup.py)
키 두 개를 **분리**합니다 (환경변수, 서로 다른 20자 이상): `BACKUP_RECOVERY_KEY`(복구용, 묶음 복호화)·`BACKUP_VERIFIER_KEY`(독립 검산용, manifest 만 복호화 — state 는 못 봅니다).
- **`create --config`**: ACCOUNT_DIR 잠금 아래에서 state·head-log·계좌 표식과 가장 최근 실행의 `result.json`·`outputs`·정산 근거(`settlement-*`·`final-settlement-*`)·주문번호 원장을 `bundle-NNNNNN.tar.gpg` 로, generation·hash·seq 사슬을 `manifest-NNNNNN.json.gpg` 로 만들고 왕복 확인 뒤 `index.jsonl` 에 추가합니다 (추가 전용, 같은 generation 은 다시 만들지 않음). account.conf 에 `BACKUP_DIR` 이 있으면 런처가 확정(또는 hold) 직후 같은 잠금 아래에서 자동으로 합니다.
- **안전한 차단**: `BACKUP_DIR` 이 설정되면 키가 없거나 같으면 시작하지 않고, **마지막 확정 generation 이 백업돼 있지 않으면(색인이 가리키는 bundle·manifest 가 없거나 hash 가 다른 경우 포함) 시작하지 않습니다**. `TRADE_MODE=LIVE` 는 `BACKUP_DIR` 이 없으면 거부합니다(백업 누락·실패·지연, `release` 직후 포함). 백업이 head 보다 앞서 있으면 롤백 의심으로 거부합니다. 백업 실패는 그 실행을 실패(종료코드 1)로 알리고 다음 시작을 막습니다. 첫 백업은 `gate.py init` 뒤 사람이 `create` 로 만듭니다.
- **`verify --backup-dir <복사본> --witness <파일>`** (개발 VPS, 별도 호스트): 검산용 키로 manifest 를 풀어 witness(마지막으로 본 seq·generation·hash)와 대조합니다. 발견: `TAMPERED`·`FORK`(사슬·이미 본 manifest 변경)·`GAP`·`BACKUP_SET_ROLLBACK`(백업 수 감소)·`ROLLBACK`(head generation 감소)·`DIVERGED`(이미 본 head 가 새 head-log 에 없음·같은 generation 의 다른 state)·`BUNDLE_MISSING/MISMATCH`·`ACCOUNT_CHANGED`·`INCONSISTENT`·`HOLD`(마지막 백업의 상태, 이미 본 항목이어도 매번 보고)·`STALE`(기본 36시간)·`MISSING`. 변조·롤백 계열이 있으면 witness 를 갱신하지 않습니다. 종료코드 0 은 발견 없음.
- **`restore --bundle … --target <빈 디렉터리> [--min-generation N]`**: 복구용 키로 풀어 파일 hash·state↔head-log 일치를 확인하고 **hold 를 건 채** 둡니다. 운영 ACCOUNT_DIR 을 덮어쓰지 않으며, 대사 뒤 `gate.py release` 가 필요합니다. witness 의 generation(`--min-generation`)보다 낮은 묶음은 거부합니다.
- **한계**: 개발 VPS 의 `verify` 결과는 운영 런처를 직접 멈추지 않습니다(알림·조치는 사람이 합니다). 운영 디스크 전체(백업 디렉터리 포함)가 되돌려지면 운영 호스트만으로는 알 수 없고 개발 VPS 의 witness 와 대조해야 드러납니다. 운영 호스트가 장악돼 검산용 키까지 쓰이면 거짓 manifest 를 만들 수 있습니다. 개발 VPS 가 복사본을 받는 수단과 주기, 보존 기간, 월 1회 복원 리허설 일정은 이 도구 밖(PR-F 이후)입니다. 운영 VPS 에는 설치하지 않았습니다.
