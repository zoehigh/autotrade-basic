"""
NHPLUG OAuth2 인증 — 접근 토큰 발급/캐싱과 lifecycle 발급 예산.

NH투자증권 나무 API 인증 방식:
- Endpoint: POST {domain}/oauth2/token
- Content-Type: application/x-www-form-urlencoded (form-data)
- Parameters: appkey, appsecretkey, grant_type=client_credentials, scope=oob
- 토큰 유효기간: 24시간 (86400초)
- 호출 시 헤더: Authorization: Bearer {token}, x-client-id, x-client-secret

발급 안전 규칙 (PR B, IGW40043 복구):
- **broker lifecycle(=NHPlugBroker 인스턴스 하나) 전체에서 토큰 발급 POST 는 최대 2회**입니다.
  최초 발급 1회 + 조회 전용 복구 발급 1회. 실패·타임아웃·연결 오류도 **보낸 것으로** 셉니다
  (서버가 요청을 받았을 수 있음). 예산은 네트워크 전송 **전에** 차감합니다.
- 발급 POST 는 재시도하지 않습니다 (타임아웃 재시도·리다이렉트 추종 없음).
- 발급 실패나 복구 실패가 한 번이라도 나면 lifecycle 이 **영구 실패(sticky latch)** 로 닫혀
  같은 인스턴스의 다음 종목/페이지/호출은 토큰을 재사용하지도, 새로 발급하지도 않습니다.
  같은 프로세스에서 같은 자격증명으로 새 lifecycle 을 자동으로 만들어도 발급되지 않습니다.
  새 lifecycle 은 별도 실행(dispatch)으로만 시작합니다.
- 토큰 캐시는 **자격증명 identity(HMAC 지문) + 인증 endpoint** 별로 분리합니다. 다른
  자격증명/도메인 사이에서 토큰을 재사용하지 않습니다. 원문 키·시크릿·토큰은 캐시 키,
  로그, 예외, 디스크 어디에도 남기지 않습니다 (캐시는 메모리 전용).
- 무효화는 identity + 거부된 토큰의 세대(generation)가 **지금 캐시와 같을 때만** 합니다.
  늦게 도착한 거부 응답이 그 사이 새로 발급된 토큰을 지우지 못하게 하기 위함입니다.
- 발급/캐시 갱신은 프로세스 내부 lock 으로 직렬화합니다. 이 lock 은 **같은 프로세스 안에서만**
  유효합니다. 러너·프로세스 사이 직렬화는 GitHub Actions concurrency 그룹(trade-nhplug-auth)이
  담당하며, 그것도 **같은 저장소 안에서만** 유효합니다 (다른 저장소/프로젝트와는 공유 안 됨).
- 시간 기반 cooldown 은 두지 않습니다 (NH 공식 수치 미확인, 승인된 정책 = 없음).
"""
import hashlib
import hmac
import itertools
import secrets
import threading
import time
from dataclasses import dataclass, field

import certifi
import requests

from broker.base import AuthError

# 토큰 발급은 항상 운영 도메인에서만 성공합니다.
# 모의투자 서버(moapi.nhplug.com)는 토큰 발급을 지원하지 않아 403을 반환하므로,
# 전달받은 domain이 모의투자 도메인이면 운영 도메인으로 교체합니다.
LIVE_DOMAIN = "https://api.nhplug.com:8443"
_AUTH_TOKEN_PATH = "/oauth2/token"

# lifecycle 당 토큰 발급 POST 상한 (최초 1 + 복구 1). 실패·타임아웃 포함.
MAX_TOKEN_POSTS_PER_LIFECYCLE = 2

# 만료 60초 전부터는 캐시 토큰을 쓰지 않습니다.
_EXPIRY_MARGIN_SECONDS = 60
_DEFAULT_EXPIRES_IN = 86400

# identity 지문용 프로세스 비밀 키 — 원문 키/시크릿 대신 HMAC 지문만 캐시 키로 씁니다.
_IDENTITY_KEY = secrets.token_bytes(32)

# 프로세스 내부 공유 상태 (모두 _LOCK 아래에서만 읽고 씁니다).
_LOCK = threading.Lock()
_TOKEN_CACHE: dict = {}             # identity -> _CacheEntry
_FAILED_IDENTITIES: set = set()     # 같은 프로세스에서 인증 lifecycle 이 실패한 identity
_GENERATION = itertools.count(1)


