"""Fail-closed KIS Demo token + read-only balance HTTP transport.

The transport has no default-on execution path. Callers must supply a one-run acknowledgement,
explicit demo mode and an independently stored expected account fingerprint. It permits only the
official Demo OAuth token endpoint and the overseas balance GET endpoint; it cannot issue orders.
Responses are bounded and only the existing structural probe record is returned to callers.
"""
from __future__ import annotations

import json
import time
from urllib.parse import parse_qsl, urlsplit

import certifi
import requests
from requests.adapters import HTTPAdapter

from kis_balance_probe import (
    BALANCE_PATH,
    BALANCE_TR_ID,
    DEMO_HOST,
    RequestBudget,
    ProbeError,
    run_probe,
    validate_demo_binding,
)

DEMO_BASE_URL = f"https://{DEMO_HOST}"
TOKEN_PATH = "/oauth2/tokenP"
TOKEN_ACK = "I_AUTHORIZE_KIS_DEMO_READ_ONLY_PROBE"
MAX_SENDS = 7  # one token + at most three pages for each of NASD and AMEX
MAX_PAGES = 3
MAX_RESPONSE_BYTES = 65536
DEFAULT_TIMEOUT_SECONDS = 15
MIN_SEND_INTERVAL_SECONDS = 1.1
_BALANCE_QUERY_KEYS = {
    "CANO",
    "ACNT_PRDT_CD",
    "OVRS_EXCG_CD",
    "TR_CRCY_CD",
    "CTX_AREA_FK200",
    "CTX_AREA_NK200",
}


