"""NH-P3-E-R: 읽기 전용 v3 인프라 Readiness 판정 및 워크플로우 불변식 검증.

- 계좌 APP KEY/SECRET 미복제 → credential 일치 미평가, Consumer Readiness 미평가 명시
- 전체 v3 스키마·토큰 존재/만료/차단 검증
- HOLD/스키마 위반은 0이 아닌 종료 코드로 실패
"""
import copy
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ops"))
import nhplug_shared_token_readiness as readiness  # noqa: E402

CRED = "a" * 64
GEN = "1" * 32


def valid_state(**overrides):
    state = {
        "version": 3, "credential": CRED, "token": "tok-1",
        "generation": GEN, "exp": time.time() + 3600, "invalid": False,
        "issue_not_before": 0, "blocked_until": 0,
        "issuance_status": "ready", "issuance_attempted_at": 1000.0,
    }
    state.update(overrides)
    return state


def write_state(tmp_path, state):
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state), encoding="utf-8")
    return str(path)


class TestInfraReadiness:
    def test_ready_is_infra_only_and_credential_unverified(self, tmp_path, capsys):
        code = readiness.main([write_state(tmp_path, valid_state())])
        out = capsys.readouterr().out
        assert code == 0
        assert "INFRA_READY" in out
        assert "INFRA_READINESS=READY" in out
        assert "CREDENTIAL_MATCH=NOT_EVALUATED" in out
        assert "CONSUMER_READINESS=NOT_EVALUATED" in out

    @pytest.mark.parametrize("overrides,reason", [
        ({"issuance_status": "pending", "invalid": True}, "issuance_status=pending"),
        ({"invalid": True}, "invalid=true"),
        ({"token": None, "generation": None, "exp": 0, "invalid": True}, "token=missing"),
        ({"exp": time.time() + 10}, "expired_or_near_expiry"),
        ({"blocked_until": time.time() + 600}, "blocked_until_active"),
        ({"issue_not_before": time.time() + 600}, "issue_not_before_future"),
    ])
    def test_hold_exits_nonzero(self, tmp_path, capsys, overrides, reason):
        code = readiness.main([write_state(tmp_path, valid_state(**overrides))])
        out = capsys.readouterr().out
        assert code != 0
        assert "INFRA_READINESS=HOLD" in out
        assert reason in out
        assert "CONSUMER_READINESS=NOT_EVALUATED" in out

    @pytest.mark.parametrize("mutation", [
        lambda s: s.pop("version"),
        lambda s: s.update(extra="unexpected"),
        lambda s: s.update(version=2),
        lambda s: s.update(credential="z" * 64),
        lambda s: s.update(generation="g" * 32),
        lambda s: s.update(token="tok\n1"),
        lambda s: s.update(invalid="false"),
        lambda s: s.update(exp=float("nan")),
        lambda s: s.update(issuance_status="pending", invalid=False),
        lambda s: s.update(token=None, generation=GEN, exp=0, invalid=True),
    ])
    def test_v3_schema_violation_exits_nonzero(self, tmp_path, capsys, mutation):
        state = valid_state()
        mutation(state)
        code = readiness.main([write_state(tmp_path, state)])
        out = capsys.readouterr().out
        assert code != 0
        assert "HOLD_SCHEMA" in out
        assert "INFRA_READINESS=HOLD" in out

    def test_duplicate_field_and_oversized_state_rejected(self, tmp_path, capsys):
        raw = json.dumps(valid_state()).encode()[:-1] + b',"version":3}'
        path = tmp_path / "dup.json"
        path.write_bytes(raw)
        assert readiness.main([str(path)]) != 0
        assert "HOLD_SCHEMA" in capsys.readouterr().out

        big = tmp_path / "big.json"
        big.write_bytes(b" " * (readiness.MAX_BYTES + 1))
        assert readiness.main([str(big)]) != 0
        assert "HOLD_SCHEMA" in capsys.readouterr().out

    def test_subprocess_exit_code_propagates(self, tmp_path):
        script = ROOT / "ops" / "nhplug_shared_token_readiness.py"
        ready = subprocess.run(
            [sys.executable, str(script), write_state(tmp_path, valid_state())],
            capture_output=True, text=True, check=False,
        )
        assert ready.returncode == 0
        assert "INFRA_READINESS=READY" in ready.stdout

        hold = subprocess.run(
            [sys.executable, str(script), write_state(tmp_path, valid_state(invalid=True))],
            capture_output=True, text=True, check=False,
        )
        assert hold.returncode != 0
        assert "INFRA_READINESS=HOLD" in hold.stdout

    def test_minimal_python_without_site_packages(self, tmp_path):
        """site-packages 없이 표준 라이브러리만으로 실행 가능한지 오프라인 검증."""
        script = ROOT / "ops" / "nhplug_shared_token_readiness.py"
        env = {"PYTHONPATH": str(ROOT / "src"), "PATH": os.environ.get("PATH", "")}
        ready = subprocess.run(
            [sys.executable, "-S", str(script), write_state(tmp_path, valid_state())],
            capture_output=True, text=True, check=False, env=env,
        )
        assert ready.returncode == 0, ready.stderr
        assert "INFRA_READINESS=READY" in ready.stdout

        hold = subprocess.run(
            [sys.executable, "-S", str(script), write_state(tmp_path, valid_state(invalid=True))],
            capture_output=True, text=True, check=False, env=env,
        )
        assert hold.returncode != 0
        assert "INFRA_READINESS=HOLD" in hold.stdout


class TestWorkflowInvariants:
    @pytest.fixture
    def workflow(self):
        raw = (ROOT / ".github/workflows/nhplug-shared-token-readiness.yml").read_text(encoding="utf-8")
        return raw, yaml.safe_load(raw)

    def test_no_account_credentials_in_environment(self, workflow):
        raw, doc = workflow
        assert "NH_APP_KEY" not in raw and "NH_APP_SECRET" not in raw
        assert doc["jobs"]["readiness"]["environment"] == "nh-token-consumer"
        assert doc["jobs"]["readiness"]["if"] == "github.ref == 'refs/heads/main'"

    def test_readiness_script_and_exit_propagation(self, workflow):
        raw, _ = workflow
        assert "set -euo pipefail" in raw
        assert "PYTHONPATH=src python3 ops/nhplug_shared_token_readiness.py" in raw

    def test_protected_temp_dir_and_download_path_alignment(self, workflow):
        raw, _ = workflow
        assert "umask 077" in raw
        assert "chmod 700 \"$d\"" in raw
        assert "trap 'rm -rf -- \"$d\"' EXIT" in raw
        assert "get /data/token-v3-%s.json %s/state.json" in raw
        assert "ops/nhplug_shared_token_readiness.py \"$d/state.json\"" in raw
