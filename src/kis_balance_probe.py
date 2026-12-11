"""KIS Demo FC-2 잔고 프로브 core.

NASD(TQQQ) / AMEX(SOXL) 거래소별로 해외주식 잔고조회(GET inquire-balance, 모의 TR `VTTS3012R`)를
거래소당 한 번의 조회 흐름으로만 수행하고, **구조적 사실만** 기록합니다. 합성 테스트는 함수를 주입하고,
실제 전송은 별도의 fail-closed KIS Demo transport 가 담당합니다.

- 모의 바인딩 검증: base_url 은 모의 호스트 정확 일치(https, userinfo/경로/쿼리 없음), TR 은 모의 TR, 계좌번호 HMAC 지문은
  운영자가 **따로** 승인한 기대 지문과 같아야 합니다. 하나라도 틀리면 전송 전에 중단합니다.
- 요청 예산: 총 전송 횟수 상한(토큰 발급 포함, 호출자가 `used` 로 반영). 예산을 넘는 전송은 시도하지 않습니다.
- 재시도·리다이렉트 없음: 3xx 는 따라가지 않고 `redirect_refused`, 응답 바이트 상한 초과는 `oversize`.
- 연속조회: 브로커 응답 헤더 `tr_cont` 가 F/M 일 때만, 본문의 CTX_AREA_FK200/NK200 을 그대로 써서 이어갑니다.
  종료는 `tr_cont` 가 D/E 로 **명시**된 경우에만 확정합니다. 헤더 부재·빈 값·알 수 없는 값·페이지 상한·구조 누락/형식 오류는
  "조회 불가(unavailable)"이며 "보유 없음"으로 추론하지 않습니다.
- 마스킹: 기록에는 계좌/토큰/주문 식별자/원문 요청·응답이 없습니다 (구조·건수·분류·정화된 짧은 메시지만).
- 주문 금지: 허용 경로는 잔고조회 하나(GET)뿐이며 `_assert_read_only` 가 매 전송 전에 확인합니다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from urllib.parse import urlsplit

DEMO_HOST = "openapivts.koreainvestment.com:29443"
BALANCE_PATH = "/uapi/overseas-stock/v1/trading/inquire-balance"
BALANCE_TR_ID = "VTTS3012R"
# 거래소 코드 → 통화 (TQQQ=NASD, SOXL=AMEX)
EXCHANGE_CURRENCY = {"NASD": "USD", "AMEX": "USD"}
MORE_PAGES = ("F", "M")
TERMINAL = ("D", "E")


class ProbeError(RuntimeError):
    """프로브를 시작/계속할 수 없음 (fail-closed, 전송 전에 중단)."""


class RequestBudget:
    """총 전송 횟수 상한 — 토큰 발급 등 호출자가 이미 쓴 횟수는 `used` 로 넘깁니다."""

    def __init__(self, max_sends, used=0):
        if not isinstance(max_sends, int) or max_sends < 1 or used < 0:
            raise ProbeError("요청 예산은 1 이상의 정수여야 합니다")
        self.max_sends = max_sends
        self.used = used

    def consume(self, method=None):
        if self.used >= self.max_sends:
            raise ProbeError("요청 예산을 모두 사용했습니다 — 더 전송하지 않습니다")
        self.used += 1


# ── 바인딩 · 읽기 전용 가드 ───────────────────────────────────────
def account_fingerprint(secret, account_no) -> str:
    digest = hmac.new(
        str(secret).strip().encode("utf-8"), str(account_no).strip().encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return "hmac-sha256:" + digest


def validate_demo_binding(*, base_url, tr_id, account_no, fingerprint_secret, expected_account_fingerprint):
    """모의 호스트·TR·계좌 지문이 모두 맞을 때만 통과합니다 (아니면 ProbeError)."""
    parts = urlsplit(str(base_url or ""))
    host = parts.netloc
    if (
        parts.scheme != "https"
        or host != DEMO_HOST
        or "@" in host
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ProbeError("base_url 이 KIS 모의 호스트와 정확히 같지 않습니다")
    if tr_id != BALANCE_TR_ID:
        raise ProbeError("TR ID 가 모의 잔고조회(VTTS3012R)가 아닙니다")
    if not str(account_no or "").strip() or not str(fingerprint_secret or "").strip():
        raise ProbeError("계좌번호/지문 비밀값이 없습니다")
    expected = str(expected_account_fingerprint or "").strip()
    actual = account_fingerprint(fingerprint_secret, account_no)
    if not expected or not hmac.compare_digest(actual, expected):
        raise ProbeError("계좌 지문이 승인된 기대 지문과 다릅니다 — 다른 계좌일 수 있어 중단합니다")


def _assert_read_only(method, path, tr_id):
    """잔고조회 하나만 허용 — 주문/취소/정정/기타 경로·메서드는 전송 전에 거부합니다."""
    if method != "GET" or path != BALANCE_PATH or tr_id != BALANCE_TR_ID:
        raise ProbeError("읽기 전용 잔고조회 외 요청은 허용하지 않습니다")


# ── 마스킹 · 분류 ────────────────────────────────────────────────
def redact(text, sensitive=()) -> str:
    """식별자성 값을 가린 짧은 문자열 (80자 상한, 제어문자 제거)."""
    out = "".join(ch if ch.isprintable() else " " for ch in str(text))
    for value in sensitive:
        value = str(value or "")
        if len(value) >= 4:
            out = out.replace(value, "[redacted]")
    out = re.sub(r"(?i)bearer\s+\S+", "[redacted]", out)
    out = re.sub(r"hmac-sha256:[0-9a-f]+", "[redacted]", out)
    out = re.sub(r"[A-Za-z0-9_\-\.]{20,}", "[redacted]", out)
    out = re.sub(r"\d{6,}", "[num]", out)
    return out[:80]


def _code(value) -> str:
    text = value if isinstance(value, str) else ""
    return text if re.fullmatch(r"[A-Za-z0-9_]{1,16}", text) else ("(absent)" if value is None else "(invalid)")


_UNUSABLE_CTX = ("absent", "null", "non_string", "empty", "whitespace_only")


def classify_field(body, key) -> dict:
    """연속조회 본문 키 기록: 키 존재(present)·JSON 타입·분류를 분리합니다.

    class: absent(키 없음) / null(키는 있고 값이 JSON null) / non_string / empty / whitespace_only /
    padded_value(앞뒤 공백 있는 값) / value. 값 자체는 기록하지 않습니다.
    """
    if key not in body:
        return {"present": False, "type": "absent", "class": "absent"}
    value = body[key]
    if value is None:
        return {"present": True, "type": "null", "class": "null"}
    kind = type(value).__name__
    if not isinstance(value, str):
        return {"present": True, "type": kind, "class": "non_string"}
    if value == "":
        label = "empty"
    elif not value.strip():
        label = "whitespace_only"
    else:
        label = "padded_value" if value != value.strip() else "value"
    return {"present": True, "type": kind, "class": label}


def _structure(body, key):
    if key not in body:
        return {"present": False, "type": "absent", "rows": None}
    value = body[key]
    kind = type(value).__name__ if value is not None else "null"
    rows = len(value) if isinstance(value, (list, dict)) else None
    return {"present": True, "type": kind, "rows": rows}


# ── 프로브 ───────────────────────────────────────────────────────
def _page_record(status, headers, body, sensitive):
    tr_cont_present = "tr_cont" in headers
    tr_cont = headers.get("tr_cont") if tr_cont_present else None
    msg1 = body.get("msg1") if "msg1" in body else None
    return {
        "http_status": status,
        "rt_cd": _code(body.get("rt_cd")),
        "msg_cd": _code(body.get("msg_cd")),
        "msg1": {
            "present": "msg1" in body,
            "type": type(msg1).__name__ if msg1 is not None else "absent",
            "text": redact(msg1, sensitive) if isinstance(msg1, str) else "",
        },
        "output1": _structure(body, "output1"),
        "output2": _structure(body, "output2"),
        "tr_cont_header": {
            "present": tr_cont_present,
            "value": tr_cont if tr_cont in ("F", "M", "D", "E", "") else ("(other)" if tr_cont_present else None),
        },
        "ctx_fk200": classify_field(body, "ctx_area_fk200"),
        "ctx_nk200": classify_field(body, "ctx_area_nk200"),
    }


def _page_problems(record):
    problems = []
    if record["rt_cd"] != "0":
        problems.append("rt_cd_not_success")
    if record["output1"]["type"] != "list":
        problems.append("output1_missing_or_malformed")
    if record["output2"]["type"] not in ("list", "dict"):
        problems.append("output2_missing_or_malformed")
    return problems


def probe_exchange(transport, exchange, *, base_url, access_token, account_no, acnt_prdt_cd,
                   budget, max_pages, max_bytes, sensitive):
    """한 거래소의 잔고조회 흐름. 결과에는 구조 사실만 담깁니다."""
    pages = []
    reasons = []
    params = {
        "CANO": account_no,
        "ACNT_PRDT_CD": acnt_prdt_cd,
        "OVRS_EXCG_CD": exchange,
        "TR_CRCY_CD": EXCHANGE_CURRENCY[exchange],
        "CTX_AREA_FK200": "",
        "CTX_AREA_NK200": "",
    }
    headers = {"authorization": f"Bearer {access_token}", "tr_id": BALANCE_TR_ID}
    terminal = False
    while True:
        if len(pages) >= max_pages:
            reasons.append("page_cap_reached_nonterminal")
            break
        _assert_read_only("GET", BALANCE_PATH, headers["tr_id"])
        # 합성 transport 는 core 에서 예산을 세고, 실제 HTTP transport 는 guarded Session.send 안에서 셉니다.
        if not getattr(transport, "counts_budget_at_send", False):
            budget.consume()
        try:
            status, resp_headers, raw = transport(
                "GET", base_url.rstrip("/") + BALANCE_PATH, dict(headers), dict(params), max_bytes
            )
        except ProbeError as error:
            reasons.append(redact(error, sensitive))
            pages.append({"http_status": None, "transport_outcome": "request_refused"})
            break
        except Exception as error:  # 재시도 없음 — 예외 종류만 기록 (메시지에 식별자가 있을 수 있음)
            reasons.append("transport_error")
            pages.append({"http_status": None, "transport_outcome": f"transport_error:{type(error).__name__}"})
            break
        if not isinstance(status, int) or isinstance(status, bool):
            reasons.append("transport_error")
            pages.append({"http_status": None, "transport_outcome": "transport_error:bad_status"})
            break
        if 300 <= status < 400:
            reasons.append("redirect_refused")
            pages.append({"http_status": status, "transport_outcome": "redirect_refused"})
            break
        if not isinstance(raw, (bytes, bytearray)) or len(raw) > max_bytes:
            reasons.append("oversize_or_non_bytes_body")
            pages.append({"http_status": status, "transport_outcome": "oversize"})
            break
        if status != 200:
            reasons.append("http_error")
            pages.append({"http_status": status, "transport_outcome": "http_error"})
            break
        try:
            body = json.loads(bytes(raw).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            body = None
        if not isinstance(body, dict):
            reasons.append("body_not_json_object")
            pages.append({"http_status": status, "transport_outcome": "malformed_body"})
            break
        normalized = {str(k).lower(): v for k, v in (resp_headers or {}).items()}
        record = _page_record(status, normalized, body, sensitive)
        record["transport_outcome"] = "ok"
        pages.append(record)
        problems = _page_problems(record)
        if problems:
            reasons.extend(problems)
            break
        cont = record["tr_cont_header"]["value"]
        if cont in TERMINAL:
            terminal = True
            break
        if cont not in MORE_PAGES:
            reasons.append("terminal_not_established")
            break
        fk, nk = body.get("ctx_area_fk200"), body.get("ctx_area_nk200")
        if record["ctx_fk200"]["class"] in _UNUSABLE_CTX or record["ctx_nk200"]["class"] in _UNUSABLE_CTX:
            reasons.append("continuation_fields_unusable")
            break
        headers["tr_cont"] = "N"
        params["CTX_AREA_FK200"] = fk
        params["CTX_AREA_NK200"] = nk
    complete = terminal and not reasons
    return {
        "exchange": exchange,
        "status": "complete" if complete else "unavailable",
        "reasons": reasons,
        "page_count": len(pages),
        "terminal_established": terminal,
        "output1_rows_total": sum((p.get("output1") or {}).get("rows") or 0 for p in pages) if complete else None,
        "pages": pages,
    }


def run_probe(transport, *, base_url, tr_id, access_token, account_no, acnt_prdt_cd,
              fingerprint_secret, expected_account_fingerprint, budget, sensitive_values=(),
              exchanges=("NASD", "AMEX"), max_pages=3, max_bytes=65536):
    """바인딩 검증 후 거래소별 프로브를 실행합니다. 어떤 검증이든 실패하면 한 번도 전송하지 않습니다."""
    validate_demo_binding(
        base_url=base_url, tr_id=tr_id, account_no=account_no,
        fingerprint_secret=fingerprint_secret, expected_account_fingerprint=expected_account_fingerprint,
    )
    if not isinstance(budget, RequestBudget):
        raise ProbeError("RequestBudget 이 필요합니다")
    if not isinstance(max_pages, int) or max_pages < 1 or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ProbeError("max_pages/max_bytes 는 1 이상의 정수여야 합니다")
    unknown = [e for e in exchanges if e not in EXCHANGE_CURRENCY]
    if unknown or len(set(exchanges)) != len(exchanges) or not exchanges:
        raise ProbeError("거래소는 NASD/AMEX 중 중복 없이 지정해야 합니다")
    sensitive = (account_no, acnt_prdt_cd, access_token, fingerprint_secret, *sensitive_values)
    results = []
    for exchange in exchanges:
        try:
            results.append(
                probe_exchange(
                    transport, exchange, base_url=base_url, access_token=access_token,
                    account_no=account_no, acnt_prdt_cd=acnt_prdt_cd, budget=budget,
                    max_pages=max_pages, max_bytes=max_bytes, sensitive=sensitive,
                )
            )
        except ProbeError as error:
            results.append({"exchange": exchange, "status": "unavailable", "reasons": [redact(error, sensitive)],
                            "page_count": 0, "terminal_established": False, "output1_rows_total": None, "pages": []})
            break
    return {"read_only": True, "sends_used": budget.used, "send_budget": budget.max_sends, "exchanges": results}
