"""Kiwoom Demo 읽기 전용 계좌 감사 (수동 dispatch 전용).

호출: 토큰 발급 + 허용 목록의 조회 TR 5개(ka00001 ust21070 ust21110 ust21150 ust21050)뿐입니다.
조회 TR 은 운영과 같은 src/broker/kiwoom/session.py KiwoomSession.request_with_tr 로만 보냅니다(별도 HTTP 클라이언트·urllib 없음).
그 세션의 requests.Session 만 리다이렉트 후속 요청을 만들지 않는 좁은 범위 세션으로 바꿔(재시도 없음·환경 프록시 없음·응답 스트리밍 상한)
토큰 응답 완료 후 첫 조회, 이후 모든 조회·페이지·TR 사이에 최소 MIN_INTERVAL(1.1초) 간격을 둡니다(Pacer, 시계/sleep 주입 가능).
토큰 발급은 운영 코드와 같은 src/broker/kiwoom/auth.py get_access_token 을 그대로 호출합니다(중복 구현 없음).
그 호출 동안만 auth 모듈의 requests 를 좁은 범위의 Session 래퍼로 바꿔(리다이렉트 금지·재시도 없음·고정 모의 URL 1회·응답 4096바이트 상한)
진단(HTTP 상태·안전한 숫자 return_code)을 기록하고, 모든 종료 경로에서 원복하며 메모리 토큰 캐시를 호출 전후에 비웁니다.
도메인은 모의(mockapi.kiwoom.com) 고정이며 실전 도메인 폴백은 없습니다.
요청·응답 스키마는 공식 가이드(키움 OpenAPI 포털 API 가이드) 문서 기준입니다.

이 파일이 하지 않는 것:
  - config/state/pipeline/trading_bot/market_data/telegram/어댑터 import (주문 가능 코드 미사용; broker.kiwoom.auth·session 과 requests 만 추가 사용)
  - state·캐시·원장 읽기/쓰기, 주문·취소, 재시도, 리다이렉트 추적
  - 원본 응답·토큰·자격증명·계좌번호·보유/금액 값 출력 (개수와 0/비0 불리언, 고정 코드만 출력)
계좌 소유는 ka00001 의 acctNo 를 기대 계좌(KIWOOM_AUDIT_EXPECTED_ACCOUNT)와 메모리에서 상수시간 비교하고,
불일치·모호(복수)이면 이후 TR 을 호출하지 않습니다. 일치해도 초기화 적합성은 자동 판정하지 않으며 HOLD 입니다.
"""
import hmac
import json
import os
import sys
import time
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import requests