class NHPlugAuthLifecycleError(AuthError):
    """인증 lifecycle 이 fail-closed 로 닫혔습니다 — 같은 lifecycle 에서 추가 발급·재시도 금지."""


@dataclass(frozen=True)
class TokenRef:
    """캐시 토큰 한 세대를 가리키는 참조. repr 에 토큰 원문을 넣지 않습니다."""

    token: str = field(repr=False)
    generation: int
    identity: tuple = field(repr=False)


@dataclass
class _CacheEntry:
    token: str = field(repr=False)
    expires_at: float
    generation: int


def auth_endpoint(domain: str) -> str:
    """토큰 발급에 실제로 쓰는 endpoint — moapi(모의) 도메인은 운영 도메인으로 바꿉니다."""
    base = str(domain or "").strip().rstrip("/")
    if not base or "moapi" in base:
        base = LIVE_DOMAIN
    return base + _AUTH_TOKEN_PATH


def token_identity(domain: str, app_key: str, app_secret: str) -> tuple:
    """캐시 identity = (브로커, 인증 endpoint, 자격증명 HMAC 지문). 원문 비저장."""
    key = str(app_key or "")
    secret = str(app_secret or "")
    material = f"{len(key)}:{key}|{len(secret)}:{secret}".encode("utf-8")
    digest = hmac.new(_IDENTITY_KEY, material, hashlib.sha256).hexdigest()
    return ("nhplug", auth_endpoint(domain), digest)


def _sanitized(value, known_secrets=(), limit: int = 160) -> str:
    """발급 오류 응답 필드를 공개 로그 규칙으로 정제합니다 (adapter 의 마스킹 재사용).

    서버가 요청한 키/시크릿 원문을 그대로 되돌려 보내도 패턴 마스킹은 알아보지 못하므로,
    이번 요청에 쓴 값(known_secrets)은 마스킹 전에 정확히 일치하는 부분을 먼저 지웁니다.
    """
    from broker.nhplug.adapter import _safe_error_text, _sanitize_error_text  # 순환 import 방지
    text = _safe_error_text(value)
    for secret in known_secrets:
        if secret:
            text = text.replace(str(secret), "***")
    return _sanitize_error_text(text, limit=limit)


