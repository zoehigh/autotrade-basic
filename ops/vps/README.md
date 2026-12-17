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
- 실행 디렉터리의 주문번호 원장(`odno-map-*.jsonl`)은 평문입니다. 백업에서는 검산 묶음(검산용 공개키)에만 들어갑니다.

## 실행 게이트 (gate.py)
`ACCOUNT_DIR/control/` 의 `head-log`(추가 전용, 줄마다 이전 줄의 sha256), `in-progress`, `hold`.
- **시작 전**: hold 없음 → in-progress 없음 → head-log 사슬 정상 → state sha256 이 마지막 head 와 같음 → state 의 모든 종목 기록이 기대 계좌 가드(epoch·계좌 지문)와 같음. 미확정 실행·사슬 이상·state 불일치는 hold 로 남기고 시작하지 않습니다 (계좌 가드 불일치는 거부만).
- **확정**: 정상 종료 + 최종 스냅샷 + 검산 통과 + 미해결 fence 없음일 때만 head 를 갱신합니다. 정산 시도 전에 멈춘 `NOT_STARTED`(state 불변, lifecycle 출력이 온전하고 `state_may_change=false`·구체적 거부 사유가 있을 때만)는 head 를 늘리지 않고 표식만 치웁니다. 출력이 없거나 잘리면 hold. 사유는 lifecycle 이 남기는 고정 문구(세션 게이트 판정 실패·출력 오류·프리장 대기 예산 초과)와 정확히 같을 때만 믿고, 가변 접미사가 붙는 `보류 상태 잔존: …` 은 잘림을 구별할 수 없어 hold 합니다.
- **순서**: `result.json` 영속화(fsync) → head 확정/hold → `in-progress` 제거. 어느 지점에서 죽어도 `in-progress` 가 남아 다음 시작이 막히고, 마지막 확정 실행(head-log 의 마지막 항목이 `run` 일 때)의 `result.json` 이 없거나 손상되면 시작 전에 hold 합니다. 사람이 `release` 한 뒤(마지막 항목이 `release`)에는 그 해제 사유가 대사 결과이므로 이전 실행의 result.json 을 다시 요구하지 않습니다. 중단·timeout·signal·재부팅·검산 실패·완료 여부 불명은 head 를 갱신하지 않고 **hold**.
- **도구**: `gate.py init`(첫 head, 사람이 state 확인 뒤), `status`, `release --reason … --state-sha256 …`(브로커 대사 뒤 사람이 해제, 현재 state sha256 을 직접 입력). release 는 **계좌 잠금(LOCK_DIR)과 ACCOUNT_DIR 잠금(`control/gate.lock`)**을 잡고(실행 중이면 거부), 자격증명이 그 디렉터리의 계좌(`control/account-key`)인지·계좌 가드·미해결 fence(`pending_order_intent`·`pending_order_batch`·`balance_mismatch`)가 없는지 확인한 뒤에만 풉니다.
- hold 는 자동으로 풀리지 않고, state 를 원래대로 돌려도 풀리지 않습니다. 해제 항목(release)도 head-log 에 남습니다.
- **한계**: state 와 head-log 가 함께 과거로 되돌려지면 이 호스트에서는 알 수 없습니다 (백업 manifest 대조는 백업 작업). 마지막 줄만 바꾸는 변조도 외부 증인이 필요합니다. 해제 전 SETTLE 을 실행하지 마세요 (미등록 체결이 T 에 반영될 수 있음).
- LIVE 는 여전히 거부합니다.


