"""`STATE_FILE` override — 미지정 시 동작 보존, 잘못된 값 Fail-Closed, 계좌별 격리."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import config
import nhplug_expiry
import state
import state_path
from ops import session_gate
from state_path import StatePathError

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def no_dotenv(tmp_path):
    """`.env` 탐색이 저장소 파일에 닿지 않도록 빈 `.env` 가 있는 디렉터리."""
    directory = tmp_path / "dotenv"
    directory.mkdir()
    (directory / ".env").write_text("", encoding="utf-8")
    return str(directory)


def _account_file(tmp_path, name):
    directory = tmp_path / name
    directory.mkdir()
    return str(directory / ".state.json")


def test_unset_returns_default_unchanged(no_dotenv):
    default = "relative/../.state.json"
    assert state_path.resolve_state_file(default, {}, no_dotenv) == default
    state_path.require_state_file("anything.json", {}, no_dotenv)


def test_valid_absolute_path_is_used_even_if_file_is_missing(tmp_path, no_dotenv):
    target = _account_file(tmp_path, "a")
    assert state_path.resolve_state_file("d", {"STATE_FILE": target}, no_dotenv) == target
    assert not os.path.exists(target)


@pytest.mark.parametrize("value", [
    "", " ", ".state.json", "sub/.state.json", "~/.state.json",
    "{tmp}/missing/.state.json", "{tmp}/", "{tmp}/dir", "{tmp}/link", "{tmp}/dangling",
    "{tmp}/file/.state.json", "{tmp}/ok.json ", " {tmp}/ok.json",
])
def test_invalid_values_fail_closed(tmp_path, no_dotenv, value):
    (tmp_path / "dir").mkdir()
    (tmp_path / "file").write_text("{}", encoding="utf-8")
    (tmp_path / "link").symlink_to(tmp_path / "file")
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    with pytest.raises(StatePathError):
        state_path.resolve_state_file(
            "default", {"STATE_FILE": value.format(tmp=tmp_path)}, no_dotenv
        )
    assert not (tmp_path / "missing").exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root 는 권한 검사를 우회합니다")
def test_unwritable_parent_fails_closed(tmp_path, no_dotenv):
    directory = tmp_path / "ro"
    directory.mkdir()
    directory.chmod(0o500)
    try:
        with pytest.raises(StatePathError):
            state_path.resolve_state_file(
                "d", {"STATE_FILE": str(directory / ".state.json")}, no_dotenv
            )
    finally:
        directory.chmod(0o700)


def test_error_message_does_not_echo_path(no_dotenv):
    with pytest.raises(StatePathError) as error:
        state_path.resolve_state_file("d", {"STATE_FILE": "secret-alias/x"}, no_dotenv)
    assert "secret-alias" not in str(error.value)


@pytest.mark.parametrize("line", [
    "STATE_FILE={p}", "  export STATE_FILE = {p}", "'STATE_FILE'={p}", "STATE_FILE",
    "STATE_FILE=", "STATE_FILE # memo", "STATE_FILE=${{ACCOUNT}}{p}",
])
@pytest.mark.parametrize("from_environ", [False, True])
def test_dotenv_declaration_is_refused(tmp_path, line, from_environ):
    # 다른 이유로 거부되지 않도록 그 자체로는 유효한 경로를 씁니다.
    target = _account_file(tmp_path, "a")
    (tmp_path / ".env").write_text(f"OTHER=1\r\n{line.format(p=target)}\n", encoding="utf-8")
    environ = {"STATE_FILE": target} if from_environ else {}
    with pytest.raises(StatePathError):
        state_path.resolve_state_file("default", environ, str(tmp_path))


def test_dotenv_without_declaration_is_ignored(tmp_path):
    (tmp_path / ".env").write_text(
        "# STATE_FILE=/x\nSTATE_FILE_OLD=/x\nA=STATE_FILE\n", encoding="utf-8"
    )
    assert state_path.resolve_state_file("default", {}, str(tmp_path)) == "default"


@pytest.mark.parametrize("modules", ["config, state", "state"])
def test_dotenv_interpolation_cannot_bypass_via_config_import(tmp_path, modules):
    """봇의 실제 순서(config 의 load_dotenv → state)에서도 `.env` 값이 채택되지 않습니다."""
    shutil.copytree(ROOT / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__", ".env"))
    (tmp_path / "states").mkdir()
    # 미정의 변수가 빈 문자열이 되면 모든 계좌가 states/.state.json 을 공유합니다.
    (tmp_path / ".env").write_text(
        "TQQQ_SEED=1000\nSOXL_SEED=1000\n"
        f"STATE_FILE={tmp_path}/states/${{ACCOUNT}}/.state.json\n", encoding="utf-8"
    )
    result = subprocess.run(
        [sys.executable, "-c", f"import {modules}"],
        env={
            "PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(tmp_path / "src"),
            # config import 가 epoch 요구 등 다른 이유로 먼저 끝나지 않는 브로커로 고정합니다.
            "BROKER": "ls", "BROKER_MODE": "real",
        },
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode != 0
    assert "StatePathError" in result.stderr


def _import_state(extra_env):
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT / "src"), **extra_env}
    return subprocess.run(
        [sys.executable, "-c", "import os, state; print(os.path.abspath(state._STATE_FILE))"],
        env=env, cwd="/", capture_output=True, text=True, timeout=60,
    )


def test_import_uses_override_and_refuses_bad_value(tmp_path):
    target = _account_file(tmp_path, "a")
    result = _import_state({"STATE_FILE": target})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == target

    result = _import_state({"STATE_FILE": "relative.json"})
    assert result.returncode != 0
    assert "StatePathError" in result.stderr


def test_import_default_is_project_root():
    if state_path.state_file_override({}) is not None:
        pytest.skip("로컬 .env 가 STATE_FILE 을 지정합니다")
    result = _import_state({})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(ROOT / ".state.json")


def test_accounts_are_isolated_and_bookkeeping_follows(tmp_path, monkeypatch):
    first = _account_file(tmp_path, "a")
    second = _account_file(tmp_path, "b")
    monkeypatch.delenv(nhplug_expiry.BOOKKEEPING_PATH_ENV, raising=False)
    # 계좌 가드가 없는 브로커로 고정해 실행 환경(BROKER)과 무관하게 경로 격리만 봅니다.
    monkeypatch.setattr(config, "BROKER", "ls")
    monkeypatch.setattr(config, "BROKER_MODE", "real")

    monkeypatch.setattr(state, "_STATE_FILE", first)
    state.save_state("TQQQ", {"T": 3.0})
    assert Path(nhplug_expiry._default_bookkeeping_path()).parent == tmp_path / "a"

    monkeypatch.setattr(state, "_STATE_FILE", second)
    assert state.load_state("TQQQ")["T"] == 0.0
    state.save_state("TQQQ", {"T": 7.0})

    assert json.loads(Path(first).read_text())["TQQQ"]["T"] == 3.0
    assert json.loads(Path(second).read_text())["TQQQ"]["T"] == 7.0
    # 임시 파일은 대상 디렉터리에 남지 않습니다.
    assert sorted(p.name for p in (tmp_path / "b").iterdir()) == [".state.json"]


@pytest.mark.parametrize("broker", ["kiwoom", "kis"])
def test_missing_override_file_is_not_auto_initialized(tmp_path, monkeypatch, broker):
    """`STATE_FILE` 이 없는 파일을 가리켜도 required/manual_only 계좌는 state 를 만들지 않습니다."""
    target = _account_file(tmp_path, "a")
    monkeypatch.setattr(state, "_STATE_FILE", target)
    monkeypatch.setattr(config, "BROKER", broker)
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    refused = state.KiwoomStateRefused if broker == "kiwoom" else state.StateInitRefused
    # 계좌 네임스페이스 검사(다른 테스트가 다룸)보다 뒤의 no-mint 정책을 확인합니다.
    monkeypatch.setattr(state, "_assert_save_namespace", lambda all_states: None)
    with pytest.raises(refused):
        state._write_all_states_atomic({"TQQQ": {"T": 0.0}})
    assert not os.path.exists(target)


def test_session_gate_reads_override(tmp_path, monkeypatch, capsys):
    target = _account_file(tmp_path, "a")
    Path(target).write_text(
        json.dumps({"TQQQ": {"pending_order_intent": {"x": 1}, "net_invested_status": "valid"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("STATE_FILE", target)
    monkeypatch.setenv("SYMBOLS", "TQQQ:NAS")
    assert session_gate.main() == 0
    assert "state_hold=TQQQ:pending_order_intent" in capsys.readouterr().out

    monkeypatch.setenv("STATE_FILE", "relative.json")
    assert session_gate.main() == 1


def test_final_snapshot_refuses_other_state_file(tmp_path, monkeypatch):
    from ops.verify_run import write_final_snapshot

    monkeypatch.setenv("STATE_FILE", _account_file(tmp_path, "a"))
    out = tmp_path / "snapshot.json"
    with pytest.raises(StatePathError):
        write_final_snapshot(
            out, str(tmp_path / "other.json"), broker="kis", broker_mode="demo",
            trade_mode="DRY", run_id="1",
        )
    assert not out.exists()


@pytest.mark.parametrize("tool", ["kis", "kiwoom", "nhplug"])
def test_manual_install_refuses_target_other_than_override(tmp_path, monkeypatch, capsys, tool):
    import importlib

    cli = importlib.import_module(f"ops.{tool}_manual_transition")
    # 가드/종목 계산은 각 도구의 기존 테스트가 다룹니다 — 여기서는 대상 경로 확인만 봅니다.
    for name in ("require_symbols_match_operational", "parse_symbols"):
        monkeypatch.setattr(cli.ms, name, lambda *a, **k: "TQQQ:NAS", raising=False)
    for name in ("expected_guard", "guard_from_env"):
        monkeypatch.setattr(cli.ms, name, lambda *a, **k: {"namespace": "n"}, raising=False)
    monkeypatch.setattr(cli, "_check_digest", lambda *a: None)
    monkeypatch.setattr(cli.ms, "provenance_digest", lambda *a: "d", raising=False)
    if tool == "kiwoom":
        monkeypatch.setattr(cli.trusted, "provenance_digest", lambda *a: "d")
    installed = []
    monkeypatch.setattr(cli.ms, "install_initial_state", lambda s, t, **k: installed.append(t) or "h")

    override = _account_file(tmp_path, "a")

    def install(target):
        argv = [
            "install", "--symbols", "TQQQ:NAS", "--epoch", "1", "--expected-sha256", "h",
            "--expected-guard-digest", "d", "--source", "s", "--target", target, "--ack", "a",
        ]
        if tool != "kiwoom":
            argv += ["--operational-symbols", "TQQQ:NAS"]
        return cli.main(argv, {"STATE_FILE": override})

    assert install(str(tmp_path / "other.json")) == 1
    assert installed == []
    assert install(override) == 0
    assert installed == [override]
