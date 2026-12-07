"""Kiwoom Demo 계좌번호 형식 프로브 (수동 dispatch 전용, 최소 범위).

모드(KIWOOM_PROBE_MODE): token_only(기본) = 모의 토큰 발급 최대 1회 후 종료(ka00001·계좌 Secret 미사용), account = 아래 동작.
account 호출: 모의 토큰 발급 1회 + ka00001 1회, 그 둘뿐입니다 (재시도·폴백·리다이렉트 없음).
감사 모듈(ops/kiwoom_demo_account_audit.py)의 전송/토큰/TR 기본 구성요소를 import 해 재사용하되,
전송 계층을 2단계 상태기계 허용목록으로 감쌉니다: 정확한 모의 토큰 URL → 정확한 모의 ka00001 URL(api-id=ka00001).
그 밖의 URL·TR·3번째 호출은 네트워크 전에 차단합니다. 거부·실패여도 재호출하지 않습니다.

출력: 성공 시 JSON(길이, 숫자 여부, 끝 2자리, 앞 8자리 일치 여부)뿐입니다.
불일치·형식 오류는 끝자리 등 어떤 계좌 문자도 출력하지 않고 고정 코드만 냅니다.
앞 8자리 일치는 전체 계좌 소유의 증거가 아니며 감사 대체물도 아닙니다 (HOLD).
broker/config/state/pipeline/dotenv import 없음, 파일 쓰기·state·캐시 접근 없음.
"""
import hmac
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

# python3 -I 는 스크립트 디렉터리를 sys.path 에 넣지 않으므로, 이 파일이 있는 ops/ 만 명시적으로 추가한다.
_OPS_DIR = str(Path(__file__).resolve().parent)
if _OPS_DIR not in sys.path:
    sys.path.insert(0, _OPS_DIR)

import kiwoom_demo_account_audit as audit  # noqa: E402

OPERATIONAL_REF = "refs/heads/main"
BASE_LEN = 8
ACCOUNT_LEN = 10
TOKEN_URL = audit.DEMO_DOMAIN + audit.TOKEN_PATH
ACCOUNT_URL = audit.DEMO_DOMAIN + audit.ALLOWED_TRS["ka00001"]
MODE_TOKEN_ONLY = "token_only"
MODE_ACCOUNT = "account"
MAX_BODY_BYTES = 4096          # 응답 본문 상한 (초과 시 파싱하지 않음)
MAX_RETURN_CODE = 999999       # 출력 허용 return_code 절대값 상한
# 진단(stage/http_status/return_code)을 덧붙이는 실패 코드. 그 외 실패(예: 계좌 불일치)는 고정 코드만 냅니다.
DIAG_REASONS = {"api_error", "auth_failed", "token_missing", "transport_error", "response_not_json",
                "response_not_object", "return_code_missing_or_malformed", "http_status_invalid"}


class FormatProbeError(Exception):
    """고정 코드만 담는 실패 (원본 문구·값 없음). length/numeric 은 형식 오류 때만 부가."""

    def __init__(self, code: str, length=None, numeric=None):
        super().__init__(code)
        self.code = code
        self.length = length
        self.numeric = numeric


def _is_ascii_digits(text, length) -> bool:
    return isinstance(text, str) and len(text) == length and text.isascii() and text.isdigit()


class TwoCallTransport:
    """상태기계: 0 → (토큰 URL 1회) → 1 → (ka00001 URL 1회) → 2 → 이후 전부 차단.
    내부 전송 호출 전에 단계를 먼저 소진하므로 실패·예외 후에도 재호출되지 않는다."""

    def __init__(self, inner):
        self._inner = inner
        self._stage = 0

    def __call__(self, url, headers, body, timeout):
        stage = self._stage
        if stage == 0 and url == TOKEN_URL:
            pass
        elif stage == 1 and url == ACCOUNT_URL and (headers or {}).get("api-id") == "ka00001":
            pass
        else:
            self._stage = 2
            raise FormatProbeError("request_not_allowed")
        self._stage = stage + 1
        return self._inner(url, headers, body, timeout)


def bounded_transport(url, headers, body, timeout):
    """POST 1회 (재시도·리다이렉트 없음). 본문은 MAX_BODY_BYTES 까지만 읽고, 초과하면 빈 본문으로 취급한다.
    HTTP 오류(4xx/5xx)도 본문을 같은 상한으로 읽어 return_code 만 뽑을 수 있게 한다 (원문은 출력하지 않음)."""
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    opener = urllib.request.build_opener(audit._NoRedirect)

    def read_bounded(fp):
        raw = fp.read(MAX_BODY_BYTES + 1)
        return raw if len(raw) <= MAX_BODY_BYTES else b""

    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, {}, read_bounded(resp)
    except urllib.error.HTTPError as e:
        try:
            return e.code, {}, read_bounded(e)
        except Exception:
            return e.code, {}, b""


