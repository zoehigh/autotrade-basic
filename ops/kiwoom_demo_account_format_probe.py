"""Kiwoom Demo 계좌번호 형식 프로브 (수동 dispatch 전용, 최소 범위).

호출: 모의 토큰 발급 1회 + ka00001 1회, 그 둘뿐입니다 (재시도·폴백·리다이렉트 없음).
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


def main(env=None, transport=audit.default_transport) -> int:
    env = os.environ if env is None else env
    if env.get("GITHUB_ACTIONS") != "true" or env.get("GITHUB_REF") != OPERATIONAL_REF:
        print("FORMAT_PROBE_FAILED reason=ref_not_operational")
        return 1
    try:
        result = run_probe(transport, env.get("KIWOOM_APP_KEY", ""), env.get("KIWOOM_APP_SECRET", ""),
                           env.get("KIWOOM_AUDIT_EXPECTED_ACCOUNT_BASE", ""))
    except FormatProbeError as e:
        extra = "" if e.length is None else f" length={e.length} numeric={str(e.numeric).lower()}"
        print(f"FORMAT_PROBE_FAILED reason={e.code}{extra}")
        return 1
    except audit.AuditError as e:
        print(f"FORMAT_PROBE_FAILED reason={e.code}")
        return 1
    except Exception:
        print("FORMAT_PROBE_FAILED reason=unexpected_error")
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
