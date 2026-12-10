"""NHPlug Demo 정산 검증: 명시 epoch 로 config.py 없이 검증 — 합성 fixture 전용.

verify job 에는 전략 시드/자격증명/.env 가 없으므로 `verify_evidence_dir` 가 전체 config 를
import 하면(TQQQ_SEED 누락) 실패했습니다. 이 테스트는 시드·자격증명이 **전혀 없는** 별도
프로세스에서 evidence + 최종 스냅샷 경로 전체를 실행하고, config 가 import 되지 않았음을 확인합니다.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from test_verify_nhplug_epoch_handoff import _evidence

ROOT = Path(__file__).resolve().parents[1]

_SCRIPT = """
import json, sys
root, evdir, broker, epoch_arg = sys.argv[1:5]
sys.path[:0] = [root + "/src", root + "/ops"]
import verify_run
snap = verify_run.write_final_snapshot(
    evdir + "/final-settlement-r1.json", evdir + "/.state.json",
    broker=broker, broker_mode="demo", trade_mode="DRY", run_id="r1",
    retry_num="0", code_version="abc123", symbols=["TQQQ:NAS"],
)
kwargs = {} if epoch_arg == "__omit__" else {"trusted_nhplug_epoch": epoch_arg}
ok, problems = verify_run.verify_evidence_dir(
    evdir, broker, "DRY", run_id="r1", retry_num="0", code_version="abc123",
    broker_mode="demo", **kwargs,
)
print("OK=" + json.dumps(ok))
print("PROBLEMS=" + json.dumps(problems, ensure_ascii=False))
print("CONFIG_IMPORTED=" + json.dumps("config" in sys.modules))
"""


def _run(tmp_path, *, broker, namespace, epoch):
    evdir = tmp_path / "evidence"
    evdir.mkdir()
    path = _evidence(evdir, broker=broker, namespace=namespace)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["retry_num"] = "0"
    data["mode"] = "DRY"
    data["committed"] = False
    path.write_text(json.dumps(data), encoding="utf-8")
    (evdir / ".state.json").write_text(
        json.dumps({"TQQQ": {"T": 5.0, "net_invested": 500.0}}),
        encoding="utf-8",
    )
    # 시드·자격증명·.env 없음: PATH 만 제공, cwd 는 빈 임시 디렉터리.
    env = {"PATH": "/usr/bin:/bin"}
    result = subprocess.run(
        [sys.executable, "-I", "-c", _SCRIPT, str(ROOT), str(evdir), broker, epoch],
        env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
    )
    out = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition("=")
        out[key] = json.loads(value)
    return result, out


def _guard_problems(problems):
    return [p for p in problems if "가드" in p or "네임스페이스" in p or "account_guard" in p
            or "NHPLUG_STATE_EPOCH" in p]


def test_correct_epoch_passes_full_dir_path_without_config(tmp_path):
    result, out = _run(tmp_path, broker="nhplug", namespace="v3-nhplug-demo", epoch="3")
    assert result.returncode == 0, result.stdout + result.stderr
    assert out["OK"] is True, out["PROBLEMS"]
    assert out["CONFIG_IMPORTED"] is False


def test_namespace_mismatch_fails_closed(tmp_path):
    result, out = _run(tmp_path, broker="nhplug", namespace="v2-nhplug-demo", epoch="3")
    assert result.returncode == 0, result.stdout + result.stderr
    assert out["OK"] is False
    assert any("네임스페이스 불일치" in p and "v3-nhplug-demo" in p for p in out["PROBLEMS"])
    assert out["CONFIG_IMPORTED"] is False


@pytest.mark.parametrize("epoch", ["", "0", "03", "100", "x", " 3", "3\n", "３", "-3", "3.0"])
def test_missing_or_invalid_epoch_fails_closed(tmp_path, epoch):
    result, out = _run(tmp_path, broker="nhplug", namespace="v3-nhplug-demo", epoch=epoch)
    assert result.returncode == 0, result.stdout + result.stderr
    assert out["OK"] is False
    assert any("NHPLUG_STATE_EPOCH" in p for p in out["PROBLEMS"])
    assert out["CONFIG_IMPORTED"] is False


def test_omitted_epoch_fails_closed_without_config(tmp_path):
    result, out = _run(tmp_path, broker="nhplug", namespace="v3-nhplug-demo", epoch="__omit__")
    assert result.returncode == 0, result.stdout + result.stderr
    assert out["OK"] is False
    assert any("NHPLUG_STATE_EPOCH" in p for p in out["PROBLEMS"])
    assert out["CONFIG_IMPORTED"] is False


def test_guardless_evidence_rejected_even_with_valid_epoch(tmp_path):
    result, out = _run(tmp_path, broker="nhplug", namespace=None, epoch="3")
    assert out["OK"] is False
    assert any("account_guard" in p for p in out["PROBLEMS"])
    assert out["CONFIG_IMPORTED"] is False


def test_other_broker_ignores_epoch_and_needs_no_config(tmp_path):
    result, out = _run(tmp_path, broker="kis", namespace=None, epoch="")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _guard_problems(out["PROBLEMS"]) == []
    assert out["CONFIG_IMPORTED"] is False


def test_explicit_namespace_helper_and_unchanged_config_path():
    import account_namespace

    assert account_namespace.explicit_nhplug_demo_namespace("3") == "v3-nhplug-demo"
    assert account_namespace.explicit_nhplug_demo_namespace(99) == "v99-nhplug-demo"
    for bad in (None, "", "0", "100", "01", "a", " 1"):
        with pytest.raises(ValueError):
            account_namespace.explicit_nhplug_demo_namespace(bad)
    # 비-NHPlug 는 config 경로 그대로 (epoch 없음 → 네임스페이스 없음)
    assert account_namespace.namespace_for("kis", "demo") == ""
