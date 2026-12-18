# 주문 fence HOLD 수동 확인·보정 절차

SETTLE 이 `order_fence_unverified` 로 보류했거나 fence 가 남아 주문이 중단될 때의 절차입니다.
**이 문서는 실행 승인이 아닙니다.** 브로커 호출·state 변경·fence 해제·LIVE 실행은 각각 승인을 받습니다.

## 0. 원칙

- 확인할 수 없으면 HOLD 를 유지합니다. fence 를 지우는 것은 "불명 주문이 어떻게 됐는지 확인했다"는 뜻입니다.
- 정기 실행을 먼저 멈춥니다. SETTLE 이 한 종목이라도 실패하면 LIFECYCLE 은 **모든 종목의 주문 단계**를 실행하지 않습니다.
- 작업자와 승인자를 나누고, 작업 전 state 를 저장소 밖에 암호화해 백업합니다.

## 1. 보류 사유

| 코드 | 뜻 | 할 일 |
|---|---|---|
| `target_session_open` | 대상 세션(애프터아워 포함)이 끝나지 않음 | 다음 정산을 기다림 |
| `target_session_unknown` | fence 의 세션 정보가 없거나 잘못됨 | 3절 |
| `balance_unknown` | 실잔고 확인 실패 | 조회 복구 후 재실행 |
| `history_incomplete` | 주문 이력이 일부만 조회됨 | 조회 복구 후 재실행, 반복되면 3절 |
| `open_unverifiable` | 이 브로커·모드는 미체결 확인을 지원하지 않거나 조회 실패 | 조회 실패면 재실행, 미지원이면 3절 |
| `open_order` | fence 이후 미체결 잔량이 있음 (만료 주문이 잔량으로 남는 경우 포함) | 3절 |
| `fill_unreadable` | 이력 행의 체결수량·세션·체결 시각을 읽을 수 없음 | 3절 |
| `unregistered_fill` | 봇이 등록하지 않은 체결이 있음 (불명 주문 또는 수동 거래) | 4절 |
| `qty_mismatch` | 이력 순수량과 실잔고가 다름 | 3절, 원인 확인 |

## 2. 자동 해제를 지원하는 범위

| 브로커 | 자동 해제 |
|---|---|
| Kiwoom 모의, Toss | 근거가 모두 확인될 때 |
| Kiwoom 실전, KIS(실전·모의), LS, Meritz, NHPlug | 하지 않음 (`open_unverifiable` 또는 `history_incomplete`) |

## 3. 불명 주문이 **접수·체결되지 않은** 것을 확인한 경우

1. 브로커 앱·HTS 에서 대상 세션의 주문내역·체결·미체결을 확인합니다 (예약주문 목록 포함).
2. state 의 `pending_order_intent`/`pending_order_batch`(종목, 방향, 수량, 가격, `target_session`,
   `plan_order_index`)와 대조합니다. 해당 주문의 체결이 없고 미체결도 없어야 합니다.
3. 보유수량이 등록된 체결과 맞는지 확인합니다.
4. `STATE_CLEAR_FENCE_ONLY=true` 로 fence 를 지웁니다 (`docs/agents/state-repair.md`).
   `STATE_CLEAR_FENCE_EXPECT_T`/`EXPECT_LAST_UPDATED`/`EXPECT_INTENT`/`EXPECT_BATCH` 는 백업한 state 값 그대로입니다
   (첫 정산 전이면 `EXPECT_LAST_UPDATED` 는 빈 값). 실행 직후 변수를 삭제합니다.
5. 다음 SETTLE 로그에서 T·순투입·잔고 대조를 확인한 뒤에 정기 실행 재개를 승인받습니다.

## 4. 불명 주문이 **체결된** 경우 (`unregistered_fill`)

fence 만 지우면 다음 SETTLE 이 이 체결을 미등록 체결로 추정 반영합니다(추가매수여도 T 가 0.5 또는 1.0 증가).
**fence 를 지운 뒤 T 보정 전에는 LIVE 실행을 하지 않습니다.**

현재 도구로 가능한 순서 (로컬 state 를 직접 관리하는 경우만):

1. 백업 → 브로커에서 체결(주문번호·수량·단가) 확정 → intent 의 `is_additional`/`t_target` 으로 올바른 T 를 계산.
2. **백업 사본에서 먼저 리허설**합니다.
3. 3절 4항으로 fence 해제 (`FORCE_T` 는 fence 가 있으면 거부됩니다).
4. `TRADE_MODE=REPAIR {SYMBOL}_FORCE_T=<값>` 으로 T 보정. 이 명령은 `orders_meta`·`reverse_mode`·원장·워터마크를 초기화합니다.
5. **`FORCE_T` 는 `net_invested` 와 `position_qty` 를 바로잡지 않습니다** (T=0 제외). `net_invested` 는 별도 감사·보정
   (`docs/agents/settlement.md`)이 필요하고, 결과를 확인하기 전에는 재개하지 않습니다.

**한계 — 해결되지 않은 부분:**
- Actions 캐시로 state 를 관리하는 계좌는 로컬에서 고친 state 를 캐시에 올릴 수 있는 경로가 없고
  Actions 의 REPAIR 는 차단돼 있습니다. 이 경우 **HOLD 를 유지**하고 별도 설계·승인을 받습니다.
- 리버스모드 중에는 위 순서를 쓰지 않습니다 (`FORCE_T` 가 리버스 상태를 지웁니다). HOLD 를 유지합니다.
- `FORCE_T` 제한 완화와 intent 를 이용한 메타데이터 자동 복원은 구현하지 않았습니다.

## 알려진 제한 (별도 개선 과제)

Kiwoom 모의에서 같은 미국 영업일의 매수·매도가 KST 자정을 사이에 두면, fence 판정은 실제 순서로 계산하지만
뒤의 잔고 교차검증(`compute_position_from_history()`)은 `ord_datetime_utc` 순서를 그대로 씁니다. 매도가 먼저 처리돼
`이력 포지션과 브로커 잔고가 불일치` 로 정산이 중단될 수 있습니다. fence 는 해제되지 않습니다.
정상 실행의 정산 코드를 바꾸는 일이므로 별도 작업으로 다룹니다.
