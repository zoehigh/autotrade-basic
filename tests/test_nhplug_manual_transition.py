"""NHPlug Demo 수동 초기 state — 기술 요건 테스트 (합성 fixture·임시 파일만 사용).

브로커 API·계정·운영 state/캐시·Actions·.env 는 쓰지 않습니다. conftest 가 HTTP/소켓을 막고 state 경로를 임시로 격리합니다.
계좌번호/비밀값은 모두 합성 값입니다. 운영 중 재초기화 금지 같은 사람 절차는 기술 보증처럼 테스트하지 않습니다.
"""
import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import account_namespace  # noqa: E402
import config  # noqa: E402
import nhplug_manual_state as ms  # noqa: E402
import nhplug_manual_transition as cli  # noqa: E402
import pipeline  # noqa: E402
import state  # noqa: E402
import trading_bot  # noqa: E402

SECRET = "unit-test-fingerprint-secret"
ACCT = "000-00-000001"  # 합성 계좌번호
EPOCH = "3"
SYMS = "TQQQ:NAS,SOXL:AMS"
SYMBOLS = ["TQQQ", "SOXL"]
CLI_PATH = ROOT / "ops" / "nhplug_manual_transition.py"
MODULE_PATH = ROOT / "src" / "nhplug_manual_state.py"
DOC = ROOT / "docs" / "nhplug-demo-account-rotation.md"


def _env(**over):
    env = {"ACCOUNT_FINGERPRINT_SECRET": SECRET, "NHPLUG_ACCT_NO": ACCT}
    env.update(over)
    return env


def _guard(epoch=EPOCH, **over):
    return ms.expected_guard(_env(**over), epoch)


def _generated(guard=None, symbols=SYMBOLS):
    guard = guard or _guard()
    data, sha = ms.generate(symbols, guard)
    return data, sha, guard


def _activate(monkeypatch, epoch=EPOCH, acct=ACCT):
    """config/trading_bot 를 NHPlug Demo 로 고정 (실제 pipeline._broker_identity 경로 사용)."""
    monkeypatch.setattr(config, "BROKER", "nhplug")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", epoch, raising=False)
    monkeypatch.setattr(trading_bot, "BROKER", "nhplug")
    monkeypatch.setattr(trading_bot, "BROKER_MODE", "demo")
    monkeypatch.setattr(config, "BROKER_CONFIG", {"app_key": "k", "app_secret": "s", "account_no": acct}, raising=False)
    monkeypatch.setenv("ACCOUNT_FINGERPRINT_SECRET", SECRET)


def _cli(args, env=None, cwd=None):
    run_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    run_env.update(_env() if env is None else env)
    return subprocess.run(
        [sys.executable, "-I", str(CLI_PATH), *args],
        env=run_env, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=60,
    )


def _cli_args(sha, guard):
    return ["--symbols", SYMS, "--operational-symbols", SYMS, "--epoch", EPOCH, "--expected-sha256", sha,
            "--expected-guard-digest", ms.provenance_digest(guard)]


# ═══════════════ 1. 생성 (결정성 · 전체 종목 · 초기값) ═══════════════
def test_generated_state_is_deterministic_full_symbol_set_and_initial():
    data, sha, guard = _generated()
    assert (data, sha) == ms.generate(SYMBOLS, guard)
    assert sha == ms.sha256_hex(data)
    parsed = json.loads(data)
    assert sorted(parsed) == sorted(SYMBOLS)
    assert guard["namespace"] == "v3-nhplug-demo"
    for record in parsed.values():
        assert record["T"] == 0 and record["position_qty"] == 0 and record["net_invested"] == 0
        assert record["net_invested_status"] == "valid"
        assert record["orders_meta"] == {} and record["settlement_ledger"] == {}
        assert record["sell_t_effects"] == {} and record["reverse_mode"] == {}
        assert record["balance_mismatch"] == {} and record["additional_loc_odno"] == []
        assert record["pending_order_intent"] is None and record["pending_order_batch"] is None
        assert record["last_settlement_id"] == "" and record["last_updated"] == ""
        assert record["last_processed_ordno"] == "" and record["cycle_start_date"] == ""
        assert record["account_guard"] == guard
    assert ms.validation_problems(data, symbols=SYMBOLS, guard=guard, expected_sha256=sha) == []