# python3 -I 는 스크립트 디렉터리를 sys.path 에 넣지 않으므로 src/ 만 명시적으로 추가한다 (broker.kiwoom.auth 재사용).
_SRC_DIR = str(Path(__file__).resolve().parent.parent / "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from broker.kiwoom import auth as _kiwoom_auth  # noqa: E402  (운영과 동일한 토큰 발급 구현)
from broker.kiwoom.session import KiwoomSession  # noqa: E402  (운영과 동일한 TR 요청 구현)

DEMO_DOMAIN = "https://mockapi.kiwoom.com"
OPERATIONAL_REF = "refs/heads/main"
TOKEN_PATH = "/oauth2/token"

# 명시적 허용 목록: TR ID → 경로. 여기에 없는 TR 은 요청 자체를 만들지 않습니다.
ALLOWED_TRS = {
    "ka00001": "/api/dostk/acnt",   # 계좌번호 목록 (개수만 사용)
    "ust21070": "/api/us/acnt",     # 잔고
    "ust21110": "/api/us/acnt",     # 예수금
    "ust21150": "/api/us/acnt",     # 일별 주문체결내역 (ord_dt 날짜별)
    "ust21050": "/api/us/acnt",     # 원장 미체결 (ord_dt 날짜별, 기간 필드 없음)
}

MAX_PAGES = 50
MAX_RANGE_DAYS = 31
HTTP_TIMEOUT = 15
MAX_BODY_BYTES = 4096     # 오류/토큰 응답 본문 상한 (초과 시 파싱하지 않음)
MAX_QUERY_BYTES = 1048576  # 조회 성공(200) 응답 본문 상한 (초과 시 고정 코드로 실패)
MAX_RETURN_CODE = 999999  # 출력 허용 return_code 절대값 상한
MIN_INTERVAL = 1.1        # 모의 계좌 1회/초 — 직전 응답 완료 후 다음 전송까지 최소 간격(토큰→첫 조회, 모든 조회·페이지·TR 사이)
ET = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")

OWNERSHIP_MATCHED = "MATCHED_EXPECTED_ACCOUNT"
INIT_SUITABILITY = "NOT_EVALUATED_HOLD_REQUIRED"   # 초기화 적합성은 자동 통과시키지 않음
MODE_FULL_ACCOUNT = "full_account"
MODE_SOXL_BALANCE_PROBE = "soxl_balance_probe"
SOXL_BALANCE_BODY = {"stex_tp": "NY", "stk_cd": "SOXL"}


class AuditError(Exception):
    """고정 코드만 담는 감사 실패 — 원본 응답/예외 문구를 담지 않습니다."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class ProbeError(AuditError):
    """SOXL 프로브의 안전한 진단값만 보존합니다 (응답 본문/필드는 보존하지 않음)."""

    def __init__(self, code: str, status=None, return_code=None, structure=None):
        super().__init__(code)
        self.status = status
        self.return_code = return_code
        self.structure = structure


# ── 전송 간격 (시계/sleep 주입 가능) ───────────────────────────────────
class Pacer:
    """직전 전송의 응답 완료(실패 포함) 시각부터 다음 전송 시작까지 최소 MIN_INTERVAL 초를 보장한다.
    토큰·모든 조회가 같은 인스턴스를 공유한다. 응답이 느려도 시작 간 간격보다 보수적으로(완료 기준) 대기한다."""

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self._clock = clock
        self._sleep = sleep
        self._last = None

    def before_send(self):
        if self._last is not None:
            remaining = MIN_INTERVAL - (self._clock() - self._last)
            if remaining > 0:
                self._sleep(remaining)
        self._last = self._clock()    # 응답 완료 전 예외 대비(시작 시각)

    def after_response(self):
        self._last = self._clock()


def _return_code(data: dict):
    """return_code 가 정수 0 이면 0, 아니면 해당 정수. 없음/비정수(bool 포함)는 fail-closed."""
    code = data.get("return_code")
    if isinstance(code, bool) or not isinstance(code, int):
        raise AuditError("return_code_missing_or_malformed")
    return code


# ── 인증 (운영 auth.get_access_token 재사용) ──────────────────────────
def safe_return_code(raw, limit=MAX_BODY_BYTES):
    """본문에서 return_code 만 엄격하게 추출: 크기 상한 이내 JSON 객체의 정수(bool 제외, 절대값 상한 이내). 아니면 None."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > limit:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    code = data.get("return_code") if isinstance(data, dict) else None
    if isinstance(code, bool) or not isinstance(code, int) or abs(code) > MAX_RETURN_CODE:
        return None
    return code


def _guarded_session(adapter=None):
    """토큰·조회 공용 좁은 범위 세션: 리다이렉트 없음·재시도 없음·환경 프록시 없음·응답 스트리밍."""
    session = _NoRedirectSession()
    session.trust_env = False
    session.stream = True     # Session.request 가 stream 을 넘기지 않으므로 세션 기본값으로 지정
    session.mount("https://", adapter or requests.adapters.HTTPAdapter(max_retries=0))
    return session


def _read_bounded(resp, limit: int) -> bytes:
    """limit 바이트까지만 읽는다(청크 단위). 초과하면 파싱하지 않도록 None."""
    raw = b""
    for chunk in resp.iter_content(1024):
        raw += chunk
        if len(raw) > limit:
            return None
    return raw


class _CheckedResponse:
    """auth 가 쓰는 raise_for_status()/json() 만 제공. 상태·본문은 이미 검증이 끝난 값입니다."""

    def __init__(self, data: dict):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class _NoRedirectSession(requests.Session):
    """리다이렉트 후속 요청 준비 자체를 하지 않는 세션. requests 는 allow_redirects=False 여도 resolve_redirects 로
    r._next 를 준비하며 3xx 본문 전체(resp.content)를 읽으므로, 빈 이터레이터로 막아 상한 4096B 를 지킨다."""

    def resolve_redirects(self, resp, req, **kwargs):
        return iter(())


class _TokenRequests:
    """auth.requests 대신 끼우는 좁은 범위 래퍼. 고정 모의 토큰 URL 1회만, 리다이렉트·재시도·환경 프록시 없음.
    HTTP 상태와 안전한 숫자 return_code 만 diag 에 기록하고(본문·헤더 미저장), 비정상 응답은 고정 코드로 거부한다."""

    def __init__(self, adapter, diag, pacer=None):
        self._adapter = adapter
        self._diag = diag
        self._pacer = pacer
        self._calls = 0

    def post(self, url, headers=None, json=None, timeout=None):   # requests.post 시그니처
        self._calls += 1
        if self._calls != 1 or url != DEMO_DOMAIN + TOKEN_PATH:
            raise AuditError("request_not_allowed")
        with _guarded_session(self._adapter) as session:
            prepared = session.prepare_request(requests.Request("POST", url, headers=headers, json=json))
            if self._pacer is not None:
                self._pacer.before_send()
            resp = session.send(prepared, timeout=timeout, allow_redirects=False, stream=True)
            try:
                status = resp.status_code
                raw = _read_bounded(resp, MAX_BODY_BYTES)
                raw = b"" if raw is None else raw     # 상한 초과 → 파싱하지 않음
            finally:
                resp.close()
                if self._pacer is not None:
                    self._pacer.after_response()
        self._diag.status = status if isinstance(status, int) and not isinstance(status, bool) else None
        self._diag.return_code = safe_return_code(raw)
        if status != 200:                             # 3xx(리다이렉트 거부)·4xx·5xx
            raise AuditError(f"http_status_{status}" if self._diag.status is not None else "http_status_invalid")
        try:
            data = _loads(raw)
        except (ValueError, TypeError):
            raise AuditError("response_not_json") from None
        if not isinstance(data, dict):
            raise AuditError("response_not_object")
        _return_code(data)                            # 없음/비정수(bool 포함)는 여기서 fail-closed
        return _CheckedResponse(data)


_loads = json.loads   # post() 의 매개변수 json 이 모듈 json 을 가리므로 별칭 사용


class TokenDiag:
    """토큰 호출의 HTTP 상태/return_code 기록용 (기본 진단 객체)."""

    def __init__(self):
        self.status = None
        self.return_code = None


def fetch_token(app_key: str, app_secret: str, adapter=None, diag=None, pacer=None) -> str:
    """운영과 같은 auth.get_access_token 으로 모의 토큰 1회 발급. adapter 는 테스트용 requests 전송 어댑터.
    메모리 토큰 캐시를 호출 전후에 비우고 auth.requests 는 모든 종료 경로에서 원복한다. 실패는 고정 코드만."""
    if not app_key or not app_secret:
        raise AuditError("credentials_missing")
    diag = TokenDiag() if diag is None else diag
    original = _kiwoom_auth.requests
    _kiwoom_auth.clear_cached_token()
    _kiwoom_auth.requests = _TokenRequests(adapter, diag, pacer)
    try:
        token = _kiwoom_auth.get_access_token(DEMO_DOMAIN, app_key, app_secret, timeout=HTTP_TIMEOUT)
    except AuditError:
        raise
    except RuntimeError:                              # auth: return_code != 0
        raise AuditError("auth_failed") from None
    except KeyError:                                  # auth: token 필드 없음
        raise AuditError("token_missing") from None
    except Exception:                                 # 연결·타임아웃·SSL 등 (원문 미노출)
        raise AuditError("transport_error") from None
    finally:
        _kiwoom_auth.requests = original
        _kiwoom_auth.clear_cached_token()
    if not isinstance(token, str) or not token:
        raise AuditError("token_missing")
    return token


# ── TR 호출 / 페이지네이션 ────────────────────────────────────────────
class QueryClient:
    """허용 목록 조회 TR 전용 공용 클라이언트. 요청은 운영 KiwoomSession.request_with_tr 가 만들고 보냅니다.
    세션의 requests.Session 만 좁은 범위 세션으로 교체합니다(KiwoomSession·TR 레지스트리는 그대로)."""

    def __init__(self, token: str, adapter=None, pacer=None, diag=None):
        self._token = token
        self._pacer = pacer
        self._diag = TokenDiag() if diag is None else diag
        self._ks = KiwoomSession(DEMO_DOMAIN, timeout=HTTP_TIMEOUT)
        verify = self._ks.session.verify
        self._ks.session.close()
        self._ks.session = _guarded_session(adapter)
        self._ks.session.verify = verify

    def close(self):
        self._ks.close()

    def call(self, tr_id: str, body: dict, cont_yn="N", next_key=""):
        """조회 TR 1회 (재시도·리다이렉트 없음). (소문자 헤더 dict, 응답 dict) 반환, 비정상이면 고정 코드 AuditError."""
        if tr_id not in ALLOWED_TRS:
            raise AuditError("tr_not_allowed")
        if self._pacer is not None:
            self._pacer.before_send()
        try:
            try:
                resp = self._ks.request_with_tr(tr_id, body, self._token, {"cont-yn": cont_yn, "next-key": next_key})
            finally:
                if self._pacer is not None:
                    self._pacer.after_response()     # 헤더 수신 시점도 기록 (예외 시에도)
            try:
                status = resp.status_code
                self._diag.status = status if isinstance(status, int) and not isinstance(status, bool) else None
                self._diag.return_code = None
                limit = MAX_QUERY_BYTES if status == 200 else MAX_BODY_BYTES
                raw = _read_bounded(resp, limit)
                resp_headers = {str(k).lower(): v for k, v in resp.headers.items()}
            finally:
                resp.close()
                if self._pacer is not None:
                    self._pacer.after_response()     # 본문 읽기 완료 시점
        except Exception:
            raise AuditError("transport_error") from None
        self._diag.return_code = safe_return_code(raw, limit) if raw is not None else None
        if status != 200:
            raise AuditError(f"http_status_{status}" if self._diag.status is not None else "http_status_invalid")
        if raw is None:
            raise AuditError("response_too_large")
        try:
            data = _loads(raw)
        except (ValueError, TypeError):
            raise AuditError("response_not_json") from None
        if not isinstance(data, dict):
            raise AuditError("response_not_object")
        return resp_headers, data


def call_tr(client, tr_id: str, body: dict, cont_yn="N", next_key=""):
    """허용 목록 TR 1회 호출. return_code != 0 은 호출자가 판단하도록 (headers, data) 반환."""
    return client.call(tr_id, body, cont_yn, next_key)


def _rows(data: dict) -> list:
    rows = data.get("result_list")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise AuditError("result_list_missing_or_malformed")
    return rows


def _qty(row: dict, field: str) -> Decimal:
    """문서상 숫자 문자열 필드. float 변환 없이 Decimal 로 엄격 검증 (1e-999 같은 언더플로 0 방지).
    누락·빈 값·비숫자·지수 표기·NaN/inf·음수는 실패."""
    raw = row.get(field)
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):   # float 은 이미 반올림됐을 수 있어 거부
        raise AuditError("field_missing_or_malformed")
    text = str(raw).strip()
    if not text:
        raise AuditError("field_missing_or_malformed")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise AuditError("field_not_numeric") from None
    if not value.is_finite() or value < 0:
        raise AuditError("field_not_finite_nonnegative")
    if "e" in text.lower():
        raise AuditError("field_not_numeric")
    return value


