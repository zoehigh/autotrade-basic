"""NHPLUG 공유 토큰 Consumer 인증 (TBK PR #17 v3 계약).

독립 토큰 발급(/oauth2/token)·자동 재발급·전역 토큰 캐시를 사용하지 않습니다.
Issuer가 SFTP에 게시한 v3 공유 상태를 읽기 전용으로 조회해 토큰을 반환합니다.
"""
from broker.base import AuthError
from broker.nhplug.shared_token import (
    LIVE_DOMAIN,
    SharedTokenConsumer,
    TokenSnapshot,
    credential_digest,
    scope_digest,
)

# 자격증명별 Consumer 인스턴스 (로컬 generation fence 공유, 토큰 원문 캐시 없음)
_CONSUMERS: dict[str, SharedTokenConsumer] = {}


def get_consumer(app_key: str, app_secret: str) -> SharedTokenConsumer:
    """동일 자격증명에 대해 단일 Consumer 인스턴스를 반환합니다."""
    key = credential_digest(app_key, app_secret)
    consumer = _CONSUMERS.get(key)
    if consumer is None:
        consumer = SharedTokenConsumer(app_key, app_secret)
        _CONSUMERS[key] = consumer
    return consumer


def get_token_snapshot(
    domain: str,
    app_key: str,
    app_secret: str,
    *,
    consumer: SharedTokenConsumer | None = None,
) -> TokenSnapshot:
    """공유 상태에서 (token, generation, issued_at) 스냅샷을 읽습니다 (발급 없음)."""
    if not app_key or not app_secret:
        raise AuthError(
            "환경변수 NHPLUG_APP_KEY와 NHPLUG_APP_SECRET이 설정되어야 합니다. "
            ".env 파일을 확인해주세요."
        )
    target = consumer or get_consumer(app_key, app_secret)
    return target.get_snapshot()


def get_access_token(
    domain: str,
    app_key: str,
    app_secret: str,
    timeout: tuple[float, float] = (10, 30),
    session=None,
    *,
    consumer: SharedTokenConsumer | None = None,
) -> str:
    """공유 토큰 상태에서 접근 토큰을 반환합니다.

    domain/session 인자는 기존 호출 호환용이며 토큰 발급에 사용되지 않습니다.
    발급·재발급은 전적으로 별도 Issuer가 담당합니다.
    """
    return get_token_snapshot(domain, app_key, app_secret, consumer=consumer).token


def invalidate_token(
    rejected: TokenSnapshot | None,
    app_key: str,
    app_secret: str,
    *,
    block: bool = True,
    consumer: SharedTokenConsumer | None = None,
) -> None:
    """인증 거부에 사용된 generation을 로컬 fence에 기록합니다."""
    target = consumer or get_consumer(app_key, app_secret)
    target.invalidate(rejected, block=block)


def block_quota(
    app_key: str,
    app_secret: str,
    retry_after=None,
    *,
    consumer: SharedTokenConsumer | None = None,
) -> None:
    """IGW42903 발생 시 로컬 APP fence로 후속 요청을 차단합니다 (공유 상태 미게시)."""
    target = consumer or get_consumer(app_key, app_secret)
    target.block_quota(retry_after)