def test_artifact_bytes_do_not_contain_secret_or_raw_account_number():
    data, _sha, _g = _generated()
    assert SECRET.encode() not in data and ACCT.encode() not in data


def test_initial_state_keeps_strategy_parameters_and_seed_untouched():
    """시드/분할수/추가매수 단계는 환경변수 설정 — state 에 넣지 않고 effective_seed=0(설정 시드 사용)으로 둔다."""
    data, _sha, _g = _generated()
    for record in json.loads(data).values():
        assert record["effective_seed"] == 0.0
        for key in ("seed", "splits", "symbol_type", "additional_loc_levels", "max_t", "force_t"):
            assert key not in record


def test_initial_record_shape_matches_real_state_record(monkeypatch):
    """도구가 만든 레코드가 `state._state_record` 가 저장하는 모양과 어긋나지 않는다 (드리프트 방지)."""
    _activate(monkeypatch)
    real = state._state_record({"position_qty": 0, "net_invested_status": "valid", "state_version": "v2"})
    mine = ms.initial_record(_guard())
    assert set(real) == set(mine) and real == mine


# ═══════════════ 2. 가드: 기존 pipeline/account_namespace 계약과 일치 ═══════════════
def test_guard_matches_pipeline_fingerprint_and_account_namespace(monkeypatch):
    _activate(monkeypatch)
    expected = account_namespace.make_guard("nhplug", "demo", pipeline._account_fingerprint(ACCT))
    assert _guard() == expected
    assert _guard() == account_namespace.current_account_guard()
    assert state._current_account_guard() == _guard()
    assert pipeline._broker_identity()["account_id"] == _guard()["account_id"]
    assert account_namespace.namespace_for("nhplug", "demo") == _guard()["namespace"] == "v3-nhplug-demo"


def test_guard_strips_whitespace_like_pipeline(monkeypatch):
    _activate(monkeypatch, acct=f"  {ACCT} ")
    assert _guard(NHPLUG_ACCT_NO=f"  {ACCT} ", ACCOUNT_FINGERPRINT_SECRET=f" {SECRET} ") == _guard()
    assert pipeline._broker_identity()["account_id"] == _guard()["account_id"]


def test_guard_binds_epoch_account_and_secret_and_rejects_bad_input():
    base = _guard()
    assert _guard(epoch="2")["namespace"] == "v2-nhplug-demo"
    assert _guard(NHPLUG_ACCT_NO="000-00-000002")["account_id"] != base["account_id"]
    assert _guard(ACCOUNT_FINGERPRINT_SECRET="other")["account_id"] != base["account_id"]
    for bad in ("", "0", "01", "100", "abc", " 3", "3 ", None):
        with pytest.raises(ms.ManualStateError):
            ms.expected_guard(_env(), bad)
    for missing in ("ACCOUNT_FINGERPRINT_SECRET", "NHPLUG_ACCT_NO"):
        env = _env()
        env.pop(missing)
        with pytest.raises(ms.ManualStateError):
            ms.expected_guard(env, EPOCH)
        with pytest.raises(ms.ManualStateError):
            ms.expected_guard({**env, missing: "   "}, EPOCH)
    with pytest.raises(ms.ManualStateError, match="epoch"):
        ms.expected_guard(_env(NHPLUG_STATE_EPOCH="2"), "3")  # 환경 epoch 와 불일치


def test_epoch_rule_matches_config_parser():
    for raw in ("1", "9", "10", "99", "0", "01", "100", "", " 2", "2 ", "x", None):
        try:
            expected = config.parse_nhplug_state_epoch(raw)
        except ValueError:
            with pytest.raises(ms.ManualStateError):
                ms.parse_epoch(raw)
        else:
            assert ms.parse_epoch(raw) == expected


def test_validation_requires_complete_nhplug_guard_on_every_record():
    data, _sha, guard = _generated()
    parsed = json.loads(data)
    for field, value in (("namespace", "v2-nhplug-demo"), ("broker", "kiwoom"), ("broker_mode", "real"),
                         ("account_id", "hmac-sha256:" + "0" * 64)):
        bad = json.loads(data)
        bad["SOXL"]["account_guard"][field] = value  # 두 번째 종목만 변조
        assert ms.validation_problems(ms.render(bad), symbols=SYMBOLS, guard=guard), field
    for drop in ("namespace", "broker", "broker_mode", "account_id"):
        bad = json.loads(data)
        bad["TQQQ"]["account_guard"].pop(drop)
        assert ms.validation_problems(ms.render(bad), symbols=SYMBOLS, guard=guard), drop
    bad = json.loads(data)
    bad["TQQQ"].pop("account_guard")
    assert ms.validation_problems(ms.render(bad), symbols=SYMBOLS, guard=guard)
    assert parsed  # 원본 불변


