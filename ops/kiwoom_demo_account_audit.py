"""Kiwoom Demo 읽기 전용 계좌 감사 (수동 dispatch 전용).

호출: 토큰 발급 + 허용 목록의 조회 TR 5개(ka00001 ust21070 ust21110 ust21150 ust21050)뿐입니다.
도메인은 모의(mockapi.kiwoom.com) 고정이며 실전 도메인 폴백은 없습니다.
요청·응답 스키마는 공식 가이드(키움 OpenAPI 포털 API 가이드) 문서 기준입니다.

이 파일이 하지 않는 것:
  - broker/config/state/pipeline/trading_bot/market_data/telegram import (주문 가능 코드 미사용, stdlib 만)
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
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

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
RATE_WAIT = 1.0           # 모의 계좌 1회/초
ET = ZoneInfo("America/New_York")
KST = ZoneInfo("Asia/Seoul")

OWNERSHIP_MATCHED = "MATCHED_EXPECTED_ACCOUNT"
INIT_SUITABILITY = "NOT_EVALUATED_HOLD_REQUIRED"   # 초기화 적합성은 자동 통과시키지 않음


class AuditError(Exception):
    """고정 코드만 담는 감사 실패 — 원본 응답/예외 문구를 담지 않습니다."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# ── 전송 계층 (테스트에서 교체) ──────────────────────────────────────
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def default_transport(url: str, headers: dict, body: bytes, timeout: float):
    """POST 1회. 재시도·리다이렉트 없음. (status, 소문자 헤더 dict, 본문 bytes) 반환."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:   # 3xx(리다이렉트 거부)·4xx·5xx
        return e.code, {k.lower(): v for k, v in e.headers.items()}, b""


def _post_json(transport, path: str, headers: dict, payload: dict):
    """고정 도메인 + 허용된 경로로만 요청. 응답은 (headers, dict) — 비정상이면 AuditError."""
    url = DEMO_DOMAIN + path
    base = {"Content-Type": "application/json; charset=utf-8"}
    base.update(headers)
    try:
        status, resp_headers, raw = transport(
            url, base, json.dumps(payload).encode("utf-8"), HTTP_TIMEOUT
        )
    except Exception:
        raise AuditError("transport_error") from None
    if status != 200:
        raise AuditError(f"http_status_{status}" if isinstance(status, int) else "http_status_invalid")
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise AuditError("response_not_json") from None
    if not isinstance(data, dict):
        raise AuditError("response_not_object")
    return {str(k).lower(): v for k, v in (resp_headers or {}).items()}, data


def _return_code(data: dict):
    """return_code 가 정수 0 이면 0, 아니면 해당 정수. 없음/비정수(bool 포함)는 fail-closed."""
    code = data.get("return_code")
    if isinstance(code, bool) or not isinstance(code, int):
        raise AuditError("return_code_missing_or_malformed")
    return code


# ── 인증 ─────────────────────────────────────────────────────────────
def fetch_token(transport, app_key: str, app_secret: str) -> str:
    if not app_key or not app_secret:
        raise AuditError("credentials_missing")
    _, data = _post_json(
        transport, TOKEN_PATH, {},
        {"grant_type": "client_credentials", "appkey": app_key, "secretkey": app_secret},
    )
    if _return_code(data) != 0:
        raise AuditError("auth_failed")
    token = data.get("token")
    if not isinstance(token, str) or not token:
        raise AuditError("token_missing")
    return token


# ── TR 호출 / 페이지네이션 ────────────────────────────────────────────
def call_tr(transport, token: str, tr_id: str, body: dict, cont_yn="N", next_key=""):
    """허용 목록 TR 1회 호출. return_code != 0 은 호출자가 판단하도록 (headers, data) 반환."""
    path = ALLOWED_TRS.get(tr_id)
    if path is None:
        raise AuditError("tr_not_allowed")
    return _post_json(
        transport, path,
        {"Authorization": f"Bearer {token}", "api-id": tr_id,
         "cont-yn": cont_yn, "next-key": next_key},
        body,
    )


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


def fetch_all_pages(transport, token: str, tr_id: str, body: dict, sleep=time.sleep):
    """cont-yn/next-key 로 끝까지 조회. 반환: (rows, pages). 불완전하면 예외."""
    cont_yn, next_key, seen = "N", "", set()
    rows, pages = [], 0
    while True:
        if pages >= MAX_PAGES:
            raise AuditError("pagination_page_limit")
        headers, data = call_tr(transport, token, tr_id, body, cont_yn, next_key)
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
        sleep(RATE_WAIT)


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
def audit_account_ownership(transport, token: str, expected: str) -> dict:
    """ka00001 의 acctNo 를 기대 계좌와 메모리에서 상수시간 비교. 불일치·모호·누락은 실패."""
    headers, data = call_tr(transport, token, "ka00001", {})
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


def audit_holdings(transport, token: str, sleep) -> dict:
    # 종목 필터 없이 전체 조회 (stex_tp/stk_cd 문서상 선택 필드) — 페이지를 끝까지 확인
    rows, pages = fetch_all_pages(transport, token, "ust21070", {"stex_tp": "", "stk_cd": ""}, sleep)
    nonzero = sum(1 for r in rows if _check_holding(r))
    return {"rows": len(rows), "pages": pages, "nonzero_position_rows": nonzero}


def audit_deposit(transport, token: str, sleep) -> dict:
    rows, pages = fetch_all_pages(transport, token, "ust21110", {}, sleep)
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


def _audit_per_day(transport, token, tr_id, start: date, end: date, make_body, sleep) -> dict:
    """구간의 매 날짜를 ord_dt 로 조회. 날짜별 커버리지(조회 일수·행 있는 일수·잔량 있는 행)를 집계."""
    days = (end - start).days + 1
    out = {"days_queried": days, "days_with_rows": 0, "rows": 0, "pages": 0,
           "unfilled_rows": 0, "days_with_unfilled": 0}
    for offset in range(days):
        day = (start + timedelta(days=offset)).strftime("%Y%m%d")
        rows, pages = fetch_all_pages(transport, token, tr_id, make_body(day), sleep)
        unfilled = sum(1 for r in rows if _check_order(r))
        out["rows"] += len(rows)
        out["pages"] += pages
        out["days_with_rows"] += 1 if rows else 0
        out["unfilled_rows"] += unfilled
        out["days_with_unfilled"] += 1 if unfilled else 0
        sleep(RATE_WAIT)
    return out


def audit_daily_orders(transport, token: str, start: date, end: date, sleep) -> dict:
    # ust21150: query_tp·slby_tp 필수 (1:주문순, 0:전체)
    return _audit_per_day(
        transport, token, "ust21150", start, end,
        lambda d: {"ord_dt": d, "query_tp": "1", "slby_tp": "0", "stk_cd": "", "stex_tp": ""}, sleep)


def audit_unfilled(transport, token: str, start: date, end: date, sleep) -> dict:
    # ust21050: 기간 필드 없음 — ord_dt 하루씩, slby_tp=0, stex_tp·stk_cd 빈 값(전체)
    return _audit_per_day(
        transport, token, "ust21050", start, end,
        lambda d: {"ord_dt": d, "slby_tp": "0", "stex_tp": "", "stk_cd": ""}, sleep)


def run_audit(transport, app_key: str, app_secret: str, expected_account: str,
              start_raw: str, end_raw: str, sleep=time.sleep, now=None) -> dict:
    """감사 실행. 실패 시 AuditError(code) — 부분 결과는 반환하지 않습니다."""
    kst_today, et_today = current_dates(now)
    start, end = resolve_range(start_raw, end_raw, kst_today, et_today)   # 네트워크 호출 전에 검증
    if not isinstance(expected_account, str) or not expected_account:
        raise AuditError("expected_account_missing")
    token = fetch_token(transport, app_key, app_secret)
    report = {"domain": "demo",
              "coverage": {"start": start.isoformat(), "end": end.isoformat(),
                           "range_days": (end - start).days + 1,
                           "kst_today": kst_today.isoformat(), "et_today": et_today.isoformat(),
                           "includes_kst_today": True, "includes_et_today": True,
                           "all_account_completeness": "NOT_ASSERTED"}}
    report.update(audit_account_ownership(transport, token, expected_account))   # 불일치면 여기서 중단
    sleep(RATE_WAIT)
    report["holdings"] = audit_holdings(transport, token, sleep)
    sleep(RATE_WAIT)
    report["deposit"] = audit_deposit(transport, token, sleep)
    sleep(RATE_WAIT)
    report["daily_orders"] = audit_daily_orders(transport, token, start, end, sleep)
    report["unfilled_orders"] = audit_unfilled(transport, token, start, end, sleep)
    report["pagination_complete"] = True
    report["decision"] = "HOLD"
    return report


def main(argv=None, env=None, transport=default_transport, sleep=time.sleep, now=None) -> int:
    env = os.environ if env is None else env
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        print("AUDIT_FAILED reason=usage (start_date end_date)")
        return 2
    if env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_REF") != OPERATIONAL_REF:
        print("AUDIT_FAILED reason=ref_not_operational")
        return 1
    try:
        report = run_audit(transport, env.get("KIWOOM_APP_KEY", ""), env.get("KIWOOM_APP_SECRET", ""),
                           env.get("KIWOOM_AUDIT_EXPECTED_ACCOUNT", ""), args[0], args[1], sleep, now)
    except AuditError as e:
        print(f"AUDIT_FAILED reason={e.code}")
        return 1
    except Exception:
        print("AUDIT_FAILED reason=unexpected_error")
        return 1
    print("AUDIT_OK " + json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
