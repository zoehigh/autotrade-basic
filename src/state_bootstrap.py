"""첫 초기화(T=0) 부트스트랩 계약 — 캐시 유실이 T=0 권한이 되지 않게 합니다.

문제
----
Actions 캐시는 7일 미사용 시 퇴출되고 miss 가 날 수 있습니다. 기존 "state 없음 +
보유 0 + 이력 0 이면 T=0 LIVE 허용" 규칙은 운영 중 캐시가 사라져도, 브로커 이력이
짧거나 비어 보이면 조용히 사이클을 처음부터 다시 시작할 수 있습니다.

계약 (네임스페이스가 있는 브로커/모드 = NHPlug/Kiwoom Demo 에서만 적용)
-------------------------------------------------------------------
1. state 가 없을 때(missing/symbol_missing) LIVE 첫 주문은 **운영자가 서명한
   첫 초기화 승인(grant)** 이 있을 때만 가능합니다. 캐시 miss 단독으로는 불가합니다.
   grant 는 namespace·계좌 지문·종목·만료에 묶인 HMAC 서명 JSON 입니다
   (키: ACCOUNT_FINGERPRINT_SECRET, 도메인 분리 접두사 사용).
2. state 파일이 손상(corrupt)이면 grant 가 있어도 거부합니다 (복구는 REPAIR).
3. grant 는 **캐시와 독립된 내구성 claim 저장소**에서 1회 소모됩니다. claim 은
   원자적 create-if-absent 여야 하며, 첫 주문 **이전에** 기록됩니다. 캐시를 잃어도
   claim 이 남으므로 다른 실행은 같은 grant/종목으로 다시 초기화할 수 없습니다.
4. 같은 run_id 의 재시도(크래시 후 재실행)만 이어서 허용하며, 이때도 호출부의
   보유 0 + 이력 0 확인은 그대로 유지됩니다.
5. 내구성 있는 원자적 저장소가 설정되지 않으면 **활성화는 하드 차단**입니다
   (기본 저장소 = BlockedClaimStore). 파일/메모리 저장소는 테스트·로컬 전용이며
   운영 백엔드로 취급하지 않습니다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from datetime import datetime, timezone

import account_namespace

GRANT_ENV = "BOOTSTRAP_GRANT"
_GRANT_DOMAIN = b"autotrade-bootstrap-grant-v1|"
UNAVAILABLE_STATES = {"missing", "symbol_missing"}


class BootstrapBlocked(RuntimeError):
    """첫 초기화를 허용할 수 없음 (fail-closed)."""


class ClaimExists(Exception):
    """이미 소모된 claim."""

    def __init__(self, record):
        super().__init__("claim exists")
        self.record = record


class BlockedClaimStore:
    """기본 저장소 — 내구성 백엔드가 없으므로 모든 claim 을 거부합니다."""

    durable = False

    def create(self, key, record):
        raise BootstrapBlocked(
            "내구성 있는 원자적 claim 저장소가 설정되지 않아 첫 초기화를 차단합니다 — "
            "운영자 백엔드 설정 전에는 활성화할 수 없습니다"
        )

    def read(self, key):
        raise BootstrapBlocked("claim 저장소가 설정되지 않았습니다")


class FileClaimStore:
    """O_CREAT|O_EXCL + fsync 기반 로컬 저장소 — 테스트/로컬 전용(운영 백엔드 아님)."""

    durable = True

    def __init__(self, directory):
        self.directory = str(directory)

    def _path(self, key):
        name = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return os.path.join(self.directory, name + ".claim.json")

    def create(self, key, record):
        os.makedirs(self.directory, exist_ok=True)
        path = self._path(key)
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise ClaimExists(self.read(key)) from None
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(record, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())

    def read(self, key):
        try:
            with open(self._path(key), "r", encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as error:
            raise BootstrapBlocked(f"claim 을 읽을 수 없습니다: {error}") from error


_store = BlockedClaimStore()


def set_claim_store(store):
    """claim 저장소를 주입합니다 (테스트/향후 백엔드 어댑터)."""
    global _store
    _store = store if store is not None else BlockedClaimStore()


def get_claim_store():
    return _store


def _secret() -> bytes:
    value = os.getenv("ACCOUNT_FINGERPRINT_SECRET", "").strip()
    if not value:
        raise BootstrapBlocked("ACCOUNT_FINGERPRINT_SECRET 가 없어 grant 를 검증할 수 없습니다")
    return value.encode("utf-8")


def _canonical(payload: dict) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_grant(payload: dict) -> str:
    """운영자 도구/테스트용 grant 서명 — `{"payload":…, "sig":…}` JSON 문자열."""
    sig = hmac.new(_secret(), _GRANT_DOMAIN + _canonical(payload), hashlib.sha256).hexdigest()
    return json.dumps({"payload": payload, "sig": sig}, sort_keys=True)


def _parse_grant(raw: str) -> dict:
    try:
        wrapper = json.loads(raw)
        payload, sig = wrapper["payload"], str(wrapper["sig"])
    except (ValueError, KeyError, TypeError) as error:
        raise BootstrapBlocked("부트스트랩 grant 형식 오류") from error
    expected = hmac.new(_secret(), _GRANT_DOMAIN + _canonical(payload), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise BootstrapBlocked("부트스트랩 grant 서명 불일치")
    return payload


def _now():
    return datetime.now(timezone.utc)


def authorize_first_initialization(
    symbol, state_unavailable, *, broker, broker_mode, account_id, run_id, now=None
):
    """첫 초기화(T=0 LIVE) 허용 여부를 판정하고 claim 을 소모합니다.

    네임스페이스가 없는 브로커/모드는 기존 동작 그대로 True 를 반환합니다
    (이 함수는 아무것도 막지 않음). 그 외에는 모든 조건이 맞아야 하며,
    하나라도 어긋나면 BootstrapBlocked 를 올립니다.
    """
    namespace = account_namespace.namespace_for(broker, broker_mode)
    if not namespace:
        return True
    symbol = str(symbol).upper()
    if state_unavailable not in UNAVAILABLE_STATES:
        raise BootstrapBlocked(
            f"{symbol} state 상태 '{state_unavailable}' 는 자동 초기화 대상이 아닙니다 — "
            "손상/불일치는 REPAIR 로 복구하세요 (T=0 자동 재시작 금지)"
        )
    account_id = str(account_id or "").strip()
    run_id = str(run_id or "").strip()
    if not account_id or not run_id:
        raise BootstrapBlocked(f"{symbol} 계좌 지문/run_id 가 없어 첫 초기화를 허용하지 않습니다")
    raw = os.getenv(GRANT_ENV, "").strip()
    if not raw:
        raise BootstrapBlocked(
            f"{symbol} state 가 없지만 첫 초기화 승인(grant)이 없습니다 — 캐시 miss 만으로 "
            "T=0 을 시작하지 않습니다"
        )
    grant = _parse_grant(raw)
    if grant.get("namespace") != namespace:
        raise BootstrapBlocked("grant namespace 불일치")
    if grant.get("account_id") != account_id:
        raise BootstrapBlocked("grant 계좌 지문 불일치")
    if symbol not in [str(s).upper() for s in grant.get("symbols", [])]:
        raise BootstrapBlocked(f"grant 에 {symbol} 이 포함되어 있지 않습니다")
    grant_id = str(grant.get("grant_id") or "").strip()
    try:
        expires = datetime.fromisoformat(str(grant.get("expires_at_utc")))
        if expires.tzinfo is None:
            raise ValueError
    except ValueError as error:
        raise BootstrapBlocked("grant 만료 시각 형식 오류") from error
    if not grant_id or (now or _now()) >= expires:
        raise BootstrapBlocked("grant 가 없거나 만료되었습니다")

    key = f"{namespace}/{account_id}/{symbol}"
    record = {"grant_id": grant_id, "run_id": run_id, "symbol": symbol, "namespace": namespace}
    store = get_claim_store()
    try:
        store.create(key, record)
        return True
    except ClaimExists as existing:
        prior = existing.record or {}
        if prior.get("grant_id") == grant_id and prior.get("run_id") == run_id:
            return True  # 같은 run 의 재시도 — 호출부 보유/이력 0 확인이 계속 적용됩니다
        raise BootstrapBlocked(
            f"{symbol} 첫 초기화 claim 이 이미 소모되었습니다 (다른 run/grant) — "
            "캐시가 유실되었더라도 자동 재초기화하지 않습니다"
        ) from None