def test_validation_rejects_non_nhplug_expected_guard():
    from kiwoom_trusted_guard import expected_guard as kiwoom_guard

    kg = kiwoom_guard({"KIWOOM_STATE_EPOCH": "3", "ACCOUNT_FINGERPRINT_SECRET": SECRET, "KIWOOM_ACCOUNT_BINDING": "x"})
    data, _sha, _g = _generated()
    assert ms.validation_problems(data, symbols=SYMBOLS, guard=kg)
    with pytest.raises(ms.ManualStateError):
        ms.generate(SYMBOLS, kg)
    for tweak in ({"namespace": "v3-nhplug-demo-x"}, {"namespace": "v03-nhplug-demo"}, {"account_id": "x"},
                  {"broker_mode": "real"}):
        with pytest.raises(ms.ManualStateError):
            ms.generate(SYMBOLS, {**_guard(), **tweak})
    with pytest.raises(ms.ManualStateError):
        ms.generate(SYMBOLS, {**_guard(), "extra": 1})


def test_installed_state_is_adopted_by_regular_load_and_real_guard_check(monkeypatch):
    """운영 채택 경로(`state.load_state` + `account_namespace.guard_problems_adopt`)가 설치될 파일을 그대로 받아들인다."""
    _activate(monkeypatch)
    data, _sha, guard = _generated()
    Path(state._STATE_FILE).write_bytes(data)
    for symbol in SYMBOLS:
        loaded = state.load_state(symbol)
        assert "_state_unavailable" not in loaded
        assert loaded["T"] == 0.0 and loaded["position_qty"] == 0 and loaded["effective_seed"] == 0.0
        assert loaded["account_guard"] == guard
        record = json.loads(data)[symbol]
        assert account_namespace.guard_problems_adopt(
            record["account_guard"], broker="nhplug", broker_mode="demo",
            expected_account_id=pipeline._broker_identity()["account_id"]) == []


@pytest.mark.parametrize("epoch,acct", [("2", ACCT), (EPOCH, "000-00-000002")])
def test_installed_state_is_rejected_by_regular_load_for_other_epoch_or_account(monkeypatch, epoch, acct):
    _activate(monkeypatch, epoch=epoch, acct=acct)
    data, _sha, _g = _generated()
    Path(state._STATE_FILE).write_bytes(data)
    with pytest.raises(RuntimeError, match="계좌 분리"):
        state.load_state("TQQQ")


# ═══════════════ 3. 종목 · 변조 검증 ═══════════════
def test_symbol_pairs_must_match_operational_full_list():
    assert ms.require_symbols_match_operational(SYMS, "") == SYMBOLS  # 비면 NHPlug 기본값(SOXL 은 AMS)
    assert ms.require_symbols_match_operational("SOXL:AMS,TQQQ:NAS", "TQQQ:NAS, SOXL:AMS") == ["SOXL", "TQQQ"]
    for given, operational in (("TQQQ:NAS", ""), ("TQQQ:NAS,SOXL:AMS,QLD:NAS", ""), ("TQQQ:NAS,SOXL:NYS", ""),
                               ("TQQQ:NAS", "TQQQ:NAS,SOXL:AMS")):
        with pytest.raises(ms.ManualStateError):
            ms.require_symbols_match_operational(given, operational)
    for bad in ("", ",", "TQQQ", "TQQQ:NAS,TQQQ:AMS", "TQQQ:", ":NAS", "1ABC:NAS"):
        with pytest.raises(ms.ManualStateError):
            ms.parse_symbol_pairs(bad)


def _mutated(mutator):
    data, _sha, guard = _generated()
    parsed = json.loads(data)
    mutator(parsed)
    return ms.render(parsed), guard


