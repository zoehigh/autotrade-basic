"""Kiwoom Demo 수동 전환용 초기 state 생성·검증·설치 (오프라인, 주문 불가).

이 모듈은 표준 라이브러리와 `kiwoom_trusted_guard` 만 import 합니다. broker / market_data / telegram /
trading_bot / config(.env 로딩) 를 가져오지 않으므로 브로커 자격증명·API·주문 경로가 없습니다.

운영자 통제 모델 (원자적 1회 소모/재생 방지 보증이 아닙니다)
----------------------------------------------------------
- 초기 state 는 T=0 · 보유 0 · 순투입 0 · 빈 원장/주문/fence · 비활성 리버스, 설정된 **전체 종목**을 담습니다.
- 설치는 별도 절차로, 운영자의 명시적 확인 문구(`install_ack_text`)를 요구합니다. 이 문구는 **절차적 확인**이지
  1회용 암호학적 증명이 아닙니다. 문구는 initial hash + namespace(epoch) + 기대 계좌 가드 요약에 묶입니다.
- 같은 초기 state 를 다시 생성하는 것은 주문이 아니며 결정적으로 같은 해시가 나옵니다. **운영 중 재초기화/
  초기 state 재사용 금지는 사람의 절차**로만 통제됩니다 (기술적으로 완전히 탐지할 수 없음). 이 도구는
  이전 이력(캐시 퇴출 후 과거 지식)을 알 수 없습니다 — 이는 운영자가 승인한 잔여 위험입니다.
- 설치는 대상이 이미 존재하면(심볼릭 링크·경쟁 포함) 덮어쓰지 않고 거부합니다 (hard link 기반 no-clobber).
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import stat

import kiwoom_trusted_guard as trusted

_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,9}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_STATE_BYTES = 1_000_000


class ManualStateError(RuntimeError):
    """초기 state 생성/검증/설치를 허용할 수 없음 (fail-closed)."""


# ── 입력 정규화 ──────────────────────────────────────────────────
def parse_symbols(raw) -> list[str]:
    """`TQQQ:NAS,SOXL:NYS` 또는 `TQQQ,SOXL` → 종목 목록. 비었거나 중복/형식 오류면 거부."""
    items = [part.strip() for part in str(raw or "").split(",")]
    symbols = []
    for item in items:
        symbol = item.split(":", 1)[0].strip().upper()
        if not _SYMBOL_RE.fullmatch(symbol):
            raise ManualStateError(f"종목 형식 오류: {item!r}")
        symbols.append(symbol)
    if not symbols:
        raise ManualStateError("종목이 비어 있습니다")
    if len(set(symbols)) != len(symbols):
        raise ManualStateError("중복 종목이 있습니다")
    return symbols


KIWOOM_DEFAULT_SYMBOLS = "TQQQ:NAS,SOXL:NYS"  # config._parse_symbols 의 Kiwoom 기본값과 같음


def parse_symbol_pairs(raw, *, default=None) -> list[tuple[str, str]]:
    """`config._parse_symbols` 와 같은 규칙으로 `SYM:EXCH` 목록을 정규화합니다 (config import 없음).

    규칙: 쉼표 분리, 공백 제거, 빈 항목 무시, `:` 필수, 종목/거래소 모두 필요, 대문자화.
    비어 있으면(`default` 가 주어진 경우) 기본값을 씁니다. 중복은 설정에는 허용되지만 여기서는 거부합니다.
    """
    text = str(raw or "").strip() or (default or "")
    pairs = []
    for item in text.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" not in item:
            raise ManualStateError(f"잘못된 SYMBOLS 형식: {item!r} (SYM:EXCH 필요)")
        symbol, exchange = (part.strip().upper() for part in item.split(":", 1))
        if not _SYMBOL_RE.fullmatch(symbol) or not re.fullmatch(r"[A-Z]{2,5}", exchange):
            raise ManualStateError(f"잘못된 SYMBOLS 항목: {item!r}")
        pairs.append((symbol, exchange))
    if not pairs:
        raise ManualStateError("종목이 비어 있습니다")
    if len(set(pairs)) != len(pairs) or len({s for s, _ in pairs}) != len(pairs):
        raise ManualStateError("중복 종목이 있습니다")
    return pairs


def require_symbols_match_operational(input_raw, operational_raw) -> list[str]:
    """입력 종목 집합이 운영 SYMBOLS(vars.SYMBOLS, 비면 Kiwoom 기본값)의 **전체**와 정확히 같아야 합니다.

    부분집합/초과/거래소 불일치는 거부합니다. 순서는 무관합니다.
    """
    given = parse_symbol_pairs(input_raw)
    operational = parse_symbol_pairs(operational_raw, default=KIWOOM_DEFAULT_SYMBOLS)
    if set(given) != set(operational):
        raise ManualStateError(
            f"입력 종목 {sorted(given)} 가 운영 SYMBOLS {sorted(operational)} 전체와 같지 않습니다"
        )
    return [symbol for symbol, _ in given]


def guard_from_env(env, epoch) -> dict:
    """현재 설정(epoch + 라벨 + 지문 비밀값)에서 기대 가드를 독립 계산합니다 (#39 신뢰 가드 재사용)."""
    epoch = str(epoch or "")
    given = str(env.get("KIWOOM_STATE_EPOCH") or "")
    if given and given != epoch:
        raise ManualStateError("환경 KIWOOM_STATE_EPOCH 와 지정한 epoch 가 다릅니다")
    scoped = {
        "KIWOOM_STATE_EPOCH": epoch,
        "ACCOUNT_FINGERPRINT_SECRET": env.get("ACCOUNT_FINGERPRINT_SECRET"),
        "KIWOOM_ACCOUNT_BINDING": env.get("KIWOOM_ACCOUNT_BINDING"),
        "BROKER_ACCOUNT_BINDING": env.get("BROKER_ACCOUNT_BINDING"),
    }
    try:
        return trusted.expected_guard(scoped)
    except trusted.TrustedGuardError as error:
        raise ManualStateError(str(error)) from error


# ── 초기 state 구성 ──────────────────────────────────────────────
def initial_record(guard: dict) -> dict:
    """한 종목의 초기 레코드 — `state._state_record()` 가 저장하는 필드와 같은 모양(테스트로 대조)."""
    return {
        "T": 0.0,
        "last_updated": "",
        "cycle_start_date": "",
        "effective_seed": 0.0,
        "net_invested": 0.0,
        "net_invested_status": "valid",
        "last_processed_ordno": "",
        "additional_loc_odno": [],
        "orders_meta": {},
        "balance_mismatch": {},
        "state_version": "v2",
        "close_prices": [],
        "reverse_mode": {},
        "pending_order_intent": None,
        "pending_order_batch": None,
        "position_qty": 0,
        "sell_t_effects": {},
        "settlement_ledger": {},
        "last_settlement_id": "",
        "last_settlement_evidence": "",
        "last_settlement_committed_at_utc": "",
        "settled_session": "",
        "execution_session": "",
        "settlement_report": {},
        "account_guard": dict(guard),
    }


def build_initial_state(symbols, guard: dict) -> dict:
    return {symbol: initial_record(guard) for symbol in symbols}


def render(all_states) -> bytes:
    """결정적 직렬화 — 같은 입력은 항상 같은 바이트(=같은 해시)."""
    text = json.dumps(all_states, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False)
    return (text + "\n").encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def generate(symbols, guard) -> tuple[bytes, str]:
    data = render(build_initial_state(symbols, guard))
    return data, sha256_hex(data)


# ── 검증 ─────────────────────────────────────────────────────────
def _reject_constant(name):
    raise ValueError(f"허용되지 않는 JSON 상수: {name}")


def _no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"중복 키: {key}")
        out[key] = value
    return out


