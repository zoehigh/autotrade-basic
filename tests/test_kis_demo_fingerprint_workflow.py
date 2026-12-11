"""KIS Demo 오프라인 지문 workflow — 정적 검사 + 합성 값으로 계산 단계 스크립트 실행.

네트워크·자격증명을 쓰지 않습니다. subprocess 환경은 상속 없이 합성 값만 전달합니다.
"""
import hashlib
import hmac
import json
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "kis_demo_fingerprint_offline.yml"
TEXT = WORKFLOW.read_text(encoding="utf-8")
DOC = yaml.safe_load(TEXT)

SYNTH_ACCOUNT = "00000000-99"
SYNTH_SECRET = "synthetic-fingerprint-secret"
EXPECTED = "hmac-sha256:" + hmac.new(
    SYNTH_SECRET.encode(), SYNTH_ACCOUNT.encode(), hashlib.sha256
).hexdigest()


def _emit_step():
    return DOC["jobs"]["fingerprint"]["steps"][-1]


def _run(script, tmp_path, cwd=ROOT, **overrides):
    summary = tmp_path / "summary.md"
    summary.write_text("")
    env = {
        "PATH": "/usr/bin:/bin",
        "TMPDIR": str(tmp_path),
        "GITHUB_STEP_SUMMARY": str(summary),
        "KIS_ACCOUNT_NO": SYNTH_ACCOUNT,
        "ACCOUNT_FINGERPRINT_SECRET": SYNTH_SECRET,
        "KIS_STATE_EPOCH": "1",
        **overrides,
    }
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=env, cwd=cwd, capture_output=True, text=True, timeout=60,
    )
    return result, summary.read_text()