MUTATIONS = {
    "T_nonzero": lambda p: p["TQQQ"].__setitem__("T", 1.0),
    "T_bool": lambda p: p["TQQQ"].__setitem__("T", False),
    "qty_nonzero": lambda p: p["SOXL"].__setitem__("position_qty", 3),
    "net_invested": lambda p: p["TQQQ"].__setitem__("net_invested", 10.0),
    "seed_changed": lambda p: p["TQQQ"].__setitem__("effective_seed", 5000.0),
    "status_unresolved": lambda p: p["TQQQ"].__setitem__("net_invested_status", "unresolved"),
    "ledger": lambda p: p["TQQQ"]["settlement_ledger"].__setitem__("x", {}),
    "orders_meta": lambda p: p["SOXL"]["orders_meta"].__setitem__("o", {}),
    "pending_intent": lambda p: p["TQQQ"].__setitem__("pending_order_intent", {"id": 1}),
    "pending_batch": lambda p: p["TQQQ"].__setitem__("pending_order_batch", {"id": 1}),
    "reverse_active": lambda p: p["TQQQ"].__setitem__("reverse_mode", {"active": True}),
    "watermark": lambda p: p["TQQQ"].__setitem__("last_updated", "2026-01-01T00:00:00+00:00"),
    "ordno_watermark": lambda p: p["TQQQ"].__setitem__("last_processed_ordno", "1"),
    "unknown_field": lambda p: p["TQQQ"].__setitem__("extra", 1),
    "missing_field": lambda p: p["TQQQ"].pop("close_prices"),
    "missing_symbol": lambda p: p.pop("SOXL"),
    "extra_symbol": lambda p: p.__setitem__("QLD", dict(p["TQQQ"])),
}


@pytest.mark.parametrize("name", list(MUTATIONS))
def test_validation_and_install_reject_mutated_state_and_create_nothing(tmp_path, name):
    data, guard = _mutated(MUTATIONS[name])
    assert ms.validation_problems(data, symbols=SYMBOLS, guard=guard)
    source = tmp_path / "bad.json"
    source.write_bytes(data)
    target_dir = tmp_path / "t"
    target_dir.mkdir()
    sha = ms.sha256_hex(data)
    with pytest.raises(ms.ManualStateError):
        ms.install_initial_state(str(source), str(target_dir / ".state.json"), symbols=SYMBOLS, guard=guard,
                                 expected_sha256=sha, ack=ms.install_ack_text(guard, sha))
    assert list(target_dir.iterdir()) == []


@pytest.mark.parametrize(
    "payload",
    [b"", b"   ", b"[]", b"null", b"{", b"\xff\xfe", b'{"TQQQ": NaN}', b'{"TQQQ": {"T": Infinity}}',
     b'{"TQQQ": {}, "TQQQ": {}}', b"x" * 2_000_000],
)
def test_validation_rejects_malformed_payloads(payload):
    assert ms.validation_problems(payload, symbols=SYMBOLS, guard=_guard())


def test_validation_rejects_wrong_hash_guard_symbols_and_noncanonical_format():
    data, sha, guard = _generated()
    assert ms.validation_problems(data, symbols=SYMBOLS, guard=guard, expected_sha256="0" * 64)
    for bad in ("", "abc", sha.upper(), sha[:-1], sha + "0"):
        assert ms.validation_problems(data, symbols=SYMBOLS, guard=guard, expected_sha256=bad)
    for other in (_guard(epoch="2"), _guard(NHPLUG_ACCT_NO="000-00-000002"), _guard(ACCOUNT_FINGERPRINT_SECRET="x")):
        assert ms.validation_problems(data, symbols=SYMBOLS, guard=other)
    assert ms.validation_problems(data, symbols=["TQQQ"], guard=guard)
    assert ms.validation_problems(data, symbols=SYMBOLS + ["QLD"], guard=guard)
    assert ms.validation_problems(json.dumps(json.loads(data)).encode(), symbols=SYMBOLS, guard=guard)


# ═══════════════ 4. 격리: 브로커/config/.env/네트워크/주문 불가 ═══════════════
FORBIDDEN_MODULES = {"broker", "market_data", "telegram", "notifier", "trading_bot", "config", "pipeline",
                     "state", "requests", "dotenv", "urllib3", "http.client"}


def test_modules_import_no_broker_config_network_or_dotenv():
    code = (
        "import sys; sys.path.insert(0, %r); import nhplug_manual_state, runpy; "
        "runpy.run_path(%r, run_name='not_main'); "
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in %r); print('BAD', bad)"
    ) % (str(ROOT / "src"), str(CLI_PATH), sorted(FORBIDDEN_MODULES))
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "BAD []"


