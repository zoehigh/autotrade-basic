"""NHPlug Demo 수동 초기 state 생성·검증·설치 (오프라인, 주문 불가).

이 모듈은 표준 라이브러리, `account_namespace`(모듈 수준 import 는 표준 라이브러리뿐), 그리고 Kiwoom 수동 전환의
범용 헬퍼(`kiwoom_manual_state`: 결정적 직렬화·엄격 JSON 검증·no-clobber 설치)만 import 합니다. config(.env 로딩) /
pipeline / broker / market_data / telegram / trading_bot 을 가져오지 않으므로 브로커 자격증명·API·토큰·주문 경로가
없습니다. (`account_namespace.make_guard` 등 config 를 지연 import 하는 함수는 **호출하지 않습니다**.)

계좌 가드 계약 (pipeline 과 같아야 하며 테스트가 대조합니다)
------------------------------------------------------------
- namespace = `v<epoch>-nhplug-demo` (`account_namespace.namespace_for`), broker=`nhplug`, broker_mode=`demo`
- account_id = `hmac-sha256:` + HMAC-SHA256(key=ACCOUNT_FINGERPRINT_SECRET, msg=NHPLUG_ACCT_NO) — `pipeline._account_fingerprint`
  와 `_broker_identity` 가 NHPlug 에서 만드는 값과 같음. 비밀값/계좌번호는 strip 후 사용하고, 비어 있으면 **중단**합니다
  (pipeline 의 DRY 기본 키 폴백·바인딩/자격증명 폴백은 오프라인 도구에서 쓰지 않습니다).
- 계좌번호 원문·비밀값은 출력/저장하지 않고 지문(HMAC)만 state 에 남습니다.

초기 state 내용
---------------
설정된 **전체 종목**, T=0 · 보유 0 · 순투입 0 · 빈 orders_meta/pending/정산 원장/주문 원장 · 비활성 리버스.
`effective_seed=0.0` 은 "복리 재투자로 확정된 시드 없음"이라 전략이 `{SYMBOL}_SEED` 설정값을 그대로 씁니다.
시드/분할수/추가매수 단계는 환경변수 설정이며 state 에 넣지 않으므로 이 도구가 바꾸지 않습니다.

운영자 통제 모델 (Kiwoom 과 동일, 원자적 1회 소모 보증 아님)
------------------------------------------------------------
같은 입력의 재생성은 같은 해시가 나오고(주문이 아님), 운영 중 재초기화·초기 state 재사용 금지는 사람 절차입니다.
설치는 대상이 있으면(심볼릭 링크·경쟁 포함) 덮어쓰지 않습니다. 확인 문구는 절차적 확인이지 암호학적 1회용 증명이 아닙니다.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets

import account_namespace
import kiwoom_manual_state as _base

ManualStateError = _base.ManualStateError
read_regular_file = _base.read_regular_file
write_new_file = _base.write_new_file
install_no_clobber = _base.install_no_clobber
sha256_hex = _base.sha256_hex
render = _base.render
parse_symbol_pairs = _base.parse_symbol_pairs
initial_record = _base.initial_record

BROKER = "nhplug"
BROKER_MODE = "demo"
# account_namespace 가 정한 기본 네임스페이스 이름(`nhplug-demo`) — 여기서 다시 쓰지 않고 가져옵니다.
BASE_NAMESPACE = account_namespace._BASE_NAMESPACE_BY_BROKER_MODE[(BROKER, BROKER_MODE)]
GUARD_FIELD = account_namespace.GUARD_FIELD
# config.parse_nhplug_state_epoch 와 같은 규칙: 1~99, 앞자리 0 금지, 공백 정규화 없음
_EPOCH_RE = re.compile(r"^[1-9][0-9]?$")
# config._parse_symbols 의 NHPlug(비 Kiwoom) 기본값
NHPLUG_DEFAULT_SYMBOLS = "TQQQ:NAS,SOXL:AMS"


# ── 입력 정규화 ──────────────────────────────────────────────────
def parse_epoch(raw) -> str:
    text = "" if raw is None else str(raw)
    if not _EPOCH_RE.fullmatch(text):
        raise ManualStateError("NHPLUG_STATE_EPOCH(1~99, 앞자리 0·공백 불가)가 없거나 형식이 틀립니다")
    return text


def require_symbols_match_operational(input_raw, operational_raw) -> list[str]:
    """입력 종목이 운영 SYMBOLS(비면 NHPlug 기본값) **전체**와 정확히 같아야 합니다 (순서 무관)."""
    given = parse_symbol_pairs(input_raw)
    operational = parse_symbol_pairs(operational_raw, default=NHPLUG_DEFAULT_SYMBOLS)
    if set(given) != set(operational):
        raise ManualStateError(
            f"입력 종목 {sorted(given)} 가 운영 SYMBOLS {sorted(operational)} 전체와 같지 않습니다"
        )
    return [symbol for symbol, _ in given]


# ── 계좌 가드 ────────────────────────────────────────────────────
def expected_guard(env, epoch) -> dict:
    """epoch + 계좌번호 + 지문 비밀값에서 기대 가드를 독립 계산합니다 (config/.env/pipeline 없음)."""
    epoch = parse_epoch(epoch)
    given = str(env.get("NHPLUG_STATE_EPOCH") or "")
    if given and given != epoch:
        raise ManualStateError("환경 NHPLUG_STATE_EPOCH 와 지정한 epoch 가 다릅니다")
    secret = str(env.get("ACCOUNT_FINGERPRINT_SECRET") or "").strip()
    if not secret:
        raise ManualStateError("ACCOUNT_FINGERPRINT_SECRET 가 없습니다")
    account_no = str(env.get("NHPLUG_ACCT_NO") or "").strip()
    if not account_no:
        raise ManualStateError("NHPLUG_ACCT_NO 가 없습니다")
    digest = hmac.new(secret.encode("utf-8"), account_no.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "namespace": f"v{epoch}-{BASE_NAMESPACE}",
        "broker": BROKER,
        "broker_mode": BROKER_MODE,
        "account_id": "hmac-sha256:" + digest,
    }


def provenance_digest(guard: dict) -> str:
    """기대 가드의 비밀 아닌 요약 (namespace + 지문)."""
    return hashlib.sha256(f"{guard['namespace']}|{guard['account_id']}".encode("utf-8")).hexdigest()


def require_nhplug_guard(guard) -> None:
    """검증에 쓰는 기대 가드가 NHPlug Demo 가드 모양인지 확인 (다른 브로커/epoch 형식 가드 거부)."""
    if not isinstance(guard, dict) or set(guard) != {"namespace", "broker", "broker_mode", "account_id"}:
        raise ManualStateError("기대 가드의 필드가 정확히 namespace/broker/broker_mode/account_id 가 아닙니다")
    if guard["broker"] != BROKER or guard["broker_mode"] != BROKER_MODE:
        raise ManualStateError("기대 가드가 nhplug/demo 가 아닙니다")
    match = re.fullmatch(rf"v([0-9]+)-{re.escape(BASE_NAMESPACE)}", str(guard["namespace"]))
    if not match or not _EPOCH_RE.fullmatch(match.group(1)):
        raise ManualStateError("기대 가드 namespace 가 v<epoch>-nhplug-demo 형식이 아닙니다")
    if not re.fullmatch(r"hmac-sha256:[0-9a-f]{64}", str(guard["account_id"])):
        raise ManualStateError("기대 가드 account_id 가 HMAC 지문 형식이 아닙니다")


# ── 생성 · 검증 ──────────────────────────────────────────────────
def build_initial_state(symbols, guard: dict) -> dict:
    require_nhplug_guard(guard)
    return {symbol: initial_record(guard) for symbol in symbols}


def generate(symbols, guard) -> tuple[bytes, str]:
    data = render(build_initial_state(symbols, guard))
    return data, sha256_hex(data)


def validation_problems(data, *, symbols, guard, expected_sha256=None) -> list[str]:
    """초기 state 바이트의 문제 목록 (비어 있으면 통과). 모든 레코드의 가드 4필드가 기대값과 정확히 같아야 하고,
    바이트가 결정적 초기 state 와 동일해야 합니다. 파일/네트워크를 쓰지 않습니다."""
    try:
        require_nhplug_guard(guard)
    except ManualStateError as error:
        return [str(error)]
    return _base.validation_problems(data, symbols=symbols, guard=guard, expected_sha256=expected_sha256)


def require_valid(data, *, symbols, guard, expected_sha256=None) -> None:
    problems = validation_problems(data, symbols=symbols, guard=guard, expected_sha256=expected_sha256)
    if problems:
        raise ManualStateError("초기 state 검증 실패: " + "; ".join(problems[:5]))


# ── 확인 문구 · 설치 ─────────────────────────────────────────────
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
