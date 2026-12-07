"""
키움증권 TR 레지스트리 — TR ID별 (method, path) 매핑.

미국주식 엔드포인트 그룹 (/api/us/*):
  /api/us/ordr     — 주문 (매수/매도/정정/취소)
  /api/us/acnt     — 계좌 (잔고/거래내역/예수금)
  /api/us/mrkcond  — 시세 (현재가/호가)

참고: /api/dostk/* 는 국내주식(KRX) 전용이며 미국주식 TR(usa*/ust*)은 /api/us/* 사용.
환전(/api/us/exchange)은 현재 프로젝트에서 불필요하므로 제외.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class TrEndpoint:
    method: str   # "POST"
    path: str     # "/api/us/ordr"


# ── 미국주식 TR 엔드포인트 ──────────────────────────────────────────
_REGISTRY: dict[str, TrEndpoint] = {
    # 주문 — /api/us/ordr
    "ust20000": TrEndpoint("POST", "/api/us/ordr"),   # 매수
    "ust20001": TrEndpoint("POST", "/api/us/ordr"),   # 매도
    "ust20002": TrEndpoint("POST", "/api/us/ordr"),   # 정정
    "ust20003": TrEndpoint("POST", "/api/us/ordr"),   # 취소

    # 계좌 — /api/us/acnt
    "ust21070": TrEndpoint("POST", "/api/us/acnt"),   # 잔고
    "ust21100": TrEndpoint("POST", "/api/us/acnt"),   # 거래내역 (실전용)
    "ust21150": TrEndpoint("POST", "/api/us/acnt"),   # 일별 주문체결내역 (모의투자용 — ust21100 미지원 대안)
    "ust21110": TrEndpoint("POST", "/api/us/acnt"),   # 예수금

    # 시세 — /api/us/mrkcond
    "usa20100": TrEndpoint("POST", "/api/us/mrkcond"), # 현재가
    "usa20101": TrEndpoint("POST", "/api/us/mrkcond"), # 10호가

    # 읽기 전용 감사/프로브 조회 (ops/kiwoom_demo_account_*.py 전용 — 전략·어댑터는 사용하지 않음)
    "ka00001": TrEndpoint("POST", "/api/dostk/acnt"),  # 계좌번호 목록
    "ust21050": TrEndpoint("POST", "/api/us/acnt"),    # 원장 미체결

    # 차트 — /api/us/chart
    "usa06012": TrEndpoint("POST", "/api/us/chart"),   # 일 차트
}


def get_endpoint(tr_id: str) -> tuple[str, str]:
    """TR ID → (method, path) 반환."""
    ep = _REGISTRY.get(tr_id)
    if ep is None:
        raise KeyError(f"등록되지 않은 TR ID: {tr_id}")
    return ep.method, ep.path


# ── 기능별 TR ID 상수 (KIS의 order_types.py와 대응) ────────────────
TR_BUY       = "ust20000"
TR_SELL      = "ust20001"
TR_CORRECT   = "ust20002"
TR_CANCEL    = "ust20003"
TR_BALANCE       = "ust21070"
TR_HISTORY       = "ust21100"   # 거래내역 (실전용)
TR_HISTORY_DEMO  = "ust21150"   # 일별 주문체결내역 (모의투자용 — ust21100 미지원 대안)
TR_DEPOSIT       = "ust21110"
TR_PRICE     = "usa20100"
TR_ORDERBOOK = "usa20101"
TR_CHART_DAILY = "usa06012"
