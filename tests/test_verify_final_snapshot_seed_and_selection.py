"""
최종 스냅샷 effective_seed 와 최신 정산 근거 선택 회귀 테스트.

배경 (2026-11-30 KIS·Kiwoom 모의 정기 LIVE):
- `write_final_snapshot` 이 effective_seed 를 옮기지 않아, 저장은 정상인데도
  "최종 후보 스냅샷 effective_seed 불일치: state=None" 으로 정산 검증이 실패했습니다.
- 같은 초에 기록된 `…Z.json`(상세) / `…Z-2.json`(확정 요약) 중 문자열 정렬 때문에
  검증기가 먼저 기록된 파일을 최신으로 골랐습니다.
"""
import json
import sys
from pathlib import Path

import pytest

_repo_root = Path(__file__).resolve().parents[1]
for _path in (_repo_root, _repo_root / "src"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from ops import verify_run  # noqa: E402

SEED = 8123.45
BASE = "settlement-TQQQ-20261130T191106Z.json"
SUMMARY = "settlement-TQQQ-20261130T191106Z-2.json"


def _evidence(*, seed=SEED, **overrides):
    evidence = {
        "symbol": "TQQQ",
        "run_id": "run-1",
        "retry_num": "0",
        "mode": "LIVE",
        "broker": "meritz",
        "broker_mode": "real",
        "code_version": "abc123",
        "scope": "settlement_summary",
        "committed": True,
        "max_t": None,
        "evidence_version": 2,
        "settlement_mode": "full_reinference",
        "balance_qty": 0,
        "basis_unknown": False,
        "hold_reason": "",
        "T_before": 0.0,
        "net_invested_before": 0.0,
        "T_after": 0.0,
        "net_invested_after": 0.0,
        "watermark_before": "",
        "ledger_before": {},
        "ledger_after": {"start_T": 0.0, "next_seq": 1, "entries": []},
        "orders_meta_before": {},
        "orders_meta_after": {},
        "orders": [],
        "fills": [],
        "skipped_fills": [],
        "last_updated": "",
        "last_processed_ordno_before": "",
        "sell_t_effects": {},
        "sell_t_effects_before": {},
        "post_processing": {
            "applied": False,
            "steps": [],
            "final_candidate": {
                "T": 0.0,
                "net_invested": 0.0,
                "effective_seed": seed,
                "cycle_start_date": "",
            },
        },
    }
    evidence.update(overrides)
    return evidence


def _detail(**overrides):
    values = {"scope": "settlement_detail"}
    values.update(overrides)
    return _evidence(**values)


def _write(directory, name, evidence):
    path = directory / name
    path.write_text(
        evidence if isinstance(evidence, str) else json.dumps(evidence)
    )
    return path


_MISSING = object()


def _snapshot(directory, *, saved_seed=SEED, trade_mode="LIVE"):
    record = {"T": 0.0, "net_invested": 0.0, "cycle_start_date": ""}
    if saved_seed is not _MISSING:
        record["effective_seed"] = saved_seed
    state_file = directory / ".state.json"
    state_file.write_text(json.dumps({"TQQQ": record}))
    return verify_run.write_final_snapshot(
        directory / "final-settlement-run-1.json",
        state_file,
        broker="meritz",
        broker_mode="real",
        trade_mode=trade_mode,
        run_id="run-1",
        retry_num="0",
        code_version="abc123",
        symbols=["TQQQ"],
    )


def _verify(directory, mode="LIVE"):
    return verify_run.verify_evidence_dir(
        directory,
        "meritz",
        mode,
        run_id="run-1",
        retry_num="0",
        code_version="abc123",
        broker_mode="real",
    )


def _has(problems, *parts):
    return any(all(part in problem for part in parts) for problem in problems)


# ── effective_seed ────────────────────────────────────────────────


def test_snapshot_copies_saved_seed(tmp_path):
    payload = _snapshot(tmp_path, saved_seed=9456.78)
    assert payload["states"]["TQQQ"]["effective_seed"] == 9456.78
    written = json.loads((tmp_path / "final-settlement-run-1.json").read_text())
    assert written["states"]["TQQQ"]["effective_seed"] == 9456.78


def test_snapshot_does_not_synthesize_missing_seed(tmp_path):
    payload = _snapshot(tmp_path, saved_seed=_MISSING)
    assert payload["states"]["TQQQ"]["effective_seed"] is None


@pytest.mark.parametrize("seed", [SEED, 0.0])
def test_matching_saved_seed_passes(tmp_path, seed):
    _write(tmp_path, SUMMARY, _evidence(seed=seed))
    _snapshot(tmp_path, saved_seed=seed)
    ok, problems = _verify(tmp_path)
    assert ok is True, problems


@pytest.mark.parametrize(
    "candidate, saved",
    [(SEED, SEED + 0.5), (SEED, 0.0), (0.0, SEED)],
)
def test_seed_mismatch_fails(tmp_path, candidate, saved):
    _write(tmp_path, SUMMARY, _evidence(seed=candidate))
    _snapshot(tmp_path, saved_seed=saved)
    ok, problems = _verify(tmp_path)
    assert ok is False
    assert _has(problems, "최종 후보 스냅샷 effective_seed 불일치"), problems


@pytest.mark.parametrize("candidate", [SEED, 0.0])
@pytest.mark.parametrize(
    "saved", [_MISSING, None, "8123.45", True, -1.0, float("nan"), float("inf")]
)
def test_missing_or_invalid_saved_seed_fails(tmp_path, candidate, saved):
    """후보가 0이어도 누락·비숫자 저장값은 0으로 간주해 통과시키지 않습니다."""
    _write(tmp_path, SUMMARY, _evidence(seed=candidate))
    _snapshot(tmp_path, saved_seed=saved)
    ok, problems = _verify(tmp_path)
    assert ok is False
    assert _has(problems, "effective_seed 가 없거나"), problems


def test_dry_does_not_compare_saved_seed(tmp_path):
    _write(tmp_path, SUMMARY, _evidence(mode="DRY", committed=False))
    _snapshot(tmp_path, saved_seed=_MISSING, trade_mode="DRY")
    ok, problems = _verify(tmp_path, mode="DRY")
    assert ok is True, problems


# ── 최신 확정 근거 선택 ───────────────────────────────────────────


def test_same_second_suffix_is_newer_than_base(tmp_path):
    # 먼저 기록된 상세 근거는 일부러 최종값과 다르게 둡니다.
    _write(tmp_path, BASE, _detail(T_after=99.0))
    _write(tmp_path, SUMMARY, _evidence())
    _snapshot(tmp_path)
    ok, problems = _verify(tmp_path)
    assert ok is True, problems


def test_wrong_latest_summary_is_not_hidden_by_earlier_file(tmp_path):
    _write(tmp_path, BASE, _detail())
    _write(tmp_path, SUMMARY, _evidence(T_after=99.0))
    _snapshot(tmp_path)
    ok, problems = _verify(tmp_path)
    assert ok is False
    assert _has(problems, SUMMARY, "T 불일치"), problems


def test_suffix_order_is_numeric(tmp_path):
    _write(tmp_path, SUMMARY, _evidence(T_after=99.0))
    _write(
        tmp_path, "settlement-TQQQ-20261130T191106Z-10.json", _evidence()
    )
    _snapshot(tmp_path)
    ok, problems = _verify(tmp_path)
    assert ok is True, problems


def test_later_second_wins_over_suffix(tmp_path):
    _write(tmp_path, SUMMARY, _evidence(T_after=99.0))
    _write(tmp_path, "settlement-TQQQ-20261130T191107Z.json", _evidence())
    _snapshot(tmp_path)
    ok, problems = _verify(tmp_path)
    assert ok is True, problems


@pytest.mark.parametrize(
    "latest, expected",
    [
        (_evidence(committed=False), "확정(committed)되지 않았습니다"),
        (_evidence(committed="true"), "확정(committed)되지 않았습니다"),
        (_detail(), "확정 요약 근거가 아닙니다"),
        (_evidence(scope="something_new"), "확정 요약 근거가 아닙니다"),
        ("{broken", "이전 근거로 대체하지 않습니다"),
        ("[]", "이전 근거로 대체하지 않습니다"),
        (_evidence(symbol=""), "이전 근거로 대체하지 않습니다"),
        (_evidence(symbol="SOXL"), "이전 근거로 대체하지 않습니다"),
    ],
)
def test_unusable_latest_never_falls_back(tmp_path, latest, expected):
    _write(tmp_path, BASE, _evidence())  # 그 자체로는 통과하는 이전 근거
    _write(tmp_path, SUMMARY, latest)
    _snapshot(tmp_path)
    ok, problems = _verify(tmp_path)
    assert ok is False
    assert _has(problems, expected), problems


@pytest.mark.parametrize(
    "field, value",
    [
        ("run_id", "run-2"),
        ("retry_num", "1"),
        ("code_version", "def456"),
        ("broker", "kis"),
        ("broker_mode", "demo"),
        ("mode", "DRY"),
    ],
)
def test_identity_mismatch_on_latest_fails(tmp_path, field, value):
    _write(tmp_path, BASE, _evidence())
    _write(tmp_path, SUMMARY, _evidence(**{field: value}))
    _snapshot(tmp_path)
    ok, problems = _verify(tmp_path)
    assert ok is False
    assert _has(problems, SUMMARY, f"{field} 불일치"), problems


def test_unordered_names_are_ambiguous(tmp_path):
    _write(tmp_path, "settlement-TQQQ-a.json", _evidence())
    _write(tmp_path, SUMMARY, _evidence())
    _snapshot(tmp_path)
    ok, problems = _verify(tmp_path)
    assert ok is False
    assert _has(problems, "최신 정산 근거를 식별할 수 없습니다"), problems


def test_legacy_evidence_without_scope_is_authoritative(tmp_path):
    evidence = _evidence()
    del evidence["scope"]
    _write(tmp_path, SUMMARY, evidence)
    _snapshot(tmp_path)
    ok, problems = _verify(tmp_path)
    assert ok is True, problems


@pytest.mark.parametrize(
    "scope", ["", "settlement_summary", "settlement_detail", "something_new"]
)
def test_authoritative_scopes_match_pipeline(scope):
    import pipeline

    assert pipeline._is_authoritative_evidence(scope) is (
        scope in verify_run._AUTHORITATIVE_SCOPES
    )


# ── 로그 검증 경로 (_load_settlement_evidence) ────────────────────


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    found = []
    monkeypatch.setattr(verify_run, "problems", found)
    return tmp_path, found


def test_loader_returns_latest_summary(log_dir):
    directory, found = log_dir
    _write(directory, BASE, _detail(T_after=1.0))
    _write(directory, SUMMARY, _evidence(T_after=2.0))
    assert verify_run._load_settlement_evidence("TQQQ", "run-1")["T_after"] == 2.0
    assert found == []


def test_loader_ignores_other_runs_and_older_broken_files(log_dir):
    directory, found = log_dir
    _write(directory, "settlement-TQQQ-20261129T000000Z.json", "{broken")
    _write(directory, SUMMARY, _evidence(T_after=2.0))
    _write(
        directory,
        "settlement-TQQQ-20261201T000000Z.json",
        _evidence(run_id="run-2", T_after=3.0),
    )
    assert verify_run._load_settlement_evidence("TQQQ", "run-1")["T_after"] == 2.0
    assert found == []


@pytest.mark.parametrize(
    "later",
    ["{broken", _evidence(run_id=""), _evidence(committed=False), _detail()],
)
def test_loader_never_falls_back_to_earlier_evidence(log_dir, later):
    directory, found = log_dir
    _write(directory, SUMMARY, _evidence())
    _write(directory, "settlement-TQQQ-20261130T191200Z.json", later)
    assert verify_run._load_settlement_evidence("TQQQ", "run-1") is None
    assert _has(found, "TQQQ", "사용할 수 없습니다"), found


def test_loader_accepts_uncommitted_dry_summary(log_dir):
    directory, found = log_dir
    _write(directory, SUMMARY, _evidence(mode="DRY", committed=False))
    assert verify_run._load_settlement_evidence("TQQQ", "run-1", mode="DRY")
    assert found == []


def test_loader_returns_none_without_matching_run(log_dir):
    directory, found = log_dir
    _write(directory, SUMMARY, _evidence(run_id="run-2"))
    assert verify_run._load_settlement_evidence("TQQQ", "run-1") is None
    assert found == []
