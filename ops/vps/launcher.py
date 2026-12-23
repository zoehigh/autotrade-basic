#!/usr/bin/env python3
"""VPS 직접 실행 런처 — 한 계좌의 LIFECYCLE 1회를 실행합니다.

    <release>/.venv/bin/python <release>/ops/vps/launcher.py --config /절대경로/account.conf

`trade_base.yml` 이 봇 스텝 앞뒤에서 하는 일(값 검증, 환경 구성, 스냅샷, 검산, 요약 알림)을
VPS 에서 대신합니다. 단계 조율은 Actions 와 **같은** `ops/run_lifecycle.sh` 가 합니다.

디렉터리
    <release>/                    코드 + .venv + REVISION (실행 중 쓰지 않음)
    <ACCOUNT_DIR>/state/          .state.json (사전 설치 — 없으면 시작하지 않음)
    <ACCOUNT_DIR>/control/        run.lock, account-key
    <ACCOUNT_DIR>/runs/<run_id>/  실행 1회의 작업 디렉터리 (계획·승인·근거·원장·로그)
    <LOCK_DIR>/<계좌>.lock        같은 계좌의 동시 실행 차단

실행마다 새 작업 디렉터리를 씁니다 (Actions 의 새 러너와 같은 조건). 봇 스텝은 시작할 때
`odno-map-*.jsonl` 을 지우므로, 디렉터리를 재사용하면 이전 실행의 근거가 사라집니다.

실행 게이트(`gate.py`)가 state 확정 이력(head-log)과 hold 를 확인합니다. LIVE 는 여전히
실행할 수 없습니다 (`LIVE_ENABLED`) — 게이트의 장애 훈련과 백업이 갖춰지기 전입니다.
"""
import argparse
import fcntl
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

RELEASE_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import backup  # noqa: E402
import gate  # noqa: E402

# 게이트(hold·head 확인)가 구현되기 전에는 실제 주문 경로를 열지 않습니다.
# 설정 파일이나 환경변수로 켤 수 없습니다.
LIVE_ENABLED = False
# LIVE 는 암호화 백업(BACKUP_DIR) 없이 시작하지 않습니다 (테스트에서만 끕니다).
LIVE_REQUIRES_BACKUP = True

SUPPORTED = ("nhplug", "demo")

# account.conf 에서 받는 런처 설정
LAUNCHER_KEYS = ("ACCOUNT_DIR", "LOCK_DIR", "RELEASE_REVISION", "TIMEOUT_MINUTES", "UV_BIN_DIR", "BACKUP_DIR",
                 "BACKUP_RECOVERY_PUBKEY", "BACKUP_RECOVERY_FPR", "BACKUP_VERIFIER_PUBKEY", "BACKUP_VERIFIER_FPR")
# account.conf 에서 받아 봇에 그대로 넘기는 값 (trade_base.yml 의 vars 에 해당, 비밀 아님)
BOT_KEYS = (
    "BROKER", "BROKER_MODE", "TRADE_MODE", "SYMBOLS", "NHPLUG_STATE_EPOCH",
    "NHPLUG_ACCT_TYPE", "NHPLUG_SIGNUP_DATE",
    "TQQQ_SPLITS", "TQQQ_SYMBOL_TYPE", "TQQQ_SEED", "TQQQ_ADDITIONAL_LOC_LEVELS", "TQQQ_MAX_T",
    "SOXL_SPLITS", "SOXL_SYMBOL_TYPE", "SOXL_SEED", "SOXL_ADDITIONAL_LOC_LEVELS", "SOXL_MAX_T",
    "ADDITIONAL_LOC_LEVELS", "QUIET_HOURS", "COMMISSION_RATE", "REINVEST",
    "ORDER_HISTORY_VERBOSE", "TELEGRAM_PERSONAL_CHAT_IDS",
)
# 프로세스 환경(systemd EnvironmentFile)에서만 받는 비밀값
REQUIRED_SECRETS = (
    "NHPLUG_APP_KEY", "NHPLUG_APP_SECRET", "NHPLUG_ACCT_NO", "ACCOUNT_FINGERPRINT_SECRET",
)
OPTIONAL_SECRETS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
# trade_base.yml 의 봇 스텝이 주는 기본값 (nhplug-demo)
BOT_DEFAULTS = {
    "SYMBOLS": "TQQQ:NAS,SOXL:AMS",
    "QUIET_HOURS": "true",
    "COMMISSION_RATE": "0.0025",
    "REINVEST": "true",
    "ORDER_HISTORY_VERBOSE": "false",
    "LS_DEMO_BYPASS_BUGS": "false",
    "STATE_DIAGNOSTIC_ONLY": "false",
    "CONNECT_TIMEOUT": "30",
    "PYTHONUNBUFFERED": "1",
}
DEFAULT_TIMEOUT_MINUTES = 340
KILL_GRACE_SECONDS = 30
# 작업 디렉터리에 release 로 연결하는 항목. 봇 스텝이 상대경로로 부르고(`trading_bot.py`,
# `ops/…`), trading_bot.py 는 `sys.path.append("src")` 라 `src` 도 필요합니다.
WORK_LINKS = ("trading_bot.py", "src", "ops")

