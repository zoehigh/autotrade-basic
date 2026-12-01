"""NHPlug Demo 계좌 네임스페이스(분리) — 캐시 키·state·Evidence·승인 바인딩.

왜 필요한가
-----------
NHPlug 모의투자(demo)는 같은 GitHub Environment(`nhplug-demo`)를 쓰더라도
계좌를 바꿔 끼울 수 있습니다. 기존 캐시 키 `state-nhplug-demo-<run_id>` 는
계좌와 무관하게 같은 접두사를 공유하므로, 다른 계좌에서 만든 state/근거/승인이
그대로 복원·채택될 수 있습니다.

**환경변수(시크릿/Environment) 분리만으로는 부족합니다** — 캐시·artifact 는
워크플로 이름이 아니라 키/이름으로 매칭되고, `.state.json` 안에는 계좌 식별자가
없었기 때문입니다. 그래서 다음 두 가지를 함께 겁니다.

1. **캐시 키에 명시적 비밀 아닌 네임스페이스를 브로커보다 앞에 둡니다.**
   - 새 키: `state-v2-nhplug-demo-<run_id>`
   - 기존 키 `state-nhplug-demo-<run_id>` 는 새 restore-keys 에서 **제외**합니다.
     (뒤에 덧붙이면 `state-nhplug-demo-` 접두사가 여전히 매칭되어 옛 캐시가
      복원되므로 "브로커 앞"에 둡니다.)
2. **state/Evidence/plan/approval 항목에 계좌 지문(HMAC) 가드**를 넣습니다.
   - 지문 계산은 `pipeline._broker_identity()` / `pipeline._account_fingerprint()`
     를 **재사용**합니다(재구현 금지).
   - `orders_meta`/워터마크(`last_updated`/`last_processed_ordno`)는 state 레코드
     전체 가드가 일치할 때만 채택됩니다(불일치 시 T·주문 메타·워터마크를 조용히
     물려받지 않음).

범위
----
`broker == "nhplug" and broker_mode == "demo"` 에서만 활성화됩니다. 다른 브로커와
NHPlug real LIVE 동작은 바뀌지 않습니다.
"""

from __future__ import annotations

# 브로커/모드 → 네임스페이스. 비밀값이 아니며 로그·캐시 키에 써도 됩니다.
_NAMESPACE_BY_BROKER_MODE = {
    ("nhplug", "demo"): "nhplug-demo",
}

# 캐시 키 접두사 — 네임스페이스가 브로커보다 **앞**에 옵니다.
CACHE_KEY_PREFIX = "state-v2"

GUARD_FIELD = "account_guard"


def _normalize(value) -> str:
    return str(value or "").strip().lower()


def namespace_for(broker, broker_mode) -> str:
    """브로커/모드에 대응하는 네임스페이스 (없으면 "").

    새 네임스페이스를 추가할 때는 여기 표에만 넣습니다. 워크플로/테스트도 같은
    표를 참조해야 키가 어긋나지 않습니다.
    """
    return _NAMESPACE_BY_BROKER_MODE.get(
        (_normalize(broker), _normalize(broker_mode)), ""
    )


def current_namespace() -> str:
    """현재 실행의 네임스페이스 (config.py 기준, 없으면 "")."""
    try:
        import config
    except Exception:  # pragma: no cover - 설정 로드 실패는 네임스페이스 없음으로 처리
        return ""
    return namespace_for(
        getattr(config, "BROKER", ""), getattr(config, "BROKER_MODE", "")
    )


def cache_key_for(broker, broker_mode, run_id) -> str:
    """state 캐시 키.

    - 네임스페이스가 있는 경우: `state-v2-<namespace>-<run_id>`
      (네임스페이스가 브로커보다 앞 → 옛 `state-<broker>-<mode>-` 접두사와 분리)
    - 없으면 기존 형식 그대로: `state-<broker>-<mode>-<run_id>`
    """
    namespace = namespace_for(broker, broker_mode)
    if namespace:
        return f"{CACHE_KEY_PREFIX}-{namespace}-{run_id}"
    return f"state-{_normalize(broker)}-{_normalize(broker_mode)}-{run_id}"


def restore_key_prefixes(broker, broker_mode) -> list[str]:
    """`actions/cache/restore` 의 restore-keys 접두사 목록.

    새 네임스페이스에서는 **옛 `state-nhplug-demo-` 폴백을 넣지 않습니다.**
    (넣으면 새 키로 복원하지 못해도 옛 캐시를 집어와 계좌가 섞입니다.)
    KIS 의 단일 브로커 시절 레거시 폴백은 기존과 동일하게 유지합니다.
    """
    broker = _normalize(broker)
    broker_mode = _normalize(broker_mode)
    namespace = namespace_for(broker, broker_mode)
    if namespace:
        return [f"{CACHE_KEY_PREFIX}-{namespace}-"]
    prefixes = [f"state-{broker}-{broker_mode}-"]
    if broker == "kis":
        prefixes.append(f"state-{broker_mode}-")
    return prefixes


