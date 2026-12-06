"""Kiwoom Demo 신뢰 가능한 '현재 기대 가드' — 검증 대상(스냅샷/Evidence)과 독립.

backup/verify/repair 는 state·Evidence 자체의 가드를 "존재"만 보면 안 되고, 현재 운영자가
설정한 epoch + 계좌 바인딩 라벨(+ 지문 비밀값)에서 **따로** 계산한 기대값과 비교해야 합니다.
이 모듈은 표준 라이브러리만 쓰며(config/pipeline import 없음) 워크플로의 시크릿 없는 단계와
`python3` 단독 실행에서도 쓸 수 있습니다. 지문 계산은 `pipeline._account_fingerprint` 의
`binding:<label>` HMAC-SHA256 계약과 같아야 하며 `tests/test_kiwoom_trusted_guard.py` 가
두 구현이 일치하는지 대조합니다.

한계: 라벨은 운영자가 정하는 값이며 실제 브로커 계좌 신원을 증명하지 않습니다(API 호출 없음).
앱키 갱신은 epoch/라벨/지문을 바꾸지 않습니다.
"""

from __future__ import annotations

import hashlib
import hmac
import re

_EPOCH_RE = re.compile(r"^[1-9][0-9]?$")
BASE = "kiwoom-demo"


class TrustedGuardError(RuntimeError):
    """신뢰 가능한 기대 가드를 만들 수 없음 (fail-closed)."""


def expected_guard(env) -> dict:
    """환경변수 매핑에서 기대 가드 {namespace, broker, broker_mode, account_id} 를 만듭니다."""
    epoch = str(env.get("KIWOOM_STATE_EPOCH") or "")
    if not _EPOCH_RE.fullmatch(epoch):
        raise TrustedGuardError("KIWOOM_STATE_EPOCH(1~99 정수)가 없거나 형식이 틀립니다")
    secret = str(env.get("ACCOUNT_FINGERPRINT_SECRET") or "").strip()
    if not secret:
        raise TrustedGuardError("ACCOUNT_FINGERPRINT_SECRET 가 없습니다")
    label = str(env.get("KIWOOM_ACCOUNT_BINDING") or "").strip() or str(
        env.get("BROKER_ACCOUNT_BINDING") or ""
    ).strip()
    if not label:
        raise TrustedGuardError("KIWOOM_ACCOUNT_BINDING(또는 BROKER_ACCOUNT_BINDING)이 없습니다")
    digest = hmac.new(
        secret.encode("utf-8"), f"binding:{label}".encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "namespace": f"v{epoch}-{BASE}",
        "broker": "kiwoom",
        "broker_mode": "demo",
        "account_id": "hmac-sha256:" + digest,
    }


def provenance_digest(guard: dict) -> str:
    """기대 가드의 비밀 아닌 요약 — preview 에 묶어 apply 가 재계산값과 대조합니다."""
    raw = f"{guard['namespace']}|{guard['account_id']}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def record_problems(guard, expected: dict) -> list[str]:
    """저장된 가드가 기대 가드와 **정확히** 같은지 대조 (존재 여부만 보지 않음)."""
    if not isinstance(guard, dict) or not guard:
        return ["account_guard 가 없습니다"]
    problems = []
    for field in ("namespace", "broker", "broker_mode", "account_id"):
        if str(guard.get(field) or "").strip() != expected[field]:
            problems.append(f"account_guard.{field} 가 현재 신뢰 설정과 다릅니다")
    return problems


def state_problems(all_states, expected: dict) -> list[str]:
    """state 파일(종목→레코드) 전체의 가드를 기대값과 대조. 레코드가 없으면 거부."""
    if not isinstance(all_states, dict) or not all_states:
        return ["state 레코드가 없어 계좌 가드를 확인할 수 없습니다"]
    problems = []
    for symbol, record in all_states.items():
        for p in record_problems(record.get("account_guard") if isinstance(record, dict) else None, expected):
            problems.append(f"{symbol}: {p}")
    return problems
