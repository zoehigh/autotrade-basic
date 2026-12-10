"""KIS Demo 수동 초기 state 생성·검증·설치 (오프라인, 주문 불가).

KIS Demo 의 state 초기화 정책은 `required` 입니다 — 정기 경로(DRY/LIVE)는 state 를 만들지 않으며, 새 계좌의
T=0 빈 원장은 **이 수동 경로로만** 만듭니다 (자동·스케줄 초기화 없음). Kiwoom/NHPlug 수동 전환의 범용 헬퍼
(`kiwoom_manual_state`: 결정적 직렬화·엄격 JSON 검증·no-clobber 설치)를 그대로 재사용합니다.

이 모듈은 표준 라이브러리, `kiwoom_manual_state`, `kis_trusted_guard` 만 import 합니다. config(.env) / pipeline /
broker / market_data / telegram / trading_bot 을 가져오지 않으므로 자격증명·API·토큰·주문 경로가 없습니다.

가드 계약: namespace=`v<epoch>-kis-demo`, broker=`kis`, broker_mode=`demo`,
account_id=`hmac-sha256:`+HMAC(ACCOUNT_FINGERPRINT_SECRET, KIS_ACCOUNT_NO) — `pipeline._broker_identity` 와 같음.
초기 state: 설정된 전체 종목, T=0 · 보유 0 · 순투입 0 · 빈 원장/주문/fence · 비활성 리버스 (`effective_seed=0.0` 은
`{SYMBOL}_SEED` 설정값을 그대로 쓴다는 뜻이며 시드/분할수는 이 도구가 바꾸지 않습니다).

운영자 통제 모델 (Kiwoom 과 동일, 원자적 1회 소모 보증 아님): 같은 입력은 같은 해시를 만들고(주문이 아님),
운영 중 재초기화·초기 state 재사용 금지는 사람 절차입니다. 설치는 대상이 있으면 덮어쓰지 않습니다.
"""

from __future__ import annotations

import re
import secrets

import kiwoom_manual_state as _base
import kis_trusted_guard as trusted

ManualStateError = _base.ManualStateError
read_regular_file = _base.read_regular_file
write_new_file = _base.write_new_file
install_no_clobber = _base.install_no_clobber
sha256_hex = _base.sha256_hex
render = _base.render
parse_symbol_pairs = _base.parse_symbol_pairs
initial_record = _base.initial_record
provenance_digest = trusted.provenance_digest

_EPOCH_RE = re.compile(r"^[1-9][0-9]?$")
# config._parse_symbols 의 KIS(비 Kiwoom) 기본값
KIS_DEFAULT_SYMBOLS = "TQQQ:NAS,SOXL:AMS"


def parse_epoch(raw) -> str:
    text = "" if raw is None else str(raw)
    if not _EPOCH_RE.fullmatch(text):
        raise ManualStateError("KIS_STATE_EPOCH(1~99, 앞자리 0·공백 불가)가 없거나 형식이 틀립니다")
    return text


def require_symbols_match_operational(input_raw, operational_raw) -> list[str]:
    """입력 종목이 운영 SYMBOLS(비면 KIS 기본값) **전체**와 정확히 같아야 합니다 (순서 무관)."""
    given = parse_symbol_pairs(input_raw)
    operational = parse_symbol_pairs(operational_raw, default=KIS_DEFAULT_SYMBOLS)
    if set(given) != set(operational):
        raise ManualStateError(
            f"입력 종목 {sorted(given)} 가 운영 SYMBOLS {sorted(operational)} 전체와 같지 않습니다"
        )
    return [symbol for symbol, _ in given]


def expected_guard(env, epoch) -> dict:
    """epoch + 계좌번호 + 지문 비밀값에서 기대 가드를 독립 계산합니다 (config/.env/pipeline 없음)."""
    epoch = parse_epoch(epoch)
    given = str(env.get("KIS_STATE_EPOCH") or "")
    if given and given != epoch:
        raise ManualStateError("환경 KIS_STATE_EPOCH 와 지정한 epoch 가 다릅니다")
    scoped = {
        "KIS_STATE_EPOCH": epoch,
        "ACCOUNT_FINGERPRINT_SECRET": env.get("ACCOUNT_FINGERPRINT_SECRET"),
        "KIS_ACCOUNT_NO": env.get("KIS_ACCOUNT_NO"),
    }
    try:
        return trusted.expected_guard(scoped)
    except trusted.TrustedGuardError as error:
        raise ManualStateError(str(error)) from error


def require_kis_guard(guard) -> None:
    """기대 가드가 KIS Demo 가드 모양인지 확인 (다른 브로커/epoch 형식 가드 거부)."""
    if not isinstance(guard, dict) or set(guard) != {"namespace", "broker", "broker_mode", "account_id"}:
        raise ManualStateError("기대 가드의 필드가 정확히 namespace/broker/broker_mode/account_id 가 아닙니다")
    if guard["broker"] != "kis" or guard["broker_mode"] != "demo":
        raise ManualStateError("기대 가드가 kis/demo 가 아닙니다")
    match = re.fullmatch(rf"v([0-9]+)-{re.escape(trusted.BASE)}", str(guard["namespace"]))
    if not match or not _EPOCH_RE.fullmatch(match.group(1)):
        raise ManualStateError("기대 가드 namespace 가 v<epoch>-kis-demo 형식이 아닙니다")
    if not re.fullmatch(r"hmac-sha256:[0-9a-f]{64}", str(guard["account_id"])):
        raise ManualStateError("기대 가드 account_id 가 HMAC 지문 형식이 아닙니다")


def build_initial_state(symbols, guard: dict) -> dict:
    require_kis_guard(guard)
    return {symbol: initial_record(guard) for symbol in symbols}


def generate(symbols, guard) -> tuple[bytes, str]:
    data = render(build_initial_state(symbols, guard))
    return data, sha256_hex(data)


def validation_problems(data, *, symbols, guard, expected_sha256=None) -> list[str]:
    try:
        require_kis_guard(guard)
    except ManualStateError as error:
        return [str(error)]
    return _base.validation_problems(data, symbols=symbols, guard=guard, expected_sha256=expected_sha256)


def require_valid(data, *, symbols, guard, expected_sha256=None) -> None:
    problems = validation_problems(data, symbols=symbols, guard=guard, expected_sha256=expected_sha256)
    if problems:
        raise ManualStateError("초기 state 검증 실패: " + "; ".join(problems[:5]))


def install_ack_text(guard: dict, sha256: str) -> str:
    """절차적 확인 문구 — namespace(epoch) · 가드 요약 · initial hash 에 묶입니다."""
    return f"INSTALL {guard['namespace']} guard={provenance_digest(guard)} sha256={sha256}"


def install_initial_state(source, target, *, symbols, guard, expected_sha256, ack) -> str:
    """검증 → 확인 문구 대조 → no-clobber 원자 설치 → 재읽기 해시 확인. 하나라도 실패하면 target 을 만들지 않습니다."""
    data = read_regular_file(source)
    require_valid(data, symbols=symbols, guard=guard, expected_sha256=expected_sha256)
    sha = sha256_hex(data)
    if not secrets.compare_digest(str(ack or ""), install_ack_text(guard, sha)):
        raise ManualStateError("설치 확인 문구가 initial hash/epoch/계좌 가드 요약과 일치하지 않습니다")
    install_no_clobber(data, target)
    if sha256_hex(read_regular_file(target)) != sha:
        raise ManualStateError("설치 후 재읽기 해시가 다릅니다 — 운영자 확인 필요 (자동 덮어쓰기 없음)")
    return sha