def test_trigger_is_manual_only_without_inputs():
    triggers = DOC.get("on", DOC.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    assert not triggers["workflow_dispatch"]  # 공개 입력(계좌번호 등) 없음
    assert "inputs." not in TEXT


def test_ref_and_event_are_checked_before_environment_is_bound():
    jobs = DOC["jobs"]
    assert set(jobs) == {"guard", "fingerprint"}
    guard, job = jobs["guard"], jobs["fingerprint"]
    assert "environment" not in guard and "env" not in guard
    assert "secrets." not in json.dumps(guard) and "vars." not in json.dumps(guard)
    assert job["needs"] == "guard"
    assert job["if"] == "github.ref == 'refs/heads/main' && github.event_name == 'workflow_dispatch'"
    assert job["environment"] == "kis-demo"


@pytest.mark.parametrize("ref,event,ok", [
    ("refs/heads/main", "workflow_dispatch", True),
    ("refs/heads/feature", "workflow_dispatch", False),
    ("refs/tags/main", "workflow_dispatch", False),
    ("refs/heads/main", "push", False),
    ("refs/heads/main", "repository_dispatch", False),
])
def test_guard_script_accepts_only_manual_main(tmp_path, ref, event, ok):
    script = DOC["jobs"]["guard"]["steps"][0]["run"]
    result, _ = _run(script, tmp_path, GITHUB_REF=ref, GITHUB_EVENT_NAME=event)
    assert (result.returncode == 0) is ok


def test_secret_and_variable_binding_is_exact_and_step_scoped():
    assert _emit_step()["env"] == {
        "KIS_ACCOUNT_NO": "${{ secrets.KIS_FINGERPRINT_ACCOUNT_NO_TMP }}",
        "ACCOUNT_FINGERPRINT_SECRET": "${{ secrets.ACCOUNT_FINGERPRINT_SECRET }}",
        "KIS_STATE_EPOCH": "${{ vars.KIS_STATE_EPOCH }}",
    }
    assert sorted(re.findall(r"secrets\.(\w+)", TEXT)) == [
        "ACCOUNT_FINGERPRINT_SECRET", "KIS_FINGERPRINT_ACCOUNT_NO_TMP",
    ]
    assert re.findall(r"vars\.(\w+)", TEXT) == ["KIS_STATE_EPOCH"]
    assert "env" not in DOC and "env" not in DOC["jobs"]["fingerprint"]
    assert "${{" not in _emit_step()["run"]


def test_no_api_state_cache_order_artifact_or_variable_write():
    steps = DOC["jobs"]["fingerprint"]["steps"]
    assert [s["uses"] for s in steps if "uses" in s] == ["actions/checkout@v4"]
    assert steps[0]["with"] == {"persist-credentials": False}
    assert DOC["permissions"] == {"contents": "read"}
    assert DOC["jobs"]["guard"]["permissions"] == {}
    assert DOC["jobs"]["fingerprint"]["permissions"] == {"contents": "read"}

    scripts = "\n".join(
        step["run"] for job in DOC["jobs"].values() for step in job["steps"] if "run" in step
    )
    code = "\n".join(line for line in scripts.splitlines() if not line.strip().startswith("#"))
    assert re.findall(r"\S+\.py\b.*?(?= 2>)", code) == ["ops/kis_guard.py emit"]
    for forbidden in (
        "curl", "wget", "gh ", "api.github.com", "koreainvestment", "token", "trading_bot",
        "state.json", "uv ", "pip ", "GITHUB_OUTPUT", "GITHUB_ENV", "set -x", "tee ",
    ):
        assert forbidden not in code, forbidden
    assert "KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT" not in json.dumps(DOC["jobs"])


def test_emit_publishes_only_the_fingerprint_to_summary(tmp_path):
    result, summary = _run(_emit_step()["run"], tmp_path)
    assert result.returncode == 0, result.stderr
    assert summary == EXPECTED + "\n"
    logs = result.stdout + result.stderr
    digest = hashlib.sha256(f"v1-kis-demo|{EXPECTED}".encode()).hexdigest()
    for secret in (SYNTH_ACCOUNT, SYNTH_SECRET, EXPECTED, EXPECTED.split(":")[1], digest, "digest=", "namespace="):
        assert secret not in logs


@pytest.mark.parametrize("name,value", [
    ("KIS_ACCOUNT_NO", ""),
    ("ACCOUNT_FINGERPRINT_SECRET", ""),
    ("KIS_STATE_EPOCH", ""),
    ("KIS_STATE_EPOCH", "100"),
])
def test_emit_fails_closed_on_missing_or_bad_config(tmp_path, name, value):
    result, summary = _run(_emit_step()["run"], tmp_path, **{name: value})
    assert result.returncode != 0 and summary == ""
    logs = result.stdout + result.stderr
    assert "KIS 가드" not in logs  # 명령 원문 미출력
    assert SYNTH_ACCOUNT not in logs and SYNTH_SECRET not in logs


@pytest.mark.parametrize("lines,code", [
    ([], 0),
    (["account_fingerprint=LEAK"], 0),
    (["account_fingerprint=hmac-sha256:" + "A" * 64], 0),
    (["account_fingerprint=hmac-sha256:" + "a" * 63], 0),
    (["account_fingerprint=hmac-sha256:" + "a" * 64 + " LEAK"], 0),
    (["account_fingerprint=hmac-sha256:" + "a" * 64] * 2, 0),
    (["account_fingerprint=hmac-sha256:" + "a" * 64, "LEAK"], 1),
])
def test_unexpected_command_output_is_rejected_without_echo(tmp_path, lines, code):
    stub_root = tmp_path / "stub"
    (stub_root / "ops").mkdir(parents=True)
    (stub_root / "ops" / "kis_guard.py").write_text(
        "import sys\n"
        f"for line in {lines!r}: print(line)\n"
        "print('LEAK', file=sys.stderr)\n"
        f"sys.exit({code})\n"
    )
    result, summary = _run(_emit_step()["run"], tmp_path, cwd=stub_root)
    assert result.returncode != 0 and summary == ""
    logs = result.stdout + result.stderr
    assert "LEAK" not in logs and "hmac-sha256:" not in logs


def test_docs_cover_operator_steps():
    text = (ROOT / "docs" / "kis-demo-fingerprint-offline.md").read_text(encoding="utf-8")
    for needle in (
        "KIS_FINGERPRINT_ACCOUNT_NO_TMP", "ACCOUNT_FINGERPRINT_SECRET", "KIS_STATE_EPOCH",
        "KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT", "kis_demo_fingerprint_offline.yml",
        "ops/kis_guard.py emit", "`main`", "삭제", "보존", "채팅",
    ):
        assert needle in text, needle