def _post_token_once(endpoint, app_key, app_secret, timeout, session) -> tuple[str, int]:
    """토큰 발급 POST 를 **정확히 한 번** 보냅니다 (재시도·리다이렉트 추종 없음).

    Returns: (access_token, expires_in 초)
    Raises: AuthError — 원문 URL/토큰/키는 메시지에 넣지 않습니다.
    """
    data = {
        "appkey": app_key,
        "appsecretkey": app_secret,
        "grant_type": "client_credentials",
        "scope": "oob",
    }
    http = session.post if session is not None else requests.post
    try:
        response = http(
            endpoint,
            verify=certifi.where(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=data,
            timeout=timeout,
            allow_redirects=False,
        )
    except requests.exceptions.RequestException as error:
        # 원 예외 문자열에는 URL/토큰이 섞일 수 있으므로 타입명만 남깁니다 (체인 비노출).
        raise AuthError(
            "NHPLUG 토큰 발급 실패 (네트워크, "
            f"{type(error).__name__}) — 재시도하지 않습니다. 연결/응답 상태를 확인하세요."
        ) from None

    status = getattr(response, "status_code", None)
    if status in (401, 403):
        raise AuthError(
            f"NHPLUG 클라이언트 인증 실패 ({status}): "
            "appkey 또는 appsecretkey가 잘못되었거나 허용되지 않은 IP입니다."
        )
    if not isinstance(status, int) or not 200 <= status < 300:
        raise AuthError(f"NHPLUG 토큰 발급 실패 (status={status}) — 재시도하지 않습니다.")
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise AuthError("NHPLUG 토큰 발급 응답 파싱 실패 — 원문 응답은 로그에 남기지 않습니다.")

    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        known = (app_key, app_secret)
        error = _sanitized(body.get("error"), known, limit=64) or "unknown"
        desc = _sanitized(body.get("error_description"), known) or "알 수 없는 오류"
        raise AuthError(f"토큰 발급 실패 [{error}]: {desc}")
    try:
        expires_in = int(body.get("expires_in", _DEFAULT_EXPIRES_IN))
    except (TypeError, ValueError):
        raise AuthError("NHPLUG 토큰 발급 응답의 expires_in 형식 오류") from None
    return token, expires_in


def _valid_entry_locked(identity, now):
    entry = _TOKEN_CACHE.get(identity)
    if entry is not None and now < entry.expires_at - _EXPIRY_MARGIN_SECONDS:
        return entry
    return None


def _invalidate_locked(rejected: TokenRef) -> bool:
    """거부된 토큰이 **지금도** 캐시의 현재 세대일 때만 지웁니다."""
    entry = _TOKEN_CACHE.get(rejected.identity)
    if (
        entry is not None
        and entry.generation == rejected.generation
        and hmac.compare_digest(entry.token, rejected.token)
    ):
        del _TOKEN_CACHE[rejected.identity]
        return True
    return False


def invalidate_token(rejected: TokenRef) -> bool:
    """조건부 무효화 — identity·세대·토큰이 모두 일치할 때만 캐시를 지웁니다."""
    with _LOCK:
        return _invalidate_locked(rejected)


def _reset_for_tests():
    """테스트에서 프로세스 캐시·실패 기록을 초기화합니다 (운영 코드는 호출하지 않음)."""
    with _LOCK:
        _TOKEN_CACHE.clear()
        _FAILED_IDENTITIES.clear()


class NHPlugTokenLifecycle:
    """broker lifecycle 하나의 토큰 발급 예산과 fail-closed 상태를 관리합니다.

    - current(): 캐시 토큰(같은 identity) 또는 최초 발급 1회
    - recover(rejected): IGW40043 을 받은 **조회 전용** 경로에서만 호출 — 복구 발급 최대 1회
    - fail(reason): lifecycle 을 영구 실패로 닫습니다 (sticky)
    """

    def __init__(
        self,
        domain: str,
        app_key: str,
        app_secret: str,
        timeout: tuple[float, float] = (10, 30),
        session=None,
        max_posts: int = MAX_TOKEN_POSTS_PER_LIFECYCLE,
    ):
        self._endpoint = auth_endpoint(domain)
        self._app_key = app_key
        self._app_secret = app_secret
        self._timeout = timeout
        self._session = session
        self._max_posts = min(int(max_posts), MAX_TOKEN_POSTS_PER_LIFECYCLE)
        self.identity = token_identity(domain, app_key, app_secret)
        self._post_attempts = 0
        self._initial_used = False
        self._recovery_used = False
        self._failed_reason = ""

    # ── 관측용 (토큰·비밀값 없음) ──────────────────────────────────────
    @property
    def post_attempts(self) -> int:
        return self._post_attempts

    @property
    def recovery_used(self) -> bool:
        return self._recovery_used

    @property
    def failed(self) -> bool:
        return bool(self._failed_reason)

    # ── 내부 ───────────────────────────────────────────────────────────
    def _raise_if_failed_locked(self):
        if self._failed_reason:
            raise NHPlugAuthLifecycleError(
                f"NHPLUG 인증 lifecycle 이 이미 실패로 닫혔습니다 ({self._failed_reason}) "
                "— 같은 실행에서 토큰 재사용·추가 발급을 하지 않습니다. 새 실행으로만 재개하세요."
            )
        if self.identity in _FAILED_IDENTITIES:
            self._failed_reason = "같은 프로세스의 이전 인증 lifecycle 실패"
            raise NHPlugAuthLifecycleError(
                "NHPLUG 인증 lifecycle 이 같은 프로세스에서 이미 실패했습니다 "
                "— 새 lifecycle 을 자동으로 만들지 않습니다. 새 실행으로만 재개하세요."
            )

    def _fail_locked(self, reason: str, rejected: TokenRef | None = None):
        self._failed_reason = reason
        _FAILED_IDENTITIES.add(self.identity)
        if rejected is not None:
            _invalidate_locked(rejected)

    def _issue_locked(self, kind: str) -> TokenRef:
        if self._post_attempts >= self._max_posts:
            self._fail_locked(f"발급 예산 소진 ({self._post_attempts}/{self._max_posts})")
            self._raise_if_failed_locked()
        # 네트워크 전송 전에 차감합니다 — 타임아웃이어도 서버가 받았을 수 있습니다.
        self._post_attempts += 1
        attempt = self._post_attempts
        try:
            token, expires_in = _post_token_once(
                self._endpoint, self._app_key, self._app_secret, self._timeout, self._session
            )
        except AuthError as error:
            self._fail_locked(f"{kind} 발급 실패")
            raise NHPlugAuthLifecycleError(
                f"{error} [{kind} 발급, POST {attempt}/{self._max_posts}] "
                "— 인증 lifecycle 을 닫습니다 (추가 발급·재시도 없음)."
            ) from None
        except Exception as error:  # noqa: BLE001 - 알 수 없는 오류도 원문 없이 fail-closed
            self._fail_locked(f"{kind} 발급 실패")
            raise NHPlugAuthLifecycleError(
                f"NHPLUG 토큰 발급 실패 ({type(error).__name__}) [{kind} 발급, "
                f"POST {attempt}/{self._max_posts}] — 인증 lifecycle 을 닫습니다."
            ) from None
        generation = next(_GENERATION)
        _TOKEN_CACHE[self.identity] = _CacheEntry(
            token=token, expires_at=time.time() + expires_in, generation=generation
        )
        print(f"[NHPLUG 인증] 토큰 발급 성공 ({kind}, POST {attempt}/{self._max_posts})")
        return TokenRef(token=token, generation=generation, identity=self.identity)

    # ── 공개 ───────────────────────────────────────────────────────────
    def current(self) -> TokenRef:
        """현재 토큰을 돌려줍니다 — 같은 identity 의 유효한 캐시가 없으면 최초 발급(최대 1회)."""
        if not self._app_key or not self._app_secret:
            raise AuthError(
                "환경변수 NHPLUG_APP_KEY와 NHPLUG_APP_SECRET이 설정되어야 합니다. "
                ".env 파일을 확인해주세요."
            )
        with _LOCK:
            self._raise_if_failed_locked()
            entry = _valid_entry_locked(self.identity, time.time())
            if entry is not None:
                return TokenRef(entry.token, entry.generation, self.identity)
            if self._initial_used:
                # 최초 발급은 lifecycle 당 1회 — 만료/무효화 뒤 자동 재발급하지 않습니다.
                self._fail_locked("최초 발급 이후 유효한 토큰 없음")
                self._raise_if_failed_locked()
            self._initial_used = True
            return self._issue_locked("최초")

    def ref_for(self, token: str) -> TokenRef | None:
        """token 이 지금 캐시된 세대와 같으면 그 참조를, 아니면 None 을 돌려줍니다."""
        with _LOCK:
            entry = _TOKEN_CACHE.get(self.identity)
            if entry is not None and isinstance(token, str) and hmac.compare_digest(entry.token, token):
                return TokenRef(entry.token, entry.generation, self.identity)
        return None

    def recover(self, rejected: TokenRef) -> TokenRef:
        """IGW40043(토큰 거부) 뒤 **조회 전용** 복구 — 새 토큰을 돌려줍니다.

        - 그 사이 다른 호출이 이미 더 새 세대를 만들었으면 발급 없이 그 토큰을 씁니다.
        - 아니면 거부된 세대만 조건부 무효화하고 복구 발급을 최대 1회 합니다.
        - 이미 복구를 썼거나 예산이 없으면 lifecycle 을 닫고 NHPlugAuthLifecycleError.
        """
        with _LOCK:
            self._raise_if_failed_locked()
            if rejected.identity != self.identity:
                self._fail_locked("다른 identity 의 토큰 거부")
                self._raise_if_failed_locked()
            entry = _valid_entry_locked(self.identity, time.time())
            if entry is not None and entry.generation != rejected.generation:
                return TokenRef(entry.token, entry.generation, self.identity)
            if self._recovery_used:
                self._fail_locked("복구 후 다시 토큰 거부(IGW40043)", rejected)
                self._raise_if_failed_locked()
            self._recovery_used = True
            _invalidate_locked(rejected)
            return self._issue_locked("복구")

    def fail(self, reason: str, rejected: TokenRef | None = None):
        """lifecycle 을 영구 실패로 닫습니다 (거부 토큰은 조건부 무효화)."""
        with _LOCK:
            self._fail_locked(reason, rejected)
