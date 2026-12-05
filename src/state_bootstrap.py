"""첫 초기화(T=0) 부트스트랩 계약 — 캐시 유실이 T=0 권한이 되지 않게 합니다.

문제
----
Actions 캐시는 7일 미사용 시 퇴출되고 miss 가 날 수 있습니다. 기존 "state 없음 +
보유 0 + 이력 0 이면 T=0 LIVE 허용" 규칙은 운영 중 캐시가 사라져도, 브로커 이력이
짧거나 비어 보이면 조용히 사이클을 처음부터 다시 시작할 수 있습니다.

계약 (Kiwoom Demo 에서만 적용 — NHPlug Demo 와 다른 브로커는 기존 동작 그대로)
-------------------------------------------------------------------
1. state 가 없을 때(missing/symbol_missing) LIVE 첫 주문은 **운영자가 서명한
   첫 초기화 승인(grant)** 이 있을 때만 가능합니다. 캐시 miss 단독으로는 불가합니다.
   grant 는 namespace·계좌 지문·종목·만료에 묶인 HMAC 서명 JSON 입니다
   (키: ACCOUNT_FINGERPRINT_SECRET, 도메인 분리 접두사 사용).
2. state 파일이 손상(corrupt)이면 grant 가 있어도 거부합니다 (복구는 REPAIR).
3. grant 는 **캐시와 독립된 내구성 claim 저장소**에서 1회 소모됩니다. claim 은
   원자적 create-if-absent 여야 하며, 첫 주문 **이전에** 기록됩니다. 캐시를 잃어도
   claim 이 남으므로 다른 실행은 같은 grant/종목으로 다시 초기화할 수 없습니다.
4. **소모된 claim 은 같은 run_id 라도 재진입을 허용하지 않습니다.** 재실행·동시
   동일 run 프로세스·지연된 브로커 이력이 주문 중복을 만들 수 있고, 정확한
   트랜잭션/멱등성 증명(내구성 주문 기록)이 이 계약에는 없기 때문입니다. 크래시 후
   복구는 수동(운영자 확인 후 새 grant/claim 정리)으로만 합니다.
5. 운영용(production_backend=True) 내구성·원자적 저장소가 설정되지 않으면 **활성화는 하드
   차단**입니다 (기본 저장소 = BlockedClaimStore, 이 저장소에는 운영 백엔드가 없습니다).
   `FileClaimStore` 는 **테스트/로컬 원자성 모델**일 뿐입니다: O_EXCL 은 같은 호스트의
   프로세스 간 원자성만 제공하고, fsync 가 있어도 러너 소멸·디스크 손실·다중 호스트에
   대한 내구성은 보장하지 않으므로 `crash_durable=False`, `production_backend=False` 로
   표시하며, 명시적 `allow_non_production=True` 없이는 주입할 수 없습니다.
   운영 백엔드 적합성 기준(원자적 create-if-absent, 러너/캐시와 독립한 내구성, 읽기 일관성)은
   docs/kiwoom-demo-state-epoch.md 의 "운영 백엔드 적합성"을 따릅니다.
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
# 부트스트랩 게이트 대상 — NHPlug Demo 는 기존 규칙(보유 0 + 이력 0)을 유지합니다.
_GATED_BROKER_MODES = {("kiwoom", "demo")}


def is_gated(broker, broker_mode) -> bool:
    return (
        str(broker or "").strip().lower(),
        str(broker_mode or "").strip().lower(),
    ) in _GATED_BROKER_MODES


class BootstrapBlocked(RuntimeError):
    """첫 초기화를 허용할 수 없음 (fail-closed)."""


class ClaimExists(Exception):
    """이미 소모된 claim."""

    def __init__(self, record):
        super().__init__("claim exists")
        self.record = record


class BlockedClaimStore:
    """기본 저장소 — 내구성 백엔드가 없으므로 모든 claim 을 거부합니다."""

    production_backend = False
    crash_durable = False
    process_atomic = False

    def create(self, key, record):
        raise BootstrapBlocked(
            "내구성 있는 원자적 claim 저장소가 설정되지 않아 첫 초기화를 차단합니다 — "
            "운영자 백엔드 설정 전에는 활성화할 수 없습니다"
        )

    def read(self, key):
        raise BootstrapBlocked("claim 저장소가 설정되지 않았습니다")


class FileClaimStore:
    """O_CREAT|O_EXCL 기반 **테스트/로컬 원자성 모델** — 운영 백엔드도, 내구 저장소도 아님.

    같은 호스트의 프로세스 간 create-if-absent 원자성만 모델링합니다. 러너/디스크 소멸이나
    다중 호스트에 대한 내구성은 주장하지 않습니다 (스레드 테스트는 프로세스/크래시 내구성의
    증거가 아니며, 프로세스 간 동작은 subprocess 테스트로 따로 확인합니다).
    """

    production_backend = False
    crash_durable = False
    process_atomic = True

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


def set_claim_store(store, *, allow_non_production=False):
    """claim 저장소를 주입합니다 (테스트/향후 백엔드 어댑터).

    production_backend 가 아닌 저장소는 `allow_non_production=True` 를 명시해야 하며,
    운영 코드 경로는 이를 쓰지 않습니다 (기본 = BlockedClaimStore).
    """
    global _store
    if store is None:
        _store = BlockedClaimStore()
        return
    if not getattr(store, "production_backend", False) and not allow_non_production:
        raise BootstrapBlocked(
            "운영 백엔드가 아닌 claim 저장소는 allow_non_production=True 없이 주입할 수 없습니다"
        )
    _store = store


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
    symbol, state_unavailable, *, broker, broker_mode, account_id, run_id, now=None,
    consume=True,
):
    """첫 초기화(T=0 LIVE) 허용 여부를 판정하고 claim 을 소모합니다.

    Kiwoom Demo 가 아니면 기존 동작 그대로 True 를 반환합니다 (아무것도 막지 않음).
    `consume=False` 는 preflight 용 사전 점검으로 claim 을 만들지 않으며, 이미
    소모된 claim 이 있으면 거부합니다. 그 외에는 모든 조건이 맞아야 하며,
    하나라도 어긋나면 BootstrapBlocked 를 올립니다.
    """
    if not is_gated(broker, broker_mode):
        return True
    namespace = account_namespace.namespace_for(broker, broker_mode)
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
    existing = store.read(key)
    if existing is not None:
        raise BootstrapBlocked(
            f"{symbol} 첫 초기화 claim 이 이미 소모되었습니다 — 같은 run 이라도 재진입하지 "
            "않습니다 (주문 중복 방지, 수동 복구 필요). 캐시가 유실되었더라도 자동 "
            "재초기화하지 않습니다"
        )
    if not consume:
        return True
    try:
        store.create(key, record)
    except ClaimExists:
        raise BootstrapBlocked(
            f"{symbol} 첫 초기화 claim 을 다른 프로세스가 먼저 소모했습니다 — 중단합니다"
        ) from None
    return True
