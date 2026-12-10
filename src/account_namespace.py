"""NHPlug Demo 계좌 네임스페이스(분리) — 캐시 키·state·Evidence·승인 바인딩.

왜 필요한가
----------
NHPlug 모의투자(demo)는 같은 GitHub Environment(`nhplug-demo`)를 쓰더라도
계좌를 바꿔 끼울 수 있습니다. 기존 캐시 키 `state-nhplug-demo-<run_id>` 는
계좌와 무관하게 같은 접두사를 공유하므로, 다른 계좌에서 만든 state/근거/승인이
그대로 복원·채택될 수 있습니다.

**환경변수(시크릿/Environment) 분리만으로는 부족합니다** — 캐시·artifact 는
워크플로 이름이 아니라 키/이름으로 매칭되고, `.state.json` 안에는 계좌 식별자가
없었기 때문입니다. 그래서 다음 두 가지를 함께 겁니다.

1. **캐시 키에 명시적 비밀 아닌 네임스페이스를 브로커보다 앞에 둡니다.**
   - epoch `2`: `state-v2-nhplug-demo-<run_id>`
   - epoch `3`: `state-v3-nhplug-demo-<run_id>`
   - epoch 는 `NHPLUG_STATE_EPOCH` 로만 정해집니다(config.py 검증). 미설정/빈 값/
     형식 오류면 다른 epoch 로 **조용히 대체하지 않고** fail-closed 로 중단합니다.
   - 기존 키 `state-nhplug-demo-<run_id>` 는 새 restore-keys 에서 **제외**합니다.
     (뒤에 덧붙이면 `state-nhplug-demo-` 접두사가 여전히 매칭되어 옛 캐시가
      복원되므로 "브로커 앞"에 둡니다.)
2. **state/Evidence/plan/approval 항목에 계좌 지문(HMAC) 가드**를 넣습니다.
   - 지문 계산은 `pipeline._broker_identity()` / `pipeline._account_fingerprint()`
     를 **재사용**합니다(재구현 금지).
   - `orders_meta`/워터마크(`last_updated`/`last_processed_ordno`)는 state 레코드
     전체 가드가 일치할 때만 채택됩니다(불일치 시 T·주문 메타·워터마크를 조용히
     물려받지 않음).
   - epoch 는 가드의 `namespace` 에 포함되므로 **다른 epoch + 같은 계좌**도,
     **같은 epoch + 다른 계좌**도 모두 거부됩니다.

병합 vs 활성화
--------------
이 코드를 병합하는 것만으로는 NHPlug Demo 가 활성화되지 않습니다. `NHPLUG_STATE_EPOCH`
가 없으면 코드가 fail-closed 로 막습니다. 활성화는 사용자가 Environment 변수
`NHPLUG_STATE_EPOCH` 를 설정하고 새 자격증명을 승인하는 **별도 절차**입니다.

범위
----
`nhplug/demo` 와 `kiwoom/demo` 에서만 활성화됩니다(Kiwoom 은 `KIWOOM_STATE_EPOCH`).
KIS/Meritz 등 다른 브로커와 NHPlug/Kiwoom real 동작은 바뀌지 않습니다.
"""

from __future__ import annotations

# 브로커/모드 → 기본 네임스페이스. 각 Demo 계좌 전환은 명시적 epoch 로 분리합니다.
_BASE_NAMESPACE_BY_BROKER_MODE = {
    ("kis", "demo"): "kis-demo",
    ("nhplug", "demo"): "nhplug-demo",
    ("kiwoom", "demo"): "kiwoom-demo",
}

# 네임스페이스 브로커별 (epoch 환경변수 이름, config 속성, config 검증기 이름).
_EPOCH_SPEC_BY_BROKER = {
    "kis": ("KIS_STATE_EPOCH", "KIS_STATE_EPOCH", "parse_kis_state_epoch"),
    "nhplug": ("NHPLUG_STATE_EPOCH", "NHPLUG_STATE_EPOCH", "parse_nhplug_state_epoch"),
    "kiwoom": ("KIWOOM_STATE_EPOCH", "KIWOOM_STATE_EPOCH", "parse_kiwoom_state_epoch"),
}

# 캐시 키 접두사 — 네임스페이스가 브로커보다 **앞**에 옵니다.
CACHE_KEY_PREFIX = "state"

GUARD_FIELD = "account_guard"


def _normalize(value) -> str:
    return str(value or "").strip().lower()


def _base_namespace(broker, broker_mode) -> str:
    return _BASE_NAMESPACE_BY_BROKER_MODE.get(
        (_normalize(broker), _normalize(broker_mode)), ""
    )


# 계좌번호가 없어 **명시적 계좌 바인딩 + 지문 비밀값**이 필수인 네임스페이스.
_EXPLICIT_BINDING_BROKER_MODES = {("kiwoom", "demo")}


def requires_explicit_binding(broker, broker_mode) -> bool:
    return (_normalize(broker), _normalize(broker_mode)) in _EXPLICIT_BINDING_BROKER_MODES


