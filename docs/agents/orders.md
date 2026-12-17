# 주문 fence·잔여 주문 정리·취소 확정

> 이 문서는 `AGENTS.md`에서 **내용 변경 없이 그대로 옮긴** 상세 규칙입니다(문서 구조 최적화). 자동으로 로딩되지 않으므로 해당 작업을 할 때만 여세요. 공통 안전 규칙·핵심 운영 정책은 `AGENTS.md`에 남아 있습니다.

## 주문 fence·이전 세션 잔여 주문 정리·취소 확정 (원문: NOTES)

- **LIVE 주문 fence**: 주문 전 `pending_order_batch`/`pending_order_intent`를 캐시에 저장하며, fence가 남아 있어도 **전체 중단하지 않고** 해당 종목만 복구를 시도합니다 (다른 종목은 계속 진행)
- **이전 세션 잔여 주문 정리** (신규 주문 제출 직전, LIVE 전용): 봇은 매 세션마다 새 주문 전체를 새로 내므로, 이전 주문이 살아 있으면 목표매도 LIMIT 등이 **중복**됩니다. 그래서 `state.orders_meta` 에 있는 봇 소유 주문 중 `미체결`/`부분체결`(잔량>0)만 취소한 뒤 신규 주문을 냅니다. 수동 주문·리버스 주문은 제외하고, 취소 실패 시 신규 주문을 내지 않고 해당 종목만 중단(`SymbolScopedError`)합니다. 취소 미지원 브로커(KIS/KIWOOM/NHPLUG)는 취소 대신 **fail-closed 보류**합니다: 오늘 세션으로 확정되는 미체결 봇 주문뿐 아니라 세션을 확정할 수 없는 미체결 후보가 남아 있어도 신규 주문을 내지 않고 중단합니다 (6개 어댑터 모두 `ord_tmd`를 채우므로 정상 행은 세션 확정 가능, 미확정 행은 비정상 취급). 복구 절차는 에러 메시지·`ops/cron.example` 참고 (브로커 앱 직접 확인·취소 후 재실행) (`trading_bot.py` `_cancel_open_bot_orders`)
- **취소 확정 확인 조건** (`_cancel_open_bot_orders`): 이력 재조회가 성공했고, 해당 주문 행이 이력에 존재하며,
  체결수량·잔량이 **유효한 숫자로 읽히고**, 취소 전 대비 체결수량·금액이 증가하지 않았고,
  주문이 **명시적인 종료 상태**(취소·체결·거부·만료·정정됨) 또는 확인된 잔량 0 이어야 확정입니다.
  이력 누락·조회 실패·값 파싱 실패·알 수 없는 상태는 "확정"이 아니라 **미확정**으로 처리합니다
  (조회 누락을 확정으로 보면 중복 주문이 됩니다).
  취소 도중 체결이 발생하면 포지션이 바뀌므로 **재계획 후** 주문해야 합니다.
  - **미접수 확정(`OrderNotAcceptedError`)**: 브로커가 명시적으로 거부(사전검증 실패 또는 거부 응답)해 주문이 접수되지 않았음이 보장되면 fence를 해제하고 해당 종목의 남은 주문만 중단 → 다음 종목 계속 진행
  - **불확실(네트워크 타임아웃/연결 오류, 주문번호 누락)**: fence 유지 → 해당 종목만 중단, 다음 종목은 계속 진행 (`SymbolScopedError`). **다음 RUN에서 아래 조건을 확인해** 자동 복구를 시도합니다. state 저장 실패(intent/checkpoint)는 공통 장애로 전체 중단 (`GlobalScopedError`, 단일 `.state.json` 공유 때문)
  - **이전 세션 자동 복구** (`src/order_fence.py` `evaluate_fence` → `trading_bot.py` `_recover_order_fence`): SETTLE 은 fence 가 있으면 T/순투입 계산과 저장 **전**에 아래를 모두 확인합니다. 하나라도 확인할 수 없으면 LIVE 는 `order_fence_unverified` 로 저장 없이 보류합니다(DRY 는 경고만).
    1. 대상 세션(`target_session`, 없으면 접수일 이후 첫 XNYS 세션)이 정산 대상에 포함되고 애프터아워까지 끝났으며, 접수일이 오늘(ET)보다 과거
    2. 주문 이력이 완전함, 3. fence 이후 미체결 잔량 없음, 4. fence 이후 `orders_meta` 에 없는 체결 없음, 5. 이력 순수량 == 실잔고
  - 2·3 은 어댑터의 `Broker.get_fence_evidence()` 가 명시합니다. **기본값은 확인 불가(HOLD)** 이며 현재 Kiwoom 모의·NHPlug·Toss·Meritz 만 재정의합니다. `get_open_orders()` 를 재정의하면 잔여 주문 취소 동작이 켜지므로 별개로 둡니다
  - 보류는 SETTLE 실패로 집계되어 LIFECYCLE 의 **모든 종목** 주문 단계가 실행되지 않습니다
  - 수동 확인·보정 절차: `docs/order-fence-manual-correction.md`
  - `STATE_CLEAR_FENCE_ONLY`로 수동 해소 가능 (자동 복구가 안 되는 경우)
  - **collar 경계 probe** (`tests/test_broker_preflight.py`, `COLLAR_PROBES`): 시장성 probe(매수 상단 ×1.19/×1.21, 매도 하단 ×0.80)는 실전에서 실제 체결이 발생하므로 `COLLAR_PROBE_LIVE_FILL=true`일 때만 실행(기본 skip). 비시장성(매수 하단 ×0.90, 매도 상단 ×1.50)만 접수→이력 매칭→취소→0체결 확인. 매도 probe는 보유 수량 있을 때만 시도. KIS 운용 기준: 매수 현재가 −97%~+20%, 매도 −20%~+200% (현지 브로커별 변동, LS FAQ는 브로커별 10~20% 명시)