def _text(row: dict, field: str) -> str:
    raw = row.get(field)
    if not isinstance(raw, str) or not raw.strip():
        raise AuditError("field_missing_or_malformed")
    return raw.strip()


# TR 별 행 검증: 문서에 있는 필드만 엄격히 확인 (값은 반환/출력하지 않음)
def _check_holding(row: dict) -> bool:
    _text(row, "stk_cd")
    settled, possessed = _qty(row, "qty"), _qty(row, "poss_qty")
    return settled > 0 or possessed > 0       # 결제기준·보유 중 하나라도 있으면 비0 (불일치도 빈 계좌로 보지 않음)


def _check_deposit(row: dict) -> None:
    _text(row, "crnc_code")


def _check_order(row: dict) -> bool:
    _text(row, "stk_cd")
    _qty(row, "ord_qty")
    _qty(row, "cntr_qty")
    return _qty(row, "ord_remnq") > 0         # 잔량 존재 여부(불리언)만 사용


def fetch_all_pages(client, tr_id: str, body: dict):
    """cont-yn/next-key 로 끝까지 조회. 반환: (rows, pages). 불완전하면 예외."""
    cont_yn, next_key, seen = "N", "", set()
    rows, pages = [], 0
    while True:
        if pages >= MAX_PAGES:
            raise AuditError("pagination_page_limit")
        headers, data = call_tr(client, tr_id, body, cont_yn, next_key)
        pages += 1
        if _return_code(data) != 0:          # "자료 없음" 포함 모든 비0 코드는 실패 (특례 없음)
            raise AuditError("api_error")
        rows.extend(_rows(data))
        resp_cont = str(headers.get("cont-yn", "")).strip().upper()
        if resp_cont == "N":
            return rows, pages
        if resp_cont != "Y":
            raise AuditError("pagination_cont_yn_invalid")
        resp_key = str(headers.get("next-key", "")).strip()
        if not resp_key:
            raise AuditError("pagination_next_key_missing")
        if resp_key in seen:
            raise AuditError("pagination_next_key_repeated")
        seen.add(resp_key)
        cont_yn, next_key = "Y", resp_key