def _has_non_finite(value) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_has_non_finite(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_non_finite(v) for v in value)
    return False


def validation_problems(data, *, symbols, guard, expected_sha256=None) -> list[str]:
    """초기 state 바이트의 문제 목록 (비어 있으면 통과). 파일을 쓰거나 네트워크를 쓰지 않습니다."""
    if not isinstance(data, (bytes, bytearray)):
        return ["state 는 bytes 여야 합니다"]
    if len(data) == 0 or len(data) > MAX_STATE_BYTES:
        return ["state 크기가 비었거나 너무 큽니다"]
    if expected_sha256 is not None:
        if not _SHA256_RE.fullmatch(str(expected_sha256)):
            return ["기대 해시 형식 오류 (소문자 hex 64자)"]
        if sha256_hex(bytes(data)) != expected_sha256:
            return ["state 해시가 기대값과 다릅니다"]
    try:
        parsed = json.loads(
            bytes(data).decode("utf-8"),
            object_pairs_hook=_no_duplicates,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, ValueError) as error:
        return [f"JSON 파싱 실패: {error}"]
    if not isinstance(parsed, dict):
        return ["최상위가 객체가 아닙니다"]
    problems = []
    expected_symbols = set(symbols)
    missing = sorted(expected_symbols - set(parsed))
    extra = sorted(set(parsed) - expected_symbols)
    if missing:
        problems.append(f"설정된 종목이 빠져 있습니다: {missing}")
    if extra:
        problems.append(f"설정에 없는 종목이 있습니다: {extra}")
    if _has_non_finite(parsed):
        problems.append("NaN/Infinity 값이 있습니다")
    problems.extend(trusted.state_problems(parsed, guard))
    if not problems and bytes(data) != render(build_initial_state(symbols, guard)):
        # 필드 누락/타입(bool vs 0)/값/직렬화 형식이 초기 state 와 다름
        problems.append("내용이 해당 종목·가드의 초기 state(T=0, 빈 원장)와 정확히 같지 않습니다")
    return problems


