"""P1 캐시 경로 호환성 — actions/cache version 충돌 회귀 방지.

actions/cache 의 캐시 version 은 **path 목록 해시**로 결정되고, lookup 은
(key, version) 으로 스코프됩니다. PR #36 이 거래 state 경로를 단일
`.state.json` 에서 2-경로 목록으로 바꾸면서 version 이 달라져 기존 캐시가
전부 miss(콜드 스타트)가 됐습니다. 이 테스트는:

  (a) 거래 restore/save path 가 모든 브로커/모드에서 단일 `.state.json` 인지
  (b) key/restore-keys 식이 PR #36 이전 baseline(d8c9f4b)과 동일한지
  (c) 문서화된 version 해시로 단일/2-경로 version 이 다르고 되돌린 값이 baseline 과 같은지
  (d) NHPlug 예상 만료 북키핑이 별도 캐시 패밀리이며 fail-soft 인지
를 YAML 파싱만으로 검증합니다 (워크플로/캐시/API 실행 없음).
"""
import hashlib
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "trade_base.yml"

RESTORE = "state 캐시 복원"
SAVE = "state 캐시 저장"
EXPIRY_RESTORE = "예상 만료 북키핑 캐시 복원"
EXPIRY_SAVE = "예상 만료 북키핑 캐시 저장"

BASELINE_COMMIT = "d8c9f4b"

# d8c9f4b (PR #36 이전) 의 값 — git blob 을 못 읽는 환경에서도 회귀를 잡습니다.
BASELINE_KEY = (
    "${{ (inputs.broker == 'nhplug' && inputs.broker_mode == 'demo') && "
    "format('state-v{0}-nhplug-demo-{1}', vars.NHPLUG_STATE_EPOCH, github.run_id) "
    "|| format('state-{0}-{1}-{2}', inputs.broker, inputs.broker_mode, github.run_id) }}"
)
# Broker Demo epoch 네임스페이스 분기 — 나머지 키는 baseline 과 동일해야 합니다.
KIS_KEY_BRANCH = (
    "(inputs.broker == 'kis' && inputs.broker_mode == 'demo') && "
    "format('state-v{0}-kis-demo-{1}', vars.KIS_STATE_EPOCH, github.run_id) || "
)
KIS_RESTORE_BRANCH = (
    "(inputs.broker == 'kis' && inputs.broker_mode == 'demo') && "
    "format('state-v{0}-kis-demo-', vars.KIS_STATE_EPOCH) || "
)
KIS_REAL_RESTORE_BRANCH = (
    "(inputs.broker == 'kis' && inputs.broker_mode == 'real') && 'state-real-' || "
)
KIS_PRE_NAMESPACE_RESTORE_BRANCH = (
    "(inputs.broker == 'kis') && format('state-{0}-', inputs.broker_mode) || "
)
KIWOOM_KEY_BRANCH = (
    "(inputs.broker == 'kiwoom' && inputs.broker_mode == 'demo') && "
    "format('state-v{0}-kiwoom-demo-{1}', vars.KIWOOM_STATE_EPOCH, github.run_id) || "
)
KIWOOM_RESTORE_BRANCH = (
    "(inputs.broker == 'kiwoom' && inputs.broker_mode == 'demo') && "
    "format('state-v{0}-kiwoom-demo-', vars.KIWOOM_STATE_EPOCH) || "
)


def _without_kiwoom(expr):
    """Kiwoom/KIS Demo epoch 분기를 제외하면 legacy 식과 byte-identical 이어야 합니다."""
    return (expr.replace(KIS_KEY_BRANCH, "").replace(KIS_RESTORE_BRANCH, "")
            .replace(KIWOOM_KEY_BRANCH, "").replace(KIWOOM_RESTORE_BRANCH, ""))


def _normalize_kis_real_restore(expr):
    """KIS Real 전용 legacy 표현을 이전의 동등한 state-{mode}-식으로 정규화합니다."""
    return expr.replace(KIS_REAL_RESTORE_BRANCH, KIS_PRE_NAMESPACE_RESTORE_BRANCH)