# ── 날짜 범위 ─────────────────────────────────────────────────────────
def parse_date(raw: str) -> date:
    text = str(raw or "").strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise AuditError("date_malformed")


def current_dates(now=None):
    """(KST 오늘, ET 오늘). now 는 테스트용 주입 시각(aware datetime)."""
    now = now or datetime.now(timezone.utc)
    return now.astimezone(KST).date(), now.astimezone(ET).date()


def resolve_range(start_raw: str, end_raw: str, kst_today: date, et_today: date):
    """명시적 구간만 허용 (기본값 없음). 종료일은 현재 KST 날짜여야 하고(과거 구간은 현재 미체결을 증명 못 함),
    시작일은 ET 오늘 이하여야 합니다(KST·ET 두 현재 날짜를 모두 조회). 최대 MAX_RANGE_DAYS 일."""
    start, end = parse_date(start_raw), parse_date(end_raw)
    if start > end:
        raise AuditError("date_range_inverted")
    if end != kst_today:
        raise AuditError("date_end_not_current_kst")
    if start > et_today:
        raise AuditError("date_start_after_et_today")
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise AuditError("date_range_too_long")
    return start, end


# ── 단계별 점검 (결과는 개수/불리언/고정 코드만) ───────────────────────
def audit_account_ownership(client, expected: str) -> dict:
    """ka00001 의 acctNo 를 기대 계좌와 메모리에서 상수시간 비교. 불일치·모호·누락은 실패."""
    headers, data = call_tr(client, "ka00001", {})
    if _return_code(data) != 0:
        raise AuditError("api_error")
    actual = data.get("acctNo")
    if not isinstance(actual, str) or not actual:
        raise AuditError("account_list_missing")
    if len(actual) != 10 or not actual.isascii() or not actual.isdigit():
        # 문서: 10자리 숫자. 쉼표 구분 복수·공백·기타 형식은 모호하므로 거부
        raise AuditError("account_ambiguous_or_malformed")
    if not hmac.compare_digest(actual.encode("utf-8"), expected.encode("utf-8")):
        raise AuditError("account_ownership_mismatch")
    return {"account_ownership": OWNERSHIP_MATCHED, "initialization_suitability": INIT_SUITABILITY}


