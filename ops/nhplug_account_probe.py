"""NH-P5-F2 — AT-B NHPlug Demo Consumer 계좌 최소 검증 경로.

기존 Consumer(`auth.py`·`shared_token.py`·`session.py`·`adapter.py`)를 재사용해
공유 토큰의 Credential 일치와 실제 Demo 계좌(`POST /n2/acctinfo`, acct_type=03)
접근 여부만 검증합니다. 독립 인증·자동 재시도·redirect·토큰 재발급·전략·정산·
상태 저장·주문·Telegram은 모두 금지합니다.

출력은 민감값 없는 8개 계약 필드만 남깁니다 (종료코드 0=PASS, 2=HOLD).
"""
import contextlib
import io
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
for _path in (str(_ROOT / "src"), str(_ROOT / "ops")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import requests  # noqa: E402

import broker.nhplug.adapter as adapter_mod  # noqa: E402
from broker.base import AuthError, BrokerError  # noqa: E402
from broker.nhplug.adapter import NHPlugBroker  # noqa: E402
from broker.nhplug.session import NHPlugSession  # noqa: E402
from broker.nhplug.shared_token import (  # noqa: E402
    LIVE_DOMAIN,
    MAX_BYTES,
    READER_USER,
    SharedStateError,
    SharedTokenConsumer,
    decode,
    validate,
)

DEMO_DOMAIN = "https://moapi.nhplug.com:8443"
ACCOUNT_INFO_PATH = "/n2/acctinfo"
EXPECTED_ACCT_TYPE = "03"
MAX_API_CALLS = 1
EXIT_HOLD = 2
_SAFE_CODE = re.compile(r"(?:[0-9]{1,10}|(?:IGW|XA|ACCT)[0-9A-Z]{0,20})\Z")


class ProbeGuardError(RuntimeError):
    """전송 상한·endpoint 위반 등 Probe 전송 가드 위반 (원문 비포함)."""


@dataclass
class ProbeResult:
    probe_result: str = "HOLD"
    credential_match: str = "NOT_EVALUATED"
    account_match: str = "NOT_EVALUATED"
    account_type_match: str = "NOT_EVALUATED"
    api_call_count: int = 0
    http_status: str = "NONE"
    rsp_cd: str = "NONE"
    hold_reasons: list[str] = field(default_factory=list)

    def hold(self, *reasons: str) -> "ProbeResult":
        self.probe_result = "HOLD"
        self.hold_reasons = list(dict.fromkeys(self.hold_reasons + list(reasons)))
        return self

    def lines(self) -> list[str]:
        return [
            f"PROBE_RESULT={self.probe_result}",
            f"CREDENTIAL_MATCH={self.credential_match}",
            f"ACCOUNT_MATCH={self.account_match}",
            f"ACCOUNT_TYPE_MATCH={self.account_type_match}",
            f"API_CALL_COUNT={self.api_call_count}",
            f"HTTP_STATUS={self.http_status}",
            f"RSP_CD={self.rsp_cd}",
            "HOLD_REASONS=" + (",".join(self.hold_reasons) if self.hold_reasons else "NONE"),
        ]


class _CachedRawStore:
    """SFTP 읽기 1회로 Consumer 검증·스냅샷 조회를 모두 충족하는 읽기 전용 래퍼."""

    def __init__(self, inner):
        self._inner = inner
        self._raw = None
        self.credential = inner.credential

    def read_raw(self) -> bytes:
        if self._raw is None:
            self._raw = self._inner.read_raw()
        return self._raw

    def read(self) -> dict:
        return decode(self.read_raw(), self.credential)


class _SingleCallSession(NHPlugSession):
    """POST /n2/acctinfo 1회 전송만 허용하고 redirect·다른 endpoint를 차단합니다."""

    def __init__(self, domain, app_key, app_secret, *, transport=None):
        super().__init__(domain, app_key, app_secret, timeout=(10, 30))
        self._session.max_redirects = 0
        self._transport = transport
        self.calls = 0
        self.status = None
        self.rsp_cd = "NONE"
        self.data = None
        self.auth_rejected = False
        self._expected_url = domain.rstrip("/") + ACCOUNT_INFO_PATH

    def request(self, method, path, token, json_body=None, extra_headers=None, domain=None):
        base = domain or self._domain
        url = f"{base}{path}"
        if method.upper() != "POST" or url != self._expected_url:
            raise ProbeGuardError("endpoint_or_method_mismatch")
        if self.calls >= MAX_API_CALLS:
            raise ProbeGuardError("call_limit_exceeded")
        self.calls += 1
        headers = self._build_headers(token, extra_headers)
        if self._transport is None:
            resp = self._session.request(
                method, url, headers=headers, json=json_body,
                timeout=self._timeout, allow_redirects=False,
            )
        else:
            resp = self._transport(
                method, url, headers=headers, json=json_body,
                timeout=self._timeout, allow_redirects=False,
            )
        self.status = getattr(resp, "status_code", None)
        try:
            self.data = resp.json()
        except (ValueError, AttributeError):
            self.data = None
        code, message = adapter_mod.NHPlugBroker._error_code_message(self.data)
        self.rsp_cd = _safe_code(code)
        if self.status == 401 or adapter_mod.NHPlugBroker._is_auth_rejection(code, message):
            self.auth_rejected = True
        return resp


def _safe_code(value) -> str:
    """공개 출력 허용 문자만 남깁니다 (토큰·계좌·URL 등 민감값 차단)."""
    if isinstance(value, bool) or value is None:
        return "NONE"
    text = str(value).strip()
    if not text:
        return "NONE"
    return text if _SAFE_CODE.fullmatch(text) else "REDACTED"


def _classify_state_error(raw: bytes) -> str:
    """공유 상태 검증 실패 사유를 민감값 없는 고정 코드로 분류합니다."""
    if len(raw) > MAX_BYTES:
        return "state_too_large"
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return "state_malformed"
    if not isinstance(obj, dict) or not isinstance(obj.get("credential"), str):
        return "state_contract_invalid"
    try:
        validate(obj, obj["credential"])
    except SharedStateError:
        return "state_contract_invalid"
    return "credential_mismatch"


def _classify_token_error(message: str) -> str:
    if "cooldown" in message:
        return "token_fence_cooldown"
    if "만료" in message:
        return "token_expired"
    if "pending" in message or "무효" in message:
        return "token_pending_or_invalid"
    if "거부됨" in message:
        return "generation_rejected"
    if "rollback" in message or "mismatch" in message:
        return "generation_fence"
    if "발급 시각" in message:
        return "token_issue_time_missing"
    return "token_fence"


def _classify_account_fault(reason: str) -> str:
    mapping = {
        "auth": "auth_error",
        "not_registered": "account_mismatch",
        "new_account_mismatch": "account_mismatch",
        "type_mismatch": "account_type_mismatch",
        "malformed": "response_malformed",
        "http": "http_error",
        "transient_network": "network_error",
        "expired": "account_expired",
        "unavailable": "account_unavailable",
    }
    return mapping.get(str(reason or ""), "account_fault")


def _rows_from_data(data) -> list | None:
    if not isinstance(data, dict):
        return None
    output = adapter_mod.NHPlugBroker._extract_output(data, "Output_0")
    if isinstance(output, dict):
        return [output] if output else []
    if isinstance(output, list):
        return [row for row in output if isinstance(row, dict)]
    return None


def _account_flags(rows, acct_no: str) -> tuple[str, str]:
    if rows is None:
        return "NOT_EVALUATED", "NOT_EVALUATED"
    target = adapter_mod._normalize_account_number(acct_no)
    matched = next(
        (row for row in rows
         if adapter_mod._normalize_account_number(row.get("acct_no")) == target),
        None,
    )
    if matched is None:
        return "FALSE", "NOT_EVALUATED"
    matched_type = str(matched.get("acct_type", "") or "").strip().zfill(2)
    return "TRUE", "TRUE" if matched_type == EXPECTED_ACCT_TYPE else "FALSE"


def _validate_config(env: dict, result: ProbeResult):
    """설정·격리·Demo endpoint·Reader 계약을 검증합니다 (API 호출 0회)."""
    app_key = str(env.get("NHPLUG_APP_KEY", "") or "").strip()
    app_secret = str(env.get("NHPLUG_APP_SECRET", "") or "").strip()
    acct_no = str(env.get("NHPLUG_ACCT_NO", "") or "").strip()
    raw_type = str(env.get("NHPLUG_ACCT_TYPE", "") or "").strip()
    acct_type = raw_type.zfill(2) if raw_type else EXPECTED_ACCT_TYPE
    runner_temp = str(env.get("RUNNER_TEMP", "") or "").strip()
    config_root = str(env.get("NH_CONFIG_PATH", "") or "").strip()
    base_url = str(env.get("NHPLUG_BASE_URL", "") or "").strip().rstrip("/")

    if not app_key or not app_secret or not acct_no:
        result.hold("config_missing")
    if acct_type != EXPECTED_ACCT_TYPE:
        result.hold("account_type_not_demo")
    if base_url and base_url != DEMO_DOMAIN:
        result.hold("endpoint_not_demo")
    if not runner_temp or not config_root:
        result.hold("config_not_isolated")
    else:
        try:
            isolated = Path(config_root).resolve().is_relative_to(Path(runner_temp).resolve())
        except (OSError, ValueError):
            isolated = False
        if not isolated:
            result.hold("config_not_isolated")
    return app_key, app_secret, acct_no, acct_type, config_root, result


def run_probe(*, env=None, store=None, transport=None) -> ProbeResult:
    """단일 계좌 Probe를 실행하고 계약 결과를 반환합니다 (외부 네트워크 미의존)."""
    env = os.environ if env is None else env
    result = ProbeResult()
    app_key, app_secret, acct_no, acct_type, config_root, result = _validate_config(env, result)
    if result.hold_reasons:
        return result

    # Reader 설정은 Consumer의 configure_from_env()가 검증합니다 (nh-token-reader-nhplug 고정).
    consumer = SharedTokenConsumer(app_key, app_secret, config_root=config_root)
    if store is None:
        if (str(env.get("NH_SFTP_PORT", "22") or "").strip() != "22"
                or str(env.get("NH_SFTP_USER", "") or "").strip() != READER_USER):
            return result.hold("reader_role_mismatch")
        try:
            inner = consumer.configure_from_env()
        except AuthError:
            return result.hold("reader_config_invalid")
    else:
        inner = store
    cached = _CachedRawStore(inner)
    consumer._store = cached

    try:
        raw = cached.read_raw()
    except (SharedStateError, OSError):
        result.credential_match = "FALSE"
        return result.hold("sftp_unavailable")

    try:
        decode(raw, consumer._credential)
        result.credential_match = "TRUE"
    except SharedStateError:
        result.credential_match = "FALSE"
        return result.hold(_classify_state_error(raw))

    try:
        consumer.get_snapshot()
    except AuthError as exc:
        return result.hold(_classify_token_error(str(exc)))

    # 기존 validate_account 의 프로세스 성공 캐시·인증 복구 재시도·네트워크 재시도를
    # 우회하지 않도록 캐시를 비우고 단일 시도 래퍼 + 1회 전송 가드를 결합합니다.
    adapter_mod._ACCOUNT_VALIDATION_OK.clear()
    session = _SingleCallSession(DEMO_DOMAIN, app_key, app_secret, transport=transport)
    broker = NHPlugBroker.__new__(NHPlugBroker)
    broker._mode = "demo"
    broker._domain = DEMO_DOMAIN
    broker._live_domain = LIVE_DOMAIN
    broker._app_key = app_key
    broker._app_secret = app_secret
    broker._account_no = acct_no
    broker._acct_type = acct_type
    broker._rate_limit_wait = 0
    broker._token_consumer = consumer
    broker._session = session
    def _single_attempt(path, body, token, **kwargs):
        # snapshot(인증 복구용)·domain 등은 단일 시도 경로에서 사용하지 않습니다.
        kwargs.pop("snapshot", None)
        return broker._request_once(path, body, token, retry_network=False, **kwargs)

    broker._request_with_rate_retry = _single_attempt

    try:
        with contextlib.redirect_stdout(io.StringIO()):
            ok = broker.validate_account()
    except ProbeGuardError as exc:
        reason = str(exc)
        result.hold("call_limit_exceeded" if reason == "call_limit_exceeded" else "endpoint_or_method_mismatch")
        if session.status == 429:
            result.hold("http_rate_limit")
        ok = False
    except adapter_mod.AccountFaultError as exc:
        result.hold("auth_error" if session.auth_rejected else _classify_account_fault(exc.reason))
        ok = False
    except (AuthError, BrokerError, requests.exceptions.RequestException):
        result.hold("auth_error" if session.auth_rejected else "http_error")
        ok = False
    except Exception:
        result.hold("unexpected_error")
        ok = False

    result.api_call_count = session.calls
    result.http_status = str(session.status) if session.status is not None else "NONE"
    result.rsp_cd = session.rsp_cd
    result.account_match, result.account_type_match = _account_flags(
        _rows_from_data(session.data), acct_no
    )
    if ok and session.calls == 1 and result.account_match == "TRUE" and result.account_type_match == "TRUE":
        result.probe_result = "PASS"
    else:
        result.probe_result = "HOLD"
        if session.calls == 0 and not result.hold_reasons:
            result.hold("no_api_call")
    return result


def main(argv=None) -> int:
    result = run_probe()
    for line in result.lines():
        print(line)
    return 0 if result.probe_result == "PASS" else EXIT_HOLD


if __name__ == "__main__":
    sys.exit(main())