def _safe_return_code(raw):
    """본문에서 return_code 만 엄격하게 추출: 크기 상한 이내 JSON 객체의 정수(bool 제외, 절대값 상한 이내). 아니면 None."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_BODY_BYTES:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    code = data.get("return_code") if isinstance(data, dict) else None
    if isinstance(code, bool) or not isinstance(code, int) or abs(code) > MAX_RETURN_CODE:
        return None
    return code


class Recorder:
    """내부 전송을 감싸 마지막 호출의 단계/HTTP 상태/return_code 만 기록한다 (본문·헤더는 저장하지 않음)."""

    def __init__(self, inner):
        self._inner = inner
        self.stage = None
        self.status = None
        self.return_code = None

    def __call__(self, url, headers, body, timeout):
        self.stage = "token" if url == TOKEN_URL else "ka00001"
        self.status = self.return_code = None
        result = self._inner(url, headers, body, timeout)
        status, _, raw = result
        self.status = status if isinstance(status, int) and not isinstance(status, bool) else None
        self.return_code = _safe_return_code(raw)
        return result


def _diag(rec) -> str:
    if rec.stage is None:
        return ""
    status = "none" if rec.status is None else rec.status
    code = "none" if rec.return_code is None else rec.return_code
    return f" stage={rec.stage} http_status={status} return_code={code}"


def run_token_only(transport, app_key: str, app_secret: str) -> None:
    """토큰 발급 최대 1회. 성공해도 ka00001 은 호출하지 않는다."""
    guarded = TwoCallTransport(transport)
    audit.fetch_token(guarded, app_key, app_secret)


def run_probe(transport, app_key: str, app_secret: str, expected_base) -> dict:
    if not _is_ascii_digits(expected_base, BASE_LEN):   # 네트워크 호출 전에 검증
        raise FormatProbeError("expected_base_malformed")
    guarded = TwoCallTransport(transport)
    token = audit.fetch_token(guarded, app_key, app_secret)
    _, data = audit.call_tr(guarded, token, "ka00001", {})
    if audit._return_code(data) != 0:
        raise FormatProbeError("api_error")
    actual = data.get("acctNo")
    if not isinstance(actual, str):
        raise FormatProbeError("account_missing")
    if not _is_ascii_digits(actual, ACCOUNT_LEN):
        raise FormatProbeError("account_malformed", length=len(actual),
                               numeric=actual.isascii() and actual.isdigit())
    if not hmac.compare_digest(actual[:BASE_LEN].encode("ascii"), expected_base.encode("ascii")):
        raise FormatProbeError("account_base_mismatch")   # 끝자리 등 출력 금지
    return {"length": len(actual), "numeric": True, "suffix2": actual[-2:], "prefix_match": True}


def main(env=None, transport=None) -> int:
    env = os.environ if env is None else env
    if env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_REF") != OPERATIONAL_REF:
        print("FORMAT_PROBE_FAILED reason=ref_not_operational")
        return 1
    mode = env.get("KIWOOM_PROBE_MODE") or MODE_TOKEN_ONLY
    if mode not in (MODE_TOKEN_ONLY, MODE_ACCOUNT):
        print("FORMAT_PROBE_FAILED reason=mode_invalid")
        return 1
    if transport is None:   # token_only 는 오류 본문의 return_code 확인용 제한 전송, account 는 기존 전송 유지
        transport = bounded_transport if mode == MODE_TOKEN_ONLY else audit.default_transport
    rec = Recorder(transport)
    key, secret = env.get("KIWOOM_APP_KEY", ""), env.get("KIWOOM_APP_SECRET", "")
    try:
        if mode == MODE_TOKEN_ONLY:
            run_token_only(rec, key, secret)
            result = None
        else:
            result = run_probe(rec, key, secret, env.get("KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE", ""))
    except FormatProbeError as e:
        extra = "" if e.length is None else f" length={e.length} numeric={str(e.numeric).lower()}"
        diag = _diag(rec) if e.code in DIAG_REASONS else ""
        print(f"FORMAT_PROBE_FAILED reason={e.code}{extra}{diag}")
        return 1
    except audit.AuditError as e:
        diag = _diag(rec) if e.code in DIAG_REASONS or e.code.startswith("http_status_") else ""
        print(f"FORMAT_PROBE_FAILED reason={e.code}{diag}")
        return 1
    except Exception:
        print("FORMAT_PROBE_FAILED reason=unexpected_error")
        return 1
    if result is None:
        print(f"TOKEN_ONLY_OK{_diag(rec)}")
        return 0
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