def _probe_value_format(value) -> dict:
    """값 자체 대신 JSON 타입과 숫자 표기 메타데이터만 설명합니다."""
    if isinstance(value, bool):
        return {"type": "boolean"}
    if isinstance(value, int):
        return {"type": "integer", "digits": len(str(abs(value))), "leading_sign": "minus" if value < 0 else "none",
                "zero_padded": False, "fraction_digits": 0}
    if not isinstance(value, str):
        return {"type": "non_string"}
    text = value.strip()
    if not text:
        return {"type": "string", "empty": True}
    sign = "plus" if text.startswith("+") else "minus" if text.startswith("-") else "none"
    signless = text[1:] if sign != "none" else text
    if signless.isascii() and signless.isdigit():
        return {"type": "string", "digits": len(signless), "leading_sign": sign,
                "zero_padded": len(signless) > 1 and signless.startswith("0"), "fraction_digits": 0}
    if signless.count(".") == 1:
        whole, fraction = signless.split(".", 1)
        if whole.isascii() and whole.isdigit() and fraction.isascii() and fraction.isdigit():
            return {"type": "string", "digits": len(whole), "leading_sign": sign,
                    "zero_padded": len(whole) > 1 and whole.startswith("0"),
                    "fraction_digits": len(fraction)}
    return {"type": "string", "format": "other"}


