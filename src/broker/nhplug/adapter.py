"""
NHPlugBroker — NH투자증권 나무(NHPLUG) Broker 구현체.

NH투자증권 나무 Open API (REST)를 통해 미국 주식 자동매매를 실행합니다.
- 실전: https://api.nhplug.com:8443, 모의: https://moapi.nhplug.com:8443
- OAuth2 Client Credentials 인증 (form-data: appkey, appsecretkey, scope=oob)
- 모든 TR은 POST 방식 (gbstock)
- 응답 검증: HTTP 200 + message.msg_code가 비어있거나 "00000"이면 성공
- 모의투자 미지원 주문 유형(LOC/LOO/MOC/MOO) → LIMIT 자동 변환

사용법:
    broker = NHPlugBroker()
    price = broker.get_stock_price("TQQQ", "NAS")
    result = broker.place_order("TQQQ", "NASD", "BUY", 10, 50.0, "LOC")

DRY 모드는 DryBroker 래퍼로 처리 — NHPlugBroker 자체는 항상 LIVE로 동작.
"""
import hashlib
import hmac
import math
import random
import re
import secrets
import time
import math
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo
from typing import Optional

import requests

from broker.base import (
    Broker,
    StockPrice,
    StockQuotation,
    Balance,
    PurchaseAmount,
    OrderResult,
    BrokerError,
    BalanceResponseError,
    AuthError,
    AccountFaultError,
    OrderError,
    OrderNotAcceptedError,
)
from broker.balance_guard import (
    require_rows, find_holding_row, build_balance, require_last_page,
)
from broker.market_utils import (
    select_recent_history,
    get_kst_now,
    is_us_trading_day,
    normalize_order_price,
    resolve_real_kst_from_ord,
    normalize_daily_candle_date,
)
# 공개 로그용 주문번호 마스킹 (표시 전용 — 주문번호 값 자체는 절대 바꾸지 않습니다)
from log_mask import mask_odno
from broker.nhplug.session import NHPlugSession
from broker.nhplug.auth import LIVE_DOMAIN, get_token_snapshot
from broker.nhplug.shared_token import SharedTokenConsumer, TokenSnapshot
from broker.nhplug.exchange import convert_exchange_code, get_api_exchange_code
from broker.nhplug.order_types import (
    get_ord_dvsn,
    DEMO_UNSUPPORTED_ORDER_TYPES,
    TR_ID_ACCTINFO,
    TR_ID_PRICE,
    TR_ID_PERIOD,
    TR_ID_BALANCE,
    TR_ID_BUYABLE_AMOUNT,
    TR_ID_DAILY_TRANSACTION,
    TR_ID_UNEXECUTED,
    TR_ID_BUY_ORDER,
    TR_ID_SELL_ORDER,
)

# NHPLUG rsp_cd 성공 코드 (openapi.json 정본 기준)
# 이 외의 rsp_cd가 HTTP 200 응답에 포함되면 실패로 판정합니다.
# XA102: 실측 확인 — 모의투자 buyableAmount(매수가능금액) 조회 시
#   rsp_cd="XA102", rsp_msg="모의투자 조회가 완료되었습니다"가 정상 성공 응답으로
#   반환됩니다 (HTTP 200, Output_0에 orr_pbl_amt 등 데이터 포함).
# 00048: 실측 확인 — 모의투자 매수주문이완료 (GH 로그 2026-08-31 00048/완료 + 잔고 3주/2주 보유 실증)
_SUCCESS_RSP_CODES = {"00000", "00166", "00221", "13578", "XA102", "00048"}

# "다음 페이지 있음"을 응답 코드로 알리는 코드 (공식 SDK CONTINUE_CODES, XA109=모의투자).
# 주문이력 조회(meta 를 넘긴 호출)에서만 오류가 아닌 "계속 신호"로 받아 완전성 판정에 씁니다. 그 외 호출은 기존대로 오류입니다.
_CONTINUE_CODES = {"XA109", "00165", "00218"}

# HTTP 오류 본문에서 공개 로그로 내보내는 값의 상한 (원문 body·URL·헤더는 절대 내보내지 않습니다).
_HTTP_ERROR_TEXT_LIMIT = 500

