"""KIS Demo 신뢰 가능한 '현재 기대 가드' — 검증 대상(Evidence/스냅샷)과 독립.

Kiwoom 의 `kiwoom_trusted_guard` 와 같은 패턴입니다: 검증기는 Evidence 자체의 가드를 "존재"만 보지 않고,
현재 운영자가 설정한 epoch + 계좌번호 + 지문 비밀값에서 **따로** 계산한 기대값과 정확히 비교합니다.
같은 epoch 에서 계좌 지문이 다른 Evidence 는 거부됩니다.

지문 계약은 `pipeline._broker_identity()` 의 KIS 경로와 같습니다:
`hmac-sha256:` + HMAC-SHA256(key=ACCOUNT_FINGERPRINT_SECRET, msg=KIS_ACCOUNT_NO). (테스트가 대조)
표준 라이브러리와 `kiwoom_trusted_guard` 의 범용 비교 함수만 쓰며 config/pipeline/broker 를 import 하지 않습니다.
계좌번호·비밀값은 출력/저장하지 않습니다.
"""

from __future__ import annotations

import hashlib
import hmac
import re

import kiwoom_trusted_guard as _generic

_EPOCH_RE = re.compile(r"^[1-9][0-9]?$")
BASE = "kis-demo"

TrustedGuardError = _generic.TrustedGuardError
provenance_digest = _generic.provenance_digest
record_problems = _generic.record_problems
state_problems = _generic.state_problems


def expected_guard(env) -> dict:
    """환경변수 매핑에서 기대 가드 {namespace, broker, broker_mode, account_id} 를 만듭니다."""
    epoch = str(env.get("KIS_STATE_EPOCH") or "")
    if not _EPOCH_RE.fullmatch(epoch):
        raise TrustedGuardError("KIS_STATE_EPOCH(1~99 정수)가 없거나 형식이 틀립니다")
    secret = str(env.get("ACCOUNT_FINGERPRINT_SECRET") or "").strip()
    if not secret:
        raise TrustedGuardError("ACCOUNT_FINGERPRINT_SECRET 가 없습니다")
    account_no = str(env.get("KIS_ACCOUNT_NO") or "").strip()
    if not account_no:
        raise TrustedGuardError("KIS_ACCOUNT_NO 가 없습니다")
    digest = hmac.new(
        secret.encode("utf-8"), account_no.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "namespace": f"v{epoch}-{BASE}",
        "broker": "kis",
        "broker_mode": "demo",
        "account_id": "hmac-sha256:" + digest,
    }