def test_static_imports_and_no_order_or_credential_surface():
    for path in (MODULE_PATH, CLI_PATH):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert not (imported & FORBIDDEN_MODULES), (path, imported & FORBIDDEN_MODULES)
        for token in ("place_order", "cancel_order", "load_dotenv", "NHPLUG_APP_KEY", "NHPLUG_APP_SECRET",
                      "app_secret", "make_guard(", "current_account_guard", "namespace_for("):
            assert token not in text, (path, token)


def test_cli_does_not_read_dotenv_or_epoch_from_cwd(tmp_path):
    (tmp_path / ".env").write_text("NHPLUG_STATE_EPOCH=99\nNHPLUG_ACCT_NO=evil\n", encoding="utf-8")
    out = tmp_path / "s.json"
    result = _cli(["generate", "--symbols", SYMS, "--operational-symbols", SYMS,
                   "--epoch", EPOCH, "--out", str(out)], cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert ms.validation_problems(out.read_bytes(), symbols=SYMBOLS, guard=_guard()) == []


def test_cli_generate_validate_never_prints_secret_or_account_and_refuses_overwrite(tmp_path):
    out = tmp_path / "s.json"
    gen = _cli(["generate", "--symbols", SYMS, "--operational-symbols", SYMS,
                "--epoch", EPOCH, "--out", str(out)])
    assert gen.returncode == 0, gen.stdout + gen.stderr
    sha = ms.sha256_hex(out.read_bytes())
    guard = _guard()
    assert f"sha256={sha}" in gen.stdout and f"guard_digest={ms.provenance_digest(guard)}" in gen.stdout
    ok = _cli(["validate", "--file", str(out), *_cli_args(sha, guard)])
    assert ok.returncode == 0
    for result in (gen, ok):
        assert SECRET not in result.stdout + result.stderr and ACCT not in result.stdout + result.stderr
    again = _cli(["generate", "--symbols", SYMS, "--operational-symbols", SYMS,
                  "--epoch", EPOCH, "--out", str(out)])
    assert again.returncode == 1 and "이미 존재" in again.stdout
    assert _cli(["validate", "--file", str(out), *_cli_args("0" * 64, guard)]).returncode == 1
    assert _cli(["validate", "--file", str(out), "--symbols", SYMS, "--operational-symbols", SYMS,
                 "--epoch", "2", "--expected-sha256", sha]
                ).returncode == 1
    assert _cli(["validate", "--file", str(out), *_cli_args(sha, guard)],
                env=_env(NHPLUG_ACCT_NO="000-00-000002")).returncode == 1
    assert _cli(["validate", "--file", str(out), *_cli_args(sha, guard)], env={}).returncode == 1
    assert _cli(["validate", "--file", str(out), "--symbols", "TQQQ:NAS", "--operational-symbols", SYMS, "--epoch", EPOCH,
                 "--expected-sha256", sha]).returncode == 1
    partial_out = tmp_path / "partial.json"
    partial = _cli(["generate", "--symbols", "TQQQ:NAS", "--operational-symbols", SYMS,
                    "--epoch", EPOCH, "--out", str(partial_out)])
    assert partial.returncode == 1 and not partial_out.exists()


def test_cli_check_symbols():
    assert _cli(["check-symbols", "--symbols", SYMS]).returncode == 0
    assert _cli(["check-symbols", "--symbols", "TQQQ:NAS"]).returncode == 1
    assert cli.main(["check-symbols", "--symbols", "TQQQ:NAS"], env={}) == 1
    assert cli.main(["check-symbols", "--symbols", SYMS, "--operational", "TQQQ:NAS,SOXL:NYS"], env={}) == 1


# ═══════════════ 5. 설치: 확인 문구 + no-clobber ═══════════════
def _stage(tmp_path):
    data, sha, guard = _generated()
    source = tmp_path / "initial.json"
    source.write_bytes(data)
    return source, tmp_path / "installed" / ".state.json", sha, guard


def _install(source, target, sha, guard, ack=None):
    target.parent.mkdir(exist_ok=True)
    return ms.install_initial_state(
        str(source), str(target), symbols=SYMBOLS, guard=guard, expected_sha256=sha,
        ack=ms.install_ack_text(guard, sha) if ack is None else ack,
    )


def test_install_succeeds_atomically_with_private_mode_and_no_temp_leftovers(tmp_path):
    source, target, sha, guard = _stage(tmp_path)
    assert _install(source, target, sha, guard) == sha
    assert target.read_bytes() == source.read_bytes()
    assert (target.stat().st_mode & 0o777) == 0o600
    assert [p.name for p in target.parent.iterdir()] == [".state.json"]


def test_ack_text_binds_namespace_guard_digest_and_hash():
    _data, sha, guard = _generated()
    ack = ms.install_ack_text(guard, sha)
    assert guard["namespace"] in ack and ms.provenance_digest(guard) in ack and sha in ack
    assert ack != ms.install_ack_text(_guard(epoch="2"), sha)
    assert ack != ms.install_ack_text(_guard(NHPLUG_ACCT_NO="000-00-000002"), sha)
    assert ack != ms.install_ack_text(guard, "0" * 64)


@pytest.mark.parametrize("ack", ["", "yes", "INSTALL", "install v3-nhplug-demo", None])
def test_install_requires_exact_acknowledgement_and_creates_nothing(tmp_path, ack):
    source, target, sha, guard = _stage(tmp_path)
    target.parent.mkdir()
    with pytest.raises(ms.ManualStateError, match="확인 문구"):
        ms.install_initial_state(str(source), str(target), symbols=SYMBOLS, guard=guard,
                                 expected_sha256=sha, ack=ack)
    assert list(target.parent.iterdir()) == []


def test_install_refuses_other_epoch_ack_wrong_hash_wrong_guard_and_bad_source(tmp_path):
    source, target, sha, guard = _stage(tmp_path)
    for ack in (ms.install_ack_text(_guard(epoch="2"), sha), ms.install_ack_text(guard, "1" * 64)):
        with pytest.raises(ms.ManualStateError):
            _install(source, target, sha, guard, ack=ack)
    with pytest.raises(ms.ManualStateError):
        _install(source, target, "0" * 64, guard)
    with pytest.raises(ms.ManualStateError):
        _install(source, target, sha, _guard(epoch="2"))
    link = tmp_path / "link.json"
    link.symlink_to(source)
    with pytest.raises(ms.ManualStateError):
        _install(link, target, sha, guard)  # 소스가 심볼릭 링크
    with pytest.raises(ms.ManualStateError):
        _install(tmp_path / "nope.json", target, sha, guard)
    with pytest.raises(ms.ManualStateError):
        _install(tmp_path, target, sha, guard)  # 디렉터리
    assert list(target.parent.iterdir()) == []


def test_install_refuses_missing_or_linked_parent(tmp_path):
    source, _t, sha, guard = _stage(tmp_path)
    ack = ms.install_ack_text(guard, sha)
    with pytest.raises(ms.ManualStateError):
        ms.install_initial_state(str(source), str(tmp_path / "nodir" / ".state.json"), symbols=SYMBOLS,
                                 guard=guard, expected_sha256=sha, ack=ack)
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "via").symlink_to(real)
    with pytest.raises(ms.ManualStateError):
        ms.install_initial_state(str(source), str(tmp_path / "via" / ".state.json"), symbols=SYMBOLS,
                                 guard=guard, expected_sha256=sha, ack=ack)
    assert list(real.iterdir()) == []


