"""
NHPLUG 인증 임시 파일 저장소 — 같은 NH LIFECYCLE 의 phase 프로세스들이 공유하는 발급 예산.

왜 필요한가:
  `ops/run_lifecycle.sh` 는 SETTLE → PREVIEW → APPROVE → EXECUTE → VERIFY 를 **서로 다른
  프로세스**로 실행합니다. 메모리 안의 발급 예산(`NHPlugTokenLifecycle`)은 프로세스마다 다시
  시작하므로 LIFECYCLE 전체의 토큰 발급 POST 상한(2회)을 지킬 수 없습니다.
  그래서 이 모듈은 상태를 **lifecycle 전용 임시 디렉터리**의 파일 하나로 공유합니다.

승인된 안전 계약 (PR B 임시파일 방식):
  - 위치: `$RUNNER_TEMP/nhplug-auth-<key>/` (mode 0700), 파일은 모두 mode 0600.
    `auth-state.json` 이 토큰·만료·발급 횟수·세대·sticky 실패 latch 를 담습니다.
    **이 전용 파일만이 토큰을 디스크에 두는 유일한 예외**입니다. 앱 키/시크릿은 저장하지 않습니다
    (자격증명 대조는 lifecycle 전용 salt 의 HMAC 지문만 씁니다).
  - 동시성: `lock` 파일의 `flock` 으로 읽기-수정-쓰기와 **발급 POST 전 구간**을 직렬화합니다.
    상태 파일은 임시 파일 → fsync → rename → 디렉터리 fsync 로만 바꿉니다 (중간 상태가 보이지 않음).
    잠금 순서: 프로세스 내부 `_THREAD_LOCK` → `lock` flock. (`lease` 는 잠금 순서에 참여하지 않음.)
  - 예산: lifecycle 전체 실제 OAuth POST ≤ 2. **POST 직전에** 횟수를 내구성 있게(디스크 fsync) 먼저
    차감합니다. 실패·타임아웃·연결 끊김도 횟수에 포함. POST 의 내부 retry/redirect 없음.
  - init 은 lifecycle 당 단 한 번: 디렉터리 이름이 lifecycle 키(run id/attempt/job)로 결정되고
    `mkdir` 이 원자적으로 하나만 성공합니다. 이미 있으면(부분 초기화 포함) 재초기화하지 않고 실패합니다.
    mkdir 보다 먼저 base 에 `<이름>.init` claim 표식을 원자적(O_EXCL)으로 만들어, 디렉터리가 닫히거나
    외부에서 지워져도 같은 키의 재초기화를 막습니다 (표식은 지우지 않음 — 러너 임시 디렉터리 정리 때 사라짐).
  - fail-closed: 초기화 완료 표식(`init.done`) 이후 표식/상태 파일의 누락·손상·권한 위반·소유자 불일치·
    심볼릭 링크는 즉시 `NHPlugAuthStoreError`. **직접 OAuth 발급 fallback 은 없습니다.**
    (읽는 쪽 코드는 디렉터리·파일을 만들지 않습니다 — 만드는 것은 `init_store` 뿐.)
  - claim: terminal close(검증+rmtree 성공)에서만 지움. 외부 삭제·검증/삭제 실패는 claim 보존(재초기화 차단).
  - 정리: 정상/실패/INT·TERM·HUP 종료는 `ops/run_lifecycle.sh` 의 trap 이 `close_store` 로 지웁니다.
    SIGKILL·러너 비정상 종료는 **즉시 삭제를 보장하지 않습니다** — 러너의 임시 디렉터리 정리와
    다음 init 의 stale 정리(`sweep_stale`)가 근거입니다. stale 정리는 같은 uid 소유·이름 규칙·
    mtime 경과·`lease` flock 을 모두 만족하는 디렉터리만 지웁니다 (다른 active lifecycle 은 건드리지 않음).
"""
import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import stat
import threading
import time

from broker.base import AuthError
from broker.nhplug.auth import (
    MAX_TOKEN_POSTS_PER_LIFECYCLE,
    NHPlugAuthLifecycleError,
    TokenRef,
    _EXPIRY_MARGIN_SECONDS,
    _post_token_once,
    auth_endpoint,
)