BASELINE_RESTORE_KEYS = (
    "${{ (inputs.broker == 'nhplug' && inputs.broker_mode == 'demo') && "
    "format('state-v{0}-nhplug-demo-', vars.NHPLUG_STATE_EPOCH) "
    "|| format('state-{0}-{1}-', inputs.broker, inputs.broker_mode) }}\n"
    "${{ (inputs.broker == 'kis') && format('state-{0}-', inputs.broker_mode) "
    "|| '_no-legacy_' }}\n"
)

# actions/cache toolkit getCacheVersion: sha256(paths + salt('1.0') joined by '|')
# https://github.com/actions/toolkit/blob/main/packages/cache/src/internal/cacheUtils.ts
SINGLE_VERSION = "31cfb0a012f78e369a987a4ef60861eb8386d8f90b5ec252a54308d419f2c0fd"
TWO_PATH_VERSION = "e491865690495b74bdef63bb1e558efbf03d196be1b30eaff8b6d37aa7256a42"


def _steps():
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return doc["jobs"]["run-trade"]["steps"]


def _step(name):
    matches = [s for s in _steps() if s.get("name") == name]
    assert len(matches) == 1, f"'{name}' 단계가 정확히 하나가 아닙니다: {len(matches)}"
    return matches[0]


def _paths(step):
    path = step["with"]["path"]
    return [line.strip() for line in path.splitlines() if line.strip()]


def _cache_version(paths):
    components = list(paths) + ["1.0"]
    return hashlib.sha256("|".join(components).encode()).hexdigest()


# ── (a) 거래 restore/save 는 모든 브로커/모드에서 단일 .state.json ──────
@pytest.mark.parametrize(
    "broker", ["kis", "kiwoom", "ls", "toss", "nhplug", "meritz"]
)
@pytest.mark.parametrize("broker_mode", ["demo", "real"])
@pytest.mark.parametrize("step_name", [RESTORE, SAVE])
def test_trading_cache_path_is_single_state_file(step_name, broker, broker_mode):
    # path 는 브로커/모드와 무관한 리터럴이어야 합니다 (조건별로 달라지면 version 이 흔들림).
    step = _step(step_name)
    assert _paths(step) == [".state.json"]
    assert ".nhplug_expiry.json" not in step["with"]["path"]


# ── (b) key/restore-keys 는 PR #36 이전 baseline 과 byte-identical ─────
def test_trading_keys_match_pre_pr36_baseline():
    restore = _step(RESTORE)
    save = _step(SAVE)
    assert _without_kiwoom(restore["with"]["key"]) == BASELINE_KEY
    assert _without_kiwoom(save["with"]["key"]) == BASELINE_KEY
    assert _normalize_kis_real_restore(_without_kiwoom(restore["with"]["restore-keys"])) == BASELINE_RESTORE_KEYS
    assert KIWOOM_KEY_BRANCH in restore["with"]["key"] and KIWOOM_KEY_BRANCH in save["with"]["key"]
    assert KIS_KEY_BRANCH in restore["with"]["key"] and KIS_KEY_BRANCH in save["with"]["key"]
    assert KIWOOM_RESTORE_BRANCH in restore["with"]["restore-keys"]
    assert KIS_RESTORE_BRANCH in restore["with"]["restore-keys"]
    assert KIS_REAL_RESTORE_BRANCH in restore["with"]["restore-keys"]


