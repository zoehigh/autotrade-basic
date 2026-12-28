"""NH-P3-E-R: 읽기 전용 v3 공유 상태 인프라 Readiness 판정.

계좌 APP KEY/SECRET을 사용하지 않으므로 credential 일치 여부를 검증할 수 없다.
따라서 Reader 설정·v3 스키마·토큰 존재/만료/차단 등 인프라 Readiness만 판정하고,
실제 Consumer Readiness는 미평가로 명시한다. HOLD는 0이 아닌 종료 코드로 실패한다.
"""
import json
import sys
import time
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from broker.nhplug.shared_token import MAX_BYTES, SharedStateError, validate

_EXPIRY_MARGIN = 60
_EXIT_HOLD = 2
_EXIT_SCHEMA = 3


def _parse(raw: bytes) -> dict:
    """Consumer와 동일한 v3 스키마·크기·중복 필드 검증 (credential 자체 일치 제외)."""
    if len(raw) > MAX_BYTES:
        raise SharedStateError("NH shared state too large")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise SharedStateError("NH duplicate state field")
            result[key] = value
        return result

    try:
        state = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError):
        raise SharedStateError("NH shared state malformed") from None
    if not isinstance(state, dict) or not isinstance(state.get("credential"), str):
        raise SharedStateError("NH shared state contract mismatch")
    return validate(state, state["credential"])


def evaluate(state: dict, now: float | None = None) -> tuple[str, list[str]]:
    """토큰 존재·만료·차단 상태를 판정한다."""
    now = time.time() if now is None else now
    reasons = []
    if state["issuance_status"] != "ready":
        reasons.append("issuance_status=" + str(state["issuance_status"]))
    if state["invalid"]:
        reasons.append("invalid=true")
    if state["token"] is None:
        reasons.append("token=missing")
    if state["exp"] <= now + _EXPIRY_MARGIN:
        reasons.append("expired_or_near_expiry")
    if state["blocked_until"] > now:
        reasons.append("blocked_until_active")
    if state["issue_not_before"] > now:
        reasons.append("issue_not_before_future")
    return ("HOLD", reasons) if reasons else ("READY", [])


def _print_distinction(infra: str, reasons: list[str]) -> None:
    print(f"INFRA_READINESS={infra}")
    print("CREDENTIAL_MATCH=NOT_EVALUATED")
    print("CONSUMER_READINESS=NOT_EVALUATED")
    if reasons:
        print("HOLD_REASONS=" + ",".join(reasons))
    print("NOTE=계좌 APP KEY/SECRET 미보유: 실제 Consumer Readiness는 계좌 Environment에서 별도 검증 필요")


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("NHPLUG shared token readiness: HOLD_SCHEMA (state file argument missing)")
        _print_distinction("HOLD", ["state_file_missing"])
        return _EXIT_SCHEMA
    try:
        state = _parse(Path(args[0]).read_bytes())
    except (OSError, SharedStateError) as exc:
        print(f"NHPLUG shared token readiness: HOLD_SCHEMA ({type(exc).__name__})")
        _print_distinction("HOLD", ["schema_or_read_failed"])
        return _EXIT_SCHEMA
    status, reasons = evaluate(state)
    if status == "HOLD":
        print("NHPLUG shared token readiness: HOLD (" + ", ".join(reasons) + ")")
        _print_distinction("HOLD", reasons)
        return _EXIT_HOLD
    print("NHPLUG shared token readiness: INFRA_READY")
    _print_distinction("READY", [])
    return 0


if __name__ == "__main__":
    sys.exit(main())
