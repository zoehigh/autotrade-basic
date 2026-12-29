"""NHPlug 공유 토큰 Consumer (TBK PR #17 v3 계약 재사용).

독립 토큰 발급·자동 재발급·전역 토큰 캐시를 사용하지 않습니다.
Issuer가 SFTP에 게시한 v3 공유 상태를 읽기 전용 Reader(`nh-token-reader-nhplug`)로
조회하고, generation/만료/pending/quota/credential 불일치를 로컬 fence와 함께 차단합니다.
"""
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from broker.base import AuthError

# TBK PR #17 HEAD(82ec25b) 계약과 동일한 상수/다이제스트 공식
LIVE_DOMAIN = "https://api.nhplug.com:8443"
_SCOPE = "oob"
_EXPIRY_MARGIN = 60
_FAILURE_COOLDOWN = 900
MAX_BYTES = 65536
FIELDS = {
    "version", "credential", "token", "generation", "exp", "invalid",
    "issue_not_before", "blocked_until", "issuance_status", "issuance_attempted_at",
}
HEX = re.compile(r"[0-9a-f]{64}\Z")
GEN = re.compile(r"[0-9a-f]{32}\Z")
READER_USER = "nh-token-reader-nhplug"


class SharedStateError(RuntimeError):
    """공유 상태 계약/전송 오류 (원문·비밀값 미포함)."""


def scope_digest(app_key: str, auth_url: str = LIVE_DOMAIN) -> str:
    """TBK Issuer와 동일한 발급 범위 다이제스트."""
    scope_key = json.dumps([app_key, auth_url, _SCOPE], separators=(",", ":"))
    return hashlib.sha256(scope_key.encode()).hexdigest()


def credential_digest(app_key: str, app_secret: str) -> str:
    """TBK Issuer와 동일한 자격증명 다이제스트 (secret 원문 미저장)."""
    return hashlib.sha256(
        json.dumps([app_key, app_secret], separators=(",", ":")).encode()
    ).hexdigest()


def _number(value) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def validate(state, credential: str) -> dict:
    if (not isinstance(state, dict) or set(state) != FIELDS
            or type(state["version"]) is not int or state["version"] != 3
            or not isinstance(credential, str) or not HEX.fullmatch(credential)
            or state["credential"] != credential
            or type(state["invalid"]) is not bool):
        raise SharedStateError("NH shared state contract mismatch")
    for key in ("exp", "issue_not_before", "blocked_until", "issuance_attempted_at"):
        if not _number(state[key]):
            raise SharedStateError("NH shared state time invalid")
    status = state["issuance_status"]
    if status not in ("ready", "pending") or (
        status == "pending" and (not state["invalid"] or state["issuance_attempted_at"] <= 0)
    ):
        raise SharedStateError("NH issuance status invalid")
    token, generation = state["token"], state["generation"]
    if token is None:
        if generation is not None or not state["invalid"] or state["exp"] != 0:
            raise SharedStateError("NH empty state invalid")
    elif (not isinstance(token, str) or not token or not token.isascii()
          or any(ord(c) < 33 or ord(c) > 126 for c in token)
          or not isinstance(generation, str) or not GEN.fullmatch(generation)
          or state["exp"] <= 0):
        raise SharedStateError("NH token state invalid")
    return state


def decode(raw: bytes, credential: str) -> dict:
    if len(raw) > MAX_BYTES:
        raise SharedStateError("NH shared state too large")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise SharedStateError("NH duplicate state field")
            result[key] = value
        return result

    try:
        state = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, UnicodeError, RecursionError):
        raise SharedStateError("NH shared state malformed") from None
    return validate(state, credential)


