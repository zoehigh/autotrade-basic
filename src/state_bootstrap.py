"""정기 실행의 자동 첫 초기화(T=0 부트스트랩) 차단 — Kiwoom Demo.

캐시 miss 는 T=0 권한이 아닙니다. Kiwoom Demo 의 정기 DRY/LIVE 는 state 가 없음/손상/종목 누락이면
**항상 중단**하고 state 를 만들지 않습니다 (이전의 grant+claim 자동 초기화 경로는 제거됨).
새 계좌의 첫 state 는 주문 없는 전용 수동 초기화(`kiwoom_manual_init`, `ops/kiwoom_init_cli.py`)로만
만들며, 소모 기록은 공개 원장(`kiwoom_init_ledger`)에 남습니다. NHPlug Demo 와 다른 브로커는 기존 규칙 그대로입니다.
"""

from __future__ import annotations

# 부트스트랩 게이트 대상 — NHPlug Demo 는 기존 규칙(보유 0 + 이력 0)을 유지합니다.
_GATED_BROKER_MODES = {("kiwoom", "demo")}


def is_gated(broker, broker_mode) -> bool:
    return (
        str(broker or "").strip().lower(),
        str(broker_mode or "").strip().lower(),
    ) in _GATED_BROKER_MODES


class BootstrapBlocked(RuntimeError):
    """정기 실행의 첫 초기화는 허용되지 않음 (fail-closed)."""


def authorize_first_initialization(symbol, state_unavailable, *, broker, broker_mode, **_unused):
    """Kiwoom Demo 가 아니면 기존 동작 그대로 True, Kiwoom Demo 는 항상 BootstrapBlocked."""
    if not is_gated(broker, broker_mode):
        return True
    raise BootstrapBlocked(
        f"{str(symbol).upper()} state 상태 '{state_unavailable}' — 정기 실행은 Kiwoom Demo state 를 "
        "만들지 않습니다. 주문 없는 수동 초기화(docs/kiwoom-demo-state-epoch.md)를 사용하세요"
    )
