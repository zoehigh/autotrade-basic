"""`STATE_FILE` 환경변수로 state 파일 위치를 지정합니다 (계좌별 state 분리용).

미지정이면 호출자가 넘긴 기본값을 **그대로** 돌려줍니다. 지정했는데 안전하게 쓸 수 없는
값이면 기본 경로로 대체하지 않고 예외를 올립니다 (Fail-Closed) — 대체하면 다른 계좌의
state 를 읽고 쓰게 됩니다. 빈 문자열도 "지정" 입니다 (런처의 미정의 변수 확장 사고 방지).

우선순위는 `load_dotenv()` 와 같습니다: 프로세스 환경변수 → `.env` → 기본값.

수동 설치 도구는 의존성을 설치하지 않은 시스템 python3 로도 실행되므로 이 모듈은
표준 라이브러리만으로 import 되어야 합니다.
"""
import os

STATE_FILE_ENV = "STATE_FILE"

_SRC_DIR = os.path.dirname(os.path.abspath(__file__))


class StatePathError(RuntimeError):
    """`STATE_FILE` 값이 안전하지 않거나, 지정한 state 파일과 다른 경로를 쓰려 할 때."""


def _find_dotenv(start_dir):
    """`src/config.py` 의 `load_dotenv()` 와 같이 위로 올라가며 첫 `.env` 를 찾습니다."""
    current = start_dir
    while True:
        candidate = os.path.join(current, ".env")
        if os.path.isfile(candidate):
            return candidate
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def _dotenv_value(start_dir):
    path = _find_dotenv(start_dir)
    if path is None:
        return None
    try:
        from dotenv import dotenv_values
    except ImportError:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                key = line.strip().removeprefix("export ").split("=", 1)[0].strip()
                if key == STATE_FILE_ENV:
                    raise StatePathError(
                        f".env 에 {STATE_FILE_ENV} 가 있지만 python-dotenv 가 없어 해석할 수 없습니다 "
                        "— 환경변수로 지정하세요"
                    )
        return None
    # 치환하지 않고 읽습니다 — `dotenv_values()` 의 치환 우선순위(파일 > 환경)는
    # `load_dotenv()`(환경 > 파일)와 달라 봇과 다른 경로가 나올 수 있습니다.
    values = dotenv_values(path, interpolate=False)
    if STATE_FILE_ENV not in values:
        return None
    value = values[STATE_FILE_ENV]
    if value is None:
        raise StatePathError(f".env 의 {STATE_FILE_ENV} 에 값이 없습니다")
    if "${" in value:
        raise StatePathError(
            f".env 의 {STATE_FILE_ENV} 에는 변수 치환을 쓸 수 없습니다 — 절대경로를 그대로 적으세요"
        )
    return value


def _validate(value):
    """지정한 경로를 검증합니다. 오류 문구에는 경로 값을 넣지 않습니다 (공개 로그)."""

    def refuse(reason):
        raise StatePathError(f"{STATE_FILE_ENV} 거부: {reason}")

    if not value or value != value.strip():
        refuse("값이 비어 있거나 앞뒤에 공백이 있습니다")
    if not os.path.isabs(value):
        refuse("절대경로가 아닙니다")
    if os.path.basename(value) in ("", ".", ".."):
        refuse("파일 이름이 없습니다")
    parent = os.path.dirname(value)
    if not os.path.isdir(parent):
        refuse("부모 디렉터리가 없습니다 (자동 생성하지 않습니다)")
    # 저장은 os.replace 라 링크 자체가 일반 파일로 바뀌어 읽기 대상과 갈라집니다.
    if os.path.islink(value):
        refuse("심볼릭 링크는 사용할 수 없습니다")
    if os.path.exists(value) and not os.path.isfile(value):
        refuse("일반 파일이 아닙니다")
    # 주문을 낸 뒤에야 저장이 실패하는 일을 막습니다.
    if not os.access(parent, os.W_OK | os.X_OK):
        refuse("부모 디렉터리에 쓸 수 없습니다")
    return value


def state_file_override(environ=None, dotenv_dir=_SRC_DIR):
    """검증한 `STATE_FILE` 값을 돌려줍니다. 지정하지 않았으면 None."""
    environ = os.environ if environ is None else environ
    value = environ.get(STATE_FILE_ENV)
    if value is None:
        value = _dotenv_value(dotenv_dir)
    if value is None:
        return None
    return _validate(value)


def resolve_state_file(default, environ=None, dotenv_dir=_SRC_DIR):
    """이번 실행이 쓸 state 파일 경로."""
    override = state_file_override(environ, dotenv_dir)
    return default if override is None else override


def require_state_file(path, environ=None, dotenv_dir=_SRC_DIR):
    """`STATE_FILE` 을 지정했다면 `path` 가 같은 파일인지 확인합니다 (미지정이면 통과).

    설치·스냅샷 도구처럼 경로를 인자로 받는 곳이 봇과 다른 파일을 다루는 것을 막습니다.
    """
    override = state_file_override(environ, dotenv_dir)
    if override is not None and os.path.realpath(path) != os.path.realpath(override):
        raise StatePathError(f"대상 경로가 {STATE_FILE_ENV} 와 다릅니다")