## 백업·복원·독립 대조 (backup.py) — 확정 설계 v1.1 §5·§7
**공개키 암호화**입니다. 운영 VPS 에는 암호화 **공개키 파일 두 개와 고정 지문**만 두고(account.conf: `BACKUP_RECOVERY_PUBKEY/FPR`, `BACKUP_VERIFIER_PUBKEY/FPR` — 비밀 아님), 복호화 개인키는 두지 않습니다. 개인키가 든 파일을 공개키로 설정하면 거부합니다. 복구용 개인키는 오프라인, 검산용 개인키는 개발 VPS 에만 있습니다.
- **복구 백업** `recovery-NNNNNN.tar.gpg` (복구용 공개키): state, NHPlug 만료 기록(`state/.nhplug_expiry.json`), head-log, 계좌 표식, `account.conf`(허용 항목 검증을 통과한 것만), 확정된 마지막 실행과 그 뒤 모든 실행(미확정·hold 근거)의 `plans/`·`approvals/`·`result.json`·`outputs`. 정산 근거·주문번호 원장은 넣지 않습니다.
- **검산 묶음** `evidence-NNNNNN.tar.gpg` (검산용 공개키): 같은 실행들의 `settlement-*`·`final-settlement-*`·주문번호 원장(`odno-map-*`)·`result.json`·`outputs`. state 는 들어 있지 않아 이것만으로는 복구할 수 없습니다.
- **manifest** `manifest-NNNNNN.json`: **평문·비밀 없음** (계좌 표식 hash, generation, state hash, 이전 manifest hash, run_id, release, hold 파일 hash, 묶음 hash, 시각). 서명하지 않습니다.
- **실제 비밀값은 백업에 넣지 않습니다**: 파일은 선별해서 넣고(account.conf 는 허용 항목 검증), 백업 직전에 환경의 비밀값(`NHPLUG_*`·`ACCOUNT_FINGERPRINT_SECRET`·텔레그램)이 묶음 안에 그대로 있으면 실패하는 스캔이 **보조 방어선**으로 돕니다.
- **안전한 차단**: `BACKUP_DIR` 이 설정되면 공개키·지문이 없거나 맞지 않거나 같으면 시작하지 않고, **마지막 확정 generation 이 일관된 상태로 백업돼 있지 않으면(manifest·묶음이 없거나 hash 가 다른 경우 포함) 시작하지 않습니다**. LIVE 는 `BACKUP_DIR` 이 없으면 거부합니다. 백업이 head 보다 앞서 있으면 롤백 의심으로 거부합니다. 백업 실패는 그 실행을 실패(종료코드 1)로 알리고 다음 시작을 막습니다. **정기 실행마다 외부 ack 를 요구하지는 않습니다.**
- **`verify`** (개발 VPS, 별도 호스트): manifest 를 witness(마지막으로 본 seq·generation·hash)와 대조합니다. 발견: `TAMPERED`·`FORK`·`GAP`·`BACKUP_SET_ROLLBACK`·`ROLLBACK`·`DIVERGED`·`BUNDLE_MISSING/MISMATCH`·`ACCOUNT_CHANGED`·`INCONSISTENT`·`HOLD`·`STALE`(36시간)·`MISSING`. `--expect-config`(개발 VPS 가 따로 가진 계좌 설정: BROKER·BROKER_MODE·TRADE_MODE·NHPLUG_STATE_EPOCH)·`--releases-dir`(`<release SHA>` 디렉터리)·`--expect-account-id`(계좌 지문 `hmac-sha256:…`)·`--gnupg-home`(검산용 개인키)을 주면 새 실행마다 검산 묶음을 풀어 **기존 `verify_run.verify_evidence_dir`(런처와 같은 `VERIFY_CODE`)** 로 정산 근거를 다시 검산합니다. 기대 계좌 지문·epoch·모드·release 는 근거 파일이 아니라 개발 VPS 쪽 값이며, 모든 정산 근거와 최종 스냅샷의 `account_guard` 가 이 값과 같아야 합니다. 계좌 지문은 비밀값이 있는 환경에서 `nhplug_manual_state.expected_guard(env, epoch)["account_id"]` 로 한 번 계산해 개발 VPS 에 등록합니다 (백업·근거에서 복사하지 않습니다). 실패는 `RECHECK_FAILED`(witness 미갱신). 정상 SKIP 은 outputs 한 줄이 아니라 `result.json`(manifest hash 일치)·정산 근거 없음·모드·release 가 모두 SKIP 모양일 때만 건너뜁니다. 개발 설정의 `RELEASE_REVISION`(쉼표로 여러 개)은 허용 release 고정입니다(선택). 같은 실행을 다시 검산하는 캐시는 근거 파일 hash·기대값에 묶이며, 근거가 없는 묶음은 witness 에 남은 PASS 기록이 있고, 그 PASS 를 확인한 manifest 와 계좌·head·state 가 같은 복원 hold 의 manifest 일 때만 이어받습니다 (`restore_hold` 플래그만으로는 안 됩니다). 승계한 뒤에는 같은 계좌·state 에서 그 head 를 이어받은 해제 기록까지만 인정합니다. 원본의 마지막 검산이 일관되지 않은 백업이었다면 승계되지 않습니다. 검산 묶음에는 head-log 도 들어가며, 개발 VPS 는 늘어난 항목이 같은 state 의 해제 기록뿐인지 확인합니다. 운영 호스트는 마지막 백업의 순번·hash 를 `control/backup-latest` 에도 남겨, 백업 디렉터리만 되돌린 상태의 ack 해제를 거부합니다. `release --ack` 는 **최신 manifest** 에 대한 ack 이고 그 백업이 36시간 이내일 때만 통과합니다. `create --refresh` 는 같은 상태의 오래된 백업(예: 36시간 넘은 hold 백업)을 새 순번으로 갱신합니다.
- **ack** (`--ack-dir DIR --verifier-fpr FPR`): 차단 발견이 없으면 마지막 manifest 에 대한 **서명된 ack** 를 만듭니다 (검산용 개인키로 서명). ack 는 계좌 표식·head generation·마지막 줄 hash·state hash·manifest hash·**현재 hold 파일 hash**·재검산 결과·확인 시각·nonce 에 묶입니다.
- **hold 해제는 ack 가 있어야 합니다**: `BACKUP_DIR` 이 있는 계좌의 `gate.py release --ack FILE` 은 잠금 안에서 서명(고정 지문 확인)·계좌·head·state·manifest·hold hash·재검산 결과(PASS·SKIPPED·NOT_APPLICABLE)·시각(48시간)을 확인하고, 하나라도 어긋나면 해제하지 않습니다. 해제 항목에 ack hash 를 남겨 재사용을 막고, 해제로 head 가 늘면 같은 ack 는 맞지 않습니다. 해제 직후 자동으로 백업합니다. ack 는 **브로커 대사를 대신하지 않습니다**(해제 전 SETTLE 금지는 그대로).
- **순환 없는 순서**: hold → `create`(manifest 에 hold hash) → 개발 VPS `verify --ack-dir` → ack 를 운영 호스트로 전달 → 브로커 대사 → `release --ack`. 복원도 같습니다: `restore`(항상 hold) → 복원본을 `create` → `verify --ack-dir` → `release --ack`. 더 낮은 generation 을 복원하면 개발 VPS 의 witness 가 `ROLLBACK` 으로 막아 ack 가 나오지 않습니다.
- **`restore --bundle recovery-… --target <빈 디렉터리> --gnupg-home <복구용 개인키 홈> [--min-generation N]`**: 임시 디렉터리에 풀어 hash·state↔head-log 를 확인하고 hold 를 건 뒤 이름을 바꿉니다. 대상이 비어 있지 않거나 심볼릭 링크이면 거부합니다.
- **마지막 백업 기록**: `control/backup-latest`(순번·manifest hash)는 앞으로만 갑니다. 시작 전 확인·`create`·`release --ack` 가 백업 디렉터리와 대조해, 되돌려졌거나 같은 순번의 hash 가 다르면 거부합니다. 게시 중단은 `create` 로 복구됩니다. `BACKUP_DIR` 를 새 디렉터리로 옮길 때는 기존 백업 파일과 색인을 함께 옮기세요. 거부가 정당한 작업 때문이면 사람이 원인을 확인한 뒤에만 이 파일을 지웁니다.
- **ack 의 범위**: ack 는 브로커 대사를 대신하지 않습니다. 재검산 대상은 마지막 **확정** 실행의 정산 근거이며, 실패한 실행이 head 를 늘리지 않고 바꾼 state 는 검산하지 않습니다 — 해제 전 사람이 대사합니다. 원본의 마지막 검산이 일관되지 않았던 백업에서 복원하면 PASS 가 승계되지 않아 사람이 처리해야 합니다.
- **한계**: manifest 는 서명하지 않으므로(설계 §5) 운영 호스트가 장악되면 거짓 manifest 를 쓸 수 있습니다 — 개발 VPS 가 이미 본 generation·hash 와 어긋나는 위조만 드러납니다. `verify` 결과는 운영 런처를 직접 멈추지 않습니다(조치는 사람이 합니다). 운영 디스크 전체(백업 디렉터리 포함)가 되돌려지면 운영 호스트만으로는 알 수 없고 개발 VPS 의 witness 와 대조해야 드러납니다. ack 의 전달(개발 VPS → 운영), 복사본 pull 용 제한 키, 보존 기간(운영 30일·개발 90일)·주 1회 오프라인 사본·월 1회 복원 리허설, systemd ExecStopPost 는 이 도구 밖(PR-F 이후)입니다. 운영 VPS 에는 설치하지 않았습니다.