def _probe_response_structure(data: dict) -> dict:
    """응답 원문 없이 키 이름, 리스트 후보별 존재/타입, 안전한 필드 형식만 반환."""
    safe_keys = sorted(key for key in data if isinstance(key, str) and len(key) <= 64
                       and key.isascii() and key.isidentifier())
    lists = {}
    for name in ("result_list", "output"):
        value = data.get(name)
        lists[name] = {"present": name in data, "type": type(value).__name__ if name in data else "missing"}
    list_key = next((name for name in ("result_list", "output")
                     if isinstance(data.get(name), list)), None)
    rows = data[list_key] if list_key else []
    row_fields = sorted({key for row in rows if isinstance(row, dict) for key in row
                         if isinstance(key, str) and len(key) <= 64
                         and key.isascii() and key.isidentifier()})
    expected_fields = ("qty", "poss_qty", "frgn_stk_book_uv")
    formats = {field: [dict(signature) for signature in sorted(
        {_format_signature(_probe_value_format(row[field])) for row in rows
         if isinstance(row, dict) and field in row}, key=str)]
        for field in expected_fields}
    return {"top_level_keys": safe_keys, "list_candidates": lists,
            "row_fields": row_fields, "field_formats": formats}


def _format_signature(metadata: dict) -> tuple:
    return tuple(sorted(metadata.items()))


def run_soxl_balance_probe(adapter, app_key: str, app_secret: str, expected_account: str,
                           sleep=time.sleep, clock=time.monotonic) -> dict:
    """계좌 바인딩 후 SOXL ust21070 1회만 조회. 다음 페이지는 절대 요청하지 않습니다."""
    if not isinstance(expected_account, str) or not expected_account:
        raise AuditError("expected_account_missing")
    pacer = Pacer(clock, sleep)
    diag = TokenDiag()
    token = fetch_token(app_key, app_secret, adapter, diag=diag, pacer=pacer)
    client = QueryClient(token, adapter, pacer, diag=diag)
    try:
        audit_account_ownership(client, expected_account)
        try:
            headers, data = call_tr(client, "ust21070", SOXL_BALANCE_BODY, "N", "")
        except AuditError as error:
            raise ProbeError(error.code, diag.status, diag.return_code) from None

        structure = _probe_response_structure(data)
        try:
            return_code = _return_code(data)
        except AuditError as error:
            raise ProbeError(error.code, diag.status, diag.return_code, structure) from None
        if return_code != 0:
            raise ProbeError("api_error", diag.status, return_code, structure)
        list_key = "result_list" if "result_list" in data else "output" if "output" in data else None
        if list_key is None:
            raise ProbeError("balance_list_missing", diag.status, return_code, structure)
        rows = data[list_key]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ProbeError("balance_list_malformed", diag.status, return_code, structure)
        # A successful response with rows that cannot be tied to the requested
        # symbol is not evidence about SOXL. Fail closed rather than reporting
        # a misleading zero-match probe as a valid observation.
        if any(
            not isinstance(row.get("stk_cd"), str)
            or row["stk_cd"].strip().upper() != "SOXL"
            for row in rows
        ):
            raise ProbeError("balance_symbol_unconfirmed", diag.status, return_code, structure)

        cont_yn = str(headers.get("cont-yn", "")).strip().upper()
        if cont_yn not in {"N", "Y"}:
            raise ProbeError("pagination_cont_yn_invalid", diag.status, return_code, structure)
        next_key = str(headers.get("next-key", "")).strip()
        report = {
            "http_status": diag.status,
            "return_code": return_code,
            "list_key": list_key,
            "list_type": "list",
            "result_rows": len(rows),
            "continuation": {"cont_yn": cont_yn, "next_key_present": bool(next_key)},
            "pagination_complete": cont_yn == "N",
        }
        report.update(structure)
        report["result_rows"] = len(rows)
        report["soxl_symbol_match_rows"] = sum(
            1 for row in rows if isinstance(row.get("stk_cd"), str)
            and row["stk_cd"].strip().upper() == "SOXL")
        return report
    finally:
        client.close()