class ConsumerStateStore:
    """SFTP 읽기 전용 공유 상태 저장소 — 발급·쓰기·삭제 기능 없음."""

    def __init__(self, *, host, port, user, key, known_hosts,
                 scope, credential, runner=subprocess.run):
        if not HEX.fullmatch(scope) or not HEX.fullmatch(credential):
            raise SharedStateError("NH consumer store configuration invalid")
        if user != READER_USER:
            raise SharedStateError("NH consumer reader role mismatch")
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", str(host))
                or type(port) is not int or not 1 <= port <= 65535):
            raise SharedStateError("NH consumer store endpoint invalid")
        self.credential = credential
        self.remote = "/data/token-v3-" + scope + ".json"
        self.argv = [
            "sftp", "-q", "-F", "/dev/null", "-b", "-", "-P", str(port),
            "-i", str(Path(key).absolute()),
            "-oBatchMode=yes", "-oPasswordAuthentication=no",
            "-oKbdInteractiveAuthentication=no", "-oClearAllForwardings=yes",
            "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes",
            "-oUserKnownHostsFile=" + str(Path(known_hosts).absolute()),
            "-oGlobalKnownHostsFile=/dev/null", "-oHostKeyAlgorithms=ssh-ed25519",
            "-oConnectTimeout=10", "-oConnectionAttempts=1",
            user + "@" + host,
        ]
        self._runner = runner

    def read_raw(self) -> bytes:
        """SFTP에서 공유 상태 원문을 읽기 전용으로 가져옵니다 (검증/파싱 없음)."""
        with tempfile.TemporaryDirectory() as d:
            try:
                result = self._runner(
                    self.argv, input=f"get {self.remote} state.json\n".encode(),
                    cwd=d, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=30, check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                raise SharedStateError("NH SFTP result unconfirmed") from None
            if result.returncode != 0:
                raise SharedStateError("NH SFTP failed")
            try:
                with open(Path(d) / "state.json", "rb") as f:
                    return f.read(MAX_BYTES + 1)
            except OSError:
                raise SharedStateError("NH shared state unavailable") from None

    def read(self) -> dict:
        return decode(self.read_raw(), self.credential)


@dataclass(frozen=True)
class TokenSnapshot:
    token: str = field(repr=False)
    generation: str
    issued_at: float = 0


class SharedTokenConsumer:
    """공유 상태 읽기 + generation/만료/quota 로컬 fence (발급 없음)."""

    def __init__(self, app_key: str, app_secret: str, *, store=None,
                 config_root: str | None = None, clock=time.time):
        self.app_key = str(app_key or "").strip()
        self.app_secret = str(app_secret or "").strip()
        self._scope = scope_digest(self.app_key)
        self._credential = credential_digest(self.app_key, self.app_secret)
        self._state_name = f"token-v2-{self._scope}.json"
        self._config_root = config_root or os.environ.get("NH_CONFIG_PATH", "").strip() or str(Path.home() / ".nhplug")
        self._store = store
        self._clock = clock
        self._last_snapshot: TokenSnapshot | None = None

    def configure_from_env(self):
        if not self.app_key or not self.app_secret:
            raise AuthError("NHPLUG 자격증명이 설정되지 않았습니다")
        try:
            store = ConsumerStateStore(
                host=os.environ["NH_SFTP_HOST"],
                port=int(os.environ.get("NH_SFTP_PORT", "22")),
                user=os.environ["NH_SFTP_USER"],
                key=os.environ["NH_SFTP_KEY_PATH"],
                known_hosts=os.environ["NH_SFTP_KNOWN_HOSTS_PATH"],
                scope=self._scope,
                credential=self._credential,
            )
        except (KeyError, ValueError, SharedStateError):
            raise AuthError("NHPLUG 공유 토큰 Reader 설정이 유효하지 않습니다") from None
        self._store = store
        return store

    def _shared_read(self) -> dict:
        if self._store is None:
            self.configure_from_env()
        try:
            return self._store.read()
        except SharedStateError:
            raise AuthError("NHPLUG 공유 토큰 상태를 확인할 수 없습니다") from None

    @contextmanager
    def _locked(self):
        try:
            os.makedirs(self._config_root, mode=0o700, exist_ok=True)
            dfd = os.open(self._config_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                ds = os.fstat(dfd)
                if ds.st_uid != os.geteuid() or stat.S_IMODE(ds.st_mode) != 0o700:
                    raise AuthError("NHPLUG 공유 토큰 로컬 디렉터리 권한 오류 (0700 필요)")
                lock = os.open(
                    self._state_name + ".consumer.lock",
                    os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o600, dir_fd=dfd,
                )
                try:
                    self._secure_file(lock)
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    yield dfd
                finally:
                    os.close(lock)
            finally:
                os.close(dfd)
        except AuthError:
            raise
        except OSError:
            raise AuthError("NHPLUG 공유 토큰 로컬 상태 잠금 실패") from None

    @staticmethod
    def _secure_file(fd: int) -> None:
        s = os.fstat(fd)
        if (not stat.S_ISREG(s.st_mode) or s.st_uid != os.geteuid()
                or stat.S_IMODE(s.st_mode) != 0o600 or s.st_nlink != 1):
            raise AuthError("NHPLUG 공유 토큰 로컬 상태 권한 오류")

    def _read_json(self, dfd: int, name: str):
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
        except FileNotFoundError:
            return None
        try:
            self._secure_file(fd)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise AuthError("NHPLUG 공유 토큰 로컬 상태 크기 오류")
            try:
                data = json.loads(raw)
            except (ValueError, UnicodeError):
                raise AuthError("NHPLUG 공유 토큰 로컬 상태 손상") from None
            if not isinstance(data, dict):
                raise AuthError("NHPLUG 공유 토큰 로컬 상태 형식 오류")
            return data
        finally:
            os.close(fd)

    def _local_name(self) -> str:
        return self._state_name + ".consumer.json"

    def _read_local(self, dfd: int) -> dict:
        data = self._read_json(dfd, self._local_name())
        if data is None:
            return {"credential": self._credential, "generation": None,
                    "issued_at": 0, "rejected": False, "blocked_until": 0}
        if (set(data) != {"credential", "generation", "issued_at", "rejected", "blocked_until"}
                or data["credential"] != self._credential
                or not all(_number(data[k]) for k in ("issued_at", "blocked_until"))
                or type(data["rejected"]) is not bool
                or (data["generation"] is None and (data["rejected"] or data["issued_at"] != 0))
                or (data["generation"] is not None and (
                    not isinstance(data["generation"], str)
                    or not GEN.fullmatch(data["generation"])
                ))):
            raise AuthError("NHPLUG 공유 토큰 로컬 fence 무결성 오류")
        return data

    def _write_local(self, dfd: int, data: dict) -> None:
        raw = json.dumps(data, allow_nan=False, separators=(",", ":")).encode()
        if len(raw) > MAX_BYTES:
            raise AuthError("NHPLUG 공유 토큰 로컬 상태 크기 오류")
        tmp = "." + self._local_name() + "." + uuid.uuid4().hex + ".tmp"
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                     0o600, dir_fd=dfd)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                self._secure_file(stream.fileno())
                json.dump(data, stream, allow_nan=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self._local_name(), src_dir_fd=dfd, dst_dir_fd=dfd)
            os.fsync(dfd)
        finally:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except FileNotFoundError:
                pass

    def get_snapshot(self) -> TokenSnapshot:
        """공유 상태에서 사용 가능한 토큰 스냅샷을 읽는다 (발급 없음)."""
        with self._locked() as dfd:
            local = self._read_local(dfd)
            state = self._shared_read()
            now = self._clock()
            if state["blocked_until"] > now or now < local["blocked_until"]:
                raise AuthError("NHPLUG 공유 토큰 cooldown 활성 — 후속 요청 차단")
            if state["issuance_status"] != "ready" or state["invalid"] or state["token"] is None:
                raise AuthError("NHPLUG 공유 토큰 pending/무효 상태 — 요청 차단")
            if state["exp"] <= now + _EXPIRY_MARGIN:
                raise AuthError("NHPLUG 공유 토큰 만료 — 요청 차단")
            generation, issued_at = state["generation"], state["issuance_attempted_at"]
            if issued_at <= 0:
                raise AuthError("NHPLUG 공유 토큰 발급 시각 누락")
            if local["generation"] is not None:
                if (issued_at < local["issued_at"]
                        or ((issued_at == local["issued_at"]) != (generation == local["generation"]))):
                    raise AuthError("NHPLUG 공유 토큰 generation rollback/mismatch — 요청 차단")
                if generation == local["generation"] and local["rejected"]:
                    raise AuthError("NHPLUG 공유 토큰 generation 거부됨 — 요청 차단")
            if generation != local["generation"]:
                local.update(generation=generation, issued_at=issued_at, rejected=False)
                self._write_local(dfd, local)
            snapshot = TokenSnapshot(state["token"], generation, issued_at)
            self._last_snapshot = snapshot
            return snapshot

    def invalidate(self, rejected: TokenSnapshot | None = None, *, block: bool = True) -> None:
        """실제 전송에 사용한 generation을 거부 처리한다 (block=True 시 cooldown 설정)."""
        rejected = rejected if rejected is not None else self._last_snapshot
        if rejected is None:
            raise AuthError("NHPLUG 거부할 generation 정보 없음")
        with self._locked() as dfd:
            local = self._read_local(dfd)
            if (rejected.generation == local["generation"]
                    and rejected.issued_at == local["issued_at"]):
                local["rejected"] = True
                if block:
                    local["blocked_until"] = max(
                        local["blocked_until"], self._clock() + _FAILURE_COOLDOWN
                    )
                self._write_local(dfd, local)

    def block_quota(self, retry_after=None) -> None:
        """로컬 APP/자격증명 단위 cooldown fence (공유 상태 게시·분산 전달 없음).

        Reader는 읽기 전용이므로 이 fence를 SFTP에 쓸 수 없다. 다른 분산 Consumer와
        Issuer에게 전달되는 APP 단위 차단은 Issuer가 게시한 shared `blocked_until`만
        사용한다.
        """
        if retry_after is not None and not _number(retry_after):
            raise AuthError("NHPLUG quota 재시도 간격 오류")
        with self._locked() as dfd:
            local = self._read_local(dfd)
            local["blocked_until"] = max(
                local["blocked_until"],
                self._clock() + max(_FAILURE_COOLDOWN, retry_after or 0),
            )
            self._write_local(dfd, local)
