"""KIS Demo 읽기 전용 일괄 대조(reconcile) + FC-2 구조 증거 — 한 번 실행 transport.

기존 `KISDemoReadOnlyClient`(모의 호스트 고정·리다이렉트/재시도/프록시 없음·응답 바이트 상한)를 확장해
잔고(NASD/AMEX), 주문·체결내역(+미체결 구조), 체결기준현재잔고(output3 스키마)만 조회합니다.

- 총 전송 상한 19회(토큰 1 + GET 최대 18). 예산은 실제 `Session.send` 직전에 매번 소모합니다.
- 흐름(flow)당 페이지 최대 3. 연속조회는 브로커의 tr_cont F/M 일 때만, 종료는 D/E 로 명시된 경우만 확정합니다.
- 허용 경로·TR·쿼리 전체가 흐름 명세와 정확히 같아야만 전송합니다 (주문/취소/기타 경로는 전송 전에 거부).
- 출력은 구조 사실(존재·JSON 타입·건수·값 분류)뿐입니다. 토큰·앱키·계좌·주문번호·금액·수량·원문은 담지 않고,
  마지막에 직렬화 결과에 민감 문자열이 남았는지 한 번 더 검사합니다 (남았으면 출력하지 않고 실패).
- 현금 결론은 항상 CASH_UNVERIFIED 입니다. 체결기준현재잔고 output3 는 공식 샘플상 외화 평가 합계 성격이며
  출금/주문 가능 현금이 아닙니다. inquire-psamount 는 종목·주문가에 의존하므로 현금으로 쓰지 않습니다.
- 미체결은 전용 TR `inquire-nccs`(모의 `VTTS3018R`, 공식 legacy/Sample01/kis_ovrseastk.py)를 NASD/AMEX 각각 흐름으로
  조회합니다. 주문체결내역(`inquire-ccnl`, CCLD_NCCS_DVSN=00)은 체결+미체결 이력을 받는 별도 흐름이며 미체결 흐름의
  대체가 아닙니다. 두 흐름의 행 수는 합산하지 않습니다 (식별자 비교 없이는 중복 제거 불가, NASD 는 미국 전체일 수 있음).
- 흐름 6개(잔고 2 + 미체결 2 + 체결내역 1 + 현재잔고 1) × 페이지 3 = GET 18, 토큰 포함 총 19 가 정확한 최대치입니다.
"""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qsl

from kis_balance_probe import (
    BALANCE_PATH,
    BALANCE_TR_ID,
    DEMO_HOST,
    EXCHANGE_CURRENCY,
    ProbeError,
    RequestBudget,
    classify_field,
    redact,
)
from kis_readonly_transport import (
    DEMO_BASE_URL,
    MAX_PAGES,
    TOKEN_PATH,
    KISDemoReadOnlyClient,
)

RECONCILE_ACK = "I_AUTHORIZE_KIS_DEMO_READONLY_RECONCILE_ONE_SHOT"
MAX_TOTAL_SENDS = 19  # 토큰 1 + GET 18
MAX_GETS = 18
PRESENT_PATH = "/uapi/overseas-stock/v1/trading/inquire-present-balance"
PRESENT_TR_ID = "VTRP6504R"
NCCS_PATH = "/uapi/overseas-stock/v1/trading/inquire-nccs"
NCCS_TR_ID = "VTTS3018R"  # 공식 legacy/Sample01/kis_ovrseastk.py: 실전 TTTS3018R / 모의 VTTS3018R
CCNL_PATH = "/uapi/overseas-stock/v1/trading/inquire-ccnl"
CCNL_TR_ID = "VTTS3035R"
CASH_CONCLUSION = "CASH_UNVERIFIED"