def test_install_never_overwrites_existing_target_of_any_kind(tmp_path):
    source, target, sha, guard = _stage(tmp_path)
    target.parent.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")

    target.write_text("existing state", encoding="utf-8")
    with pytest.raises(ms.ManualStateError, match="이미 존재"):
        _install(source, target, sha, guard)
    assert target.read_text(encoding="utf-8") == "existing state"
    target.unlink()

    target.symlink_to(outside)  # 살아있는 심볼릭 링크
    with pytest.raises(ms.ManualStateError, match="이미 존재"):
        _install(source, target, sha, guard)
    assert outside.read_text(encoding="utf-8") == "keep" and target.is_symlink()
    target.unlink()

    target.symlink_to(tmp_path / "dangling")  # 끊어진 링크 — 따라가서 만들지 않는다
    with pytest.raises(ms.ManualStateError, match="이미 존재"):
        _install(source, target, sha, guard)
    assert not (tmp_path / "dangling").exists()
    target.unlink()

    target.mkdir()
    with pytest.raises(ms.ManualStateError, match="이미 존재"):
        _install(source, target, sha, guard)
    target.rmdir()
    assert list(target.parent.iterdir()) == []  # 실패가 임시 파일을 남기지 않음


def test_repeated_install_is_refused_and_bytes_unchanged(tmp_path):
    source, target, sha, guard = _stage(tmp_path)
    _install(source, target, sha, guard)
    before = target.read_bytes()
    for _ in range(3):
        with pytest.raises(ms.ManualStateError, match="이미 존재"):
            _install(source, target, sha, guard)
    assert target.read_bytes() == before