SNAPSHOT_CODE = """
import os, sys
sys.path[:0] = [os.environ["LAUNCH_RELEASE"], os.environ["LAUNCH_RELEASE"] + "/src"]
run_dir = os.environ["LAUNCH_RUN_DIR"]
from ops.verify_run import write_final_snapshot
write_final_snapshot(
    f"{run_dir}/final-settlement-{os.environ['RUN_ID']}.json",
    os.environ["STATE_FILE"],
    broker=os.environ["BROKER"], broker_mode=os.environ["BROKER_MODE"],
    trade_mode=os.environ["TRADE_MODE"], run_id=os.environ["RUN_ID"],
    retry_num=os.environ["RETRY_NUM"], code_version=os.environ["CODE_VERSION"],
    symbols=[s for s in os.environ["SYMBOLS"].split(",") if s.strip()],
)
"""
# verify.yml 의 '정산 근거 독립 검산' 과 같은 호출입니다. 기대값(run_id, mode, epoch)은
# 근거에서 읽지 않고 런처가 전달합니다.
VERIFY_CODE = """
import glob, os, sys
sys.path[:0] = [os.environ["LAUNCH_RELEASE"] + "/ops", os.environ["LAUNCH_RELEASE"] + "/src"]
run_dir = os.environ["LAUNCH_RUN_DIR"]
import verify_run
files = sorted(glob.glob(glob.escape(run_dir) + "/settlement-*.json"))
if not files:
    print("[정산 검증][실패] 정산 근거 파일이 없습니다 — 검증 불가")
    sys.exit(1)
ok, problems = verify_run.verify_evidence_dir(
    run_dir, os.environ["BROKER"], os.environ["TRADE_MODE"],
    run_id=os.environ["RUN_ID"], retry_num=os.environ["RETRY_NUM"],
    code_version=os.environ["CODE_VERSION"], broker_mode=os.environ["BROKER_MODE"],
    trusted_nhplug_epoch=os.environ["NHPLUG_STATE_EPOCH"],
)
if ok:
    print(f"[정산 검증][OK ] evidence {len(files)}건 + 최종 스냅샷 검증 통과")
else:
    print("[정산 검증][!! ] 정산 검증 실패")
    for problem in problems:
        print(f"       - {problem}")
    sys.exit(1)
"""
NOTIFY_CODE = """
import os, sys
sys.path.insert(0, os.environ["LAUNCH_RELEASE"] + "/src")
from notifier import notify
notify(os.environ["RUN_SUMMARY_MESSAGE"], urgent=True)
"""


class Refused(RuntimeError):
    """봇 스텝을 시작하기 전에 중단 (state 변경 없음)."""


def read_config(path):
    """`KEY=VALUE` 설정. 알 수 없는 키(비밀값·복구 모드 포함)는 거부합니다."""
    values = {}
    for number, raw in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or key not in LAUNCHER_KEYS + BOT_KEYS:
            raise Refused(f"account.conf {number}행: 허용하지 않는 항목입니다")
        if key in values:
            raise Refused(f"account.conf {number}행: {key} 가 중복입니다")
        if value:
            values[key] = value
    return values