def epoch_for(broker, broker_mode):
    """NHPlug/Kiwoom Demo 의 epoch (다른 브로커/real 은 None).

    epoch 가 없거나 형식이 틀리면 **기본값으로 대체하지 않고** 중단합니다.
    config 가 이미 검증하지만, 테스트/재로딩 등으로 config 전역이 비어 있을 수
    있으므로 채택 경로에서도 같은 검증을 다시 겁니다 (fail-closed).
    """
    if not _base_namespace(broker, broker_mode):
        return None
    env_name, attr, parser_name = _EPOCH_SPEC_BY_BROKER[_normalize(broker)]
    try:
        import config
    except Exception as error:  # pragma: no cover - 설정 로드 실패는 fail-closed
        raise RuntimeError(
            f"{env_name} 를 확인할 수 없습니다 — 명시적 state epoch(1~99)가 필요합니다"
        ) from error
    parser = getattr(config, parser_name, None)
    if parser is None:  # pragma: no cover - 구버전 config 와의 혼용 방지
        raise RuntimeError(
            f"{env_name} 검증기를 찾을 수 없습니다 — 명시적 state epoch(1~99)가 필요합니다"
        )
    try:
        return parser(getattr(config, attr, ""))
    except ValueError as error:
        raise RuntimeError(str(error)) from error


def namespace_for(broker, broker_mode) -> str:
    """브로커/모드에 대응하는 네임스페이스 (없으면 "").

    격리 대상 Demo 는 `v<epoch>-<broker>-demo` 형식입니다.
    """
    base = _base_namespace(broker, broker_mode)
    if not base:
        return ""
    return f"v{epoch_for(broker, broker_mode)}-{base}"


def explicit_nhplug_demo_namespace(epoch) -> str:
    """검증 전용(오프라인): 신뢰 경로가 넘긴 epoch 로 NHPlug Demo 네임스페이스를 계산합니다.

    config.py 를 import 하지 않습니다(전략 시드/자격증명이 없는 verify job 용).
    허용 집합은 config.parse_nhplug_state_epoch(`^[1-9][0-9]?$`)와 같고,
    미설정/빈 값/형식 오류는 기본값으로 대체하지 않고 ValueError 로 중단합니다.
    """
    text = "" if epoch is None else str(epoch)
    if not (1 <= len(text) <= 2 and text.isascii() and text.isdigit()) or text[0] == "0":
        raise ValueError(
            "NHPLUG_STATE_EPOCH 가 없거나 형식 오류입니다 — 1~99 의 0 으로 시작하지 않는 "
            "정수여야 합니다"
        )
    return f"v{text}-{_base_namespace('nhplug', 'demo')}"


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

    - 네임스페이스가 있는 경우: `state-v<epoch>-<namespace>-<run_id>`
      (네임스페이스가 브로커보다 앞 → 옛 `state-<broker>-<mode>-` 접두사와 분리)
    - 없으면 기존 형식 그대로: `state-<broker>-<mode>-<run_id>`
    """
    namespace = namespace_for(broker, broker_mode)
    if namespace:
        return f"{CACHE_KEY_PREFIX}-{namespace}-{run_id}"
    return f"state-{_normalize(broker)}-{_normalize(broker_mode)}-{run_id}"


def restore_key_prefixes(broker, broker_mode) -> list[str]:
    """`actions/cache/restore` 의 restore-keys 접두사 목록.

    새 네임스페이스에서는 **설정된 epoch 의 접두사 하나만** 돌려줍니다.
    옛 접두사나 다른 epoch 접두사를 넣으면 계좌/epoch 가 섞이므로 추가하지 않습니다.
    """
    broker = _normalize(broker)
    broker_mode = _normalize(broker_mode)
    namespace = namespace_for(broker, broker_mode)
    if namespace:
        return [f"{CACHE_KEY_PREFIX}-{namespace}-"]
    prefixes = [f"state-{broker}-{broker_mode}-"]
    if broker == "kis" and broker_mode == "real":
        # 단일 브로커 시절 레거시 폴백은 KIS Real 에만 유지 (KIS Demo 는 위 네임스페이스 경로)
        prefixes.append("state-real-")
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
    if not _base_namespace(broker, broker_mode):
        return {}
    from pipeline import _broker_identity  # 지연 import (순환참조 방지)

    identity = _broker_identity() or {}
    return make_guard(broker, broker_mode, identity.get("account_id", ""))


def guard_problems(
    guard, *, broker, broker_mode, expected_account_id=None, expected_namespace=None
) -> list[str]:
    """저장된 가드와 현재 브로커/모드(및 계좌 지문)를 대조해 문제 목록을 반환합니다.

    네임스페이스가 없는 브로커/모드는 **검사하지 않습니다**(기존 동작 불변).
    `expected_account_id` 가 주어지면 계좌 지문까지 정확히 일치해야 합니다.
    주어지지 않으면(예: verify job 에 지문 비밀값이 없음) 지문이 **존재**하는지만
    확인하고, 브로커/모드/네임스페이스 일치는 항상 검사합니다.
    """
    # expected_namespace: 검증 전용 오프라인 경로가 미리 계산해 넘긴 기대값(config 미사용).
    namespace = expected_namespace or namespace_for(broker, broker_mode)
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
