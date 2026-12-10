"""Static/workspace-only tests for KIS manual cache install; never access GitHub or Actions cache."""
import sys
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ops"))
import kis_state_install_checks as checks  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "kis_demo_manual_state_install.yml"


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _fake_api(keys, *, page_size=checks.PER_PAGE, mutate=None):
    calls = []

    def fetch(repo, prefix, page):
        calls.append((repo, prefix, page))
        matches = [key for key in keys if key.startswith(prefix)]
        start = (page - 1) * page_size
        chunk = matches[start : start + page_size]
        result = {"total_count": len(matches), "actions_caches": [{"key": key} for key in chunk]}
        return mutate(page, result) if mutate else result

    fetch.calls = calls
    return fetch


def test_manual_cache_absence_preflight_is_paged_exact_epoch_and_fail_closed():
    fetch = _fake_api([
        "state-v11-kis-demo-1",
        "state-v3-nhplug-demo-2",
        "state-kis-real-3",
    ])
    checks.require_no_epoch_cache(fetch, "owner/repo", "1")
    assert fetch.calls == [("owner/repo", "state-v1-kis-demo-", 1)]

    with pytest.raises(checks.CheckError, match="같은 KIS Demo epoch"):
        checks.require_no_epoch_cache(_fake_api(["state-v3-kis-demo-101"]), "owner/repo", "3")

    keys = [f"state-v2-kis-demo-{index}" for index in range(150)]
    with pytest.raises(checks.CheckError, match="150"):
        checks.require_no_epoch_cache(_fake_api(keys), "owner/repo", "2")


@pytest.mark.parametrize(
    "response",
    [
        [],
        {"total_count": True, "actions_caches": []},
        {"total_count": 1, "actions_caches": []},
        {"total_count": 1, "actions_caches": [{"id": 1}]},
    ],
)
def test_cache_listing_schema_and_partial_pages_fail_closed(response):
    with pytest.raises(checks.CheckError):
        checks.matching_cache_keys(lambda *_args: response, "owner/repo", "state-v2-kis-demo-")


@pytest.mark.parametrize("raw", [None, "", "0", "01", "100", "1 ", "x"])
def test_epoch_invalid_values_fail_closed(raw):
    with pytest.raises(checks.CheckError):
        checks.parse_epoch(raw)


def test_epoch_must_match_environment():
    assert checks.check_epoch("3", "3") == "3"
    with pytest.raises(checks.CheckError, match="다릅니다"):
        checks.check_epoch("3", "4")


def test_workflow_is_manual_only_and_separates_generate_from_install():
    doc = _workflow()
    triggers = doc.get("on", doc.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    assert set(triggers["workflow_dispatch"]["inputs"]["mode"]["options"]) == {"generate_only", "install"}
    assert set(doc["jobs"]) == {"generate", "reproduce", "install", "confirm"}
    assert "inputs.mode == 'generate_only'" in doc["jobs"]["generate"]["if"]
    assert "inputs.mode == 'generate_only'" in doc["jobs"]["reproduce"]["if"]
    assert doc["jobs"]["reproduce"]["needs"] == "generate"
    assert "inputs.mode == 'install'" in doc["jobs"]["install"]["if"]
    assert "inputs.mode == 'install'" in doc["jobs"]["confirm"]["if"]
    assert doc["jobs"]["install"]["permissions"]["actions"] == "write"
    assert doc["jobs"]["confirm"]["permissions"]["actions"] == "read"

    content = WORKFLOW.read_text(encoding="utf-8")
    assert "state-v${IN_EPOCH}-kis-demo-${GITHUB_RUN_ID}" in content
    assert "actions/cache/save@v4" in content
    assert "actions/cache/restore@v4" in content
    assert "restore-keys:" not in content
    assert "fail-on-cache-miss: true" in content
    assert "KIS_APP_KEY" not in content and "KIS_APP_SECRET" not in content
    assert "KIS_ACCOUNT_NO" in content and "ACCOUNT_FINGERPRINT_SECRET" in content
    assert "BROKER_API" not in content and "inquire-balance" not in content
    assert "github.ref" not in content or "refs/heads/main" in content
    assert "workflow_call:" not in content

    install_names = [step.get("name", "") for step in doc["jobs"]["install"]["steps"]]
    assert install_names.index("같은 epoch cache 부재 확인 (페이지 완전성, fail-closed)") < install_names.index(
        "승인된 initial state 재생성·대조·임시 설치 (오프라인)"
    )
    assert install_names.index("저장 직전 같은 epoch cache 부재 재확인") < install_names.index(
        "정확한 epoch key 로 state cache 저장"
    )
    confirm_names = [step.get("name", "") for step in doc["jobs"]["confirm"]["steps"]]
    assert confirm_names.index("정확한 cache hit 확인") < confirm_names.index(
        "새 runner 복원 state hash·계좌 guard 확인"
    )
    for job in doc["jobs"].values():
        for step in job["steps"]:
            script = step.get("run")
            if script:
                checked = subprocess.run(
                    ["bash", "-n"], input=script, text=True, capture_output=True, check=False
                )
                assert checked.returncode == 0, (step.get("name"), checked.stderr)