_MAX_CTX_LEN = 256
_MAX_SCHEMA_KEYS = 80
_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,40}$")
_NUMERIC_RE = re.compile(r"^-?[0-9]+(\.[0-9]+)?$")
_UNUSABLE_CTX = ("absent", "null", "non_string", "empty", "whitespace_only")
_DATE_RE = re.compile(r"^[0-9]{8}$")
_LONG_DIGITS_RE = re.compile(r"[0-9]{6,}")
# 원문 그대로 기록해도 되는 msg_cd — KIS 공식 공개 샘플에 있는 값만 (전체 목록 아님, 성공/실패 판정에 쓰지 않음)
_CONFIRMED_MSG_CODES = frozenset({"EGW00123", "EGW00201"})
LONG_DIGIT_CODE = "(long_digit_code)"
SANITIZATION_STAGE = "output_sanitization"
_SANITIZATION_MESSAGES = {
    "sensitive_value": "출력에 민감 문자열이 남아 있어 결과를 폐기합니다",
    "account_fingerprint": "출력에 식별자성 값이 남아 있어 결과를 폐기합니다",
    "bearer_token": "출력에 식별자성 값이 남아 있어 결과를 폐기합니다",
    "long_digit_run": "출력에 식별자성 값이 남아 있어 결과를 폐기합니다",
    "unsafe_response_code": "응답 코드 필드 형식이 안전하지 않아 결과를 폐기합니다",
    "unsafe_field_name": "응답 필드명이 안전하지 않아 결과를 폐기합니다",
}


class SanitizationError(ProbeError):
    """출력 정화 실패. 고정 실패 종류(failure)와 건수 진단(diagnostic)만 담고 결과·값은 담지 않습니다."""

    def __init__(self, failure, diagnostic=None):
        super().__init__(_SANITIZATION_MESSAGES[failure])
        self.failure = failure
        self.diagnostic = diagnostic


class ReconcileBudget(RequestBudget):
    """총 19회 + GET 18회 상한. 한도를 넘는 전송은 예산 소모 단계에서 거부합니다."""

    def __init__(self, max_sends=MAX_TOTAL_SENDS, max_gets=MAX_GETS):
        super().__init__(max_sends)
        if not isinstance(max_gets, int) or isinstance(max_gets, bool) or not 0 <= max_gets <= MAX_GETS:
            raise ProbeError("GET 예산은 0~18 회여야 합니다")
        self.max_gets = max_gets
        self.gets = 0

    def consume(self, method=None):
        if method == "GET" and self.gets >= self.max_gets:
            raise ProbeError("GET 요청 예산을 모두 사용했습니다 — 더 전송하지 않습니다")
        super().consume(method)
        if method == "GET":
            self.gets += 1


class FlowSpec:
    """한 조회 흐름의 고정 계약: 경로·TR·쿼리 키·연속조회 방식·필수 응답 구조."""

    def __init__(self, name, path, tr_id, keys, ctx_keys, required, optional=()):
        self.name = name
        self.path = path
        self.tr_id = tr_id
        self.keys = frozenset(keys)
        self.ctx_keys = tuple(ctx_keys)  # 요청 쿼리 이름 (응답 본문 키는 소문자)
        self.required = dict(required)  # output 이름 → 허용 JSON 타입
        self.optional = tuple(optional)