STORE_ENV = "NHPLUG_AUTH_STORE_DIR"
DIR_PREFIX = "nhplug-auth-"
STATE_NAME = "auth-state.json"
MARKER_NAME = "init.done"
LOCK_NAME = "lock"
LEASE_NAME = "lease"
CLAIM_SUFFIX = ".init"      # base 쪽 claim 표식 — 디렉터리가 지워져도 같은 키의 재초기화를 막습니다
STATE_VERSION = 1

# flock 대기 상한 — 발급 POST(connect 10 + read 30)를 잠금 안에서 하므로 그보다 넉넉히 둡니다.
LOCK_TIMEOUT_SECONDS = 120.0
# stale 정리 대상이 되려면 마지막 변경 후 이 시간이 지나야 합니다 (init 직후 lease 를 잡기 전 틈을 보호).
STALE_MIN_AGE_SECONDS = 3600.0
_MAX_FILE_BYTES = 64 * 1024
_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")

# 프로세스 안의 스레드 직렬화 (flock 보다 먼저 잡습니다).
_THREAD_LOCK = threading.Lock()

# 테스트에서 중간 중단을 주입하기 위한 간접 참조 (운영 코드는 그대로 os 함수를 씁니다).
_fsync = os.fsync
_rename = os.rename


class NHPlugAuthStoreError(NHPlugAuthLifecycleError):
    """인증 임시 저장소가 없거나 손상·권한 위반·잠금/쓰기 실패 — 발급 없이 fail-closed."""


# ═══════════════════════════════════════════════════════════════════
# 저수준: 안전한 파일 열기·원자적 쓰기
# ═══════════════════════════════════════════════════════════════════

def _open_dir(path: str) -> int:
    """lifecycle 디렉터리를 심볼릭 링크 없이 열고 소유자·모드(0700)를 검사합니다."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise NHPlugAuthStoreError(
            f"NHPLUG 인증 임시 디렉터리를 열 수 없습니다 ({errno.errorcode.get(error.errno, error.errno)})"
            " — 재초기화·직접 발급 없이 중단합니다."
        ) from None
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise NHPlugAuthStoreError(
                "NHPLUG 인증 임시 디렉터리의 소유자/권한(0700)이 올바르지 않습니다 — 중단합니다."
            )
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_file(dirfd: int, name: str) -> bytes:
    """0600·단일 링크·본인 소유 일반 파일만 읽습니다 (없거나 어긋나면 NHPlugAuthStoreError)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd)
    except OSError as error:
        raise NHPlugAuthStoreError(
            f"NHPLUG 인증 임시 파일({name})을 열 수 없습니다 ({errno.errorcode.get(error.errno, error.errno)})"
            " — 재초기화·직접 발급 없이 중단합니다."
        ) from None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or info.st_size > _MAX_FILE_BYTES
        ):
            raise NHPlugAuthStoreError(
                f"NHPLUG 인증 임시 파일({name})의 종류/소유자/권한(0600)이 올바르지 않습니다 — 중단합니다."
            )
        chunks = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as error:
        raise NHPlugAuthStoreError(
            f"NHPLUG 인증 임시 파일({name}) 읽기 실패 ({errno.errorcode.get(error.errno, error.errno)})"
        ) from None
    finally:
        os.close(fd)


