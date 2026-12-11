"""잔고 응답 전용 엄격 검증 헬퍼.

원칙: **확인되지 않은 응답은 무보유(None)도 보유도 아닙니다** → BalanceResponseError.
- 기존 가격 파싱 함수(_parse_price/_to_float/_to_int)는 건드리지 않고, 잔고 전용 경로에서만 씁니다.
- 수량은 반올림·절삭하지 않습니다 (소수 수량은 예외).
- 종목은 정규화(strip/upper) 후 **정확 일치**만 인정합니다. 부분문자열 일치는 쓰지 않습니다.
"""
from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Optional

from .base import Balance, BalanceResponseError


def _fail(ctx: str, reason: str):
    raise BalanceResponseError(f"{ctx} 잔고 응답을 확인할 수 없습니다: {reason}")


def require_rows(body: dict, keys: tuple, ctx: str) -> list:
    """응답 본문에서 필수 목록 블록을 꺼냅니다. 키 누락·None·형식 오류는 예외, 빈 목록은 그대로 돌려줍니다.

    단일 객체(dict)로 오는 블록은 1행 목록으로 취급합니다 (KIS/LS 문서상 단일 객체 가능).
    """
    if not isinstance(body, dict):
        _fail(ctx, "응답 본문이 객체가 아닙니다")
    key = next((k for k in keys if k in body), None)
    if key is None:
        _fail(ctx, f"필수 블록 누락 ({'/'.join(keys)})")
    value = body[key]
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or any(not isinstance(r, dict) for r in value):
        _fail(ctx, f"{key} 블록 형식 오류")
    return value


_QTY_RE = re.compile(r"\+?[0-9]+(\.[0-9]+)?", re.ASCII)
_PRICE_RE = re.compile(r"\+?([0-9]+|[0-9]{1,3}(,[0-9]{3})+)(\.[0-9]+)?", re.ASCII)


def strict_quantity(raw, ctx: str) -> int:
    """보유 수량 엄격 파싱: 문자열/정수만. ASCII 숫자(+선택 부호, 소수부 선택)만 허용하고,
    음수·밑줄·쉼표·공백 내부·지수·NaN/Inf·유니코드 숫자·소수값(0 이 아닌 소수부)은 거부."""
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        _fail(ctx, "수량 누락 또는 형식 오류")
    text = str(raw).strip()
    if not text:
        _fail(ctx, "수량 누락 또는 빈값")
    if not _QTY_RE.fullmatch(text):
        _fail(ctx, "수량이 비숫자·음수·비표준 표기입니다")
    value = Decimal(text)
    if value != value.to_integral_value():
        _fail(ctx, "소수 수량은 지원하지 않습니다(반올림하지 않음)")
    return int(value)


def strict_price(raw, ctx: str) -> float:
    """평단 엄격 파싱: 누락·빈값·비표준 표기·NaN/Inf·음수·0 거부(보유 수량이 있으면 평단은 양수여야 함).
    허용: 선행 '+' 하나, 천 단위 쉼표(올바른 위치), 소수부."""
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        _fail(ctx, "평단 누락 또는 형식 오류")
    if isinstance(raw, float):
        if not math.isfinite(raw):
            _fail(ctx, "평단이 유한하지 않습니다")
        text = repr(raw)
        if "e" in text.lower():
            _fail(ctx, "평단 표기가 비표준입니다")
    else:
        text = str(raw).strip()
    if not text:
        _fail(ctx, "평단 누락 또는 빈값")
    if not _PRICE_RE.fullmatch(text):
        _fail(ctx, "평단이 비숫자·음수·비표준 표기입니다")
    value = Decimal(text.replace(",", ""))
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        _fail(ctx, "평단은 0 보다 큰 유한한 값이어야 합니다")
    return number


def first_present(row: dict, keys: tuple):
    """키 후보 중 값이 있는(None 아님) 첫 항목을 (키, 값)으로. 없으면 (None, None).

    빈 문자열은 "있는 값"으로 보고 그대로 돌려줍니다 → 호출부의 엄격 파서가 거부합니다
    (빈 값 때문에 다른 후보 필드로 조용히 넘어가지 않게 하려는 의도).
    """
    for key in keys:
        value = row.get(key)
        if value is not None:
            return key, value
    return None, None