def test_link_failure_mid_install_leaves_no_partial_target(tmp_path, monkeypatch):
    source, target, sha, guard = _stage(tmp_path)
    monkeypatch.setattr(os, "link", MagicMock(side_effect=OSError("boom")))
    with pytest.raises(ms.ManualStateError):
        _install(source, target, sha, guard)
    assert not target.exists() and list(target.parent.iterdir()) == []


def test_cli_install_end_to_end_each_refusal_then_success_then_no_clobber(tmp_path):
    data, sha, guard = _generated()
    source = tmp_path / "initial.json"
    source.write_bytes(data)
    target_dir = tmp_path / "cache"
    target_dir.mkdir()
    target = target_dir / ".state.json"
    ack = _cli(["ack-text", "--symbols", SYMS, "--operational-symbols", SYMS,
                "--epoch", EPOCH, "--expected-sha256", sha]).stdout.strip()
    assert ack == ms.install_ack_text(guard, sha)
    base = ["install", "--source", str(source), "--target", str(target), *_cli_args(sha, guard)]

    assert _cli([*base, "--ack", "no"]).returncode == 1 and not target.exists()
    wrong_digest = ["install", "--source", str(source), "--target", str(target), "--symbols", SYMS,
                    "--operational-symbols", SYMS,
                    "--epoch", EPOCH, "--expected-sha256", sha, "--expected-guard-digest", "0" * 64, "--ack", ack]
    assert _cli(wrong_digest).returncode == 1 and not target.exists()
    assert _cli([*base, "--ack", ack], env=_env(NHPLUG_ACCT_NO="000-00-000002")).returncode == 1
    assert not target.exists()

    ok = _cli([*base, "--ack", ack])
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert target.read_bytes() == data
    assert SECRET not in ok.stdout + ok.stderr and ACCT not in ok.stdout + ok.stderr
    again = _cli([*base, "--ack", ack])
    assert again.returncode == 1 and target.read_bytes() == data
    restored = _cli(["verify-restored", "--file", str(target), *_cli_args(sha, guard)])
    assert restored.returncode == 0, restored.stdout + restored.stderr


def test_verify_restored_rejects_tampered_or_linked_files(tmp_path):
    data, sha, guard = _generated()
    good = tmp_path / "good.json"
    good.write_bytes(data)
    args = _cli_args(sha, guard)
    assert _cli(["verify-restored", "--file", str(good), *args]).returncode == 0
    cases = {
        "tampered": data.replace(b'"T": 0.0', b'"T": 1.0', 1),
        "truncated": data[: len(data) // 2],
        "empty": b"",
        "partial_symbols": ms.render({"TQQQ": json.loads(data)["TQQQ"]}),
    }
    for name, payload in cases.items():
        f = tmp_path / f"{name}.json"
        f.write_bytes(payload)
        assert _cli(["verify-restored", "--file", str(f), *args]).returncode == 1, name
    link = tmp_path / "link.json"
    link.symlink_to(good)
    assert _cli(["verify-restored", "--file", str(link), *args]).returncode == 1


# ═══════════════ 6. 런북 (정적 문서 확인 — 사람 절차는 기술 보증이 아님) ═══════════════
def test_runbook_documents_split_caches_probe_distinction_and_approval_boundaries():
    text = DOC.read_text(encoding="utf-8")
    assert "PR #37" in text and "expiry-v" in text and "state-v" in text
    assert "읽기 전용 조회" in text and "주문 거부 프로브" in text
    assert "nhplug_manual_transition.py" in text and "별도 승인" in text
    assert "예상 만료" in text and "계좌 유효성" in text
    assert "같은 캐시 키/복원·저장 path 목록에 포함" not in text  # PR #37 이전의 잘못된 설명