def audit_holdings(client) -> dict:
    # 종목 필터 없이 전체 조회 (stex_tp/stk_cd 문서상 선택 필드) — 페이지를 끝까지 확인
    rows, pages = fetch_all_pages(client, "ust21070", {"stex_tp": "", "stk_cd": ""})
    nonzero = sum(1 for r in rows if _check_holding(r))
    return {"rows": len(rows), "pages": pages, "nonzero_position_rows": nonzero}


def audit_deposit(client) -> dict:
    rows, pages = fetch_all_pages(client, "ust21110", {})
    for r in rows:
        _check_deposit(r)
    usd = [r for r in rows if r["crnc_code"].strip() == "USD"]
    if len(usd) != 1:                          # USD 행 없음 또는 중복은 모호하므로 실패
        raise AuditError("usd_deposit_row_not_unique")
    return {
        "rows": len(rows), "pages": pages,
        "usd_deposit_nonzero": _qty(usd[0], "fc_entra") > 0,
        "usd_orderable_nonzero": _qty(usd[0], "fc_ord_alowa") > 0,
    }


def _audit_per_day(client, tr_id, start: date, end: date, make_body) -> dict:
    """구간의 매 날짜를 ord_dt 로 조회. 날짜별 커버리지(조회 일수·행 있는 일수·잔량 있는 행)를 집계."""
    days = (end - start).days + 1
    out = {"days_queried": days, "days_with_rows": 0, "rows": 0, "pages": 0,
           "unfilled_rows": 0, "days_with_unfilled": 0}
    for offset in range(days):
        day = (start + timedelta(days=offset)).strftime("%Y%m%d")
        rows, pages = fetch_all_pages(client, tr_id, make_body(day))
        unfilled = sum(1 for r in rows if _check_order(r))
        out["rows"] += len(rows)
        out["pages"] += pages
        out["days_with_rows"] += 1 if rows else 0
        out["unfilled_rows"] += unfilled
        out["days_with_unfilled"] += 1 if unfilled else 0
    return out


def audit_daily_orders(client, start: date, end: date) -> dict:
    # ust21150: query_tp·slby_tp 필수 (1:주문순, 0:전체)
    return _audit_per_day(
        client, "ust21150", start, end,
        lambda d: {"ord_dt": d, "query_tp": "1", "slby_tp": "0", "stk_cd": "", "stex_tp": ""})


def audit_unfilled(client, start: date, end: date) -> dict:
    # ust21050: 기간 필드 없음 — ord_dt 하루씩, slby_tp=0, stex_tp·stk_cd 빈 값(전체)
    return _audit_per_day(
        client, "ust21050", start, end,
        lambda d: {"ord_dt": d, "slby_tp": "0", "stex_tp": "", "stk_cd": ""})