def test_trading_keys_match_d8c9f4b_blob_when_available():
    try:
        result = subprocess.run(
            ["git", "show", f"{BASELINE_COMMIT}:.github/workflows/trade_base.yml"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        pytest.skip(f"{BASELINE_COMMIT} baseline blob 을 읽을 수 없습니다 (shallow clone?)")
        return
    steps = yaml.safe_load(result.stdout)["jobs"]["run-trade"]["steps"]
    base_restore = next(s for s in steps if s.get("name") == RESTORE)
    base_save = next(s for s in steps if s.get("name") == SAVE)
    assert _without_kiwoom(_step(RESTORE)["with"]["key"]) == base_restore["with"]["key"]
    assert (
        _normalize_kis_real_restore(_without_kiwoom(_step(RESTORE)["with"]["restore-keys"]))
        == base_restore["with"]["restore-keys"]
    )
    assert _without_kiwoom(_step(SAVE)["with"]["key"]) == base_save["with"]["key"]


# ── (c) version 해시 재현: 단일 vs 2-경로, 되돌린 값 = baseline ────────
def test_version_hash_distinguishes_single_and_two_paths():
    single = _cache_version([".state.json"])
    two = _cache_version([".state.json", ".nhplug_expiry.json"])
    assert single != two
    assert single == SINGLE_VERSION
    assert two == TWO_PATH_VERSION


def test_workflow_paths_reproduce_baseline_version_not_broken_version():
    trading_paths = _paths(_step(RESTORE))
    broken_paths = trading_paths + [".nhplug_expiry.json"]
    assert _cache_version(trading_paths) == _cache_version([".state.json"])
    assert _cache_version(trading_paths) != _cache_version(broken_paths)
    # 저장도 복원과 같은 version 을 써야 저장된 캐시가 복원됩니다.
    assert _cache_version(_paths(_step(SAVE))) == _cache_version(trading_paths)


# ── (d) NHPlug 예상 만료 북키핑: 별도 캐시 패밀리, fail-soft ──────────
@pytest.mark.parametrize("step_name", [EXPIRY_RESTORE, EXPIRY_SAVE])
def test_expiry_step_is_scoped_to_nhplug_demo_only(step_name):
    cond = _step(step_name)["if"]
    assert "inputs.broker == 'nhplug'" in cond
    assert "inputs.broker_mode == 'demo'" in cond


@pytest.mark.parametrize("step_name", [EXPIRY_RESTORE, EXPIRY_SAVE])
def test_expiry_step_uses_single_dedicated_path(step_name):
    step = _step(step_name)
    assert _paths(step) == [".nhplug_expiry.json"]
    assert ".state.json" not in step["with"]["path"]


@pytest.mark.parametrize("step_name", [EXPIRY_RESTORE, EXPIRY_SAVE])
def test_expiry_key_is_separate_epoch_scoped_family(step_name):
    key = _step(step_name)["with"]["key"]
    assert key.startswith("expiry-v${{ vars.NHPLUG_STATE_EPOCH }}-nhplug-demo-")
    assert "${{ github.run_id }}" in key
    # 거래 state 키와 접두사가 겹치지 않습니다.
    assert not key.startswith("state-")
    assert key != _step(SAVE)["with"]["key"]


def test_expiry_restore_soft_misses_and_never_matches_trading():
    restore = _step(EXPIRY_RESTORE)
    assert "fail-on-cache-miss" not in restore["with"]
    assert restore["with"]["restore-keys"].strip() == (
        "expiry-v${{ vars.NHPLUG_STATE_EPOCH }}-nhplug-demo-"
    )
    # 거래 state 복원의 restore-keys 는 예상 만료 패밀리를 절대 매칭하지 않습니다.
    assert "expiry-" not in _step(RESTORE)["with"]["restore-keys"]


def test_expiry_save_mirrors_unchanged_trading_guard():
    trading_if = _step(SAVE)["if"].strip()
    assert trading_if.startswith("${{") and trading_if.endswith("}}")
    guard = trading_if[3:-2].strip()
    expiry_if = _step(EXPIRY_SAVE)["if"]
    assert guard in expiry_if, "예상 만료 저장은 거래 저장 가드를 그대로 포함해야 합니다"
    assert "inputs.broker == 'nhplug' && inputs.broker_mode == 'demo'" in expiry_if