def check_config(config):
    if (config.get("BROKER"), config.get("BROKER_MODE")) != SUPPORTED:
        raise Refused("지원하는 계좌는 nhplug demo 뿐입니다")
    trade_mode = config.get("TRADE_MODE")
    if trade_mode not in ("DRY", "LIVE"):
        raise Refused("TRADE_MODE 는 DRY 또는 LIVE 로 명시해야 합니다")
    if trade_mode != "DRY" and not LIVE_ENABLED:
        raise Refused("LIVE 는 아직 실행할 수 없습니다 (실행 게이트 구현 전)")
    if not re.fullmatch(r"[1-9][0-9]?", config.get("NHPLUG_STATE_EPOCH", "")):
        raise Refused("NHPLUG_STATE_EPOCH(1~99) 가 필요합니다")
    for key in ("ACCOUNT_DIR", "LOCK_DIR"):
        if not os.path.isabs(config.get(key, "")) or not os.path.isdir(config[key]):
            raise Refused(f"{key} 는 존재하는 디렉터리의 절대경로여야 합니다")
    if trade_mode == "LIVE" and LIVE_REQUIRES_BACKUP and not config.get("BACKUP_DIR"):
        raise Refused("LIVE 는 BACKUP_DIR(암호화 백업)이 있어야 합니다")
    if "BACKUP_DIR" in config and (
            not os.path.isabs(config["BACKUP_DIR"]) or not os.path.isdir(config["BACKUP_DIR"])):
        raise Refused("BACKUP_DIR 는 존재하는 디렉터리의 절대경로여야 합니다")
    pubkeys = [key for key in ("BACKUP_RECOVERY_PUBKEY", "BACKUP_VERIFIER_PUBKEY") if key in config]
    if any(not os.path.isabs(config[key]) or not os.path.isfile(config[key]) for key in pubkeys):
        raise Refused("백업 공개키 파일은 존재하는 파일의 절대경로여야 합니다")
    if not re.fullmatch(r"[0-9]{1,4}", config.get("TIMEOUT_MINUTES", str(DEFAULT_TIMEOUT_MINUTES))):
        raise Refused("TIMEOUT_MINUTES 형식 오류")


def check_release(release, expected_revision):
    for name in WORK_LINKS + ("ops/run_lifecycle.sh", "pyproject.toml", ".venv", "REVISION"):
        if not (release / name).exists():
            raise Refused(f"release 에 {name} 가 없습니다")
    revision = (release / "REVISION").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise Refused("release/REVISION 은 40자리 커밋 SHA 여야 합니다")
    if expected_revision != revision:
        raise Refused("account.conf 의 RELEASE_REVISION 이 release 와 다릅니다")
    return revision


def check_no_dotenv(release, account_dir):
    """봇의 `load_dotenv()` 가 위로 올라가며 읽을 수 있는 `.env` 가 있으면 중단합니다."""
    directories = [release / "src", release / "ops", account_dir / "runs"]
    for start in list(directories):
        directories.extend(start.parents)
    if any((directory / ".env").exists() for directory in directories):
        raise Refused(".env 파일이 release 또는 계좌 디렉터리 경로에 있습니다")


def check_state(account_dir, symbols):
    """state 는 사전에 설치돼 있어야 합니다 — 없는 상태의 T=0 자동 초기화를 막습니다."""
    path = account_dir / "state" / ".state.json"
    if path.is_symlink() or not path.is_file():
        raise Refused("state 파일이 없습니다 (자동 생성하지 않습니다)")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise Refused("state 파일을 읽을 수 없습니다") from error
    wanted = [item.split(":")[0].strip().upper() for item in symbols.split(",") if item.strip()]
    if not isinstance(data, dict) or not wanted or not all(
        isinstance(data.get(symbol), dict) for symbol in wanted
    ):
        raise Refused("state 에 설정 종목의 기록이 없습니다")
    return path