def run_audit(adapter, app_key: str, app_secret: str, expected_account: str,
              start_raw: str, end_raw: str, sleep=time.sleep, now=None, clock=time.monotonic) -> dict:
    """감사 실행. 실패 시 AuditError(code) — 부분 결과는 반환하지 않습니다.
    adapter 는 테스트용 requests 전송 어댑터(None 이면 실제 HTTPAdapter). clock/sleep 은 전송 간격(Pacer) 주입용."""
    kst_today, et_today = current_dates(now)
    start, end = resolve_range(start_raw, end_raw, kst_today, et_today)   # 네트워크 호출 전에 검증
    if not isinstance(expected_account, str) or not expected_account:
        raise AuditError("expected_account_missing")
    pacer = Pacer(clock, sleep)
    token = fetch_token(app_key, app_secret, adapter, pacer=pacer)
    report = {"domain": "demo",
              "coverage": {"start": start.isoformat(), "end": end.isoformat(),
                           "range_days": (end - start).days + 1,
                           "kst_today": kst_today.isoformat(), "et_today": et_today.isoformat(),
                           "includes_kst_today": True, "includes_et_today": True,
                           "all_account_completeness": "NOT_ASSERTED"}}
    client = QueryClient(token, adapter, pacer)
    try:
        report.update(audit_account_ownership(client, expected_account))   # 불일치면 여기서 중단
        report["holdings"] = audit_holdings(client)
        report["deposit"] = audit_deposit(client)
        report["daily_orders"] = audit_daily_orders(client, start, end)
        report["unfilled_orders"] = audit_unfilled(client, start, end)
    finally:
        client.close()
    report["pagination_complete"] = True
    report["decision"] = "HOLD"
    return report


def main(argv=None, env=None, adapter=None, sleep=time.sleep, now=None, clock=time.monotonic) -> int:
    env = os.environ if env is None else env
    args = list(sys.argv[1:] if argv is None else argv)
    if env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_REF") != OPERATIONAL_REF:
        print("AUDIT_FAILED reason=ref_not_operational")
        return 1
    mode = env.get("KIWOOM_AUDIT_MODE") or MODE_FULL_ACCOUNT
    if mode not in {MODE_FULL_ACCOUNT, MODE_SOXL_BALANCE_PROBE}:
        print("AUDIT_FAILED reason=mode_invalid")
        return 2
    if mode == MODE_FULL_ACCOUNT and len(args) != 2:
        print("AUDIT_FAILED reason=usage (start_date end_date)")
        return 2
    if mode == MODE_SOXL_BALANCE_PROBE and args:
        print("SOXL_PROBE_FAILED reason=usage")
        return 2
    try:
        if mode == MODE_SOXL_BALANCE_PROBE:
            report = run_soxl_balance_probe(
                adapter, env.get("KIWOOM_APP_KEY", ""), env.get("KIWOOM_APP_SECRET", ""),
                env.get("KIWOOM_AUDIT_EXPECTED_ACCOUNT", ""), sleep, clock)
            if not report["pagination_complete"]:
                print("SOXL_PROBE_INCOMPLETE " + json.dumps(report, sort_keys=True))
                return 1
            print("SOXL_PROBE_OK " + json.dumps(report, sort_keys=True))
            return 0
        report = run_audit(adapter, env.get("KIWOOM_APP_KEY", ""), env.get("KIWOOM_APP_SECRET", ""),
                           env.get("KIWOOM_AUDIT_EXPECTED_ACCOUNT", ""), args[0], args[1], sleep, now, clock)
    except ProbeError as e:
        status = "none" if e.status is None else e.status
        code = "none" if e.return_code is None else e.return_code
        detail = "" if e.structure is None else " structure=" + json.dumps(e.structure, sort_keys=True)
        print(f"SOXL_PROBE_FAILED reason={e.code} http_status={status} return_code={code}{detail}")
        return 1
    except AuditError as e:
        prefix = "SOXL_PROBE_FAILED" if mode == MODE_SOXL_BALANCE_PROBE else "AUDIT_FAILED"
        print(f"{prefix} reason={e.code}")
        return 1
    except Exception:
        print("AUDIT_FAILED reason=unexpected_error")
        return 1
    print("AUDIT_OK " + json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