def find_holding_row(rows: list, symbol: str, code_keys: tuple, ctx: str,
                     matcher=None, near_is_error: bool = True) -> Optional[dict]:
    """종목 행을 **정확 일치**로 찾습니다.

    - 모든 행에 종목코드가 있어야 합니다 (없으면 예외 — 어느 종목인지 알 수 없는 응답).
    - 정확 일치가 2건 이상이면 예외 (중복 행 합산·선택 금지).
    - 정확 일치가 없고 부분 포함 행만 있으면, near_is_error 일 때 예외 (종목 표기 형식 확인 불가).
    - 아무 것도 없으면 None (이 종목 보유 없음).
    """
    target = str(symbol or "").strip().upper()
    if not target:
        _fail(ctx, "요청 종목이 비어 있습니다")
    exact, near = [], []
    for row in rows:
        _, code = first_present(row, code_keys)
        if not isinstance(code, str) or not code.strip():
            _fail(ctx, "행에 종목코드가 없습니다")
        norm = code.strip().upper()
        hit = matcher(norm, target) if matcher else norm == target
        if hit:
            exact.append(row)
        elif target in norm or norm in target:
            near.append(row)
    if len(exact) > 1:
        _fail(ctx, "동일 종목 행이 중복되었습니다")
    if exact:
        return exact[0]
    if near and near_is_error:
        _fail(ctx, "종목 표기가 달라 일치 여부를 확인할 수 없습니다")
    return None


def build_balance(row: dict, qty_keys: tuple, price_keys: tuple, ctx: str,
                  *, zero_is_none: bool = False, require_agree: bool = False) -> Optional[Balance]:
    """종목 행 → Balance. 수량 필수, 평단은 수량이 0보다 클 때만 필수(양수).

    require_agree: 후보 수량 필드가 둘 이상 있으면 값이 모두 같아야 합니다(다르면 예외).
    """
    present = [(k, row.get(k)) for k in qty_keys if row.get(k) is not None]
    if not present:
        _fail(ctx, "수량 필드 누락")
    quantities = [strict_quantity(v, ctx) for _, v in (present if require_agree else present[:1])]
    if len(set(quantities)) != 1:
        _fail(ctx, "수량 필드 값이 서로 다릅니다")
    qty = quantities[0]
    if qty == 0:
        return None if zero_is_none else Balance(quantity=0, avg_price=0.0)
    pkey, praw = first_present(row, price_keys)
    if pkey is None:
        _fail(ctx, "평단 필드 누락")
    return Balance(quantity=qty, avg_price=strict_price(praw, ctx))


def header_signal(headers, name: str, ctx: str) -> str:
    """연속조회 신호 헤더 값(대문자, 없으면 빈 문자열).

    헤더 객체를 읽을 수 없거나(None·비매핑·예외) 비어 있으면 '조회 완료'를 확인할 수 없으므로 예외입니다.
    (실제 HTTP 응답은 항상 헤더를 가집니다.) 키는 대소문자 무시, bytes 는 ASCII 로만 해석합니다(비ASCII·동일 헤더 중복은 예외).
    """
    if headers is None or not hasattr(headers, "items"):
        _fail(ctx, "응답 헤더를 읽을 수 없어 연속조회 여부를 확인할 수 없습니다")
    try:
        items = list(headers.items())
    except Exception:
        _fail(ctx, "응답 헤더를 읽을 수 없어 연속조회 여부를 확인할 수 없습니다")
    if not items:
        _fail(ctx, "응답 헤더가 비어 있어 연속조회 여부를 확인할 수 없습니다")
    want = name.lower()
    matches = []
    for key, value in items:
        if isinstance(key, bytes):
            key = _strict_ascii(key, ctx)
        if str(key).lower() == want:
            matches.append(value)
    if not matches:
        return ""
    if len(matches) > 1:
        _fail(ctx, "연속조회 헤더가 중복되었습니다")
    value = matches[0]
    if isinstance(value, bytes):
        value = _strict_ascii(value, ctx)
    if not isinstance(value, str) or not value.isascii():
        _fail(ctx, "연속조회 헤더 값 형식 오류")
    return value.strip().upper()


def _strict_ascii(raw: bytes, ctx: str) -> str:
    """헤더 bytes 해석. 비ASCII 바이트를 버리거나 치환하지 않고 확인 불가로 처리합니다."""
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError:
        _fail(ctx, "연속조회 헤더에 비ASCII 바이트가 있습니다")


def require_last_page(headers, name: str, terminal: tuple, ctx: str) -> None:
    """연속조회 신호가 브로커별 **명시적 종료값**일 때만 통과합니다.

    헤더 키 누락·빈 값·알 수 없는 값은 '조회 완료'가 아니라 확인 불가이므로 예외입니다.
    """
    value = header_signal(headers, name, ctx)
    if value not in terminal:
        # 원문 값은 싣지 않습니다 (예상 밖 헤더 값이 로그에 남지 않게).
        _fail(ctx, f"연속조회 종료를 확인할 수 없습니다 ({name} 미완료·누락·미확정)")