def _atomic_write(dirfd: int, name: str, payload: bytes) -> None:
    """임시 파일(0600) → fsync → rename → 디렉터리 fsync. 실패 시 임시 파일을 지웁니다."""
    tmp = f".{name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    fd = os.open(
        tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dirfd
    )
    renamed = False
    try:
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            _fsync(fd)
        finally:
            os.close(fd)
        _rename(tmp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
        renamed = True
        _fsync(dirfd)
    except BaseException:
        if not renamed:
            try:
                os.unlink(tmp, dir_fd=dirfd)
            except OSError:
                pass
        raise


def _create_private_file(dirfd: int, name: str) -> None:
    fd = os.open(
        name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dirfd
    )
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


# ═══════════════════════════════════════════════════════════════════
# 상태 스키마
# ═══════════════════════════════════════════════════════════════════

def _new_state(lifecycle_id: str, salt_hex: str) -> dict:
    return {
        "version": STATE_VERSION,
        "lifecycle_id": lifecycle_id,
        "salt": salt_hex,
        "max_posts": MAX_TOKEN_POSTS_PER_LIFECYCLE,
        "posts_used": 0,
        "initial_used": False,
        "recovery_used": False,
        "failed": False,
        "failed_reason": "",
        "identity_fp": None,
        "token": None,
        "expires_at": 0.0,
        "generation": 0,
    }


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_state(state, lifecycle_id: str) -> dict:
    """스키마·범위 검사 — 하나라도 어긋나면 손상으로 보고 fail-closed."""
    bad = NHPlugAuthStoreError("NHPLUG 인증 임시 상태 파일이 손상되었습니다 — 재초기화·직접 발급 없이 중단합니다.")
    if not isinstance(state, dict):
        raise bad
    template = _new_state("", "")
    if set(state) != set(template):
        raise bad
    if state["version"] != STATE_VERSION or state["lifecycle_id"] != lifecycle_id:
        raise bad
    if not isinstance(state["salt"], str) or not _HEX32.match(state["salt"]):
        raise bad
    if state["max_posts"] != MAX_TOKEN_POSTS_PER_LIFECYCLE:
        raise bad
    if not _is_int(state["posts_used"]) or not 0 <= state["posts_used"] <= MAX_TOKEN_POSTS_PER_LIFECYCLE:
        raise bad
    for key in ("initial_used", "recovery_used", "failed"):
        if not isinstance(state[key], bool):
            raise bad
    if not isinstance(state["failed_reason"], str) or len(state["failed_reason"]) > 300:
        raise bad
    if state["identity_fp"] is not None and (
        not isinstance(state["identity_fp"], str) or not _HEX32.match(state["identity_fp"])
    ):
        raise bad
    if state["token"] is not None and (not isinstance(state["token"], str) or not state["token"]):
        raise bad
    if isinstance(state["expires_at"], bool) or not isinstance(state["expires_at"], (int, float)):
        raise bad
    if not _is_int(state["generation"]) or state["generation"] < 0:
        raise bad
    # 일관성: 복구는 최초 발급 뒤에만, 토큰이 있으면 최초 발급이 끝난 상태, 복구는 POST 2회째
    if state["recovery_used"] and not state["initial_used"]:
        raise bad
    if state["token"] is not None and not state["initial_used"]:
        raise bad
    if state["posts_used"] < int(state["initial_used"]) + int(state["recovery_used"]):
        raise bad
    return state


def _encode(state: dict) -> bytes:
    return json.dumps(state, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _load_state(dirfd: int) -> dict:
    """표식(init.done) 먼저, 그다음 상태 파일. 표식이 없으면 초기화가 끝난 적이 없으므로 중단."""
    try:
        marker = json.loads(_read_file(dirfd, MARKER_NAME).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise NHPlugAuthStoreError("NHPLUG 인증 임시 초기화 표식이 손상되었습니다 — 중단합니다.") from None
    if (
        not isinstance(marker, dict)
        or marker.get("version") != STATE_VERSION
        or not isinstance(marker.get("lifecycle_id"), str)
        or not _HEX32.match(marker["lifecycle_id"])
    ):
        raise NHPlugAuthStoreError("NHPLUG 인증 임시 초기화 표식이 올바르지 않습니다 — 중단합니다.")
    try:
        state = json.loads(_read_file(dirfd, STATE_NAME).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise NHPlugAuthStoreError(
            "NHPLUG 인증 임시 상태 파일을 해석할 수 없습니다 — 재초기화·직접 발급 없이 중단합니다."
        ) from None
    return _validate_state(state, marker["lifecycle_id"])


# ═══════════════════════════════════════════════════════════════════
# init / close / stale 정리 (디렉터리를 만들고 지우는 것은 여기뿐)
# ═══════════════════════════════════════════════════════════════════

def _check_key(key: str) -> str:
    if not isinstance(key, str) or not _KEY_PATTERN.match(key) or key.endswith(CLAIM_SUFFIX):
        raise NHPlugAuthStoreError("NHPLUG 인증 lifecycle 키가 없거나 형식이 올바르지 않습니다 — 초기화하지 않습니다.")
    return key


def _check_base(base: str) -> None:
    if not isinstance(base, str) or not os.path.isabs(base):
        raise NHPlugAuthStoreError("RUNNER_TEMP 가 절대 경로가 아닙니다 — 인증 임시 저장소를 만들지 않습니다.")
    try:
        info = os.lstat(base)
    except OSError:
        raise NHPlugAuthStoreError("RUNNER_TEMP 를 찾을 수 없습니다 — 인증 임시 저장소를 만들지 않습니다.") from None
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise NHPlugAuthStoreError("RUNNER_TEMP 가 본인 소유 디렉터리가 아닙니다 — 인증 임시 저장소를 만들지 않습니다.")


def init_store(base: str, key: str) -> str:
    """lifecycle 전용 디렉터리를 **한 번만** 만들고 경로를 돌려줍니다.

    이미 같은 키의 claim 표식(`.init`)이나 디렉터리가 있으면 (부분 초기화 포함) 실패합니다 — 재초기화로
    발급 횟수가 되돌려지는 경로를 만들지 않습니다.
    """
    _check_base(base)
    name = DIR_PREFIX + _check_key(key)
    path = os.path.join(base, name)
    sweep_stale(base, keep_name=name)
    # claim 먼저: 같은 키로 두 번째 init(재시작·중복 호출·디렉터리 삭제 후 재시도)은 여기서 막힙니다.
    try:
        claim = os.open(path + CLAIM_SUFFIX, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        os.close(claim)
    except FileExistsError:
        raise NHPlugAuthStoreError(
            "이 lifecycle 의 인증 저장소는 이미 초기화된 적이 있습니다 — 재초기화하지 않습니다 (발급 횟수 초기화 금지)."
        ) from None
    except OSError as error:
        raise NHPlugAuthStoreError(
            f"인증 저장소 claim 표식을 만들 수 없습니다 ({errno.errorcode.get(error.errno, error.errno)})"
        ) from None
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        raise NHPlugAuthStoreError(
            "이 lifecycle 의 인증 저장소가 이미 있습니다 — 재초기화하지 않습니다 (발급 횟수 초기화 금지)."
        ) from None
    except OSError as error:
        raise NHPlugAuthStoreError(
            f"인증 임시 디렉터리를 만들 수 없습니다 ({errno.errorcode.get(error.errno, error.errno)})"
        ) from None
    dirfd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fchmod(dirfd, 0o700)
        _create_private_file(dirfd, LOCK_NAME)
        _create_private_file(dirfd, LEASE_NAME)
        lifecycle_id = secrets.token_hex(16)
        state = _new_state(lifecycle_id, secrets.token_hex(16))
        # 상태 → 표식 순서: 표식이 있으면 상태가 이미 완전하다는 뜻입니다.
        _atomic_write(dirfd, STATE_NAME, _encode(state))
        marker = {"version": STATE_VERSION, "lifecycle_id": lifecycle_id, "created_at": int(time.time())}
        _atomic_write(dirfd, MARKER_NAME, _encode(marker))
    finally:
        os.close(dirfd)
    return path


def _validated_store_path(path: str) -> tuple[str, str]:
    """close/stale 정리용: 이름 규칙·본인 소유·심볼릭 링크 아님을 확인하고 (base, name) 을 돌려줍니다."""
    base, name = os.path.split(os.path.abspath(path))
    if not name.startswith(DIR_PREFIX) or not _KEY_PATTERN.match(name[len(DIR_PREFIX):]):
        raise NHPlugAuthStoreError("인증 임시 디렉터리 이름 규칙이 아닙니다 — 삭제하지 않습니다.")
    info = os.lstat(os.path.join(base, name))
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise NHPlugAuthStoreError("인증 임시 디렉터리가 일반 디렉터리/본인 소유가 아닙니다 — 삭제하지 않습니다.")
    return base, name


def _remove_claim(base: str, name: str) -> bool:
    """terminal close 가 끝난 뒤에만 sibling claim 표식을 지웁니다. 안전하지 않으면 표식을 보존합니다(False)."""
    claim_path = os.path.join(base, name + CLAIM_SUFFIX)
    try:
        info = os.lstat(claim_path)
    except FileNotFoundError:
        return True                                    # 표식 없음 — best-effort 성공
    except OSError:
        return False
    # 우리가 만든 표식은 본인 소유 일반 파일(빈 파일)입니다. 심볼릭 링크·타인 소유·다른 형태는 건드리지 않습니다.
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size != 0:
        return False
    try:
        os.unlink(claim_path)
    except OSError:
        return False
    return True


def close_store(path: str) -> bool:
    """lifecycle 디렉터리를 지웁니다.

    디렉터리 검증(이름·소유자·심볼릭 링크)과 rmtree 가 **모두 성공한 terminal close 에서만** claim 표식을 지웁니다.
    디렉터리가 이미 없거나(외부 삭제) 검증/삭제가 실패하면 claim 을 보존해 재초기화를 계속 막습니다.
    이미 없으면 False.
    """
    try:
        base, name = _validated_store_path(path)
    except FileNotFoundError:
        return False
    shutil.rmtree(os.path.join(base, name))   # shutil.rmtree 는 심볼릭 링크를 따라가지 않습니다 (실패 시 예외 → claim 보존)
    _remove_claim(base, name)
    return True


def sweep_stale(base: str, keep_name: str = "", min_age: float = STALE_MIN_AGE_SECONDS) -> list[str]:
    """죽은 lifecycle 이 남긴 디렉터리만 지웁니다 (best-effort, 실패해도 init 을 막지 않음).

    지우는 조건 (모두 만족): 이름 규칙 + 본인 uid 소유 + 일반 디렉터리 + mtime 이 min_age 보다 오래됨
    + `lease` 에 비차단 flock 이 걸림(= 살아 있는 소유 셸/자식이 없음). 하나라도 어긋나면 건드리지 않습니다.
    """
    removed = []
    try:
        names = os.listdir(base)
    except OSError:
        return removed
    now = time.time()
    for name in names:
        if name == keep_name or not name.startswith(DIR_PREFIX) or name.endswith(CLAIM_SUFFIX):
            continue
        if not _KEY_PATTERN.match(name[len(DIR_PREFIX):]):
            continue
        full = os.path.join(base, name)
        try:
            info = os.lstat(full)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                continue
            if now - info.st_mtime < min_age:
                continue
            dirfd = os.open(full, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            try:
                lease = os.open(LEASE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd)
            except FileNotFoundError:
                lease = None            # lease 가 없으면 부분 초기화 잔해 — age 조건만으로 stale
            except OSError:
                continue
            try:
                if lease is not None:
                    try:
                        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError:
                        continue        # 누군가 lease 를 쥐고 있음 → active
                shutil.rmtree(full)
                removed.append(name)
            except OSError:
                continue
            finally:
                if lease is not None:
                    os.close(lease)
        finally:
            os.close(dirfd)
    return removed


def store_dir_from_env(environ=None) -> str | None:
    """어댑터가 쓸 저장소 경로 — env 에 **경로만** 있고 토큰/소켓은 없습니다.

    비어 있으면 None(기존 메모리 lifecycle). TRADE_MODE=REPAIR 는 이 backend 를 쓰지 않습니다.
    """
    environ = os.environ if environ is None else environ
    path = str(environ.get(STORE_ENV, "") or "").strip()
    if not path:
        return None
    if str(environ.get("TRADE_MODE", "") or "").strip().upper() == "REPAIR":
        return None
    return path


# ═══════════════════════════════════════════════════════════════════
# 트랜잭션 (스레드 lock → flock → 상태 읽기 → 수정 → 원자적 저장)
# ═══════════════════════════════════════════════════════════════════

class _Transaction:
    def __init__(self, path: str, timeout: float | None = None):
        self._path = path
        self._timeout = LOCK_TIMEOUT_SECONDS if timeout is None else timeout
        self._dirfd = None
        self._lockfd = None
        self._thread_locked = False
        self.state: dict = {}

    def __enter__(self):
        deadline = time.monotonic() + self._timeout
        if not _THREAD_LOCK.acquire(timeout=self._timeout):
            raise NHPlugAuthStoreError("NHPLUG 인증 임시 저장소 스레드 잠금 시간 초과 — 발급 없이 중단합니다.")
        self._thread_locked = True
        try:
            self._dirfd = _open_dir(self._path)
            try:
                self._lockfd = os.open(LOCK_NAME, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=self._dirfd)
            except OSError:
                raise NHPlugAuthStoreError(
                    "NHPLUG 인증 임시 잠금 파일을 열 수 없습니다 — 재초기화·직접 발급 없이 중단합니다."
                ) from None
            info = os.fstat(self._lockfd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise NHPlugAuthStoreError("NHPLUG 인증 임시 잠금 파일의 종류/권한이 올바르지 않습니다 — 중단합니다.")
            while True:
                try:
                    fcntl.flock(self._lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise NHPlugAuthStoreError(
                            "NHPLUG 인증 임시 저장소 잠금 시간 초과 — 발급 없이 중단합니다."
                        ) from None
                    time.sleep(0.05)
            self.state = _load_state(self._dirfd)
        except BaseException:
            self._release()
            raise
        return self

    def save(self) -> None:
        """현재 self.state 를 원자적·내구성 있게 저장합니다 (실패하면 NHPlugAuthStoreError)."""
        try:
            _atomic_write(self._dirfd, STATE_NAME, _encode(self.state))
        except OSError as error:
            raise NHPlugAuthStoreError(
                f"NHPLUG 인증 임시 상태 저장 실패 ({errno.errorcode.get(error.errno, error.errno)})"
                " — 직접 발급 없이 중단합니다."
            ) from None

    def _release(self):
        if self._lockfd is not None:
            try:
                os.close(self._lockfd)       # 닫으면 flock 도 풀립니다
            except OSError:
                pass
            self._lockfd = None
        if self._dirfd is not None:
            try:
                os.close(self._dirfd)
            except OSError:
                pass
            self._dirfd = None
        if self._thread_locked:
            self._thread_locked = False
            _THREAD_LOCK.release()

    def __exit__(self, *_exc):
        self._release()
        return False


# ═══════════════════════════════════════════════════════════════════
# 파일 기반 lifecycle (NHPlugTokenLifecycle 과 같은 공개 인터페이스)
# ═══════════════════════════════════════════════════════════════════

class NHPlugFileTokenLifecycle:
    """같은 LIFECYCLE 의 여러 프로세스가 공유하는 토큰 발급 예산·fail-closed latch.

    공개 인터페이스는 `NHPlugTokenLifecycle` 과 같습니다: current / ref_for / recover / fail,
    그리고 post_attempts / recovery_used / failed (마지막으로 읽은 상태의 관측값).
    저장소 오류는 모두 `NHPlugAuthStoreError`(= NHPlugAuthLifecycleError) 이며 직접 발급으로 우회하지 않습니다.
    """

    def __init__(
        self,
        store_dir: str,
        domain: str,
        app_key: str,
        app_secret: str,
        timeout: tuple[float, float] = (10, 30),
        session=None,
    ):
        self._store_dir = store_dir
        self._endpoint = auth_endpoint(domain)
        self._app_key = app_key
        self._app_secret = app_secret
        self._timeout = timeout
        self._session = session
        self._seen = {"posts_used": 0, "recovery_used": False, "failed": False}

    # ── 관측용 (마지막으로 읽은 상태) ─────────────────────────────────
    @property
    def post_attempts(self) -> int:
        return self._seen["posts_used"]

    @property
    def recovery_used(self) -> bool:
        return self._seen["recovery_used"]

    @property
    def failed(self) -> bool:
        return self._seen["failed"]

    # ── 내부 ───────────────────────────────────────────────────────────
    def _fingerprint(self, state: dict) -> str:
        material = (
            f"{self._endpoint}|{len(self._app_key)}:{self._app_key}|{len(self._app_secret)}:{self._app_secret}"
        ).encode("utf-8")
        return hmac.new(bytes.fromhex(state["salt"]), material, hashlib.sha256).hexdigest()[:32]

    def _ref(self, state: dict) -> TokenRef:
        return TokenRef(
            token=state["token"], generation=state["generation"],
            identity=("nhplug", self._endpoint, state["identity_fp"]),
        )

    def _observe(self, state: dict):
        self._seen = {
            "posts_used": state["posts_used"],
            "recovery_used": state["recovery_used"],
            "failed": state["failed"],
        }

    def _latch(self, txn: _Transaction, reason: str):
        """sticky 실패를 디스크에 확정하고 raise 합니다."""
        state = txn.state
        state["failed"] = True
        state["failed_reason"] = reason[:300]
        state["token"] = None
        state["expires_at"] = 0.0
        self._observe(state)
        txn.save()
        raise NHPlugAuthLifecycleError(
            f"NHPLUG 인증 lifecycle 이 실패로 닫혔습니다 ({reason}) "
            "— 같은 실행에서 토큰 재사용·추가 발급을 하지 않습니다. 새 실행으로만 재개하세요."
        )

    def _begin(self, txn: _Transaction):
        """공통 사전 검사: latch 확인 + 자격증명/endpoint 지문 대조(최초 사용 시 고정)."""
        state = txn.state
        self._observe(state)
        if state["failed"]:
            raise NHPlugAuthLifecycleError(
                f"NHPLUG 인증 lifecycle 이 이미 실패로 닫혔습니다 ({state['failed_reason']}) "
                "— 같은 실행에서 토큰 재사용·추가 발급을 하지 않습니다. 새 실행으로만 재개하세요."
            )
        fingerprint = self._fingerprint(state)
        if state["identity_fp"] is None:
            state["identity_fp"] = fingerprint      # 이 쓰기는 뒤따르는 선차감 저장에 함께 실립니다
        elif not hmac.compare_digest(state["identity_fp"], fingerprint):
            self._latch(txn, "다른 자격증명/endpoint 의 토큰 요청")

    def _charge_and_post(self, txn: _Transaction, kind: str) -> TokenRef:
        """예산 확인 → **디스크에 선차감** → POST 1회 → 결과 저장. (호출 전에 플래그를 정해 둡니다)"""
        state = txn.state
        if state["posts_used"] >= state["max_posts"]:
            self._latch(txn, f"발급 예산 소진 ({state['posts_used']}/{state['max_posts']})")
        state["posts_used"] += 1
        attempt = state["posts_used"]
        self._observe(state)
        txn.save()          # 선차감이 durable 하지 않으면 POST 하지 않습니다 (NHPlugAuthStoreError)
        try:
            token, expires_in = _post_token_once(
                self._endpoint, self._app_key, self._app_secret, self._timeout, self._session
            )
        except AuthError as error:
            message = (
                f"{error} [{kind} 발급, POST {attempt}/{state['max_posts']}] "
                "— 인증 lifecycle 을 닫습니다 (추가 발급·재시도 없음)."
            )
            self._latch_after_failure(txn, f"{kind} 발급 실패", message)
        except Exception as error:  # noqa: BLE001 - 알 수 없는 오류도 원문 없이 fail-closed
            message = (
                f"NHPLUG 토큰 발급 실패 ({type(error).__name__}) [{kind} 발급, "
                f"POST {attempt}/{state['max_posts']}] — 인증 lifecycle 을 닫습니다."
            )
            self._latch_after_failure(txn, f"{kind} 발급 실패", message)
        state["generation"] += 1
        state["token"] = token
        state["expires_at"] = time.time() + expires_in
        try:
            txn.save()
        except NHPlugAuthStoreError:
            # 토큰을 저장하지 못했습니다. 메모리 토큰으로 계속 쓰지 않고(직접 발급 fallback 금지와 같은 이유)
            # 가능하면 latch 를 남기고 중단합니다.
            state["token"] = None
            state["failed"], state["failed_reason"] = True, f"{kind} 발급 후 토큰 저장 실패"
            try:
                txn.save()
            except NHPlugAuthStoreError:
                pass
            raise
        print(f"[NHPLUG 인증] 토큰 발급 성공 ({kind}, POST {attempt}/{state['max_posts']})")
        return self._ref(state)

    def _latch_after_failure(self, txn: _Transaction, reason: str, message: str):
        state = txn.state
        state["failed"], state["failed_reason"] = True, reason
        state["token"], state["expires_at"] = None, 0.0
        self._observe(state)
        try:
            txn.save()
        except NHPlugAuthStoreError:
            raise NHPlugAuthStoreError(f"{message} (latch 저장 실패 — 이후 호출도 중단)") from None
        raise NHPlugAuthLifecycleError(message) from None

    def _valid_token(self, state: dict) -> bool:
        return state["token"] is not None and time.time() < state["expires_at"] - _EXPIRY_MARGIN_SECONDS

    # ── 공개 ───────────────────────────────────────────────────────────
    def current(self) -> TokenRef:
        """공유 토큰을 돌려줍니다 — 유효한 토큰이 없고 최초 발급 전이면 발급 1회(lifecycle 전체 기준)."""
        if not self._app_key or not self._app_secret:
            raise AuthError(
                "환경변수 NHPLUG_APP_KEY와 NHPLUG_APP_SECRET이 설정되어야 합니다. "
                ".env 파일을 확인해주세요."
            )
        with _Transaction(self._store_dir) as txn:
            self._begin(txn)
            state = txn.state
            if self._valid_token(state):
                return self._ref(state)
            if state["initial_used"]:
                # 최초 발급은 lifecycle 당 1회 — 만료/무효화 뒤 자동 재발급하지 않습니다.
                self._latch(txn, "최초 발급 이후 유효한 토큰 없음")
            state["initial_used"] = True
            return self._charge_and_post(txn, "최초")

    def ref_for(self, token: str) -> TokenRef | None:
        """token 이 지금 공유된 세대와 같으면 그 참조를, 아니면 None."""
        with _Transaction(self._store_dir) as txn:
            state = txn.state
            self._observe(state)
            if (
                state["token"] is not None
                and isinstance(token, str)
                and hmac.compare_digest(state["token"], token)
                and state["identity_fp"] is not None
            ):
                return self._ref(state)
        return None

    def recover(self, rejected: TokenRef) -> TokenRef:
        """IGW40043 뒤 **조회 전용** 복구 — lifecycle 전체에서 복구 발급은 최대 1회."""
        with _Transaction(self._store_dir) as txn:
            self._begin(txn)
            state = txn.state
            if rejected.identity != ("nhplug", self._endpoint, state["identity_fp"]):
                self._latch(txn, "다른 identity 의 토큰 거부")
            if self._valid_token(state) and state["generation"] != rejected.generation:
                return self._ref(state)     # 다른 호출이 이미 새 세대를 만들었음 — 발급 없음
            if state["recovery_used"]:
                self._latch(txn, "복구 후 다시 토큰 거부(IGW40043)")
            state["recovery_used"] = True
            state["token"], state["expires_at"] = None, 0.0     # 거부된 세대 무효화 (선차감 저장에 함께 실림)
            return self._charge_and_post(txn, "복구")

    def fail(self, reason: str, rejected: TokenRef | None = None):
        """lifecycle 을 영구 실패로 닫습니다 (공유 토큰도 지웁니다)."""
        with _Transaction(self._store_dir) as txn:
            state = txn.state
            if not state["failed"]:
                state["failed_reason"] = str(reason)[:300]
            state["failed"] = True
            state["token"], state["expires_at"] = None, 0.0
            self._observe(state)
            txn.save()
