"""Kiwoom Demo 수동 초기화 (주문 없음) + 일반 실행 게이트.

정기 거래(DRY/LIVE)는 state 를 **만들지 않습니다**. 없음/손상/불일치는 모두 중단이고, 새 state 는
이 모듈의 전용 단계(`ops/kiwoom_init_cli.py`)로만 만들어집니다 (REPAIR 에 생성 경로 없음).

단계 (공개 원장 이력과 1:1):  INIT_STARTED → INSTALLED → HANDOFF_CONSUMED
  initialize : 서명된 승인 검증 → 원장에 INIT_STARTED(소모) → T=0 초기 state 설치 (비공개 manifest 기록)
  install    : **새 러너**가 복원한 state 의 해시가 manifest/공개 커밋먼트와 정확히 같음을 증명 → INSTALLED
  handoff    : 같은 증명 후 HANDOFF_CONSUMED 로 초기 스냅샷을 소모하고 state 를 HANDED_OFF 표식으로 교체
일반 실행은 HANDED_OFF 표식 + 원장의 HANDOFF_CONSUMED 가 맞을 때만 진행합니다 (읽기 전용).
초기 스냅샷은 핸드오프 후 어떤 캐시 이름으로 복원돼도 표식(INITIAL)이 거부합니다.

모든 쓰기는 한 번만 시도하고 재시도하지 않습니다. 쓰기 결과가 불분명하거나 중간에 죽으면 그 세대는
멈춘 채 남고 (환불/재초기화 없음) 별도 승인된 수동 복구만 가능합니다.
승인 서명(운영자 Ed25519 개인키)은 러너의 지문 계산(HMAC 비밀값)과 서로 다른 키 체계입니다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timezone

import account_namespace
import ed25519_pure
import kiwoom_init_ledger as ledger_mod
import kiwoom_trusted_guard as trusted
import state

PUBKEY_ENV = "KIWOOM_INIT_APPROVER_PUBKEY"
APPROVAL_ENV = "KIWOOM_INIT_APPROVAL"
GENESIS_PIN_ENV = "KIWOOM_INIT_LEDGER_GENESIS"
_APPROVAL_DOMAIN = b"autotrade-kiwoom-manual-init-approval-v1|"
_PROOF_DOMAIN = "kiwoom-init-handoff-v1"
PHASE_INITIAL, PHASE_HANDED_OFF = "INITIAL", "HANDED_OFF"
_APPROVAL_KEYS = {
    "approval_id", "generation_id", "ledger_id", "genesis_hash", "namespace",
    "scope_salt", "symbols", "expires_at_utc",
}


class InitBlocked(RuntimeError):
    """초기화/핸드오프를 허용할 수 없음 (fail-closed)."""


# ── 승인 (운영자 비대칭 서명) ─────────────────────────────────────
def sign_approval(secret_key: bytes, payload: dict) -> str:
    """운영자 도구/테스트용. 개인키는 러너에 두지 않습니다."""
    sig = ed25519_pure.sign(secret_key, _APPROVAL_DOMAIN + ledger_mod.canonical(payload))
    return json.dumps({"payload": payload, "sig": sig.hex()}, sort_keys=True)


def verify_approval(env, *, namespace, now=None) -> dict:
    try:
        wrapper = json.loads(env.get(APPROVAL_ENV, ""))
        payload, sig = wrapper["payload"], bytes.fromhex(wrapper["sig"])
        pub = bytes.fromhex(str(env.get(PUBKEY_ENV, "")).strip())
    except (ValueError, KeyError, TypeError) as error:
        raise InitBlocked("초기화 승인/승인자 공개키 형식 오류") from error
    if len(pub) != 32 or not isinstance(payload, dict) or set(payload) != _APPROVAL_KEYS:
        raise InitBlocked("승인/공개키 형식이 기대와 다릅니다")
    if not ed25519_pure.verify(pub, _APPROVAL_DOMAIN + ledger_mod.canonical(payload), sig):
        raise InitBlocked("승인 서명 불일치")
    if payload["namespace"] != namespace:
        raise InitBlocked("승인 namespace 불일치")
    try:
        expires = datetime.fromisoformat(str(payload["expires_at_utc"]))
        if expires.tzinfo is None or (now or datetime.now(timezone.utc)) >= expires:
            raise ValueError
    except ValueError as error:
        raise InitBlocked("승인이 만료되었거나 만료 시각 형식 오류") from error
    for key in ("approval_id", "generation_id"):
        if not ledger_mod._HEX.fullmatch(str(payload[key])):
            raise InitBlocked(f"승인 {key} 는 무작위 hex ID 여야 합니다")
    return payload


def scope_commitment(scope_salt, guard) -> str:
    """원장 genesis 가 가리키는 namespace+계좌 지문 커밋먼트 (salt 없이는 추정 불가)."""
    return ledger_mod.commit(scope_salt, "scope", f"{guard['namespace']}|{guard['account_id']}")


# ── state 구성/검증 ──────────────────────────────────────────────
def snapshot_hash(all_states) -> str:
    return hashlib.sha256(ledger_mod.canonical(all_states)).hexdigest()


def _initial_record(generation_id):
    record = {
        "T": 0.0, "last_updated": "", "cycle_start_date": "", "effective_seed": 0.0,
        "net_invested": 0.0, "net_invested_status": "valid", "last_processed_ordno": "",
        "additional_loc_odno": [], "orders_meta": {}, "balance_mismatch": {},
        "state_version": "v2", "close_prices": [], "reverse_mode": {},
        "pending_order_intent": None, "pending_order_batch": None, "position_qty": 0,
        "sell_t_effects": {}, "settlement_ledger": {}, "last_settlement_id": "",
        "last_settlement_evidence": "", "last_settlement_committed_at_utc": "",
        "settled_session": "", "execution_session": "", "settlement_report": {},
        "init_generation": {"generation_id": generation_id, "phase": PHASE_INITIAL},
    }
    return state._state_record(record)


def initial_record_problems(record, generation_id) -> list[str]:
    """T=0·보유 0·순투입 0·빈 원장·리버스 비활성·fence 없음 + INITIAL 표식."""
    problems = []
    marker = record.get("init_generation") or {}
    if marker != {"generation_id": generation_id, "phase": PHASE_INITIAL}:
        problems.append("초기 세대 표식이 다릅니다")
    zero = {"T": 0, "net_invested": 0, "position_qty": 0, "effective_seed": 0}
    empty = ("settlement_ledger", "sell_t_effects", "orders_meta", "reverse_mode",
             "balance_mismatch", "additional_loc_odno", "close_prices")
    if any(record.get(k) != v or isinstance(record.get(k), bool) for k, v in zero.items()):
        problems.append("T/보유/순투입/시드가 0 이 아닙니다")
    if any(record.get(k) for k in empty):
        problems.append("원장/주문 메타/리버스가 비어 있지 않습니다")
    if record.get("pending_order_intent") or record.get("pending_order_batch"):
        problems.append("주문 fence 가 있습니다")
    if record.get("last_updated") or record.get("last_settlement_id"):
        problems.append("워터마크/정산 id 가 비어 있지 않습니다")
    return problems


def _write_manifest(path, manifest):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)  # 같은 manifest 재사용 금지
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(manifest, f, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())


def _read_manifest(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        for key in ("generation_id", "approval_id", "salt", "snapshot_hash", "started_entry_hash", "symbols"):
            manifest[key]
        return manifest
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise InitBlocked("비공개 초기화 manifest 를 읽을 수 없습니다") from error


def _expected_guard(env):
    """신뢰 설정(env)에서 독립 계산한 기대 가드가 현재 실행 가드와 같아야 합니다."""
    try:
        expected = trusted.expected_guard(env)
    except trusted.TrustedGuardError as error:
        raise InitBlocked(str(error)) from error
    if trusted.record_problems(account_namespace.current_account_guard(), expected):
        raise InitBlocked("현재 실행 계좌 가드가 신뢰 설정과 다릅니다")
    return expected


def _require_kiwoom_demo():
    broker, mode = state._namespace_context()
    if (broker.lower(), mode.lower()) != ("kiwoom", "demo"):
        raise InitBlocked("Kiwoom Demo 에서만 사용할 수 있습니다")


def _restored_snapshot(env, manifest, history, upto_event):
    """새 러너가 복원한 state 가 manifest/공개 커밋먼트와 정확히 같은지 증명합니다."""
    started = history[1]
    if (history[-1]["event"] != upto_event or started["hash"] != manifest["started_entry_hash"]
            or started["generation_id"] != manifest["generation_id"]
            or started["approval_id"] != manifest["approval_id"]):
        raise InitBlocked("원장 이력이 manifest/기대 단계와 다릅니다")
    all_states = state._read_all_states()
    digest = snapshot_hash(all_states)
    if digest != manifest["snapshot_hash"] or ledger_mod.commit(
            manifest["salt"], "snapshot", digest) != started["commitment"]:
        raise InitBlocked("복원된 state 가 초기 스냅샷과 정확히 같지 않습니다")
    if sorted(all_states) != sorted(manifest["symbols"]):
        raise InitBlocked("복원된 state 종목이 manifest 와 다릅니다")
    guard_problems = trusted.state_problems(all_states, _expected_guard(env))
    record_problems = [p for r in all_states.values()
                       for p in initial_record_problems(r, manifest["generation_id"])]
    if guard_problems or record_problems:
        raise InitBlocked("복원된 state 검증 실패: " + "; ".join((guard_problems + record_problems)[:3]))
    return all_states, digest


# ── 전용 쓰기 단계 ───────────────────────────────────────────────
def initialize(env, ledger, manifest_path, symbols, *, now=None):
    """1단계. 승인 소모(INIT_STARTED) 후 T=0 state 를 설치합니다. 주문/브로커 호출 없음."""
    _require_kiwoom_demo()
    namespace = account_namespace.namespace_for("kiwoom", "demo")
    approval = verify_approval(env, namespace=namespace, now=now)
    guard = _expected_guard(env)
    pin = str(env.get(GENESIS_PIN_ENV, "")).strip().lower()
    history = ledger.read(pin)
    if len(history) != 1:
        raise InitBlocked("이 원장은 이미 초기화가 시작/소모되었습니다 (재초기화 없음)")
    genesis = history[0]
    if (approval["genesis_hash"] != pin or approval["ledger_id"] != genesis["ledger_id"]
            or scope_commitment(approval["scope_salt"], guard) != genesis["commitment"]):
        raise InitBlocked("승인이 이 원장/namespace/계좌에 묶여 있지 않습니다")
    if sorted(s.upper() for s in approval["symbols"]) != sorted(s.upper() for s in symbols):
        raise InitBlocked("승인 종목이 설정 종목과 다릅니다")
    if os.path.exists(state._STATE_FILE):
        raise InitBlocked("state 파일이 이미 있습니다 — 새 계좌 초기화만 허용합니다")
    generation_id = approval["generation_id"]
    all_states = {s.upper(): _initial_record(generation_id) for s in symbols}
    digest, salt = snapshot_hash(all_states), secrets.token_hex(32)
    entry = ledger_mod.new_entry(
        ledger_mod.STARTED, genesis, commitment=ledger_mod.commit(salt, "snapshot", digest),
        generation_id=generation_id, approval_id=approval["approval_id"],
    )
    # manifest 를 원장 기록 **전에** 만들어 둡니다: 이후 어디서 죽어도 비공개 증거가 남습니다.
    _write_manifest(manifest_path, {
        "generation_id": generation_id, "approval_id": approval["approval_id"], "salt": salt,
        "snapshot_hash": digest, "started_entry_hash": entry["hash"], "symbols": sorted(all_states),
    })
    ledger.append(entry, pin, history)  # 소모 — 이후 실패해도 환불 없음
    state._write_all_states_atomic(all_states)
    if snapshot_hash(state._read_all_states()) != digest:
        raise InitBlocked("설치된 state 가 기대 스냅샷과 다릅니다")
    return entry


def install(env, ledger, manifest_path):
    """2단계(새 러너). 복원본 해시 증명 후 INSTALLED 기록."""
    _require_kiwoom_demo()
    manifest = _read_manifest(manifest_path)
    pin = str(env.get(GENESIS_PIN_ENV, "")).strip().lower()
    history = ledger.read(pin)
    if len(history) != 2:
        raise InitBlocked("INSTALLED 는 INIT_STARTED 직후에만 기록할 수 있습니다")
    _, digest = _restored_snapshot(env, manifest, history, ledger_mod.STARTED)
    entry = ledger_mod.new_entry(
        ledger_mod.INSTALLED, history[-1], commitment=ledger_mod.commit(manifest["salt"], "installed", digest),
        generation_id=manifest["generation_id"],
    )
    ledger.append(entry, pin, history)
    return entry


def _handoff_proof(env, generation_id, entry_hash) -> str:
    secret = str(env.get("ACCOUNT_FINGERPRINT_SECRET", "")).strip()
    if not secret:
        raise InitBlocked("ACCOUNT_FINGERPRINT_SECRET 가 없습니다")
    return hmac.new(secret.encode("utf-8"), f"{_PROOF_DOMAIN}|{generation_id}|{entry_hash}".encode("utf-8"),
                    hashlib.sha256).hexdigest()


def handoff(env, ledger, manifest_path):
    """3단계(새 러너). 초기 스냅샷을 소모(HANDOFF_CONSUMED)하고 state 를 HANDED_OFF 로 교체."""
    _require_kiwoom_demo()
    manifest = _read_manifest(manifest_path)
    pin = str(env.get(GENESIS_PIN_ENV, "")).strip().lower()
    history = ledger.read(pin)
    if len(history) != 3:
        raise InitBlocked("HANDOFF 는 INSTALLED 직후에만 기록할 수 있습니다")
    all_states, digest = _restored_snapshot(env, manifest, history, ledger_mod.INSTALLED)
    if ledger_mod.commit(manifest["salt"], "installed", digest) != history[-1]["commitment"]:
        raise InitBlocked("INSTALLED 커밋먼트가 복원본과 다릅니다")
    generation_id = manifest["generation_id"]
    entry = ledger_mod.new_entry(
        ledger_mod.HANDOFF, history[-1], commitment=ledger_mod.commit(manifest["salt"], "handoff", digest),
        generation_id=generation_id,
    )
    ledger.append(entry, pin, history)  # 단일 소모 — 이후 실패해도 환불 없음
    for record in all_states.values():
        record["init_generation"] = {
            "generation_id": generation_id, "phase": PHASE_HANDED_OFF, "handoff_entry": entry["hash"],
            "proof": _handoff_proof(env, generation_id, entry["hash"]),
        }
    state._write_all_states_atomic(all_states)
    return entry


# ── 일반 실행 게이트 (읽기 전용) ─────────────────────────────────
def assert_regular_run_state(symbol, loaded_state, *, env=None, ledger=None):
    """정기 DRY/LIVE 가 state 를 쓰기 전에 호출 — 핸드오프된 정당한 state 만 통과."""
    env = os.environ if env is None else env
    symbol = str(symbol).upper()
    if loaded_state.get("_state_unavailable"):
        raise InitBlocked(
            f"{symbol} state 를 확인할 수 없습니다({loaded_state['_state_unavailable']}) — 정기 실행은 state 를 "
            "만들지 않습니다. 수동 초기화/복구 절차를 사용하세요"
        )
    marker = loaded_state.get("init_generation")
    if not isinstance(marker, dict) or marker.get("phase") != PHASE_HANDED_OFF:
        raise InitBlocked(f"{symbol} state 에 핸드오프 완료 표식이 없습니다 (초기 스냅샷/레거시 state 거부)")
    pin = str(env.get(GENESIS_PIN_ENV, "")).strip().lower()
    history = ledger_mod.ReadOnlyLedger(ledger or ledger_mod.get_ledger()).read(pin)
    last = history[-1]
    if len(history) != 4 or last["event"] != ledger_mod.HANDOFF or last["hash"] != marker.get("handoff_entry") \
            or last["generation_id"] != marker.get("generation_id"):
        raise InitBlocked(f"{symbol} state 표식이 원장의 HANDOFF_CONSUMED 와 맞지 않습니다")
    expected = _handoff_proof(env, last["generation_id"], last["hash"])
    if not hmac.compare_digest(expected, str(marker.get("proof", ""))):
        raise InitBlocked(f"{symbol} 핸드오프 표식 증명이 맞지 않습니다")