def require_valid(data, *, symbols, guard, expected_sha256=None) -> None:
    problems = validation_problems(
        data, symbols=symbols, guard=guard, expected_sha256=expected_sha256
    )
    if problems:
        raise ManualStateError("초기 state 검증 실패: " + "; ".join(problems[:5]))


# ── 확인 문구 · 파일 IO ──────────────────────────────────────────
def install_ack_text(guard: dict, sha256: str) -> str:
    """운영자가 입력하는 절차적 확인 문구 — initial hash · namespace(epoch) · 기대 계좌 가드 요약에 묶입니다."""
    return f"INSTALL {guard['namespace']} guard={trusted.provenance_digest(guard)} sha256={sha256}"


def read_regular_file(path, *, max_bytes=MAX_STATE_BYTES) -> bytes:
    """심볼릭 링크를 따라가지 않고 일반 파일만 읽습니다."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise ManualStateError(f"파일을 열 수 없습니다(링크/없음 포함): {path}") from error
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ManualStateError(f"일반 파일이 아닙니다: {path}")
    with os.fdopen(fd, "rb") as f:
        data = f.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ManualStateError(f"파일이 너무 큽니다: {path}")
    return data


def _fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_new_file(path, data: bytes) -> None:
    """존재하지 않는 경로에만 씁니다 (O_EXCL|O_NOFOLLOW). 이미 있으면 거부."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    except FileExistsError as error:
        raise ManualStateError(f"대상이 이미 존재합니다(덮어쓰지 않음): {path}") from error
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def install_no_clobber(data: bytes, target) -> None:
    """임시 파일에 완전히 쓴 뒤 hard link 로 target 을 **원자적으로 만듭니다**.

    target 이 이미 있으면(일반 파일·심볼릭 링크·끊어진 링크·동시 설치 경쟁 모두) `os.link` 가
    FileExistsError 를 내므로 덮어쓰지 않습니다. 부분 파일이 target 에 보이는 순간이 없습니다.
    """
    target = os.path.abspath(target)
    directory = os.path.dirname(target)
    if not os.path.isdir(directory) or os.path.islink(directory):
        raise ManualStateError(f"대상 디렉터리가 없거나 링크입니다: {directory}")
    if os.path.lexists(target):
        raise ManualStateError(f"대상이 이미 존재합니다(덮어쓰지 않음): {target}")
    temp = os.path.join(directory, f".{os.path.basename(target)}.install.{secrets.token_hex(8)}")
    write_new_file(temp, data)
    try:
        try:
            os.link(temp, target)
        except FileExistsError as error:
            raise ManualStateError(
                f"대상이 이미 존재합니다(동시 설치 포함, 덮어쓰지 않음): {target}"
            ) from error
        except OSError as error:
            raise ManualStateError(f"원자적 설치(link)를 할 수 없습니다: {error}") from error
    finally:
        try:
            os.unlink(temp)
        except OSError:
            pass
    _fsync_dir(directory)


def install_initial_state(source, target, *, symbols, guard, expected_sha256, ack) -> str:
    """검증 → 확인 문구 대조 → no-clobber 설치 → 재읽기 해시 확인. 설치된 해시를 반환합니다.

    검증/확인이 하나라도 실패하면 target 을 만들지 않습니다. 이 함수에는 주문·네트워크 기능이 없습니다.
    """
    data = read_regular_file(source)
    require_valid(data, symbols=symbols, guard=guard, expected_sha256=expected_sha256)
    sha = sha256_hex(data)
    if not secrets.compare_digest(str(ack or ""), install_ack_text(guard, sha)):
        raise ManualStateError("설치 확인 문구가 initial hash/epoch/계좌 가드 요약과 일치하지 않습니다")
    install_no_clobber(data, target)
    installed = read_regular_file(target)
    if sha256_hex(installed) != sha:
        raise ManualStateError("설치 후 재읽기 해시가 다릅니다 — 운영자 확인 필요 (자동 덮어쓰기 없음)")
    return sha