# 비밀값/계좌번호 마스킹 — 메시지 필드 안에 섞여 있어도 공개 로그로 새지 않게 합니다.
# URL 은 쿼리 값만 지우면 host/path 가 남으므로 URL **전체**를 [url] 로 치환합니다.
_URL_RE = re.compile(r"(?i)\b(?:https?|ftp)://[^\s|<>\"'`]+")
_SECRET_QUERY_RE = re.compile(
    r"(?i)([?&](?:app[_-]?key|app[_-]?secret|appsecretkey|access[_-]?token|"
    r"refresh[_-]?token|client[_-]?secret|token|secret|key)=)[^&\s]+"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
# 민감 헤더는 값 내부를 해석하지 않고 헤더 값 전체를 [redacted] 로 폐기합니다.
# 값이 따옴표로 감싸여 있으면 이스케이프를 인식해 닫는 따옴표까지 통째로 소비하므로
# `Cookie: "a=ONE; b=O'LEAK"` 처럼 반대 종류의 따옴표가 섞여도 잔존물이 없습니다.
# 따옴표가 없으면 다음 필드 구분자(` | `)·줄바꿈 전까지 전부 지웁니다.
_SECRET_HEADER_RE = re.compile(
    r"""(?ix)
    (?P<kq>["']?)
    \b(?P<key>set-cookie|cookie|proxy-authorization|authorization)\b
    (?P=kq)
    \s*[:=]\s*
    (?:
        "(?:[^"\\]|\\.)*"
        |
        '(?:[^'\\]|\\.)*'
        |
        [^\r\n|]*
    )
    """
)
# JSON(`{"appkey": "SECRET"}`)처럼 키/값에 따옴표·공백이 있어도 키 이름으로 제거합니다.
# 값은 따옴표 종류와 이스케이프(`\"`)를 인식해 끝까지 소비하므로, 따옴표 안의
# 이스케이프된 인용부호에서 조기 종료해 나머지(`LEAK"}`)가 새지 않습니다.
_SECRET_KEY_VALUE_RE = re.compile(
    r"""(?ix)
    (?P<kq>["']?)
    \b(?P<key>app[_-]?key|app[_-]?secret(?:key)?|access[_-]?token|refresh[_-]?token|
        client[_-]?secret|x-client-secret|x-client-id|
        token|secret)\b
    (?P=kq)
    \s*[:=]\s*
    (?:bearer\s+)?
    (?:
        "(?:[^"\\]|\\.)*"
        |
        '(?:[^'\\]|\\.)*'
        |
        [^\s,;&|}]+
    )
    """
)
_ACCOUNT_CANDIDATE_RE = re.compile(r"\b\d[\d-]{7,}\d\b")

# 계좌 계열 오류 코드 — 공식 오류코드표(nhplug.com/testbed-howto) 기준.
# IGW40018 = "토큰정보에 발급된 계좌정보가 존재하지 않습니다. 계좌번호(act_no)를
# 확인해주세요." → 계좌 미바인딩이지 **만료가 아닙니다**.
# 공식 표에 계좌 만료 전용 코드는 없으므로 `_ACCOUNT_EXPIRED_CODES` 는 비워 두고,
# 만료 문구가 명시된 계좌 오류만 expired 로 분류합니다.
_ACCOUNT_FAULT_CODES = {"IGW40018"}
_ACCOUNT_EXPIRED_CODES: set[str] = set()
_ACCOUNT_MESSAGE_HINTS = ("계좌", "acct", "account")

# 계좌번호 비교용 정규화 — 하이픈/공백만 제거합니다. 표시/진단용이며
# 실제 요청 바디의 계좌번호를 다시 쓰지 않습니다.
_ACCOUNT_NUMBER_STRIP_RE = re.compile(r"[\s-]+")

# 계좌 사전검증 **성공**만 프로세스 수준으로 메모이즈합니다. 실패는 캐시하지
# 않으므로 같은 프로세스라도 다음 호출에서 다시 검증합니다 (일시 장애를 성공으로
# 고정하지 않기 위함). 캐시는 성공한 **동일 identity**(브로커/모드·계좌·계좌유형·
# 자격증명 지문·실제 인증/조회 endpoint)에만 재사용됩니다. 같은 계좌번호라도
# APP KEY/SECRET 이나 endpoint 가 다르면 별도 identity 이므로 다시 검증합니다.
_ACCOUNT_VALIDATION_OK: set[tuple] = set()

# 자격증명 지문용 프로세스 비밀 키 — 원문 키/시크릿을 저장·출력하지 않고
# HMAC-SHA256 식별자만 캐시 identity 에 남기기 위해 사용합니다.
_ACCOUNT_FINGERPRINT_KEY = secrets.token_bytes(32)
_ACCOUNT_INFO_PATH = "/n2/acctinfo"
# 계좌 검증 캐시 identity 구분용 문자열 (실제 발급 요청은 하지 않음)
_AUTH_TOKEN_PATH = "/oauth2/token"

# 읽기 전용 API만 인증 복구 후 최대 1회 재요청합니다 (주문 경로는 자동 재전송 금지).
_READ_ONLY_PATHS = frozenset({
    "/n2/acctinfo",
    "/gbstock/quote/v1/current",
    "/gbstock/quote/v1/period",
    "/gbstock/inquiry/v1/balance",
    "/gbstock/inquiry/v1/buyableAmount",
    "/gbstock/inquiry/v1/unexecuted",
    "/gbstock/inquiry/v1/dailyTransaction",
})
_AUTH_REJECT_CODES = frozenset({"IGW40043", "IGW40044"})
_AUTH_REJECT_MARKERS = ("IGW40043", "IGW40044", "유효하지 않은 token")
# 실제 관측된 발급/호출 제한 코드만 명시 처리 (미확인 코드는 fail-closed 유지)
_QUOTA_CODE = "IGW42903"
_KST = ZoneInfo("Asia/Seoul")


def _kst_next_day_at(ts: float, hour: int = 7, minute: int = 30) -> float:
    """TBK H1과 동일한 KST 익일 07:30 epoch (IGW42903 로컬 APP fence 기준)."""
    day = datetime.fromtimestamp(ts, _KST).date() + timedelta(days=1)
    return datetime.combine(day, datetime.min.time().replace(hour=hour, minute=minute), tzinfo=_KST).timestamp()


class NHPlugAuthRejectedError(AuthError):
    """전송 후 인증 거부 — 실제 전송에 사용한 generation 기준으로 차단합니다."""

    def __init__(self, code: str = "", status=None):
        super().__init__("NHPLUG 인증 거부 — 공유 토큰 generation 확인 필요")
        self.code = str(code or "")
        self.status = status


class NHPlugQuotaError(AuthError):
    """IGW42903 — 후속 요청 차단 (로컬 APP fence, 공유 상태 자동 게시 없음)."""

    def __init__(self, retry_after=None, status=None):
        super().__init__("NHPLUG 호출 한도 초과 (IGW42903) — 후속 요청 차단")
        self.retry_after = retry_after
        self.status = status


def _reset_account_validation_cache_for_tests():
    """테스트에서 프로세스 성공 캐시를 초기화합니다 (운영 코드는 호출하지 않음)."""
    _ACCOUNT_VALIDATION_OK.clear()


def _normalize_account_number(value) -> str:
    return _ACCOUNT_NUMBER_STRIP_RE.sub("", str(value or "")).strip()


def _credential_fingerprint(app_key, app_secret) -> str:
    """APP KEY/SECRET 원문 대신 비교용 HMAC 지문을 만듭니다 (원문 비저장)."""
    key = str(app_key or "")
    secret = str(app_secret or "")
    material = f"{len(key)}:{key}|{len(secret)}:{secret}".encode("utf-8")
    return hmac.new(_ACCOUNT_FINGERPRINT_KEY, material, hashlib.sha256).hexdigest()


def _normalize_endpoint(value) -> str:
    return str(value or "").strip().rstrip("/")


def _account_auth_endpoint(live_domain) -> str:
    """토큰 발급에 실제로 쓰이는 endpoint — auth 의 moapi→운영 도메인 대체를 반영."""
    base = _normalize_endpoint(live_domain)
    if "moapi" in base:
        base = _normalize_endpoint(LIVE_DOMAIN)
    return base + _AUTH_TOKEN_PATH


def _account_inquiry_endpoint(domain, session=None) -> str:
    """계좌 목록 조회(/n2/acctinfo)에 실제로 쓰이는 endpoint."""
    base = _normalize_endpoint(domain) or _normalize_endpoint(
        getattr(session, "_domain", "")
    )
    return base + _ACCOUNT_INFO_PATH


def _account_validation_key(broker) -> tuple:
    """프로세스 성공 캐시 키 — 전체 identity 가 일치할 때만 재사용합니다."""
    return (
        str(getattr(broker, "name", "") or "").strip().lower(),
        str(getattr(broker, "_mode", "") or "").strip().lower(),
        str(getattr(broker, "_acct_type", "") or "").strip().zfill(2),
        _normalize_account_number(getattr(broker, "_account_no", "")),
        _credential_fingerprint(
            getattr(broker, "_app_key", ""), getattr(broker, "_app_secret", "")
        ),
        _account_auth_endpoint(getattr(broker, "_live_domain", "")),
        _account_inquiry_endpoint(
            getattr(broker, "_domain", ""), getattr(broker, "_session", None)
        ),
    )


def _account_fault_reason(code, *messages) -> str:
    """오류 코드/문구가 계좌 계열이면 사유를, 아니면 "" 를 돌려줍니다.

    코드 표에 명시된 IGW40018 외에도, 공식 문서가 추가 계좌 코드를 안내할 수
    있으므로 메시지에 계좌 관련 문구가 있는 IGW/ACCT 계열 코드를 함께 인식합니다.
    만료(expired)는 계좌 문맥에서 만료 문구가 **명시된** 경우에만 인정합니다.
    """
    normalized = str(code or "").strip().upper()
    text = " ".join(str(m or "") for m in messages)
    text_l = text.lower()
    account_context = any(hint.lower() in text_l for hint in _ACCOUNT_MESSAGE_HINTS)
    known = normalized in _ACCOUNT_FAULT_CODES
    account_code = normalized.startswith("ACCT") or normalized.startswith("ACCOUNT")
    if not (known or account_code or (account_context and normalized.startswith("IGW"))):
        return ""
    expired = normalized in _ACCOUNT_EXPIRED_CODES or (
        account_context
        and ("만료" in text or "expired" in text_l)
        and normalized not in _ACCOUNT_FAULT_CODES
    )
    return "expired" if expired else "unavailable"


def _raise_account_fault(code, status, source, *messages, broker_mode=""):
    """계좌 계열 오류를 정제된 AccountFaultError 로 올립니다 (비밀값 미포함).

    **NHPlug Demo 전용 분류**입니다. Real/타 모드에서는 기존 오류 분류(HTTP/
    메시지 봉투)를 그대로 유지하기 위해 아무것도 하지 않습니다.
    """
    if str(broker_mode or "").strip().lower() != "demo":
        return
    reason = _account_fault_reason(code, *messages)
    if not reason:
        return
    safe_code = _sanitize_error_text(code, limit=64)
    safe_status = str(status) if status is not None else "unknown"
    details = [
        _sanitize_error_text(message, limit=160)
        for message in messages
        if _sanitize_error_text(message, limit=160)
    ]
    text = (
        f"NHPLUG 계좌 오류 (status={safe_status}, source={source or 'unknown'})"
        + (f" [{safe_code}]" if safe_code else "")
        + (": " + " | ".join(details) if details else "")
        + " — 계좌번호(act_no)와 API 계좌 바인딩을 확인하세요."
    )
    raise AccountFaultError(
        text[:_HTTP_ERROR_TEXT_LIMIT],
        code=safe_code,
        status=status,
        source=source or "unknown",
        reason=reason,
    ) from None


def _safe_error_text(value) -> str:
    """오류 봉투 필드에서 문자열/숫자만 안전하게 꺼냅니다 (dict/list/None 은 무시)."""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _mask_sensitive_error_text(text: str) -> str:
    """계좌번호·토큰/키·Bearer·쿼리 파라미터·헤더/쿠키·URL 전체를 공개 로그에서 가립니다."""
    text = _SECRET_HEADER_RE.sub(lambda match: match.group("key") + "=[redacted]", text)
    text = _BEARER_RE.sub(lambda match: match.group(1) + " ***", text)
    text = _SECRET_KEY_VALUE_RE.sub(lambda match: match.group("key") + "=***", text)
    text = _SECRET_QUERY_RE.sub(lambda match: match.group(1) + "***", text)
    text = _URL_RE.sub("[url]", text)

    def _mask_account(match):
        digits = re.sub(r"\D", "", match.group(0))
        return "***" if len(digits) >= 9 else match.group(0)

    return _ACCOUNT_CANDIDATE_RE.sub(_mask_account, text)


def _sanitize_error_text(value, limit: int = _HTTP_ERROR_TEXT_LIMIT) -> str:
    """허용 필드 값을 마스킹하고 상한(기본 500자)으로 자릅니다."""
    text = _safe_error_text(value)
    if not text:
        return ""
    return _mask_sensitive_error_text(text)[:limit]


def _network_error_message(error) -> str:
    """네트워크 재시도 로그/최종 예외용 고정 문구 — 원문 URL/토큰을 담지 않습니다."""
    return (
        f"NHPLUG 네트워크 오류 ({type(error).__name__}) — "
        "연결/응답 상태를 확인한 뒤 다시 실행하세요."
    )


def _http_error_allowlist(data):
    """HTTP 오류 응답에서 공개 가능한 필드만 뽑습니다 → (source, code, [(필드명, 값)]).

    message 봉투(openapi 정본) → error 봉투 → rsp_cd/rsp_msg 순서로 확인합니다.
    비-dict 봉투·비-문자열 필드는 조용히 무시합니다 (원문 body 를 대신 찍지 않습니다).
    """
    if not isinstance(data, dict):
        return "http", "", []

    message_block = data.get("message")
    if isinstance(message_block, dict):
        code = _safe_error_text(message_block.get("msg_code"))
        fields = []
        for key in ("msg", "usr_msg", "dvlp_msg"):
            value = _safe_error_text(message_block.get(key))
            if value:
                fields.append((key, value))
        if code or fields:
            return "message", code, fields

    error_block = data.get("error")
    if isinstance(error_block, dict):
        code = _safe_error_text(error_block.get("code"))
        message = _safe_error_text(error_block.get("message"))
        fields = [("message", message)] if message else []
        if code or fields:
            return "error", code, fields

    code = _safe_error_text(data.get("rsp_cd"))
    message = _safe_error_text(data.get("rsp_msg"))
    fields = [("rsp_msg", message)] if message else []
    if code or fields:
        return "rsp_cd", code, fields

    return "http", "", []


def _format_http_error(resp, source: str, code: str, fields) -> str:
    """HTTP 상태·출처·오류코드·정제된 메시지만으로 오류 문구를 만듭니다."""
    status = getattr(resp, "status_code", None)
    status_text = str(status) if status is not None else "unknown"
    text = f"NHPLUG HTTP 오류 (status={status_text}, source={source})"
    safe_code = _sanitize_error_text(code, limit=64)
    if safe_code:
        text += f" [{safe_code}]"
    details = [
        f"{name}={_sanitize_error_text(value)}"
        for name, value in fields
        if _sanitize_error_text(value)
    ]
    if details:
        text += ": " + " | ".join(details)
    return text[:_HTTP_ERROR_TEXT_LIMIT]


class NHPlugHTTPError(BrokerError):
    """HTTP 오류 응답을 정제해 보존하는 BrokerError (status/code/source 는 비밀이 아닌 관측 정보)."""

    def __init__(self, message, *, status=None, code: str = "", source: str = "http"):
        super().__init__(message)
        self.status = status
        # 표시용 문구와 같은 정제·길이 제한을 속성에도 적용합니다 (원문 비밀값 보존 금지).
        self.code = _sanitize_error_text(code, limit=64)
        self.source = source


class NHPlugPagingError(BrokerError):
    """하루치 주문이력을 완전하게 모았다고 증명하지 못했습니다 (필터·정렬·건수 모순, 조회 오류 등). 일부 이력으로 정산하면 안 됩니다."""


# 주문체결내역(GSB10030) 수량·가격 표기 — 부호 없는 ASCII 십진수만 (음수·지수·쉼표·공백 내부·NaN/Inf 거부).
_HISTORY_NUMBER_RE = re.compile(r"\+?[0-9]+(\.[0-9]+)?", re.ASCII)


def _history_decimal(value, field: str) -> Decimal:
    """GSB10030 수량·가격 값을 Decimal 로 엄격 파싱합니다 (형식 오류는 NHPlugPagingError — 정산 보류)."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        raise NHPlugPagingError(f"주문이력 {field} 형식 오류 — 일부 이력만으로 진행하지 않습니다")
    if isinstance(value, Decimal):
        # decimal_numbers 로 읽은 JSON 숫자 — 원래 자릿수를 그대로 씁니다.
        if not value.is_finite() or value.is_signed():
            raise NHPlugPagingError(f"주문이력 {field} 값이 음수이거나 유한하지 않습니다 — 일부 이력만으로 진행하지 않습니다")
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0:
            raise NHPlugPagingError(f"주문이력 {field} 값이 음수이거나 유한하지 않습니다 — 일부 이력만으로 진행하지 않습니다")
        return Decimal(repr(value))
    text = str(value).strip()
    if not _HISTORY_NUMBER_RE.fullmatch(text):
        raise NHPlugPagingError(f"주문이력 {field} 값이 비숫자·음수·비표준 표기입니다 — 일부 이력만으로 진행하지 않습니다")
    return Decimal(text)


def _history_qty_text(value, field: str):
    """GSB10030 수량 → 정수 텍스트.

    12/20 이후 수량은 double(21,6) 로 와서 `12.000000` 처럼 보일 수 있습니다. 정확히 정수인 값만 `"12"` 로 바꾸고,
    소수 체결(`12.5`)은 정수 state(T·체결 마커) 계약상 반올림·절삭 없이 거부합니다 (NHPlugPagingError → 정산 보류).
    누락·빈 값은 기존 동작(호출부 기본값) 그대로 둡니다.
    """
    if value is None or value == "":
        return value
    number = _history_decimal(value, field)
    if number != number.to_integral_value():
        raise NHPlugPagingError(
            f"주문이력 {field} 가 소수 수량입니다 — 정수 수량 계약상 반올림·절삭하지 않고 정산을 보류합니다"
        )
    return str(int(number))


def _history_price_text(value, field: str):
    """GSB10030 체결가격 검증 — 원문 표기를 그대로 돌려줍니다 (정밀도 보존). 누락·빈 값은 기존 동작 그대로."""
    if value is None or value == "":
        return value
    _history_decimal(value, field)
    return value


def _balance_row_numbers_as_text(row: dict) -> dict:
    """GSB10010 잔고 행의 JSON 숫자(Decimal) 를 공용 엄격 파서가 받는 텍스트로 바꿉니다 (NHPLUG 전용).

    12/20 이후 cns_bse_bnc_qty 는 double(21,6) 이라 JSON 숫자 `12.0` 으로 올 수 있습니다.
    - 수량: 유한·0 이상·정확히 정수인 Decimal 만 `"12"` 로 바꿉니다. 소수·음수·비유한 값은 그대로 두어
      공용 파서(strict_quantity)가 거부합니다 (반올림·절삭 없음).
    - 평단: 유한한 Decimal 은 원래 표기(`str`) 그대로 텍스트로 넘깁니다 — 음수·비표준 표기 판정은 공용 파서 몫입니다.
    문자열·정수·그 밖의 값은 건드리지 않습니다.
    """
    out = dict(row)
    qty = out.get("cns_bse_bnc_qty")
    if isinstance(qty, Decimal) and qty.is_finite() and not qty.is_signed() and qty == qty.to_integral_value():
        out["cns_bse_bnc_qty"] = str(int(qty))
    price = out.get("fc_phs_uit_pr")
    if isinstance(price, Decimal) and price.is_finite():
        out["fc_phs_uit_pr"] = str(price)
    return out


class NHPlugBroker(Broker):
    """
    NH투자증권 나무 API Broker 구현체.

    config.py의 BROKER_CONFIG["nhplug"]에서 설정을 읽습니다.
    BROKER_MODE에 따라 실전(real) / 모의(demo) 도메인이 결정됩니다.
    """

    provides_daily_candle_dates = True   # 일봉 응답의 trade_date(YYYYMMDD)를 세션 날짜로 제공

    def __init__(self):
        from config import BROKER_CONFIG, BROKER_MODE, HTTP_TIMEOUT

        self._mode = BROKER_MODE  # "real" or "demo"
        self._domain = BROKER_CONFIG["domain"]
        self._app_key = BROKER_CONFIG["app_key"]
        self._app_secret = BROKER_CONFIG["app_secret"]
        self._account_no = BROKER_CONFIG.get("account_no", "")
        self._acct_type = BROKER_CONFIG.get(
            "acct_type", "01" if self._mode == "real" else "03"
        )
        # 토큰 발급 전용 운영 도메인 — 모의투자 서버(moapi)는 토큰 발급을 지원하지 않습니다.
        self._live_domain = BROKER_CONFIG.get(
            "live_domain", "https://api.nhplug.com:8443"
        )
        self._session = NHPlugSession(
            self._domain,
            app_key=self._app_key,
            app_secret=self._app_secret,
            timeout=HTTP_TIMEOUT,
        )
        # 공유 토큰 Consumer (독립 발급 없음, 로컬 generation fence 공유)
        self._token_consumer = SharedTokenConsumer(self._app_key, self._app_secret)

        # rate-limit: 실전/모의 공통으로 보수적 대기 (모의 1회/초 기준)
        self._rate_limit_wait = 0.05 if self._mode == "real" else 1.0

    @property
    def name(self) -> str:
        """증권사 식별자"""
        return "nhplug"

    # ═══════════════════════════════════════════════════════════════════
    # 내부 유틸리티
    # ═══════════════════════════════════════════════════════════════════

    def _get_token_snapshot(self) -> TokenSnapshot:
        """공유 토큰 상태에서 (token, generation, issued_at)을 읽습니다 (발급 없음)."""
        return get_token_snapshot(
            self._live_domain,
            self._app_key,
            self._app_secret,
            consumer=self._token_consumer,
        )

    def _get_token(self) -> str:
        """공유 토큰 상태에서 접근 토큰을 반환합니다 (독립 발급·전역 캐시 없음)."""
        return self._get_token_snapshot().token

    def _get_account_no(self) -> str:
        """
        주문/잔고 API에 사용할 계좌번호를 반환합니다.

        NHPLUG API의 acct_no는 모든 해외주식 주문/잔고 API의 필수 필드입니다.
        NHPLUG_ACCT_NO 환경변수가 필수이며, 미설정 시 BrokerError를 발생합니다.

        Returns:
            str: 계좌번호

        Raises:
            BrokerError: NHPLUG_ACCT_NO가 설정되지 않은 경우
        """
        if self._account_no:
            return self._account_no
        raise BrokerError(
            "NHPLUG_ACCT_NO 환경변수가 설정되지 않았습니다. "
            "NHPLUG 계좌번호를 설정해주세요."
        )

    def _fetch_account_rows(self) -> list | None:
        """공식 계좌 목록(/n2/acctinfo)을 조회해 dict 행 목록으로 돌려줍니다.

        토큰은 기존 경로(`_get_token`, 캐시 포함)를 그대로 재사용합니다.
        Output_0 은 객체/배열 어느 쪽도 허용합니다(공식 응답은 배열).
        """
        snapshot = self._get_token_snapshot()
        data = self._request_with_rate_retry(
            "/n2/acctinfo", {"Input_0": {}}, snapshot.token, snapshot=snapshot
        )
        output = self._extract_output(data, "Output_0")
        if isinstance(output, dict):
            return [output] if output else []
        if isinstance(output, list):
            return [row for row in output if isinstance(row, dict)]
        return None

    def validate_account(self) -> bool:
        """NHPlug **모의투자(Demo)** 계좌 바인딩을 공식 계좌 목록으로 검증합니다.

        조건(모두 만족해야 성공):
          - 설정된 NHPLUG_ACCT_NO 가 `/n2/acctinfo` 의 `acct_no` 목록에 존재
            (정확 일치 또는 하이픈/공백만 제거한 정규화 비교 — 요청값은 불변)
          - 일치한 행의 `acct_type` 이 `"03"`(모의투자)

        실패는 전부 `AccountFaultError`(retryable=False)로 fail-closed 입니다.
        성공만 인스턴스/프로세스에 메모이즈하며, 실패는 캐시하지 않습니다.
        따라서 **성공한 동일 identity 사전검증은 프로세스 내에서 재사용**되고,
        identity(브로커/모드·계좌·계좌유형·자격증명 지문·실제 인증/조회 endpoint)가
        하나라도 다르면 다시 검증합니다. 여기서 1회는 논리적 사전검증 횟수이며,
        네트워크 재시도 횟수와는 별개입니다. Real 모드에서는 no-op(성공)입니다.
        """
        if str(getattr(self, "_mode", "") or "").strip().lower() != "demo":
            # precheck/분류는 Demo 전용 — Real 의 기존 동작·호출 횟수를 바꾸지 않습니다.
            return True
        cache_key = _account_validation_key(self)
        if (
            getattr(self, "_account_validation_ok", False)
            and getattr(self, "_account_validation_identity", None) == cache_key
        ):
            return True
        if cache_key in _ACCOUNT_VALIDATION_OK:
            self._account_validation_ok = True
            self._account_validation_identity = cache_key
            return True

        self._account_inquiry_count = int(
            getattr(self, "_account_inquiry_count", 0) or 0
        ) + 1

        configured = str(getattr(self, "_account_no", "") or "").strip()
        if not configured:
            raise AccountFaultError(
                "NHPLUG 계좌 확인 실패 [not_registered]: NHPLUG_ACCT_NO 가 "
                "설정되지 않았습니다 — 계좌 신규 발급/API 바인딩을 확인하세요.",
                source="config",
                reason="not_registered",
            )

        try:
            rows = self._fetch_account_rows()
        except AccountFaultError:
            raise
        except AuthError as error:
            raise AccountFaultError(
                "NHPLUG 계좌 확인 실패 [auth]: 계좌 목록 조회 인증에 실패했습니다 "
                "— APP KEY/SECRET 과 계좌 바인딩을 확인하세요.",
                source="auth",
                reason="auth",
            ) from None
        except requests.exceptions.RequestException:
            # 원 예외 메시지(URL 등)를 체인에 남기지 않습니다.
            raise AccountFaultError(
                "NHPLUG 계좌 확인 실패 [transient_network]: 계좌 목록 조회 중 "
                "네트워크 오류가 발생했습니다 — 잠시 후 재실행하세요.",
                source="network",
                reason="transient_network",
            ) from None
        except BrokerError as error:
            raise AccountFaultError(
                f"NHPLUG 계좌 확인 실패 [http]: {error}",
                code=getattr(error, "code", ""),
                status=getattr(error, "status", None),
                source=getattr(error, "source", "http"),
                reason="http",
            ) from None

        if rows is None:
            raise AccountFaultError(
                "NHPLUG 계좌 확인 실패 [malformed]: 계좌 목록 응답에 Output_0 이 "
                "없습니다 — 계좌 신규 발급/API 바인딩을 확인하세요.",
                source="acctinfo",
                reason="malformed",
            )
        if not rows:
            raise AccountFaultError(
                "NHPLUG 계좌 확인 실패 [not_registered]: 계좌 목록이 비어 있습니다 "
                "— 계좌 신규 발급/API 바인딩을 확인하세요.",
                source="acctinfo",
                reason="not_registered",
            )

        target = _normalize_account_number(configured)
        matched = None
        saw_account = False
        for row in rows:
            raw_no = row.get("acct_no")
            if raw_no is None or str(raw_no).strip() == "":
                continue
            saw_account = True
            if _normalize_account_number(raw_no) == target:
                matched = row
                break
        if not saw_account:
            raise AccountFaultError(
                "NHPLUG 계좌 확인 실패 [malformed]: 계좌 목록에 acct_no 가 없습니다 "
                "— 계좌 신규 발급/API 바인딩을 확인하세요.",
                source="acctinfo",
                reason="malformed",
            )

        demo_rows = [
            row
            for row in rows
            if str(row.get("acct_type", "") or "").strip().zfill(2) == "03"
        ]
        if matched is None:
            reason = "new_account_mismatch" if demo_rows else "type_mismatch"
            raise AccountFaultError(
                (
                    "NHPLUG 계좌 확인 실패 "
                    f"[{reason}]: 설정된 계좌가 API 계좌 목록에 없습니다 "
                    "— 계좌 신규 발급/API 바인딩을 확인하세요."
                ),
                source="acctinfo",
                reason=reason,
            )

        matched_type = str(matched.get("acct_type", "") or "").strip().zfill(2)
        if matched_type != "03":
            raise AccountFaultError(
                "NHPLUG 계좌 확인 실패 [type_mismatch]: 설정된 계좌가 모의투자"
                "(acct_type=03) 계좌가 아닙니다 — 계좌 신규 발급/API 바인딩을 "
                "확인하세요.",
                source="acctinfo",
                reason="type_mismatch",
            )

        self._account_validation_ok = True
        self._account_validation_identity = cache_key
        _ACCOUNT_VALIDATION_OK.add(cache_key)
        print("[계좌 확인] NHPlug Demo 계좌 바인딩 확인 완료 (acct_type=03)")
        return True

    # 명시적인 별칭 — 호출측이 Demo 전용임을 드러내고 싶을 때 사용합니다.
    validate_demo_account = validate_account

    @property
    def account_inquiry_count(self) -> int:
        """테스트/관측용 — 이 인스턴스에서 계좌 목록을 조회한 횟수."""
        return int(getattr(self, "_account_inquiry_count", 0) or 0)

    @staticmethod
    def _to_float(value, default: float = 0.0) -> float:
        """문자열/숫자 값을 float로 안전 변환합니다."""
        if value is None or value == "":
            return default
        try:
            return float(value)
        except (ValueError, TypeError):
            return default

    @staticmethod
    def _extract_output(data: dict, block: str = "Output_0"):
        """
        응답에서 Output 블록을 추출합니다.

        NHPLUG 응답은 Output_0(단건)/Output_1(복수) 블록을 사용합니다.
        방어적으로 소문자 output 키도 지원합니다.
        """
        for key in (block, block.lower(), "output"):
            if key in data:
                return data[key]
        return None

    @staticmethod
    def _response_headers(resp) -> dict:
        """응답 헤더를 소문자 키 dict 로 돌려줍니다 (읽을 수 없으면 빈 dict)."""
        headers = getattr(resp, "headers", None)
        try:
            result: dict = {}
            for k, v in dict(headers).items():
                key = str(k).lower()
                # 대소문자만 다른 중복은 덮어쓰지 않고 이어 붙입니다 (잔고 종료 판정에서 거부, 주문이력은 하나라도 Y면 연속 신호).
                result[key] = f"{result[key]},{v}" if key in result else str(v)
            return result
        except (TypeError, ValueError):
            return {}

    @staticmethod
    def _is_rate_limit_error(code: str, message: str) -> bool:
        """rate-limit 오류 여부를 판단합니다 (HTTP 429 또는 error envelope).

        IGW42903(발급/호출 제한)은 일반 rate-limit 재시도 대상이 아니므로
        (quota fence 차단 신호) 방어적으로 항상 False 를 돌려줍니다.
        """
        code_l = (code or "").strip().lower()
        if code_l == _QUOTA_CODE.lower():
            return False
        msg = message or ""
        if _QUOTA_CODE in msg:
            return False
        return (
            "rate" in code_l
            or "limit" in code_l
            or "초당" in msg
            or ("호출" in msg and "제한" in msg)
        )

    def _build_body(self, tr_cd: str, symbol: str, input_block: dict) -> dict:
        """NHPLUG 공통 요청 바디를 구성합니다."""
        return {
            "tr_cd": tr_cd,
            "tr_key": symbol.upper(),
            "tr_cont": "N",
            "Input_0": input_block,
        }

    def _input_block(self, **fields) -> dict:
        """
        Input_0 블록을 구성합니다.

        계좌번호(act_no)는 NHPLUG 주문/잔고 API의 필수 필드이므로 항상 포함합니다.
        NHPLUG_ACCT_NO 환경변수가 필수입니다.
        """
        block = {"acct_type": self._acct_type}
        block["act_no"] = self._get_account_no()
        block.update(fields)
        return block

    @staticmethod
    def _is_auth_rejection(code: str, message: str) -> bool:
        """공유 토큰 인증 거부 코드/문구 여부."""
        normalized = str(code or "").strip().upper()
        text = str(message or "")
        return normalized in _AUTH_REJECT_CODES or any(
            marker in text for marker in _AUTH_REJECT_MARKERS
        )

    @staticmethod
    def _error_code_message(data) -> tuple[str, str]:
        """오류 봉투(message → error → rsp_cd)에서 코드/메시지를 안전하게 추출."""
        if not isinstance(data, dict):
            return "", ""
        message_block = data.get("message") or {}
        code = str(message_block.get("msg_code", "") or "")
        message = str(message_block.get("usr_msg", "") or "")
        if not code:
            error = data.get("error", {}) or {}
            code = str(error.get("code", "") or "")
            message = str(error.get("message", "") or "")
        if not code:
            code = str(data.get("rsp_cd", "") or "")
            message = str(data.get("rsp_msg", "") or "")
        return code, message

    @staticmethod
    def _retry_after_seconds(resp) -> float | None:
        headers = getattr(resp, "headers", None)
        value = headers.get("Retry-After") if hasattr(headers, "get") else None
        try:
            seconds = float(value)
            return max(0.0, seconds) if math.isfinite(seconds) else None
        except (TypeError, ValueError, OverflowError):
            return None

    def _raise_quota_signal(self, code: str, message: str, resp) -> None:
        """관측된 IGW42903 신호면 quota 차단 예외를 발생시킵니다."""
        normalized = str(code or "").strip().upper()
        text = str(message or "")
        if normalized == _QUOTA_CODE or _QUOTA_CODE in text:
            raise NHPlugQuotaError(
                self._retry_after_seconds(resp),
                getattr(resp, "status_code", None),
            ) from None

    def _request_with_rate_retry(
        self,
        path: str,
        body: dict,
        token: str,
        retry_network: bool = True,
        domain: str | None = None,
        meta: dict | None = None,
        snapshot: TokenSnapshot | None = None,
        decimal_numbers: bool = False,
    ) -> dict:
        """인증 복구(읽기 전용 최대 1회) + quota 차단 래퍼.

        인증 거부는 실제 전송에 사용한 generation(snapshot) 기준으로 처리하며,
        신규 generation이 확인된 읽기 전용 API만 1회 재요청합니다.
        주문 경로는 인증 거부 시 자동 재전송하지 않습니다.
        """
        read_only = path in _READ_ONLY_PATHS
        for auth_attempt in range(2 if read_only else 1):
            try:
                return self._request_once(
                    path, body, token,
                    retry_network=retry_network, domain=domain, meta=meta,
                    decimal_numbers=decimal_numbers,
                )
            except NHPlugQuotaError as exc:
                consumer = getattr(self, "_token_consumer", None)
                if consumer is None:
                    raise AuthError("NHPLUG 공유 토큰 Consumer 미설정 — 후속 요청 차단") from None
                # TBK H1 정합: IGW42903 로컬 APP fence는 익일 07:30 KST까지
                # (Retry-After가 더 길면 그 값까지). 이 로컬 fence는 공유 상태에
                # 게시되지 않으며 다른 분산 Consumer/Issuer로 자동 전달되지 않는다.
                now = time.time()
                until = _kst_next_day_at(now)
                consumer.block_quota(max(until - now, exc.retry_after or 0))
                raise AuthError(str(exc)) from None
            except NHPlugAuthRejectedError as exc:
                consumer = getattr(self, "_token_consumer", None)
                if consumer is None:
                    raise AuthError("NHPLUG 공유 토큰 Consumer 미설정 — 인증 거부 차단") from None
                recover = read_only and auth_attempt == 0 and snapshot is not None
                try:
                    consumer.invalidate(snapshot, block=not recover)
                except AuthError:
                    raise AuthError("NHPLUG 인증 상태 저장 실패 — 후속 요청 차단") from None
                if not recover:
                    # 전송 후 거부는 주문 unknown 계약 유지를 위해 NHPlugAuthRejectedError 보존
                    raise NHPlugAuthRejectedError(exc.code, exc.status) from None
                new_snapshot = self._get_token_snapshot()
                if (new_snapshot.generation == snapshot.generation
                        or new_snapshot.issued_at <= snapshot.issued_at):
                    raise AuthError("NHPLUG 신규 generation 미확인 — 재요청 차단") from None
                token, snapshot = new_snapshot.token, new_snapshot
                continue
        raise AuthError("NHPLUG 인증 복구 실패 — 후속 요청 차단")

    def _request_once(
        self,
        path: str,
        body: dict,
        token: str,
        retry_network: bool = True,
        domain: str | None = None,
        meta: dict | None = None,
        decimal_numbers: bool = False,
    ) -> dict:
        """
        NHPLUG API 요청 래퍼 — rate-limit/타임아웃 재시도 포함.

        주문이력 조회만 `meta`(출력용 dict)를 넘깁니다. meta 를 넘기면 응답 헤더(`meta["headers"]`, 소문자 키)와
        "다음 페이지 있음" 응답코드(`meta["continue_code"]`, XA109 등)를 돌려받고, 그 코드는 오류로 처리하지 않습니다.
        meta 를 넘기지 않는 기존 호출은 동작이 달라지지 않습니다.

        decimal_numbers=True 는 JSON 소수 숫자를 float 가 아닌 Decimal 로 읽습니다 (12/20 이후 double 필드의 자릿수 보존).
        잔고(GSB10010)·주문체결내역(GSB10030) 조회만 사용합니다 — 다른 호출의 응답 해석은 바뀌지 않습니다.

        - rate-limit(HTTP 429 또는 message 봉투의 rate-limit 코드):
          fixed-wait 후 재시도 (최대 3회)
        - 타임아웃(ConnectTimeout, ReadTimeout): 지수 백오프 + jitter 후 재시도 (최대 3회)

        Parameters:
            path: API 경로
            body: 요청 바디
            token: 접근 토큰
            retry_network: 네트워크 오류 재시도 여부 (주문은 False)
            domain: 요청에 사용할 베이스 도메인. 미지정 시 모드별 도메인 사용.
                    시세 API(quote 4종)는 모의투자 서버(moapi)가 지원하지 않으므로
                    self._live_domain(운영 도메인)을 전달해 라우팅합니다.

        기본은 dict(파싱된 JSON)를 반환합니다.

        에러 판정 (openapi.json 정본 기준):
        - 성공: message.msg_code가 비어있거나 "00000"
        - 실패: message.msg_code가 비어있지 않고 "00000"이 아니면
          usr_msg/dvlp_msg로 BrokerError 발생
        - message 블록이 없으면 데이터 없음 (성공으로 간주)

        Raises:
            BrokerError: message 봉투(비즈니스 오류) 또는 재시도 초과 시
        """
        MAX_RETRIES = 3
        network_retry_count = 0

        while network_retry_count <= MAX_RETRIES:
            try:
                for _ in range(MAX_RETRIES + 1):
                    time.sleep(self._rate_limit_wait)
                    resp = self._session.request(
                        "POST", path, token, json_body=body, domain=domain
                    )

                    # 인증 거부(401/IGW40043·44)와 관측된 quota 신호(IGW42903)는
                    # 일반 429 재시도보다 우선 차단
                    if resp.status_code in (401, 429):
                        try:
                            pre_code, pre_message = self._error_code_message(resp.json())
                        except Exception:
                            pre_code, pre_message = "", ""
                        if (resp.status_code == 401
                                or self._is_auth_rejection(pre_code, pre_message)):
                            raise NHPlugAuthRejectedError(
                                pre_code, getattr(resp, "status_code", None)
                            ) from None
                        self._raise_quota_signal(pre_code, pre_message, resp)

                    # rate-limit (HTTP 429) 처리
                    if resp.status_code == 429:
                        print("⏳ NHPLUG rate-limit 초과 (429), 재시도...")
                        time.sleep(self._rate_limit_wait)
                        continue

                    try:
                        resp.raise_for_status()
                    except requests.exceptions.HTTPError:
                        data = None
                        # HTTP 오류 응답에 rate-limit 코드가 있는지 확인 (기존 판정식 유지)
                        try:
                            data = resp.json()
                            message_block = data.get("message") or {}
                            code = str(message_block.get("msg_code", "") or "")
                            message = str(message_block.get("usr_msg", "") or "")
                            # 방어적 fallback: 비표준 error/rsp_cd 봉투도 확인
                            if not code:
                                error = data.get("error", {}) or {}
                                code = str(error.get("code", ""))
                                message = str(error.get("message", ""))
                            if not code:
                                code = str(data.get("rsp_cd", "") or "")
                                message = str(data.get("rsp_msg", "") or "")
                        except Exception:
                            data = None
                            code = ""
                            message = ""
                        if (getattr(resp, "status_code", None) == 401
                                or self._is_auth_rejection(code, message)):
                            raise NHPlugAuthRejectedError(
                                code, getattr(resp, "status_code", None)
                            ) from None
                        self._raise_quota_signal(code, message, resp)
                        if self._is_rate_limit_error(code, message):
                            time.sleep(self._rate_limit_wait)
                            continue
                        # 원문 body/URL/헤더 대신 상태·오류코드·정제된 메시지만 보존합니다.
                        source, detail_code, fields = _http_error_allowlist(data)
                        _raise_account_fault(
                            detail_code,
                            getattr(resp, "status_code", None),
                            source,
                            *[value for _name, value in fields],
                            broker_mode=getattr(self, "_mode", ""),
                        )
                        raise NHPlugHTTPError(
                            _format_http_error(resp, source, detail_code, fields),
                            status=getattr(resp, "status_code", None),
                            code=detail_code,
                            source=source,
                        ) from None

                    # JSON 파싱
                    try:
                        data = resp.json(parse_float=Decimal) if decimal_numbers else resp.json()
                    except ValueError:
                        raise BrokerError(
                            f"NHPLUG 응답 파싱 실패 (status={resp.status_code}) "
                            "— 원문 응답은 공개 로그에 남기지 않습니다"
                        ) from None

                    # HTTP 200 + 에러 봉투 처리 (NHPLUG 공통 에러 형식)
                    # 1) message 봉투: msg_code가 비어있거나 "00000"이거나 usr_msg에 "완료" 포함이면 성공 (공식 SDK 안전망)
                    message_block = data.get("message") or {}
                    msg_code = str(message_block.get("msg_code", "") or "")
                    usr_msg = str(message_block.get("usr_msg", "알 수 없는 오류"))
                    cont_code = ""
                    if meta is not None:
                        # 주문이력 조회: 응답 헤더(cts_flag 등)와 "다음 페이지 있음" 응답코드를 돌려줍니다.
                        meta["headers"] = self._response_headers(resp)
                        for candidate in (msg_code, str(data.get("rsp_cd", "") or "")):
                            if candidate in _CONTINUE_CODES:
                                cont_code = candidate
                        meta["continue_code"] = cont_code
                    if msg_code and msg_code != "00000" and "완료" not in usr_msg and msg_code != cont_code:
                        dvlp_msg = str(message_block.get("dvlp_msg", ""))
                        if self._is_auth_rejection(msg_code, usr_msg) or self._is_auth_rejection(msg_code, dvlp_msg):
                            raise NHPlugAuthRejectedError(
                                msg_code, getattr(resp, "status_code", None)
                            ) from None
                        self._raise_quota_signal(msg_code, f"{usr_msg} {dvlp_msg}", resp)
                        if self._is_rate_limit_error(msg_code, usr_msg):
                            print("⏳ NHPLUG rate-limit 감지, 재시도...")
                            time.sleep(self._rate_limit_wait)
                            continue
                        _raise_account_fault(
                            msg_code,
                            getattr(resp, "status_code", None),
                            "message",
                            usr_msg,
                            dvlp_msg,
                            broker_mode=getattr(self, "_mode", ""),
                        )
                        safe_dvlp = _sanitize_error_text(dvlp_msg)
                        detail = f" [{safe_dvlp}]" if safe_dvlp else ""
                        raise BrokerError(
                            (
                                f"NHPLUG API 오류 (status={resp.status_code}) "
                                f"[{_sanitize_error_text(msg_code, limit=64)}]: "
                                f"{_sanitize_error_text(usr_msg)}{detail}"
                            )[:_HTTP_ERROR_TEXT_LIMIT]
                        )

                    # 2) rsp_cd/rsp_msg 봉투: 성공 코드(00000/00166/00221/13578/XA102/00048)가
                    #    아니면 실패 (예: "14580" 모의투자 장종료) — 단 rsp_msg에 "완료" 포함이면 성공 (공식 SDK 안전망)
                    rsp_cd = str(data.get("rsp_cd", "") or "")
                    rsp_msg = str(data.get("rsp_msg", "알 수 없는 오류"))
                    if rsp_cd and rsp_cd not in _SUCCESS_RSP_CODES and "완료" not in rsp_msg and rsp_cd != cont_code:
                        if self._is_auth_rejection(rsp_cd, rsp_msg):
                            raise NHPlugAuthRejectedError(
                                rsp_cd, getattr(resp, "status_code", None)
                            ) from None
                        self._raise_quota_signal(rsp_cd, rsp_msg, resp)
                        if self._is_rate_limit_error(rsp_cd, rsp_msg):
                            print("⏳ NHPLUG rate-limit 감지, 재시도...")
                            time.sleep(self._rate_limit_wait)
                            continue
                        _raise_account_fault(
                            rsp_cd,
                            getattr(resp, "status_code", None),
                            "rsp_cd",
                            rsp_msg,
                            broker_mode=getattr(self, "_mode", ""),
                        )
                        raise BrokerError(
                            (
                                f"NHPLUG API 오류 (status={resp.status_code}) "
                                f"[{_sanitize_error_text(rsp_cd, limit=64)}]: "
                                f"{_sanitize_error_text(rsp_msg)}"
                            )[:_HTTP_ERROR_TEXT_LIMIT]
                        )

                    return data

                raise BrokerError("API 호출 실패: 초당 호출 제한 재시도 초과")

            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                # 원 예외 문자열에는 URL/토큰이 섞일 수 있으므로 로그와 최종
                # 예외 모두 고정 문구(타입명만)로 정제합니다 (체인 비노출).
                safe_network_error = _network_error_message(e)
                if not retry_network:
                    raise type(e)(safe_network_error) from None
                network_retry_count += 1
                if network_retry_count <= MAX_RETRIES:
                    wait = min(30, 2 ** network_retry_count) * random.uniform(0.75, 1.25)
                    print(
                        "⏳ 타임아웃/연결 오류 발생 "
                        f"({type(e).__name__}) — 재시도합니다..."
                    )
                    print(f"   {wait:.1f}초 후 재시도합니다... ({network_retry_count}/{MAX_RETRIES})")
                    time.sleep(wait)
                    continue
                raise type(e)(safe_network_error) from None

        # 도달 불가능 — 루프는 항상 return 또는 raise로 종료
        raise BrokerError("API 호출 실패: 재시도 한도 초과")

    def _normalize_unexecuted_item(self, raw: dict) -> dict:
        """
        GSB10030(unexecuted) 응답 필드를 state.py 표준 필드로 변환.
        openapi.json 기준: orr_dt, orr_tm, orr_no, iem_cd, sby_dit_nm, orr_qty, cns_qty, cns_pr, ny_cns_orr_qty 등
        → state 기대 필드(ord_dt, ord_tmd, odno, ft_ord_qty, ft_ccld_qty 등)로 매핑.
        """
        # GSB10030 필드 → KIS 호환 필드로 매핑
        ord_dt = raw.get("orr_dt", "") or raw.get("ord_dt", "")
        # orr_tm 은 HHMMSS 형태, 없으면 000000
        ord_tmd_raw = raw.get("orr_tm", "") or raw.get("ord_tmd", "") or raw.get("orr_tmd_raw", "")
        ord_tmd = ord_tmd_raw.zfill(6) if ord_tmd_raw else ""
        # 수량/가격: 원본 필드 우선, 없으면 KIS 호환 필드 fallback
        # 12/20 I/O 변경: 수량 long(18) → double(21,6), 체결가격 double(15,6) → double(24,6).
        # 수량은 정확히 정수일 때만 정수 텍스트로 받고, 소수·음수·비숫자는 NHPlugPagingError(정산 보류)입니다.
        ft_ord_qty = _history_qty_text(raw.get("orr_qty", raw.get("ft_ord_qty")), "주문수량")
        ft_ccld_qty = _history_qty_text(raw.get("cns_qty", raw.get("ft_ccld_qty", "0")), "체결수량")
        ft_ccld_unpr3 = _history_price_text(raw.get("cns_pr", raw.get("ft_ccld_unpr3", "0")), "체결가격")
        # 체결금액은 단가*수량으로 계산하거나 fc_trd_amt 있으면 사용 (Decimal 로 계산해 float 오차를 만들지 않습니다)
        ft_ccld_amt3 = raw.get("ft_ccld_amt3", "")
        if not ft_ccld_amt3 or ft_ccld_amt3 == "0":
            try:
                with localcontext() as ctx:
                    ctx.prec = 64
                    amt = _history_decimal(ft_ccld_unpr3, "체결가격") * _history_decimal(ft_ccld_qty, "체결수량")
                ft_ccld_amt3 = str(amt) if amt else "0"
            except Exception:
                ft_ccld_amt3 = raw.get("fc_trd_amt", "0")
        nccs_qty = _history_qty_text(raw.get("ny_cns_orr_qty", raw.get("nccs_qty", "0")), "미체결수량")
        odno = str(raw.get("orr_no", raw.get("odno", "")))
        sby = raw.get("sby_dit_nm", raw.get("sll_buy_dvsn_cd_name", ""))
        # 매도/매수 한글 보정: 0=전체, 1=매도, 2=매수 → 한글로 변환 (테스트 호환)
        if sby in ("1", "01"):
            sby = "매도"
        elif sby in ("2", "02"):
            sby = "매수"
        prcs_stat = raw.get("orr_sts_nm", raw.get("prcs_stat_name", ""))
        if not prcs_stat:
            # 체결/미체결 구분: cns_qty >0 이면 체결
            try:
                prcs_stat = "체결" if float(ft_ccld_qty) > 0 else "미체결"
            except Exception:
                prcs_stat = ""
        # 시간 처리: ord_dt(미국영업일)+ord_tmd(KST) → 실제 KST 복원 후 UTC 변환 (오라클 필수 조치 1)
        # GSB10030은 ord_tmd 없이 일자만 오므로 04:10 KST를 가정, resolve 실패 시 직접 파싱 폴백
        ord_datetime_kst_iso = None
        ord_datetime_utc_iso = None
        resolved_kst_iso = None
        if ord_dt:
            ord_tmd_for_resolve = ord_tmd if ord_tmd else "041000"
            try:
                resolved_kst = resolve_real_kst_from_ord(ord_dt, ord_tmd_for_resolve)
                if resolved_kst is not None:
                    ord_datetime_kst_iso = resolved_kst.isoformat()
                    ord_datetime_utc_iso = resolved_kst.astimezone(ZoneInfo("UTC")).isoformat()
                    resolved_kst_iso = resolved_kst.isoformat()
                elif ord_tmd:
                    # resolve 실패 시 기존 직접 파싱 유지 (폴백)
                    kst_dt = datetime.strptime(ord_dt + ord_tmd, "%Y%m%d%H%M%S")
                    kst_dt = kst_dt.replace(tzinfo=ZoneInfo("Asia/Seoul"))
                    ord_datetime_kst_iso = kst_dt.isoformat()
                    ord_datetime_utc_iso = kst_dt.astimezone(ZoneInfo("UTC")).isoformat()
            except Exception:
                pass
        row = {
            "ord_dt": ord_dt,
            "ord_tmd": ord_tmd_raw,
            "ord_datetime_kst": ord_datetime_kst_iso,
            "ord_datetime_utc": ord_datetime_utc_iso,
            "_ord_dt_is_us_trading_date": True,
            "_resolved_kst_iso": resolved_kst_iso,
            "prdt_name": raw.get("tck_iem_cd", raw.get("iem_cd", raw.get("prdt_name", ""))),
            "sll_buy_dvsn_cd_name": sby,
            "ft_ccld_qty": str(ft_ccld_qty),
            "ft_ccld_unpr3": str(ft_ccld_unpr3),
            "ft_ccld_amt3": str(ft_ccld_amt3),
            "nccs_qty": str(nccs_qty),
            "prcs_stat_name": prcs_stat,
            "tr_mket_name": raw.get("tr_mket_name", ""),
            "tr_crcy_cd": raw.get("tr_crcy_cd", "USD"),
            "odno": odno,
            "ovrs_excg_cd": raw.get("ovrs_excg_cd", ""),
        }
        # 원주문 수량 필드가 없으면 "0"을 합성하지 않고 키를 생략합니다.
        if "orr_qty" in raw or "ft_ord_qty" in raw:
            row["ft_ord_qty"] = str(ft_ord_qty)
        return row

    def _normalize_order_item(self, raw: dict) -> dict:
        """
        NHPLUG 응답 필드를 state.py가 기대하는 표준 필드명으로 변환.

        TODO: dailyTransaction(GSB10040) 응답 필드명은 openapi.json 정본 기준으로
        재확인 필요 — 응답 필드명이 KIS와 다를 수 있습니다. 실전 응답 확인 전까지는
        기존 KIS 컨벤션 매핑(ord_dt/ord_tmd/prdt_name 등)을 유지합니다.
        """
        ord_dt = raw.get("ord_dt", "")
        ord_tmd_raw = raw.get("ord_tmd", "")
        ord_tmd = ord_tmd_raw.zfill(6) if ord_tmd_raw else ""

        ord_datetime_kst_iso = None
        ord_datetime_utc_iso = None
        if ord_dt and ord_tmd:
            try:
                # NHPLUG도 한국 증권사 컨벤션(ord_dt=미국(ET) 영업일, ord_tmd=KST)을
                # 따를 것으로 가정. 상태 체인(last_updated)은 이 규칙을 유지해야 하므로
                # ord_dt를 그대로 KST로 해석합니다 (KIS/LS/KIWOOM과 동일).
                kst_dt = datetime.strptime(ord_dt + ord_tmd, "%Y%m%d%H%M%S")
                kst_dt = kst_dt.replace(tzinfo=ZoneInfo("Asia/Seoul"))
                ord_datetime_kst_iso = kst_dt.isoformat()
                ord_datetime_utc_iso = kst_dt.astimezone(ZoneInfo("UTC")).isoformat()
            except Exception:
                pass

        # 표시용 실제 KST 복원 (ord_dt=미국영업일 + ord_tmd=KST → 실제 KST)
        resolved_kst_iso = None
        if ord_dt and ord_tmd:
            try:
                resolved_kst = resolve_real_kst_from_ord(ord_dt, ord_tmd)
                if resolved_kst is not None:
                    resolved_kst_iso = resolved_kst.isoformat()
            except Exception:
                pass

        row = {
            "ord_dt": ord_dt,
            "ord_tmd": ord_tmd_raw,
            "ord_datetime_kst": ord_datetime_kst_iso,
            "ord_datetime_utc": ord_datetime_utc_iso,
            "_ord_dt_is_us_trading_date": True,
            "_resolved_kst_iso": resolved_kst_iso,
            "prdt_name": raw.get("prdt_name", ""),
            "sll_buy_dvsn_cd_name": raw.get("sll_buy_dvsn_cd_name", ""),
            "ft_ccld_qty": raw.get("ft_ccld_qty", "0"),
            "ft_ccld_unpr3": raw.get("ft_ccld_unpr3", "0"),
            "ft_ccld_amt3": raw.get("ft_ccld_amt3", "0"),
            "nccs_qty": raw.get("nccs_qty", "0"),
            "prcs_stat_name": raw.get("prcs_stat_name", ""),
            "tr_mket_name": raw.get("tr_mket_name", ""),
            "tr_crcy_cd": raw.get("tr_crcy_cd", "USD"),
            "odno": raw.get("odno", ""),
            "ovrs_excg_cd": raw.get("ovrs_excg_cd", ""),
        }
        # 원주문 수량 필드가 없으면 "0"을 합성하지 않고 키를 생략합니다.
        if "ft_ord_qty" in raw:
            row["ft_ord_qty"] = raw["ft_ord_qty"]
        return row

    # ═══════════════════════════════════════════════════════════════════
    # 시장 정보
    # ═══════════════════════════════════════════════════════════════════

    def is_trading_day(self) -> bool:
        """오늘이 미국 증시 영업일인지 확인합니다 (NYSE 기준)."""
        return is_us_trading_day()

    # ═══════════════════════════════════════════════════════════════════
    # 조회 API
    # ═══════════════════════════════════════════════════════════════════

    def get_stock_price(self, symbol: str, exchange: str) -> StockPrice:
        """
        해외주식 현재가를 조회합니다 → StockPrice(open, last).

        TR: GSS10030 (현재가)
        Input_0: iem_cd (종목코드) — 거래소/통화 필드 없음
        응답 Output_0: trdprc(현재가), open_prc(시가)

        ⚠️ 시세 API는 모의투자 서버(moapi)가 지원하지 않으므로(IGW40019)
        항상 운영 도메인(self._live_domain)으로 라우팅합니다.
        """
        snapshot = self._get_token_snapshot()

        body = self._build_body(TR_ID_PRICE, symbol, {
            "iem_cd": symbol.upper(),
        })

        try:
            data = self._request_with_rate_retry(
                "/gbstock/quote/v1/current", body, snapshot.token,
                domain=self._live_domain, snapshot=snapshot,
            )
            output = self._extract_output(data, "Output_0") or {}
            return StockPrice(
                open=self._to_float(output.get("open_prc")),
                last=self._to_float(output.get("trdprc")),
            )
        except requests.exceptions.RequestException as e:
            raise BrokerError(f"현재가 조회 실패: {str(e)}")

    def get_stock_quotation(self, symbol: str, exchange: str) -> StockQuotation:
        """
        해외주식 현재체결가를 조회합니다 → StockQuotation(tradable, last).

        TR: GSS10030 (현재가)
        Input_0: iem_cd (종목코드) — 거래소/통화 필드 없음
        NHPLUG 현재가 응답에 주문가능여부 전용 필드가 없으므로 tradable=True 기본값 사용.

        ⚠️ 시세 API는 모의투자 서버(moapi)가 지원하지 않으므로(IGW40019)
        항상 운영 도메인(self._live_domain)으로 라우팅합니다.
        """
        snapshot = self._get_token_snapshot()

        body = self._build_body(TR_ID_PRICE, symbol, {
            "iem_cd": symbol.upper(),
        })

        try:
            data = self._request_with_rate_retry(
                "/gbstock/quote/v1/current", body, snapshot.token,
                domain=self._live_domain, snapshot=snapshot,
            )
            output = self._extract_output(data, "Output_0") or {}
            return StockQuotation(
                tradable=True,
                last=self._to_float(output.get("trdprc")),
            )
        except requests.exceptions.RequestException as e:
            raise BrokerError(f"현재체결가 조회 실패: {str(e)}")

    def get_balance(self, symbol: str, exchange: str) -> Optional[Balance]:
        """
        해외주식 보유 잔고를 조회합니다 → Balance(quantity, avg_price).

        TR: GSB10010 (잔고)
        Input_0: act_no, qut_iqr_dit_cd("1"=정규장), fc_sec_trd_nat_cd("200"),
                 cur_cd("USD")
        응답: Output_0 = 객체(집계), Output_1 = 배열(종목별: iem_cd,
             cns_bse_bnc_qty, fc_phs_uit_pr 등)
        해당 종목의 잔고가 없으면 None을 반환합니다.
        """
        snapshot = self._get_token_snapshot()
        api_exch, currency = convert_exchange_code(exchange)

        body = self._build_body(TR_ID_BALANCE, symbol, self._input_block(
            qut_iqr_dit_cd="1",
            fc_sec_trd_nat_cd=api_exch,
            cur_cd=currency,
        ))

        try:
            meta: dict = {}
            data = self._request_with_rate_retry(
                "/gbstock/inquiry/v1/balance", body, snapshot.token, meta=meta,
                snapshot=snapshot, decimal_numbers=True,
            )
            # cts_flag=N(실측) 명시만 종료입니다. 계속 응답코드·누락·빈 값·미확정 값은 확인 불가.
            if meta.get("continue_code"):
                raise BalanceResponseError(
                    "NHPLUG 잔고 응답이 연속조회 미완료입니다 — 무보유로 인정하지 않습니다"
                )
            require_last_page(meta.get("headers"), "cts_flag", ("N",), "NHPLUG")
            # Output_1(종목별 배열)이 없으면 확인 불가 — 무보유로 보지 않습니다.
            rows = require_rows(data, ("Output_1", "output_1", "output"), "NHPLUG")
            if not rows:
                return None
            row = find_holding_row(rows, symbol, ("iem_cd",), "NHPLUG")
            if row is None:
                return None
            return build_balance(
                _balance_row_numbers_as_text(row), ("cns_bse_bnc_qty",), ("fc_phs_uit_pr",), "NHPLUG"
            )

        except requests.exceptions.RequestException as e:
            resp_info = ""
            try:
                if hasattr(e, "response") and e.response is not None:
                    resp = e.response
                    resp_info = f" (status={resp.status_code}) response_body={resp.text}"
            except Exception:
                resp_info = ""
            raise BrokerError(f"잔고 조회 실패: {str(e)}{resp_info}")

    def get_purchase_amount(self, symbol: str, exchange: str) -> PurchaseAmount:
        """
        해외주식 매수가능금액을 조회합니다 → PurchaseAmount(orderable_cash).

        TR: GSB10020 (매수가능금액)
        Input_0: act_no, pcs_dit("1"=매수가능금액조회), fc_sec_trd_nat_cd("200"),
                 iem_cd, wtm_cur_knd_cd("1"), oss_orr_knd_cd("1"=GTS 미국시장주문),
                 ahi_nmn_pr_tp_cd("00")
        응답 Output_0: orr_pbl_amt(주문가능금액) — 12/20 I/O 변경으로 double(15,3) → double(24,6), 이름·의미 유지.
        선택 요청 orr_amt(12/20 추가)는 보내지 않습니다.
        ⚠️ oss_orr_knd_cd 는 현재 공식 명세의 이 API Input 목록에 없습니다 (예약주문 API 에만 있음). 서버가 거부한다는
        근거가 없어 기존 요청을 그대로 유지합니다 — 제거 여부는 실측·공식 확인 후 별도로 결정합니다.
        """
        snapshot = self._get_token_snapshot()
        api_exch, currency = convert_exchange_code(exchange)

        body = self._build_body(TR_ID_BUYABLE_AMOUNT, symbol, self._input_block(
            pcs_dit="1",
            fc_sec_trd_nat_cd=api_exch,
            iem_cd=symbol.upper(),
            wtm_cur_knd_cd="1",
            oss_orr_knd_cd="1",
            ahi_nmn_pr_tp_cd="00",
        ))

        try:
            data = self._request_with_rate_retry(
                "/gbstock/inquiry/v1/buyableAmount", body, snapshot.token, snapshot=snapshot
            )
            output = self._extract_output(data, "Output_0") or {}
            if not output:
                raise BrokerError("매수가능금액 정보를 조회할 수 없습니다")

            return PurchaseAmount(
                orderable_cash=self._to_float(output.get("orr_pbl_amt")),
            )

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"매수가능금액 조회 실패: {str(e)}")

    def _history_input(self, symbol: str, dt: str, **overrides) -> dict:
        """주문체결내역(GSB10030) Input_0 블록. overrides 로 정렬(sot_dit)·방향(sby_dit_cd) 분할 조회 값을 바꿉니다.

        12/20 I/O 변경: 매매구분 필수 요청 키가 oss_sby_dit_cd → sby_dit_cd 로 바뀌었습니다 (구 키는 보내지 않습니다).
        """
        fields = {
            "orr_dt": dt,
            "sby_dit_cd": "0",
            "sot_dit": "0",
            "ost_cns_dit": "0",
            "iem_cd": symbol.upper(),
        }
        fields.update(overrides)
        return self._input_block(**fields)

    @staticmethod
    def _order_id_of(row) -> str:
        return str((row or {}).get("orr_no", (row or {}).get("odno", "")))

    @staticmethod
    def _norm_order_id(value) -> str:
        """주문번호 비교용 정규화 (선행 0 제거). 숫자가 아니면 문자열 그대로."""
        text = str(value or "").strip()
        return str(int(text)) if text.isdigit() else text

    # ── 하루치 이력 수집: 15건 상한 대응용 상수·첫 페이지 조회·완전성 판정 ──────────────────────────────────────
    _PAGE_CAP = 15   # 관측값: 한 조회가 돌려주는 최대 행 수 (공식 문서에는 명시되지 않음)
    # 분할은 **전체를 빠짐없이 나누는** 방향(매수/매도)으로만 합니다. 체결/미체결로 나누면 체결수량·미체결수량이 모두 0인
    # 취소·거부 주문(0체결 종결 주문)이 어느 분할에도 들지 않아 조용히 빠집니다 (Codex P1).
    _EXHAUSTIVE_PARTITIONS = (("2", "0", "매수"), ("1", "0", "매도"))

    def _probe_page1(self, symbol, dt, token, overrides, snapshot=None) -> dict:
        """연속조회를 따라가지 않고 **첫 페이지만** 조회합니다 (관측: 연속조회는 비어 오거나 키가 반복되어 신뢰할 수 없음)."""
        body = self._build_body(TR_ID_UNEXECUTED, symbol, self._history_input(symbol, dt, **overrides))
        meta: dict = {}
        data = self._request_with_rate_retry(
            "/gbstock/inquiry/v1/unexecuted", body, token, meta=meta,
            snapshot=snapshot, decimal_numbers=True,
        )
        rows = self._extract_output(data, "Output_0") or []
        if isinstance(rows, dict):
            rows = [rows]
        headers = meta.get("headers") or {}
        flag = (headers.get("cts_flag") or "").strip().upper()
        return {
            "rows": rows,
            "ids": [self._norm_order_id(self._order_id_of(r)) for r in rows],       # 응답 순서 유지
            "signal": "Y" in [f.strip() for f in flag.split(",")] or bool(meta.get("continue_code")),
            "flag": flag or "없음",
            "code": meta.get("continue_code") or "없음",
            "cts": bool((headers.get("cts") or "").strip()),
        }

    # ── 하루치 이력 완전 수집 (15건 상한 대응) ────────────────────────────────────────────────────────
    # 관측(2026-11-19 DRY): 한 조회는 최대 15건만 돌려주고 연속조회(cts)는 비어 오거나 신호가 일관되지 않아 믿을 수 없습니다.
    # 그래서 연속조회 대신 **오름·내림 첫 페이지**(가장 작은 15건 + 가장 큰 15건)를 조합하고, 겹치면 하루치 전체를 덮은 것으로
    # 증명합니다. 겹치지 않으면(30건 이상) 방향(매수/매도)으로 분할해 같은 규칙을 적용하고, 그래도 증명 못 하면 실패합니다.
    # 전제: 한 응답 최대 15건(관측값), 오름/내림 정렬이 주문번호 기준(응답으로 검증).
    _ROW_CONSISTENCY_FIELDS = (
        "orr_no", "orr_dt", "sby_dit_nm", "iem_cd", "orr_qty", "cns_qty", "cns_pr", "ny_cns_orr_qty",
        "orr_sts_nm", "cor_can_dit_cd", "can_qty", "orr_tm",
    )

    @classmethod
    def _merge_rows_by_id(cls, responses) -> list:
        """여러 응답의 실제 이력 행을 주문번호로 합칩니다. 같은 주문이 여러 응답에 있으면 수량·상태가 같아야 하며,
        다르면 NHPlugPagingError(Fail-Closed). 주문번호 오름차순으로 돌려줍니다 (행은 정산에 쓰이도록 원본 그대로 보존)."""
        merged: dict = {}
        for rows in responses:
            for row in rows:
                if not isinstance(row, dict):
                    raise NHPlugPagingError("이력 행 형식이 올바르지 않습니다")
                rid = cls._norm_order_id(cls._order_id_of(row))
                if not rid:
                    raise NHPlugPagingError("주문번호가 없는 이력 행이 있습니다")
                previous = merged.get(rid)
                if previous is None:
                    merged[rid] = row
                    continue
                sig_a = tuple(str(previous.get(k, "")) for k in cls._ROW_CONSISTENCY_FIELDS)
                sig_b = tuple(str(row.get(k, "")) for k in cls._ROW_CONSISTENCY_FIELDS)
                if sig_a != sig_b:
                    raise NHPlugPagingError("같은 주문이 응답마다 수량·상태가 다릅니다 — 이력 일관성을 확인할 수 없습니다")
        return [merged[k] for k in sorted(merged, key=lambda x: (0, int(x)) if x.isdigit() else (1, x))]

    def _validate_single_response(self, resp: dict) -> str:
        """한 응답 안의 모순(중복·오름 정렬 위반·상한 초과)을 찾습니다. 문제가 없으면 빈 문자열."""
        ids = resp["ids"]
        if len(ids) != len(set(ids)):
            return "한 응답 안에 중복 주문"
        if not self._is_monotonic(ids, False):
            return "정렬 방향이 요청(오름)과 다름"
        if len(ids) > self._PAGE_CAP:
            return f"한 응답이 {self._PAGE_CAP}건을 넘음 — 상한 가정이 깨짐"
        return ""

    def _page1_or_fail(self, symbol, dt, token, overrides, snapshot=None) -> dict:
        try:
            return self._probe_page1(symbol, dt, token, overrides, snapshot=snapshot)
        except NHPlugPagingError:
            raise
        except AccountFaultError:
            # 계좌 오류는 이력 완전성 오류(NHPlugPagingError)로 감싸지 않습니다.
            raise
        except BrokerError as error:
            raise NHPlugPagingError(f"{symbol} {dt} 주문이력 조회 오류: {error} — 일부 이력만으로 진행하지 않습니다") from error

    def _collect_day_rows(self, symbol: str, dt: str, token: str, snapshot=None) -> list:
        """하루치(orr_dt) 주문체결내역을 **완전성을 확인하며** 모아 실제 이력 행 목록으로 돌려줍니다 (완전성을 못 증명하면 NHPlugPagingError)."""
        cap = self._PAGE_CAP
        asc = self._page1_or_fail(symbol, dt, token, {"sot_dit": "0"}, snapshot=snapshot)
        problem = self._validate_single_response(asc)
        if problem:
            raise NHPlugPagingError(f"{symbol} {dt} 이력 응답 모순: {problem} — 일부 이력만으로 진행하지 않습니다")
        if len(asc["ids"]) < cap and not asc["signal"]:
            return self._merge_rows_by_id([asc["rows"]])     # 상한 미만이고 계속 신호도 없으면 하루치 전체 (이전 동작과 같음)

        # 상한(15건)에 닿았거나 계속 신호가 있음 → 내림 첫 페이지와 조합해 전체를 덮는지 증명합니다.
        desc = self._page1_or_fail(symbol, dt, token, {"sot_dit": "1"}, snapshot=snapshot)
        _union, verdict, complete = self._judge_partition(asc, desc, "0", "0")
        if complete:
            rows = self._merge_rows_by_id([asc["rows"], desc["rows"]])
            print(f"[주문이력] {symbol} {dt} 상한({cap}건) 도달 → 오름·내림 조합으로 완전 수집: {len(rows)}건 ({verdict})")
            return rows
        if verdict.startswith("모순"):
            raise NHPlugPagingError(f"{symbol} {dt} 이력 완전성 확인 실패: {verdict} — 일부 이력만으로 진행하지 않습니다")

        # 30건 이상일 수 있음 → 방향(매수/매도)으로 분할하고 각 분할에 같은 규칙 적용 (빠짐없이 나누는 분할만 사용)
        responses = []
        for side, fill, name in self._EXHAUSTIVE_PARTITIONS:
            base = {"sby_dit_cd": side, "ost_cns_dit": fill}
            p_asc = self._page1_or_fail(symbol, dt, token, {**base, "sot_dit": "0"}, snapshot=snapshot)
            p_desc = self._page1_or_fail(symbol, dt, token, {**base, "sot_dit": "1"}, snapshot=snapshot)
            _ids, part_verdict, part_complete = self._judge_partition(p_asc, p_desc, side, fill)
            if not part_complete:
                raise NHPlugPagingError(
                    f"{symbol} {dt} 분할[{name}] 이력 완전성 확인 실패: {part_verdict} — 일부 이력만으로 진행하지 않습니다"
                )
            responses += [p_asc["rows"], p_desc["rows"]]
        rows = self._merge_rows_by_id(responses)
        print(f"[주문이력] {symbol} {dt} 30건 이상 의심 → 방향(매수/매도) 분할로 완전 수집: {len(rows)}건")
        return rows

    @staticmethod
    def _is_monotonic(ids, descending: bool) -> bool:
        nums = [int(i) for i in ids if i.isdigit()]
        if len(nums) != len(ids):
            return False
        return nums == sorted(nums, reverse=descending)

    def _check_filter_semantics(self, rows, side, fill) -> str:
        """필터가 실제로 적용됐는지 행 내용으로 확인합니다 (무시되면 모순). 문제가 없으면 빈 문자열."""
        for row in rows:
            norm = self._normalize_unexecuted_item(row)
            if side == "2" and norm.get("sll_buy_dvsn_cd_name") != "매수":
                return "매수 필터인데 매수가 아닌 행이 있음"
            if side == "1" and norm.get("sll_buy_dvsn_cd_name") != "매도":
                return "매도 필터인데 매도가 아닌 행이 있음"
            try:
                filled = float(norm.get("ft_ccld_qty") or 0) > 0
                open_qty = float(norm.get("nccs_qty") or 0) > 0
            except (TypeError, ValueError):
                return "수량을 읽을 수 없음"
            if fill == "1" and not filled:
                return "체결 필터인데 체결수량 0인 행이 있음"
            if fill == "2" and not open_qty:
                return "미체결 필터인데 미체결수량 0인 행이 있음"
        return ""

    def _judge_partition(self, asc: dict, desc: dict, side: str, fill: str):
        """분할 하나의 완전성 판정 → (고유 주문 집합, 판정 문구, 완전 여부).

        완전성은 '잔고가 맞다'거나 '결과가 겹친다'는 사실만으로 판정하지 않고 아래를 모두 만족할 때만 인정합니다.
          - 필터가 실제 적용됐고(행 내용 검증), 오름 응답은 오름·내림 응답은 내림 정렬이며
          - 페이지네이션 신호와 반환 건수가 모순되지 않을 때:
              · 상한(15) 미만이면 연속조회 신호가 없어야 하고, 내림 조회도 같은 집합이어야 함
              · 상한에 닿았으면 내림도 정확히 15건이어야 하고(비대칭이면 모순), 오름(가장 작은 15)·내림(가장 큰 15)이 겹치고
                겹침 구간이 일관돼야 전체를 덮음 (겹치지 않으면 30건 이상일 수 있어 불완전)
        """
        cap = self._PAGE_CAP
        a_ids, d_ids = asc["ids"], desc["ids"]
        union = set(a_ids) | set(d_ids)
        for part in (asc["rows"], desc["rows"]):
            problem = self._check_filter_semantics(part, side, fill)
            if problem:
                return union, f"모순({problem})", False
        if len(a_ids) != len(set(a_ids)) or len(d_ids) != len(set(d_ids)):
            return union, "모순(한 응답 안에 중복 주문)", False
        if not self._is_monotonic(a_ids, False) or not self._is_monotonic(d_ids, True):
            return union, "모순(정렬 방향이 요청과 다름)", False
        if len(a_ids) > cap or len(d_ids) > cap:
            return union, f"모순(한 응답이 {cap}건을 넘음 — 상한 가정이 깨짐)", False
        if len(a_ids) < cap:
            if asc["signal"]:
                return union, "모순(연속조회 신호가 있는데 상한 미만)", False
            if set(a_ids) != set(d_ids):
                return union, "모순(상한 미만인데 오름·내림 집합이 다름)", False
            return union, "완전(상한 미만·신호 없음·오름내림 일치)", True
        # 오름이 상한(15건)에 닿았다면 전체는 15건 이상이므로 내림도 정확히 15건이어야 합니다. 건수가 비대칭이면
        # (예: 오름 15건·내림 5건) 겹치더라도 한쪽이 잘렸거나 서버 응답을 믿을 수 없다는 뜻이라 완전성을 증명하지 못합니다.
        if len(d_ids) != cap:
            return union, f"모순(오름 {len(a_ids)}건·내림 {len(d_ids)}건 — 비대칭 응답)", False
        # 오름=전체의 가장 작은 15건, 내림=가장 큰 15건 이므로 두 응답은 정렬 순서상 연속 구간입니다. 겹침 구간
        # [내림의 최소, 오름의 최대] 안의 주문은 양쪽에 모두 있어야 합니다 (아니면 서로 일관되지 않은 응답).
        lo, hi = min(int(i) for i in d_ids), max(int(i) for i in a_ids)
        if hi >= lo:
            if not all(i in set(d_ids) for i in a_ids if int(i) >= lo) or not all(i in set(a_ids) for i in d_ids if int(i) <= hi):
                return union, "모순(오름·내림의 겹침 구간이 일치하지 않음)", False
            return union, "완전(상한 도달·오름내림 겹침으로 전체를 덮음)", True
        return union, f"불완전(상한 도달·오름내림 겹침 없음 — {cap * 2}건 이상일 수 있음)", False

    def get_order_history(
        self,
        symbol: str,
        exchange: str,
        days: int = 30,
        verbose: bool = False,
        limit: int = 100,
    ) -> list[dict]:
        """
        해외주식 주문 체결 내역을 조회합니다 → list[dict].

        TR: GSB10030 (주문체결내역) — GSB10040(일별거래내역)은 원장용이라 주문체결 추적 불가
        Input_0: orr_dt(YYYYMMDD, 단일일), act_no, sby_dit_cd("0"=전체),
                 sot_dit("0"=전체), ost_cns_dit("0"=전체), iem_cd(선택)
        ⚠️ 단일일 조회이므로 days 만큼 루프 호출(30일≈30회, 데모 1회/초 rate-limit 준수)
        응답: Output_0 = 배열(orr_dt, orr_no, cns_qty, cns_pr 등)
        각 dict는 state.py가 기대하는 표준 필드로 정규화(_normalize_unexecuted_item):
            ord_dt, ord_tmd, ord_datetime_kst, ord_datetime_utc,
            prdt_name, sll_buy_dvsn_cd_name, ft_ord_qty, ft_ccld_qty,
            ft_ccld_unpr3, ft_ccld_amt3, nccs_qty, prcs_stat_name,
            tr_mket_name, tr_crcy_cd, odno, ovrs_excg_cd
        """
        snapshot = self._get_token_snapshot()

        # 날짜 계산 (KST 기준) — GSB10030은 단일일(orr_dt) 조회라 루프
        now_kst = get_kst_now()
        start_date = now_kst - timedelta(days=days)
        ord_strt_dt = start_date.strftime("%Y%m%d")
        ord_end_dt = now_kst.strftime("%Y%m%d")

        print(f"[주문이력] {symbol} 체결내역 조회 시작: {ord_strt_dt} ~ {ord_end_dt} (GSB10030 unexecuted, {days}일 루프)")

        order_history: list[dict] = []
        seen_odnos: set[str] = set()

        try:
            # days일치 루프: orr_dt를 하루씩 조회 (과거→현재 순)
            for offset in range(days, -1, -1):
                dt = (now_kst - timedelta(days=offset)).strftime("%Y%m%d")
                try:
                    output = self._collect_day_rows(symbol, dt, snapshot.token, snapshot=snapshot)
                except NHPlugPagingError:
                    # 하루치 이력을 완전하게 모으지 못한 날짜는 일부 데이터로 진행하지 않습니다 (Fail-Closed).
                    raise
                except AccountFaultError:
                    # 계좌 바인딩 오류는 날짜별 이력 오류로 감싸지 않습니다 — 파이프라인이
                    # `history_unavailable` 과 구분된 계좌 보류 사유로 처리해야 합니다.
                    raise
                except BrokerError as e:
                    # 예전에는 날짜별 오류를 '건너뜀'으로 넘겼지만, 그러면 그 날짜의 체결이 이력에서 사라져
                    # 포지션 불일치·잘못된 정산이 됩니다(2026-11-18 XA109). 최근 실행에서 건너뛴 사례는 이 장애뿐이었으므로 실패시킵니다.
                    raise NHPlugPagingError(f"{symbol} {dt} 주문이력 조회 오류: {e} — 일부 이력만으로 진행하지 않습니다") from e
                if output:
                    print(f"[주문이력] {symbol} {dt} 조회 성공: {len(output)}건")
                for item in output:
                    norm = self._normalize_unexecuted_item(item)
                    # 중복 제거: 동일 odno+ord_dt는 1회만
                    dedup_key = f"{norm.get('odno')}:{norm.get('ord_dt')}:{norm.get('ft_ccld_qty')}"
                    if dedup_key in seen_odnos:
                        continue
                    seen_odnos.add(dedup_key)
                    # 심볼 필터: iem_cd가 있으면 해당 종목만 (서버가 필터 안 할 경우 대비)
                    prdt = norm.get("prdt_name", "")
                    if prdt and prdt.upper() != symbol.upper():
                        # iem_cd가 다른 종목이면 스킵 (원장 필터 보정)
                        continue
                    order_history.append(norm)

            print(f"[주문이력] {symbol} 체결내역 총 {len(order_history)}건 조회 완료")

            # Human-friendly summary (optional)
            if verbose and order_history:
                try:
                    n = int(limit) if limit and int(limit) > 0 else 100
                except Exception:
                    n = 100
                n = min(n, len(order_history))

                print(f"[주문이력 요약] {symbol} 최근 {n}건(전체 {len(order_history)}건 중, 시간순) (간단 요약)")
                for item in select_recent_history(order_history, n):
                    ord_dt = item.get("ord_dt", "")
                    ord_tmd = (item.get("ord_tmd") or "").zfill(6)

                    # 미국 영업일 (NHPLUG 원본 ord_dt — 가공 없이 표시)
                    if ord_dt and len(ord_dt) == 8:
                        us_dt_str = f"{ord_dt[:4]}-{ord_dt[4:6]}-{ord_dt[6:8]}"
                    else:
                        us_dt_str = "(날짜없음)"

                    # 실제 한국 시각 (ord_dt=미국영업일 + ord_tmd=KST → 복원)
                    real_kst = None
                    if ord_dt and ord_tmd:
                        real_kst = resolve_real_kst_from_ord(ord_dt, ord_tmd)
                    if real_kst:
                        kst_str = real_kst.strftime("%Y-%m-%d %H:%M:%S") + " KST"
                    else:
                        kst_str = "(시간없음)"

                    odno = item.get("odno", "")
                    side = item.get("sll_buy_dvsn_cd_name", "")
                    qty = item.get("ft_ccld_qty", "0")
                    price = item.get("ft_ccld_unpr3", "0")
                    amt = item.get("ft_ccld_amt3", "0")

                    try:
                        price_s = f"{float(price):.2f}"
                    except Exception:
                        price_s = price
                    try:
                        amt_s = f"{float(amt):.2f}"
                    except Exception:
                        amt_s = amt

                    print(
                        f"미국영업일 {us_dt_str} | 한국시각 {kst_str} | odno={mask_odno(odno)}"
                        f" | {side} | qty={qty} | price={price_s} | amt={amt_s}"
                    )

            return order_history

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"주문체결내역 조회 실패: {str(e)}")

    # ═══════════════════════════════════════════════════════════════════
    # 일봉 종가
    # ═══════════════════════════════════════════════════════════════════

    def _fetch_daily_rows(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """일봉 원본 행을 {"date", "close"}로 정규화해 조회합니다 (응답 순서 = 최신순).

        TR: GSC10060 (기간별시세). 응답 Output_1 의 trade_date / close_prc 를 읽습니다.
        ⚠️ 시세 API는 모의투자 서버(moapi)가 지원하지 않으므로(IGW40019)
        항상 운영 도메인(self._live_domain)으로 라우팅합니다.
        """
        snapshot = self._get_token_snapshot()

        now_kst = get_kst_now()
        end_dt = now_kst.strftime("%Y%m%d")

        body = self._build_body(TR_ID_PERIOD, symbol, {
            "iem_cd": symbol.upper(),
            "end_dt": end_dt,
            "count": str(max(days * 2, 10)),
            "maxavg": "0",
            "gubun": "3",
            "xtick": "0001",
            "today_cls": "0",
            "market_cls": "0",
        })

        try:
            data = self._request_with_rate_retry(
                "/gbstock/quote/v1/period", body, snapshot.token,
                domain=self._live_domain, snapshot=snapshot,
            )
            output = self._extract_output(data, "Output_1") or []
            if isinstance(output, dict):
                output = [output]

            rows = []
            for item in output:
                close = self._to_float(item.get("close_prc"))
                if close <= 0:
                    continue
                rows.append({
                    "date": normalize_daily_candle_date(item.get("trade_date")),
                    "close": close,
                })
            return rows

        except requests.exceptions.RequestException as e:
            raise BrokerError(f"일자별종가 조회 실패: {str(e)}")

    def get_daily_closes(self, symbol: str, exchange: str, days: int = 5) -> list[float]:
        """해외주식 기간별시세(일봉) 종가를 조회합니다 → list[float] (오래된 순). TR: GSC10060."""
        rows = self._fetch_daily_rows(symbol, exchange, days)
        return [row["close"] for row in reversed(rows)][-days:]

    def get_daily_candles(self, symbol: str, exchange: str, days: int = 5) -> list[dict]:
        """일봉을 날짜 포함으로 조회합니다 → [{"date", "close"}] (오래된 순).

        trade_date(YYYYMMDD)를 'YYYY-MM-DD'로 정규화합니다. 날짜를 못 읽은 행은 date=None 으로 남깁니다.
        """
        rows = self._fetch_daily_rows(symbol, exchange, days)
        return [
            {"date": row["date"], "close": row["close"]}
            for row in reversed(rows)
        ][-days:]

    # ═══════════════════════════════════════════════════════════════════
    # 주문 API
    # ═══════════════════════════════════════════════════════════════════

    def place_order(
        self,
        symbol: str,
        exchange: str,
        side: str,
        quantity: int,
        price: float,
        order_type: str,
    ) -> Optional[OrderResult]:
        """
        해외주식 주문을 실행합니다.

        TR: GSO10010 (매수) / GSO10020 (매도)

        - 모의투자 미지원 주문 유형(LOC 등)은 LIMIT으로 자동 변환합니다.
        - DRY 모드는 DryBroker가 처리하므로, 이 메서드는 항상 LIVE로 동작합니다.
        - NHPLUG는 예약주문을 지원하지 않으므로 is_reservation은 항상 False입니다.

        exchange 규약 (KIS place_order와 동일):
          - place_order는 호출 측에서 broker.exchange_code()로 변환된 API 국가코드
            ("200"=미국)를 받습니다. 여기서는 추가 변환 없이 그대로 사용합니다.

        Input_0 (매수): act_no, fc_sec_trd_nat_cd("200"), iem_cd, orr_qty(int),
                        fc_orr_uit_pr(float, 지정가 계열 시 필수), ahi_nmn_pr_tp_cd,
                        wtm_cur_knd_cd("1")
        Input_0 (매도): 매수와 동일하되 wtm_cur_knd_cd 없음
        응답 Output_0: orr_no(주문번호)

        ⚠️ 타입 주의 (openapi.json 정본): orr_qty는 integer(int64),
        fc_orr_uit_pr는 number(double) — 문자열로 보내면 IGW40011
        "orr_qty 길이나 data type을 확인하세요" 400 에러가 발생합니다.

        Returns:
            OrderResult: 주문 성공 시 (주문번호, 시각, 예약여부=False)
        """
        try:
            snapshot = self._get_token_snapshot()
        except AuthError as e:
            # 전송 전 공유 토큰 차단 → 주문 미접수 확정
            raise OrderNotAcceptedError(str(e)) from None

        # 모의투자 미지원 주문 유형 자동 변환
        if self._mode != "real" and order_type in DEMO_UNSUPPORTED_ORDER_TYPES:
            print(
                f"⚠️  모의투자 미지원 주문 유형: {order_type}"
                f" → LIMIT(지정가)으로 자동 변환합니다."
            )
            order_type = "LIMIT"

        # 브로커 호가 단위 규칙에 맞춰 주문가를 정규화 ($1+ → 소수점 2자리 등)
        price = normalize_order_price(price)

        ahi_nmn_pr_tp_cd = get_ord_dvsn(order_type)

        # exchange는 이미 broker.exchange_code()로 변환된 API 국가코드("200")이므로
        # 그대로 사용합니다. convert_exchange_code()를 다시 호출하면 이중 변환됩니다.
        api_exch = exchange

        if side == "BUY":
            tr_cd = TR_ID_BUY_ORDER
            path = "/gbstock/order/v1/buy"
            body = self._build_body(tr_cd, symbol, self._input_block(
                fc_sec_trd_nat_cd=api_exch,
                iem_cd=symbol.upper(),
                orr_qty=quantity,
                fc_orr_uit_pr=price,
                ahi_nmn_pr_tp_cd=ahi_nmn_pr_tp_cd,
                wtm_cur_knd_cd="1",
            ))
        else:
            tr_cd = TR_ID_SELL_ORDER
            path = "/gbstock/order/v1/sell"
            body = self._build_body(tr_cd, symbol, self._input_block(
                fc_sec_trd_nat_cd=api_exch,
                iem_cd=symbol.upper(),
                orr_qty=quantity,
                fc_orr_uit_pr=price,
                ahi_nmn_pr_tp_cd=ahi_nmn_pr_tp_cd,
            ))

        try:
            data = self._request_with_rate_retry(
                path, body, snapshot.token, retry_network=False, snapshot=snapshot
            )
            output = self._extract_output(data, "Output_0") or {}
            order_id = output.get("orr_no", "")

            print("\n========== [LIVE 모드] 주문 성공 ==========")
            print(f"종목 코드: {symbol}")
            print(f"주문번호: {mask_odno(order_id)}")
            print(f"주문수량: {quantity}주")
            print(f"주문가격: ${price}")
            print("==========================================\n")

            return OrderResult(
                order_id=order_id,
                order_time=get_kst_now().strftime("%Y%m%d%H%M%S"),
                is_reservation=False,
            )

        except AccountFaultError:
            # 계좌 오류는 재시도 불가한 fail-closed 신호입니다. OrderNotAcceptedError 로
            # 강등하면 fence 가 해제되어 "주문 미접수"로 오인될 수 있으므로 그대로 올립니다.
            raise
        except NHPlugAuthRejectedError as e:
            # 전송 후 인증 거부는 주문 접수 여부가 불확실 → 기존 unknown 계약(fence 유지) 유지.
            raise OrderError(f"주문 실행 실패: {str(e)}") from None
        except AuthError as e:
            # 전송 후 AuthError(IGW42903·인증 복구 실패·로컬 fence 오류 등)는
            # 미접수 근거가 없으므로 UNKNOWN(OrderError, fence 유지)으로 처리한다.
            # 미접수 확정(OrderNotAcceptedError)은 위 _get_token_snapshot()의
            # 전송 전 차단과 명시적 브로커 거부 응답에만 제한한다.
            raise OrderError(f"주문 실행 실패: {str(e)}") from None
        except NHPlugHTTPError as e:
            # HTTP 오류 응답은 주문 접수 여부가 불확실할 수 있으므로 기존처럼 OrderError(fence 유지)로 래핑합니다.
            raise OrderError(f"주문 실행 실패: {str(e)}") from e
        except BrokerError as e:
            # error envelope 거부 응답 또는 rate-limit 재시도 초과 → 주문 미접수가 확정
            raise OrderNotAcceptedError(str(e)) from e
        except requests.exceptions.RequestException as e:
            # 네트워크 타임아웃/연결 오류 → 접수 여부 불확실 (fence 유지)
            raise OrderError(f"주문 실행 실패: {str(e)}")

    # ═══════════════════════════════════════════════════════════════════
    # 유틸리티
    # ═══════════════════════════════════════════════════════════════════

    def exchange_code(self, user_code: str) -> str:
        """사용자 거래소 코드 → API 국가코드 변환 (예: 'NAS' → '200')."""
        return get_api_exchange_code(user_code)

    def close(self):
        """HTTP 세션을 종료합니다."""
        self._session.close()