BALANCE_SPEC = FlowSpec(
    "balance", BALANCE_PATH, BALANCE_TR_ID,
    ("CANO", "ACNT_PRDT_CD", "OVRS_EXCG_CD", "TR_CRCY_CD", "CTX_AREA_FK200", "CTX_AREA_NK200"),
    ("CTX_AREA_FK200", "CTX_AREA_NK200"),
    {"output1": ("list",), "output2": ("list", "dict")},
)
NCCS_SPEC = FlowSpec(
    "open_orders", NCCS_PATH, NCCS_TR_ID,
    ("CANO", "ACNT_PRDT_CD", "OVRS_EXCG_CD", "SORT_SQN", "CTX_AREA_FK200", "CTX_AREA_NK200"),
    ("CTX_AREA_FK200", "CTX_AREA_NK200"),
    {"output": ("list",)},
)
CCNL_SPEC = FlowSpec(
    "order_history", CCNL_PATH, CCNL_TR_ID,
    ("CANO", "ACNT_PRDT_CD", "PDNO", "ORD_STRT_DT", "ORD_END_DT", "SLL_BUY_DVSN", "CCLD_NCCS_DVSN",
     "OVRS_EXCG_CD", "SORT_SQN", "ORD_DT", "ORD_GNO_BRNO", "ODNO", "CTX_AREA_NK200", "CTX_AREA_FK200"),
    ("CTX_AREA_FK200", "CTX_AREA_NK200"),
    {"output": ("list",)},
)
PRESENT_SPEC = FlowSpec(
    "present_balance", PRESENT_PATH, PRESENT_TR_ID,
    ("CANO", "ACNT_PRDT_CD", "WCRC_FRCR_DVSN_CD", "NATN_CD", "TR_MKET_CD", "INQR_DVSN_CD"),
    (),
    {"output3": ("list", "dict")},
    optional=("output1", "output2"),
)
SPECS = {spec.path: spec for spec in (BALANCE_SPEC, NCCS_SPEC, CCNL_SPEC, PRESENT_SPEC)}