def make_guard(broker, broker_mode, account_id) -> dict:
    """네임스페이스 + 브로커/모드 + HMAC 계좌 지문 가드 (네임스페이스 없으면 {})."""
    namespace = namespace_for(broker, broker_mode)
    if not namespace:
        return {}
    return {
        "namespace": namespace,
        "broker": _normalize(broker),
        "broker_mode": _normalize(broker_mode),
        "account_id": str(account_id or "").strip(),
    }


def current_account_guard() -> dict:
    """현재 실행의 계좌 가드. NHPlug Demo 가 아니면 {}.

    계좌 지문은 `pipeline._broker_identity()` 를 그대로 씁니다 — 여기서 HMAC 을
    다시 구현하면 승인 파일과 state/Evidence 의 지문이 어긋날 수 있습니다.
    """
    try:
        import config
    except Exception:  # pragma: no cover
        return {}
    broker = getattr(config, "BROKER", "")
    broker_mode = getattr(config, "BROKER_MODE", "")
    if not namespace_for(broker, broker_mode):
        return {}
    from pipeline import _broker_identity  # 지연 import (순환참조 방지)

    identity = _broker_identity() or {}
    return make_guard(broker, broker_mode, identity.get("account_id", ""))


def guard_problems(guard, *, broker, broker_mode, expected_account_id=None) -> list[str]:
    """저장된 가드와 현재 브로커/모드(및 계좌 지문)를 대조해 문제 목록을 반환합니다.

    네임스페이스가 없는 브로커/모드는 **검사하지 않습니다**(기존 동작 불변).
    `expected_account_id` 가 주어지면 계좌 지문까지 정확히 일치해야 합니다.
    주어지지 않으면(예: verify job 에 지문 비밀값이 없음) 지문이 **존재**하는지만
    확인하고, 브로커/모드/네임스페이스 일치는 항상 검사합니다.
    """
    namespace = namespace_for(broker, broker_mode)
    if not namespace:
        return []
    if not isinstance(guard, dict) or not guard:
        return [
            "계좌 가드(account_guard)가 없습니다 — 이전(레거시) state/근거/승인은 "
            f"{namespace} 네임스페이스에서 채택하지 않습니다"
        ]
    problems: list[str] = []
    stored_namespace = str(guard.get("namespace") or "").strip()
    if stored_namespace != namespace:
        problems.append(
            f"네임스페이스 불일치: 저장={stored_namespace or '(없음)'}, 기대={namespace}"
        )
    if _normalize(guard.get("broker")) != _normalize(broker):
        problems.append(
            f"브로커 불일치: 저장={guard.get('broker') or '(없음)'}, 기대={broker}"
        )
    if _normalize(guard.get("broker_mode")) != _normalize(broker_mode):
        problems.append(
            f"브로커 모드 불일치: 저장={guard.get('broker_mode') or '(없음)'}, "
            f"기대={broker_mode}"
        )
    stored_account = str(guard.get("account_id") or "").strip()
    if not stored_account:
        problems.append("계좌 가드에 account_id(HMAC 지문)가 없습니다")
    elif expected_account_id is not None and stored_account != str(
        expected_account_id or ""
    ).strip():
        problems.append(
            "계좌 지문 불일치: 저장/승인 파일의 계좌와 현재 계좌가 다릅니다"
        )
    return problems


def guard_problems_adopt(guard, *, broker, broker_mode, expected_account_id) -> list[str]:
    """**실제 채택 경로** 전용 대조 — 현재 계좌 지문이 없으면 fail-closed.

    `guard_problems` 는 계좌 지문 비밀값이 없는 오프라인 검증(예: verify job)에서
    "지문이 존재하는지"만 확인하도록 `expected_account_id=None` 을 허용합니다.
    그러나 state/Evidence/승인을 실제로 채택·실행하는 경로에서 현재 지문을
    계산할 수 없다면, 다른 계좌의 유효한 가드(지문 존재)를 그대로 받아들이는
    fail-open 이 됩니다. 그래서 채택 경로는 이 함수를 써서 현재 지문 누락 시
    무조건 거부합니다 (오프라인 존재 검사와 분리).
    """
    namespace = namespace_for(broker, broker_mode)
    if not namespace:
        return []
    expected = str(expected_account_id or "").strip()
    if not expected:
        return [
            "현재 계좌 지문(account_id)을 확인할 수 없습니다 — "
            f"{namespace} 네임스페이스의 state/근거/승인은 채택하지 않습니다"
        ]
    return guard_problems(
        guard,
        broker=broker,
        broker_mode=broker_mode,
        expected_account_id=expected,
    )


def guard_matches(guard, *, broker, broker_mode, expected_account_id=None) -> bool:
    return not guard_problems(
        guard,
        broker=broker,
        broker_mode=broker_mode,
        expected_account_id=expected_account_id,
    )