def account_key(secrets, epoch):
    """실제 계좌 기준 식별자 — 기존 수동 설치 도구의 지문 계산을 그대로 씁니다."""
    src = str(Path(__file__).resolve().parents[2] / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import nhplug_manual_state

    try:
        guard = nhplug_manual_state.expected_guard(secrets, epoch)
    except Exception as error:
        raise Refused("계좌 지문을 계산할 수 없습니다") from error
    return "nhplug-" + guard["account_id"].rsplit(":", 1)[-1][:32]


def bind_account_dir(account_dir, key):
    """한 계좌 디렉터리를 다른 계좌가 쓰지 못하게 첫 실행의 계좌를 기록해 둡니다."""
    marker = account_dir / "control" / "account-key"
    try:
        with open(marker, "x", encoding="utf-8") as handle:
            handle.write(key + "\n")
    except FileExistsError:
        if marker.read_text(encoding="utf-8").strip() != key:
            raise Refused("이 ACCOUNT_DIR 는 다른 계좌의 것입니다")


def lock_account(lock_dir, key):
    descriptor = os.open(Path(lock_dir) / f"{key}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise Refused("같은 계좌의 실행이 이미 진행 중입니다")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def base_env(config, run_dir):
    """모든 하위 프로세스의 출발점 — 런처의 환경은 물려주지 않습니다."""
    home = os.environ.get("HOME", "/")
    uv_dir = config.get("UV_BIN_DIR", os.path.join(home, ".local", "bin"))
    return {
        "PATH": f"{uv_dir}:/usr/local/bin:/usr/bin:/bin",
        "HOME": home,
        "LANG": "C.UTF-8",
        # Actions 러너와 같은 시간대
        "TZ": "UTC",
        "TMPDIR": str(run_dir / "tmp"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def bot_env(config, secrets, release, run_dir, account_dir, run_id, revision):
    env = base_env(config, run_dir)
    env.update(BOT_DEFAULTS)
    env.update({key: config[key] for key in BOT_KEYS if key in config})
    env.update(secrets)
    env.update({
        "RUN_PHASE": "LIFECYCLE",
        "RUN_ID": run_id,
        "RETRY_NUM": "0",
        "CODE_VERSION": revision,
        "STATE_FILE": str(account_dir / "state" / ".state.json"),
        "RUN_LOCK_PATH": str(account_dir / "control" / "run.lock"),
        "GITHUB_OUTPUT": str(run_dir / "outputs"),
        # 6시간 제한이 있는 GitHub hosted 러너가 아닙니다. 시간 상한은 런처가 둡니다.
        "RUNNER_ENVIRONMENT": "self-hosted",
        # NH LIFECYCLE 인증 임시 저장소(ops/run_lifecycle.sh)의 상위 디렉터리 — 실행별 tmp 입니다.
        "RUNNER_TEMP": str(run_dir / "tmp"),
        # 읽기 전용 release 의 가상환경을 그대로 씁니다 (설치·동기화 금지).
        "UV_PROJECT": str(release),
        "UV_NO_SYNC": "1",
        "UV_FROZEN": "1",
        "UV_OFFLINE": "1",
    })
    # PLAN_DIR/APPROVALS_DIR 는 넣지 않습니다 — 봇 스텝이 `plans`/`approvals` 를 고정으로 읽습니다.
    return env


def _group_alive(process):
    process.poll()  # 끝난 셸(좀비)은 거둬야 그룹이 비었는지 알 수 있습니다.
    try:
        os.killpg(process.pid, 0)
    except ProcessLookupError:
        return False
    return True


def end_group(process):
    """봇 스텝의 프로세스 그룹에 남은 것이 있으면 TERM → 유예 → KILL 로 끝냅니다.

    남아 있었으면 True. 셸만 죽고 봇이 살아 있으면 주문·state 저장이 계속될 수 있고,
    그 상태에서 만든 스냅샷·검산은 실행 결과가 아닙니다. KILL 로도 남는 프로세스는 계좌
    잠금 fd 를 쥐고 있어 다음 실행이 차단됩니다.
    """
    if not _group_alive(process):
        return False
    for number in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, number)
        except ProcessLookupError:
            break
        deadline = time.monotonic() + KILL_GRACE_SECONDS
        while _group_alive(process) and time.monotonic() < deadline:
            time.sleep(0.1)
    return True


def run_lifecycle(env, run_dir, lock_fd, timeout_seconds):
    """`ops/run_lifecycle.sh` 실행. 종료코드와 중단 사유를 돌려줍니다."""
    interrupted = []
    with open(run_dir / "lifecycle.log", "wb") as log:
        process = subprocess.Popen(
            ["bash", "ops/run_lifecycle.sh"], cwd=run_dir, env=env, stdout=log,
            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True,
            # 런처가 죽어도 자식이 살아 있는 동안 계좌 잠금이 유지됩니다.
            pass_fds=tuple(lock_fd) if isinstance(lock_fd, tuple) else (lock_fd,),
        )

        def stop(reason):
            interrupted.append(reason)
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

        previous = {
            number: signal.signal(number, lambda *_: stop("signal"))
            for number in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            deadline = time.monotonic() + timeout_seconds
            while process.poll() is None and not interrupted:
                if time.monotonic() >= deadline:
                    stop("timeout")
                else:
                    time.sleep(0.2)
            if interrupted:
                try:
                    process.wait(timeout=KILL_GRACE_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            # 정상 종료·비정상 종료·중단 어느 경우든 남은 자식이 없어야 다음 단계로 갑니다.
            if end_group(process) and not interrupted:
                interrupted.append("orphan")
            process.wait()
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
    return process.returncode, interrupted[0] if interrupted else ""


# ops/run_lifecycle.sh 가 봇 시작 전 거부에서 남기는 고정 사유 (한 글자라도 다르면 손상으로 봅니다).
# 가변 접미사가 붙는 "보류 상태 잔존: …" 은 잘림을 구별할 수 없어 clear 하지 않고 hold 합니다.
NOT_STARTED_REASONS = ("세션 게이트 판정 실패", "세션 게이트 출력 오류", "프리장 대기 시간 예산 초과")


def specific_not_started_reason(reason):
    return reason in NOT_STARTED_REASONS


def read_outputs(path):
    """lifecycle 출력을 읽습니다. 돌려주는 (값, 온전함): 파일이 없거나 마지막 줄이 잘렸거나
    `key=value` 가 아닌 줄이 있으면 온전하지 않습니다 (호출자는 fail-closed)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, False
    except (OSError, UnicodeDecodeError):
        return {}, False
    lines = text.split("\n")
    complete = text.endswith("\n")
    values, clean = {}, complete and bool(text)
    for line in lines[:-1] if complete else lines:
        if not line:
            continue
        if "=" not in line:
            clean = False
            continue
        key, value = line.split("=", 1)
        values[key] = value
    return values, clean


def run_python(code, env, run_dir, log_name):
    with open(run_dir / log_name, "wb") as log:
        try:
            return subprocess.run(
                [sys.executable, "-c", code], cwd=run_dir, env=env, stdout=log,
                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=600,
            ).returncode == 0
        except subprocess.TimeoutExpired:
            return False


def summary_message(result):
    return (
        f"[{SUPPORTED[0]}-{SUPPORTED[1]}] 자동매매 실행 결과 (VPS): "
        f"{'정상' if result['exit_code'] == 0 else '확인 필요'}\n"
        f"모드: {result['trade_mode']} / 결과: {result['outcome']} / "
        f"정산 검산: {result['verify']} / 주문 검증: {result['order_verify'] or '(기록 없음)'}\n"
        f"사유: {result['reason'] or '없음'}\n"
        f"run: {result['run_id']}"
    )


def notify(release, env_base, secrets, config, message):
    """요약 알림. 실패해도 실행 결과는 바꾸지 않습니다."""
    env = dict(env_base)
    env.pop("TMPDIR", None)
    env.update({key: secrets[key] for key in OPTIONAL_SECRETS if key in secrets})
    env.update({
        "LAUNCH_RELEASE": str(release),
        "RUN_SUMMARY_MESSAGE": message,
        "TELEGRAM_PERSONAL_CHAT_IDS": config.get("TELEGRAM_PERSONAL_CHAT_IDS", ""),
    })
    try:
        done = subprocess.run(
            [sys.executable, "-c", NOTIFY_CODE], env=env, cwd="/", stdin=subprocess.DEVNULL,
            capture_output=True, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("[런처] 알림 발송 실패")
        return
    if done.returncode != 0:
        print("[런처] 알림 발송 실패")


def alert(text):
    """실행 결과를 만들지 못한 경우의 알림 (무인 실행에서 조용히 멈추지 않게)."""
    secrets = {key: os.environ[key] for key in OPTIONAL_SECRETS if os.environ.get(key)}
    if not secrets:
        return
    env = base_env({}, RELEASE_DIR)
    message = f"[{SUPPORTED[0]}-{SUPPORTED[1]}] 자동매매 (VPS) {text}"
    notify(RELEASE_DIR, env, secrets, {}, message)


def launch(config_path, environ=None, release=RELEASE_DIR, now=None):
    """1회 실행. 결과 dict 를 돌려줍니다. 시작 전 문제는 `Refused`."""
    environ = os.environ if environ is None else environ
    release = Path(release).resolve()
    os.umask(0o077)
    config = read_config(config_path)
    check_config(config)
    account_dir = Path(config["ACCOUNT_DIR"]).resolve()
    if account_dir == release or release in account_dir.parents:
        raise Refused("ACCOUNT_DIR 는 release 밖이어야 합니다")
    secrets = {
        key: environ[key] for key in REQUIRED_SECRETS + OPTIONAL_SECRETS if environ.get(key)
    }
    missing = [key for key in REQUIRED_SECRETS if key not in secrets]
    if missing:
        raise Refused(f"환경에 필요한 값이 없습니다: {', '.join(missing)}")
    recipients = None
    if config.get("BACKUP_DIR"):  # 운영 호스트에는 공개키만 있습니다 (복호화 개인키 없음).
        try:
            recipients = backup.recipients_from_config(config)
        except backup.BackupError as error:
            raise Refused(f"백업 키: {error}") from error
    revision = check_release(release, config.get("RELEASE_REVISION"))
    check_no_dotenv(release, account_dir)
    symbols = config.get("SYMBOLS", BOT_DEFAULTS["SYMBOLS"])

    key = account_key(secrets, config["NHPLUG_STATE_EPOCH"])
    lock_fd = lock_account(config["LOCK_DIR"], key)
    try:
        (account_dir / "control").mkdir(exist_ok=True)
        try:
            dir_lock_fd = gate.lock_account_dir(account_dir)
        except gate.GateRefused as error:
            raise Refused(f"게이트: {error}") from error
        lock_fds = (lock_fd, dir_lock_fd)
        (account_dir / "runs").mkdir(exist_ok=True)
        gate._fsync_dir(account_dir)
        bind_account_dir(account_dir, key)
        check_state(account_dir, symbols)
        try:
            control, state_before = gate.preflight(
                account_dir, secrets, config["NHPLUG_STATE_EPOCH"], symbols)
            if recipients:  # 마지막 확정 generation 이 백업돼 있지 않으면 시작하지 않습니다.
                backup.check_fresh(account_dir, config["BACKUP_DIR"])
        except gate.GateRefused as error:
            raise Refused(f"게이트: {error}") from error

        now = now or datetime.now(timezone.utc)
        run_id = f"vps-{now:%Y%m%dT%H%M%SZ}-{os.getpid()}"
        run_dir = account_dir / "runs" / run_id
        run_dir.mkdir()  # 이미 있으면 실패 — 이전 실행의 근거를 덮어쓰지 않습니다.
        (run_dir / "tmp").mkdir()
        # result.json 까지의 경로(runs/<run_id>)가 전원 장애에도 남도록 상위 디렉터리를 먼저 확정합니다.
        gate._fsync_dir(run_dir)
        gate._fsync_dir(run_dir.parent)
        # 실행이 확정되기 전에는 남습니다. 도중에 죽으면 다음 실행이 hold 로 전환합니다.
        gate.mark_in_progress(control, run_id, state_before, revision)
        for name in WORK_LINKS:
            (run_dir / name).symlink_to(release / name)

        env = bot_env(config, secrets, release, run_dir, account_dir, run_id, revision)
        timeout = int(config.get("TIMEOUT_MINUTES", DEFAULT_TIMEOUT_MINUTES)) * 60
        rc, stopped = run_lifecycle(env, run_dir, lock_fds, timeout)

        outputs, outputs_ok = read_outputs(run_dir / "outputs")
        settlement = outputs.get("settlement_status", "")
        outcome = outputs.get("run_outcome", "") or "UNKNOWN"
        reason = outputs.get("run_reason", "")
        if stopped:
            reason = f"{stopped} 로 중단" + (f" — {reason}" if reason else "")

        # 스냅샷·검산에는 브로커 자격증명을 주지 않습니다.
        clean = base_env(config, run_dir)
        clean.update({
            "LAUNCH_RELEASE": str(release), "LAUNCH_RUN_DIR": str(run_dir),
            "BROKER": env["BROKER"], "BROKER_MODE": env["BROKER_MODE"],
            "TRADE_MODE": env["TRADE_MODE"], "SYMBOLS": symbols, "RUN_ID": run_id,
            "RETRY_NUM": "0", "CODE_VERSION": revision,
            "NHPLUG_STATE_EPOCH": config["NHPLUG_STATE_EPOCH"],
            "STATE_FILE": env["STATE_FILE"],
        })
        snapshot_ok = run_python(SNAPSHOT_CODE, clean, run_dir, "snapshot.log")
        # trade_base.yml 의 verify-settlement 조건: 성공한 정상 SKIP 만 제외합니다.
        if rc == 0 and settlement == "SKIPPED":
            verify = "skipped"
        else:
            verify = "passed" if run_python(VERIFY_CODE, clean, run_dir, "verify.log") else "failed"

        succeeded = rc == 0 and not stopped and snapshot_ok and verify != "failed"
        result = {
            "run_id": run_id,
            "run_dir": str(run_dir),
            "revision": revision,
            "trade_mode": env["TRADE_MODE"],
            "lifecycle_rc": rc,
            "outcome": outcome,
            "reason": reason,
            "settlement": settlement,
            "order_verify": outputs.get("order_verify_status", ""),
            "snapshot_ok": snapshot_ok,
            "verify": verify,
            "exit_code": 0 if succeeded else 1,
            "outputs_ok": outputs_ok,
            "state_may_change": outputs.get("state_may_change", ""),
            "reason_specific": specific_not_started_reason(outputs.get("run_reason", "")),
        }
        result["stopped"] = stopped
        # result.json 을 먼저 디스크에 확정한 뒤에야 head 확정·in-progress 제거를 합니다.
        decision, hold_reason = gate.finish(
            control, state_before, result, revision,
            persist=lambda data: gate._write_atomic(
                run_dir / "result.json", json.dumps(data, ensure_ascii=False, indent=2)),
        )
        if recipients:
            # 확정(또는 hold) 직후 같은 잠금 아래에서 백업합니다. 실패하면 다음 시작이 막힙니다(check_fresh).
            try:
                result["backup"] = backup.create(account_dir, config["BACKUP_DIR"], recipients, config_path=config_path,
                                                    secrets=secrets, locked=True)["status"]
            except (backup.BackupError, OSError) as error:
                result["backup"] = "FAILED"
                result["exit_code"] = 1
                result["reason"] = (result["reason"] + " " if result["reason"] else "") + f"[백업 실패: {error}]"
        notify(release, base_env(config, run_dir), secrets, config, summary_message(result))
        return result
    finally:
        if "dir_lock_fd" in locals():
            os.close(dir_lock_fd)
        os.close(lock_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, help="account.conf 절대경로")
    args = parser.parse_args(argv)
    try:
        result = launch(args.config)
    except Refused as error:
        print(f"[런처] 시작하지 않음: {error}", file=sys.stderr)
        alert(f"시작하지 않음: {error}")
        return 2
    except OSError as error:
        print(f"[런처] 실행 실패: {type(error).__name__}", file=sys.stderr)
        alert(f"실행 실패: {type(error).__name__}")
        return 1
    print(summary_message(result))
    return result["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