# ── 구조 기록 (값은 담지 않음) ───────────────────────────────────
def _value_class(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        if value == "":
            return "empty"
        if not value.strip():
            return "blank"
        return "numeric_string" if _NUMERIC_RE.fullmatch(value.strip()) else "text"
    return type(value).__name__


def _type_name(value) -> str:
    return "null" if value is None else type(value).__name__


def _schema(value) -> dict:
    """필드명(영숫자_ 40자 이하만)과 값 분류별 행 수. 값은 기록하지 않습니다."""
    rows = [value] if isinstance(value, dict) else [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []
    fields = {}
    invalid = 0
    for row in rows:
        for key, item in row.items():
            if not isinstance(key, str) or not _KEY_RE.fullmatch(key):
                invalid += 1
                continue
            if key not in fields and len(fields) >= _MAX_SCHEMA_KEYS:
                continue
            bucket = fields.setdefault(key, {})
            cls = _value_class(item)
            bucket[cls] = bucket.get(cls, 0) + 1
    return {"fields": fields, "invalid_field_names": invalid}


def _structure(body, key) -> dict:
    if key not in body:
        return {"present": False, "type": "absent", "rows": None}
    value = body[key]
    return {
        "present": True,
        "type": _type_name(value),
        "rows": len(value) if isinstance(value, (list, dict)) else None,
    }


def _qty_class(value) -> str:
    """수량 필드를 값 없이 분류: positive / zero / absent / unparsable."""
    if value is None:
        return "absent"
    try:
        number = float(str(value).strip())
    except ValueError:
        return "unparsable"
    if number != number or number in (float("inf"), float("-inf")):
        return "unparsable"
    return "positive" if number > 0 else ("zero" if number == 0 else "unparsable")


def _order_row_counts(rows) -> dict:
    counts = {"nccs_qty": {"positive": 0, "zero": 0, "absent": 0, "unparsable": 0},
              "ft_ccld_qty": {"positive": 0, "zero": 0, "absent": 0, "unparsable": 0}}
    for row in rows:
        if not isinstance(row, dict):
            continue
        for field in counts:
            counts[field][_qty_class(row.get(field))] += 1
    return counts


def _add_counts(total, part):
    for field, buckets in part.items():
        for name, value in buckets.items():
            total[field][name] += value


def _page_record(spec, status, headers, body, sensitive=()) -> dict:
    tr_cont_present = "tr_cont" in headers
    tr_cont = headers.get("tr_cont") if tr_cont_present else None
    msg1 = body.get("msg1") if "msg1" in body else None
    record = {
        "http_status": status,
        "rt_cd": _code(body.get("rt_cd")),
        "msg_cd": _msg_code(body.get("msg_cd"), sensitive),
        "msg1": {
            "present": "msg1" in body,
            "type": _type_name(msg1) if msg1 is not None else "absent",
            "length": len(msg1) if isinstance(msg1, str) else None,  # 본문은 금액·식별자 가능성 때문에 기록하지 않음
        },
        "tr_cont_header": {
            "present": tr_cont_present,
            "value": tr_cont if tr_cont in ("F", "M", "D", "E", "") else ("(other)" if tr_cont_present else None),
        },
        "outputs": {},
    }
    for name in (*spec.required, *spec.optional):
        record["outputs"][name] = {**_structure(body, name), **(_schema(body[name]) if name in body else {})}
    if spec.ctx_keys:
        record["ctx_fk200"] = classify_field(body, "ctx_area_fk200")
        record["ctx_nk200"] = classify_field(body, "ctx_area_nk200")
    return record


def _code(value) -> str:
    text = value if isinstance(value, str) else ""
    return text if re.fullmatch(r"[A-Za-z0-9_]{1,16}", text) else ("(absent)" if value is None else "(invalid)")


def _msg_code(value, sensitive=()) -> str:
    """msg_cd 기록값. 확인 목록 밖의 긴 숫자열 코드는 원문 대신 고정 분류값으로 바꿉니다.

    민감 문자열이 담긴 값은 바꾸지 않고 남겨, 출력 전 검사가 결과 전체를 폐기하게 합니다.
    """
    text = _code(value)
    if text in _CONFIRMED_MSG_CODES or not _LONG_DIGITS_RE.search(text):
        return text
    if any(len(str(item or "")) >= 4 and str(item) in text for item in sensitive):
        return text
    return LONG_DIGIT_CODE


def _page_problems(spec, record) -> list:
    problems = []
    if record["rt_cd"] != "0":
        problems.append("rt_cd_not_success")
    for name, allowed in spec.required.items():
        if record["outputs"][name]["type"] not in allowed:
            problems.append(f"{name}_missing_or_malformed")
    for name in spec.optional:
        if record["outputs"][name]["type"] not in ("absent", "list", "dict"):
            problems.append(f"{name}_malformed")
    return problems


class KISDemoReconcileClient(KISDemoReadOnlyClient):
    """토큰 1회 + 승인된 3종 조회만 허용하는 일회성 Demo transport."""

    _max_budget = MAX_TOTAL_SENDS
    _ack = RECONCILE_ACK

    def __init__(self, *, issue_date, end_date, budget=None, **kwargs):
        if not isinstance(issue_date, str) or not _DATE_RE.fullmatch(issue_date):
            raise ProbeError("계좌 개설일은 YYYYMMDD 여야 합니다")
        if not isinstance(end_date, str) or not _DATE_RE.fullmatch(end_date) or end_date < issue_date:
            raise ProbeError("조회 종료일은 YYYYMMDD 이고 개설일 이상이어야 합니다")
        super().__init__(budget=budget or ReconcileBudget(), **kwargs)
        if not isinstance(self.budget, ReconcileBudget):
            raise ProbeError("ReconcileBudget 이 필요합니다")
        self.issue_date = issue_date
        self.end_date = end_date
        self._expected = None
        self._active_authorization = ""

    # ── 요청 명세 ──────────────────────────────────────────────
    def _static_params(self, spec, exchange):
        base = {"CANO": self.account_no, "ACNT_PRDT_CD": self.acnt_prdt_cd}
        if spec is BALANCE_SPEC:
            return {**base, "OVRS_EXCG_CD": exchange, "TR_CRCY_CD": EXCHANGE_CURRENCY[exchange]}
        if spec is NCCS_SPEC:
            return {**base, "OVRS_EXCG_CD": exchange, "SORT_SQN": "DS"}
        if spec is CCNL_SPEC:
            # 모의 허용값만: PDNO/거래소 공란(전체), 매수·매도 00, 체결·미체결 00, 정렬 기본값 DS.
            return {
                **base, "PDNO": "", "ORD_STRT_DT": self.issue_date, "ORD_END_DT": self.end_date,
                "SLL_BUY_DVSN": "00", "CCLD_NCCS_DVSN": "00", "OVRS_EXCG_CD": "", "SORT_SQN": "DS",
                "ORD_DT": "", "ORD_GNO_BRNO": "", "ODNO": "",
            }
        return {**base, "WCRC_FRCR_DVSN_CD": "02", "NATN_CD": "000", "TR_MKET_CD": "00", "INQR_DVSN_CD": "00"}

    # ── 전송 직전 가드 ─────────────────────────────────────────
    def _guard_prepared(self, prepared):
        parts = self._prepared_parts(prepared)
        if parts.path == TOKEN_PATH:
            return super()._guard_prepared(prepared)
        spec = SPECS.get(parts.path)
        expected = self._expected
        if (
            spec is None
            or expected is None
            or expected["spec"] is not spec
            or parts.scheme != "https"
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
        ):
            raise ProbeError("승인된 잔고·체결내역·현재잔고 조회 이외 API 경로·메서드는 허용하지 않습니다")
        method = str(prepared.method or "").upper()
        headers = {str(k).lower(): str(v) for k, v in (prepared.headers or {}).items()}
        if parts.netloc != DEMO_HOST or method != "GET" or prepared.body is not None:
            raise ProbeError("KIS Demo HTTPS 호스트의 GET 조회 외 전송은 허용하지 않습니다")
        try:
            pairs = parse_qsl_strict(parts.query)
        except ValueError:
            raise ProbeError("조회 파라미터 형식이 잘못되어 전송을 거부했습니다") from None
        keys = [key for key, _ in pairs]
        query = dict(pairs)
        if len(keys) != len(spec.keys) or set(keys) != spec.keys:
            raise ProbeError("조회 파라미터가 허용 목록과 다릅니다")
        for key, value in query.items():
            want = expected["params"].get(key)
            if value != want or (key in spec.ctx_keys and len(value) > _MAX_CTX_LEN):
                raise ProbeError("조회 파라미터가 승인된 값과 다릅니다")
        if (
            headers.get("tr_id") != spec.tr_id
            or headers.get("custtype") != "P"
            or headers.get("authorization", "") != self._active_authorization
            or not self._active_authorization
            or headers.get("appkey") != self.app_key
            or headers.get("appsecret") != self.app_secret
            or headers.get("tr_cont", "") != expected["tr_cont"]
        ):
            raise ProbeError("조회 Demo 계좌/TR 바인딩이 일치하지 않습니다")

    def _get(self, spec, params, tr_cont):
        self._expected = {"spec": spec, "params": dict(params), "tr_cont": tr_cont}
        headers = {
            "authorization": self._active_authorization,
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "tr_id": spec.tr_id,
            "custtype": "P",
            **({"tr_cont": tr_cont} if tr_cont else {}),
        }
        try:
            return self._send("GET", DEMO_BASE_URL + spec.path, headers=headers, params=dict(params))
        finally:
            self._expected = None

    # ── 한 흐름 (페이지 상한 3, 종료는 D/E 명시만) ───────────────
    def _run_flow(self, spec, label, exchange, sensitive):
        params = {**self._static_params(spec, exchange), **{key: "" for key in spec.ctx_keys}}
        flow = {"flow": spec.name, "label": label, "status": "unavailable", "reasons": [], "page_count": 0,
                "terminal_established": False, "pages": []}
        counts = _order_row_counts([]) if spec is CCNL_SPEC else None
        rows_total = 0
        tr_cont_req = ""
        seen_cursors = set()
        terminal = False
        reasons = flow["reasons"]
        pages = flow["pages"]
        try:
            while True:
                if len(pages) >= self.max_pages:
                    reasons.append("page_cap_reached_nonterminal")
                    break
                status, resp_headers, raw = self._get(spec, params, tr_cont_req)
                if not isinstance(status, int) or isinstance(status, bool):
                    reasons.append("transport_error")
                    break
                if 300 <= status < 400:
                    reasons.append("redirect_refused")
                    pages.append({"http_status": status, "transport_outcome": "redirect_refused"})
                    break
                if not isinstance(raw, (bytes, bytearray)) or len(raw) > self.max_bytes:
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
                record = _page_record(
                    spec, status, {str(k).lower(): v for k, v in (resp_headers or {}).items()}, body, sensitive)
                record["transport_outcome"] = "ok"
                pages.append(record)
                problems = _page_problems(spec, record)
                if problems:
                    reasons.extend(problems)
                    break
                primary = next(iter(spec.required))
                rows_total += record["outputs"][primary]["rows"] or 0
                if counts is not None:
                    _add_counts(counts, _order_row_counts(body["output"]))
                cont = record["tr_cont_header"]["value"]
                if cont in ("D", "E"):
                    terminal = True
                    break
                if cont not in ("F", "M"):
                    reasons.append("terminal_not_established")
                    break
                tr_cont_req = "N"
                if spec.ctx_keys:
                    if record["ctx_fk200"]["class"] in _UNUSABLE_CTX or record["ctx_nk200"]["class"] in _UNUSABLE_CTX:
                        reasons.append("continuation_fields_unusable")
                        break
                    cursor = (body["ctx_area_fk200"], body["ctx_area_nk200"])
                    if cursor in seen_cursors:
                        reasons.append("continuation_cursor_repeated")
                        break
                    seen_cursors.add(cursor)
                    params = {**params, "CTX_AREA_FK200": cursor[0], "CTX_AREA_NK200": cursor[1]}
        except ProbeError as error:
            reasons.append(redact(error, sensitive))
        except Exception as error:  # 메시지에 식별자가 있을 수 있어 종류만 기록
            reasons.append(f"unexpected:{type(error).__name__}")
        flow["page_count"] = len(pages)
        flow["terminal_established"] = terminal
        complete = terminal and not reasons
        flow["status"] = "complete" if complete else "unavailable"
        flow["rows_total"] = rows_total if complete else None
        if counts is not None:
            flow["row_value_classes"] = counts if complete else None
        return flow

    def reconcile(self):
        """토큰 → 잔고(NASD, AMEX) → 미체결(NASD, AMEX) → 주문·체결내역 → 현재잔고. 한 흐름이라도 불완전하면 이후 흐름은 실행하지 않습니다."""
        token = self._issue_access_token()
        self._active_authorization = f"Bearer {token}"
        sensitive = (self.account_no, self.acnt_prdt_cd, token, self.fingerprint_secret, self.app_key, self.app_secret)
        plan = [(BALANCE_SPEC, "balance_NASD", "NASD"), (BALANCE_SPEC, "balance_AMEX", "AMEX"),
                (NCCS_SPEC, "open_orders_NASD", "NASD"), (NCCS_SPEC, "open_orders_AMEX", "AMEX"),
                (CCNL_SPEC, "order_history_all", None), (PRESENT_SPEC, "present_balance_all", None)]
        flows = []
        try:
            for spec, label, exchange in plan:
                flow = self._run_flow(spec, label, exchange, sensitive)
                flows.append(flow)
                if flow["status"] != "complete":
                    break
        finally:
            self._active_authorization = ""
            token = ""
        not_run = [label for _, label, _ in plan[len(flows):]]
        result = {
            "read_only": True,
            "sends_used": self.budget.used,
            "send_budget": self.budget.max_sends,
            "gets_used": self.budget.gets,
            "get_budget": self.budget.max_gets,
            "overall": "complete" if not not_run and all(f["status"] == "complete" for f in flows) else "incomplete",
            "flows": flows,
            "flows_not_run": not_run,
            "conclusions": conclusions(),
        }
        try:
            assert_output_clean(result, sensitive)
        except SanitizationError as error:
            raise SanitizationError(error.failure, self._sanitization_diagnostic(error.failure, flows)) from None
        return result

    def _sanitization_diagnostic(self, failure, flows) -> dict:
        """고정 문자열과 이 실행이 직접 센 건수만 담습니다 (응답에서 온 값 없음)."""
        return {
            "diagnostic": "sanitization_failure",
            "failure": failure,
            "stage": SANITIZATION_STAGE,
            "send_attempts": self.budget.used,  # 예산은 Session.send 직전에 소모
            "get_attempts": self.budget.gets,
            "flows_run": len(flows),
            "flows_completed": sum(flow["status"] == "complete" for flow in flows),
            "pages_recorded": sum(flow["page_count"] for flow in flows),
        }


def parse_qsl_strict(query):
    return parse_qsl(query, keep_blank_values=True, strict_parsing=True) if query else []


def conclusions() -> dict:
    """현금·초기자본 결론은 항상 미검증. 설정 시드와 실제 입금/계좌 자산은 서로 추론하지 않습니다."""
    return {
        "open_orders": {
            "flows": "inquire-nccs NASD+AMEX (explicit open/unfilled flows)",
            "order_history_flow_is_substitute": False,
            "not_summed": True,  # 흐름별 행 수만 기록; NASD/AMEX/체결내역 간 중복 가능, 식별자 비교 안 함
        },
        "cash": CASH_CONCLUSION,
        "cash_note": "output3 는 외화 평가 합계 성격(공식 샘플)이며 출금/주문 가능 현금이 아님; 스키마 존재·타입만 기록",
        "initial_capital": {
            "configured_strategy_seed": "NOT_READ_BY_THIS_RUN",
            "actual_initial_deposit": "UNVERIFIED",
            "account_cash_or_equity": CASH_CONCLUSION,
            "cross_inference": "FORBIDDEN",
        },
    }


def _without_validated_codes(encoded):
    """`flows[].pages[]` 의 필드명·msg_cd 를 검사하고, 확인 목록의 msg_cd 만 비운 직렬화 사본을 돌려줍니다."""
    copy = json.loads(encoded)
    for flow in copy.get("flows", []):
        for page in flow.get("pages", []):
            for output in page.get("outputs", {}).values():
                for name in output.get("fields", {}):
                    if not _KEY_RE.fullmatch(name) or _LONG_DIGITS_RE.search(name):
                        raise SanitizationError("unsafe_field_name")
            code = page.get("msg_cd")
            if isinstance(code, str):
                if code in _CONFIRMED_MSG_CODES:
                    page["msg_cd"] = ""
                elif _LONG_DIGITS_RE.search(code):
                    raise SanitizationError("unsafe_response_code")
    return json.dumps(copy, ensure_ascii=False)


def assert_output_clean(result, sensitive):
    """직렬화 결과에 민감 문자열·긴 숫자열·지문이 남았으면 출력 전에 실패합니다.

    긴 숫자열 검사의 예외는 `flows[].pages[].msg_cd` 가 `_CONFIRMED_MSG_CODES` 와 정확히 같은 경우뿐이며,
    민감 문자열·지문·Bearer 검사는 그 필드를 포함한 전체 결과에 적용합니다.
    """
    encoded = json.dumps(result, ensure_ascii=False)
    for value in sensitive:
        value = str(value or "")
        if len(value) >= 4 and value in encoded:
            raise SanitizationError("sensitive_value")
    if "hmac-sha256:" in encoded:
        raise SanitizationError("account_fingerprint")
    if re.search(r"(?i)bearer\s", encoded):
        raise SanitizationError("bearer_token")
    if _LONG_DIGITS_RE.search(_without_validated_codes(encoded)):
        raise SanitizationError("long_digit_run")