class KISDemoReadOnlyClient:
    """One-shot KIS Demo transport; access token stays in memory and is never returned."""

    counts_budget_at_send = True
    _max_budget = MAX_SENDS
    _ack = TOKEN_ACK

    def __init__(
        self,
        *,
        mode,
        approval,
        account_no,
        acnt_prdt_cd,
        app_key,
        app_secret,
        fingerprint_secret,
        expected_account_fingerprint,
        budget=None,
        max_pages=MAX_PAGES,
        max_bytes=MAX_RESPONSE_BYTES,
        timeout=DEFAULT_TIMEOUT_SECONDS,
        session=None,
        pacer=time.sleep,
    ):
        if mode != "demo":
            raise ProbeError("KIS 모의 모드에서만 실행할 수 있습니다")
        if approval != self._ack:
            raise ProbeError("이번 실행에 대한 명시적 읽기 전용 승인 문구가 없습니다")
        if not str(app_key or "").strip() or not str(app_secret or "").strip():
            raise ProbeError("KIS 모의 앱 자격증명이 없습니다")
        if not str(acnt_prdt_cd or "").strip():
            raise ProbeError("계좌 상품 코드가 없습니다")
        validate_demo_binding(
            base_url=DEMO_BASE_URL,
            tr_id=BALANCE_TR_ID,
            account_no=account_no,
            fingerprint_secret=fingerprint_secret,
            expected_account_fingerprint=expected_account_fingerprint,
        )
        if not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= MAX_PAGES:
            raise ProbeError("페이지 예산은 1~3 사이여야 합니다")
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or not 1 <= max_bytes <= MAX_RESPONSE_BYTES:
            raise ProbeError("응답 크기 예산은 1~65536 바이트여야 합니다")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= DEFAULT_TIMEOUT_SECONDS:
            raise ProbeError("요청 시간 제한은 0 초과 15 초 이하여야 합니다")
        budget = budget or RequestBudget(self._max_budget)
        if not isinstance(budget, RequestBudget) or not 1 <= budget.max_sends <= self._max_budget:
            raise ProbeError(f"총 요청 예산은 1~{self._max_budget} 회여야 합니다")

        self.account_no = str(account_no)
        self.acnt_prdt_cd = str(acnt_prdt_cd)
        self.app_key = str(app_key)
        self.app_secret = str(app_secret)
        self.fingerprint_secret = str(fingerprint_secret)
        self.expected_account_fingerprint = str(expected_account_fingerprint)
        self.budget = budget
        self.max_pages = max_pages
        self.max_bytes = max_bytes
        self.timeout = float(timeout)
        self.session = session or requests.Session()
        self.pacer = pacer
        self._last_send_at = None
        # Prevent ambient proxy/netrc settings from redirecting credential-bearing traffic.
        if hasattr(self.session, "trust_env"):
            self.session.trust_env = False
        if hasattr(self.session, "mount"):
            self.session.mount("https://", HTTPAdapter(max_retries=0))

    @staticmethod
    def _prepared_parts(prepared):
        try:
            parts = urlsplit(prepared.url)
            return parts
        except Exception:
            raise ProbeError("요청 URL을 확인할 수 없어 전송을 거부했습니다") from None

    def _guard_prepared(self, prepared):
        parts = self._prepared_parts(prepared)
        if (
            parts.scheme != "https"
            or parts.netloc != DEMO_HOST
            or parts.username is not None
            or parts.password is not None
            or parts.fragment
        ):
            raise ProbeError("KIS Demo HTTPS 호스트 외 전송은 허용하지 않습니다")
        method = str(prepared.method or "").upper()
        headers = {str(k).lower(): str(v) for k, v in (prepared.headers or {}).items()}
        if parts.path == TOKEN_PATH:
            if method != "POST" or parts.query:
                raise ProbeError("OAuth 토큰 발급 경로만 POST 할 수 있습니다")
            try:
                body = json.loads(prepared.body or b"{}")
            except (TypeError, ValueError):
                raise ProbeError("OAuth 요청 본문 형식이 잘못되어 전송을 거부했습니다") from None
            if body != {
                "grant_type": "client_credentials",
                "appkey": self.app_key,
                "appsecret": self.app_secret,
            }:
                raise ProbeError("허용된 OAuth 요청 본문이 아닙니다")
            if "application/json" not in headers.get("content-type", "").lower():
                raise ProbeError("OAuth 요청 Content-Type 이 JSON 이 아닙니다")
            return
        if parts.path != BALANCE_PATH or method != "GET" or prepared.body is not None:
            raise ProbeError("잔고 조회 이외 주문/취소/정정 등 API 경로·메서드는 허용하지 않습니다")
        query = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
        query_keys = [key for key, _ in query]
        values = dict(query)
        if len(query_keys) != len(_BALANCE_QUERY_KEYS) or set(query_keys) != _BALANCE_QUERY_KEYS:
            raise ProbeError("잔고 조회 파라미터가 허용 목록과 다릅니다")
        if (
            values.get("CANO") != self.account_no
            or values.get("ACNT_PRDT_CD") != self.acnt_prdt_cd
            or values.get("TR_CRCY_CD") != "USD"
            or values.get("OVRS_EXCG_CD") not in ("NASD", "AMEX")
            or headers.get("tr_id") != BALANCE_TR_ID
            or headers.get("custtype") != "P"
            or headers.get("authorization", "") != getattr(self, "_active_authorization", "")
            or headers.get("appkey") != self.app_key
            or headers.get("appsecret") != self.app_secret
            or headers.get("tr_cont", "") not in ("", "N")
        ):
            raise ProbeError("잔고 조회 Demo 계좌/TR 바인딩이 일치하지 않습니다")

    def _send(self, method, url, *, headers, params=None, json_body=None):
        request = requests.Request(method, url, headers=headers, params=params, json=json_body)
        try:
            prepared = self.session.prepare_request(request)
        except Exception:
            raise ProbeError("요청 생성 실패 — 민감정보 보호를 위해 세부내용은 숨깁니다") from None
        self._guard_prepared(prepared)
        self.budget.consume(method)  # one counter immediately before every actual Session.send
        now = time.monotonic()
        if self._last_send_at is not None:
            remaining = MIN_SEND_INTERVAL_SECONDS - (now - self._last_send_at)
            if remaining > 0:
                self.pacer(remaining)
        self._last_send_at = time.monotonic()
        try:
            response = self.session.send(
                prepared,
                allow_redirects=False,
                stream=True,
                timeout=self.timeout,
                verify=certifi.where(),
            )
        except Exception as error:
            raise ProbeError(f"HTTP 전송 실패({type(error).__name__})") from None
        try:
            status = response.status_code
            response_headers = {}
            for key, value in (response.headers or {}).items():
                if str(key).lower() == "tr_cont":
                    response_headers["tr_cont"] = value
                    break
            raw = response.raw.read(self.max_bytes + 1, decode_content=True)
            if not isinstance(raw, (bytes, bytearray)):
                raise ProbeError("응답 본문 형식이 잘못됐습니다")
            return status, response_headers, bytes(raw)
        except ProbeError:
            raise
        except Exception as error:
            raise ProbeError(f"응답 읽기 실패({type(error).__name__})") from None
        finally:
            response.close()

    def _issue_access_token(self):
        headers = {"content-type": "application/json; charset=UTF-8"}
        payload = {
            "grant_type": "client_credentials",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
        }
        status, _, raw = self._send(
            "POST", DEMO_BASE_URL + TOKEN_PATH, headers=headers, json_body=payload
        )
        if status != 200 or len(raw) > self.max_bytes:
            raise ProbeError("KIS Demo 토큰 발급 실패 — 응답 세부내용은 출력하지 않습니다")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ProbeError("KIS Demo 토큰 응답 형식 오류") from None
        token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token or len(token) > 350 or data.get("token_type") != "Bearer":
            raise ProbeError("KIS Demo 토큰 응답에 유효한 Bearer 토큰이 없습니다")
        return token

    def __call__(self, method, url, headers, params, max_bytes):
        if max_bytes != self.max_bytes:
            raise ProbeError("프로브 응답 상한이 transport 승인 범위와 다릅니다")
        headers = {
            "authorization": self._active_authorization,
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "tr_id": BALANCE_TR_ID,
            "custtype": "P",
            **({"tr_cont": headers["tr_cont"]} if headers.get("tr_cont") else {}),
        }
        return self._send(method, url, headers=headers, params=params)

    def probe(self, *, exchanges=("NASD", "AMEX")):
        token = self._issue_access_token()
        self._active_authorization = f"Bearer {token}"
        try:
            return run_probe(
                self,
                base_url=DEMO_BASE_URL,
                tr_id=BALANCE_TR_ID,
                access_token=token,
                account_no=self.account_no,
                acnt_prdt_cd=self.acnt_prdt_cd,
                fingerprint_secret=self.fingerprint_secret,
                expected_account_fingerprint=self.expected_account_fingerprint,
                budget=self.budget,
                exchanges=exchanges,
                max_pages=self.max_pages,
                max_bytes=self.max_bytes,
                sensitive_values=(self.app_key, self.app_secret),
            )
        finally:
            self._active_authorization = ""
            token = ""

    def close(self):
        self.session.close()
