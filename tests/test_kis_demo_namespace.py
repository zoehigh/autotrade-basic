"""KIS Demo account-epoch namespace contract; synthetic only, no broker calls."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "src"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import account_namespace
import config
import pipeline
import state_policy


@pytest.mark.parametrize("value", ["", None, "0", "01", "100", " 2", "2 ", "x"])
def test_epoch_rejects_missing_or_malformed_values(value):
    with pytest.raises(ValueError):
        config.parse_kis_state_epoch(value)


@pytest.mark.parametrize("value", ["1", "9", "10", "99"])
def test_epoch_accepts_only_explicit_range(value):
    assert config.parse_kis_state_epoch(value) == value


def test_kis_demo_namespace_is_epoch_scoped_and_has_no_legacy_fallback(monkeypatch):
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "4")
    assert account_namespace.cache_key_for("kis", "demo", "55") == "state-v4-kis-demo-55"
    assert account_namespace.restore_key_prefixes("kis", "demo") == ["state-v4-kis-demo-"]
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "5")
    assert account_namespace.cache_key_for("kis", "demo", "55") == "state-v5-kis-demo-55"
    assert account_namespace.restore_key_prefixes("kis", "demo") == ["state-v5-kis-demo-"]


def test_kis_guard_reuses_pipeline_identity_and_real_path_is_unchanged(monkeypatch):
    monkeypatch.setattr(config, "BROKER", "kis")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "KIS_STATE_EPOCH", "4")
    monkeypatch.setattr(pipeline, "_broker_identity", lambda: {"account_id": "hmac-sha256:synthetic"})
    assert account_namespace.current_account_guard() == {
        "namespace": "v4-kis-demo",
        "broker": "kis",
        "broker_mode": "demo",
        "account_id": "hmac-sha256:synthetic",
    }
    assert account_namespace.namespace_for("kis", "real") == ""
    assert state_policy.init_policy("kis", "demo") == state_policy.REQUIRED
    assert state_policy.init_policy("kis", "real") == state_policy.EXEMPT
    guard = account_namespace.current_account_guard()
    assert account_namespace.guard_problems_adopt(
        guard, broker="kis", broker_mode="demo", expected_account_id=guard["account_id"]
    ) == []
    assert account_namespace.guard_problems_adopt(
        guard, broker="kis", broker_mode="demo", expected_account_id="hmac-sha256:other"
    )


def test_trade_workflow_has_kis_epoch_and_never_restores_legacy_demo_prefix():
    text = (ROOT / ".github/workflows/trade_base.yml").read_text(encoding="utf-8")
    assert "vars.KIS_STATE_EPOCH" in text
    assert "state-v{0}-kis-demo-" in text
    assert "(inputs.broker == 'kis') && format('state-{0}-'" not in text


def test_backup_workflow_requires_exact_kis_key_and_uploads_only_ciphertext():
    text = (ROOT / ".github/workflows/backup_state.yml").read_text(encoding="utf-8")
    assert "^state-kis-demo-[0-9]+$" in text
    assert "key: ${{ inputs.kis_cache_key }}" in text
    assert "restore-keys:" not in text
    upload = text.split("- name: Upload encrypted KIS snapshot only", 1)[1]
    assert "backup-kis-demo.gpg" in upload
    assert "backup-kis-demo.state.sha256" in upload
    assert ".state.json" not in upload
