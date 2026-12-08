"""Kiwoom Demo 수동 전환 — 기술 요건 테스트 (오프라인 · 합성 임시 파일/gpg 만 사용).

브로커 API·계정·운영 state/캐시·Actions 는 쓰지 않습니다. conftest 가 HTTP/소켓을 막고 state 경로를
임시로 격리합니다. **절차(사람) 요건은 맨 아래 '절차 문서' 섹션에서 문서 존재만 따로 확인**합니다 —
기술적으로 강제되지 않는 항목(운영 중 재초기화 금지 등)을 기술 보증처럼 테스트하지 않습니다.
"""
import ast
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import config  # noqa: E402
import kiwoom_manual_state as ms  # noqa: E402
import kiwoom_manual_transition as cli  # noqa: E402
import kiwoom_trusted_guard as trusted  # noqa: E402
import pipeline  # noqa: E402
import state  # noqa: E402
import trading_bot  # noqa: E402

SECRET = "unit-test-fingerprint-secret"
LABEL = "acct-A"
EPOCH = "2"
SYMS = "TQQQ:NAS,SOXL:NYS"
SYMBOLS = ["TQQQ", "SOXL"]
CLI_PATH = ROOT / "ops" / "kiwoom_manual_transition.py"
WORKFLOW = ROOT / ".github" / "workflows" / "kiwoom_manual_state_install.yml"
DOC = ROOT / "docs" / "kiwoom-demo-manual-transition.md"


def _env(**over):
    env = {"ACCOUNT_FINGERPRINT_SECRET": SECRET, "KIWOOM_ACCOUNT_BINDING": LABEL}
    env.update(over)
    return env


def _guard(epoch=EPOCH, **over):
    return ms.guard_from_env(_env(**over), epoch)


def _generated(guard=None, symbols=SYMBOLS):
    guard = guard or _guard()
    data, sha = ms.generate(symbols, guard)
    return data, sha, guard


def _activate(monkeypatch, epoch=EPOCH, label=LABEL, mode="demo", broker="kiwoom"):
    """config/trading_bot 를 Kiwoom Demo 로 고정 (실제 _broker_identity 경로 사용)."""
    monkeypatch.setattr(config, "BROKER", broker)
    monkeypatch.setattr(config, "BROKER_MODE", mode)
    monkeypatch.setattr(config, "KIWOOM_STATE_EPOCH", epoch)
    monkeypatch.setattr(trading_bot, "BROKER", broker)
    monkeypatch.setattr(trading_bot, "BROKER_MODE", mode)
    monkeypatch.setattr(config, "BROKER_CONFIG", {"app_key": "k", "app_secret": "s"}, raising=False)
    monkeypatch.setenv("ACCOUNT_FINGERPRINT_SECRET", SECRET)
    monkeypatch.setenv("KIWOOM_ACCOUNT_BINDING", label)


def _cli(args, env=None, cwd=None):
    run_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    run_env.update(_env() if env is None else env)
    return subprocess.run(
        [sys.executable, "-I", str(CLI_PATH), *args],
        env=run_env, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=60,
    )


def _cli_args(sha, guard, **extra):
    return ["--symbols", SYMS, "--epoch", EPOCH, "--expected-sha256", sha,
            "--expected-guard-digest", trusted.provenance_digest(guard)]


# ═══════════════ 1. 생성 · 검증 (오프라인, 주문 불가) ═══════════════
def test_generated_state_is_deterministic_full_symbol_set_and_initial():
    data, sha, guard = _generated()
    assert (data, sha) == ms.generate(SYMBOLS, guard)  # 같은 입력 = 같은 바이트/해시 (재생성은 주문이 아님)
    parsed = json.loads(data)
    assert sorted(parsed) == sorted(SYMBOLS)
    assert guard["namespace"] == "v2-kiwoom-demo"
    for record in parsed.values():
        assert record["T"] == 0 and record["position_qty"] == 0 and record["net_invested"] == 0
        assert record["net_invested_status"] == "valid"
        assert record["settlement_ledger"] == {} and record["orders_meta"] == {}
        assert record["sell_t_effects"] == {} and record["reverse_mode"] == {}
        assert record["pending_order_intent"] is None and record["pending_order_batch"] is None
        assert record["last_settlement_id"] == "" and record["last_updated"] == ""
        assert record["account_guard"] == guard
    assert ms.validation_problems(data, symbols=SYMBOLS, guard=guard, expected_sha256=sha) == []


def test_initial_record_shape_matches_real_state_record(monkeypatch):
    """수동 도구의 레코드 키/값이 `state._state_record` 가 저장하는 모양과 어긋나지 않는다 (드리프트 방지)."""
    _activate(monkeypatch)
    loaded = {"position_qty": 0, "net_invested_status": "valid", "state_version": "v2"}
    real = state._state_record(loaded)
    mine = ms.initial_record(_guard())
    assert set(real) == set(mine)
    assert real == mine


def test_guard_is_computed_by_trusted_guard_and_binds_epoch_and_label():
    base = _guard()
    assert base == trusted.expected_guard(
        {"KIWOOM_STATE_EPOCH": EPOCH, "ACCOUNT_FINGERPRINT_SECRET": SECRET, "KIWOOM_ACCOUNT_BINDING": LABEL}
    )
    assert _guard(epoch="3")["namespace"] == "v3-kiwoom-demo"
    assert _guard(KIWOOM_ACCOUNT_BINDING="acct-B")["account_id"] != base["account_id"]
    assert _guard(ACCOUNT_FINGERPRINT_SECRET="other")["account_id"] != base["account_id"]
    for bad in ("", "0", "01", "100", "abc", " 2", None):
        with pytest.raises(ms.ManualStateError):
            ms.guard_from_env(_env(), bad)
    with pytest.raises(ms.ManualStateError):
        ms.guard_from_env({"ACCOUNT_FINGERPRINT_SECRET": SECRET}, EPOCH)  # 라벨 없음
    with pytest.raises(ms.ManualStateError):
        ms.guard_from_env({"KIWOOM_ACCOUNT_BINDING": LABEL}, EPOCH)  # 비밀값 없음
    with pytest.raises(ms.ManualStateError, match="epoch"):
        ms.guard_from_env(_env(KIWOOM_STATE_EPOCH="3"), "2")  # 환경 epoch 와 불일치


@pytest.mark.parametrize("raw", ["", " ", ",", "TQQQ,TQQQ", "TQQQ:NAS,tqqq:AMS", "TQ QQ", "1ABC", "T" * 12, "TQQQ,,SOXL"])
def test_symbol_parsing_rejects_bad_input(raw):
    with pytest.raises(ms.ManualStateError):
        ms.parse_symbols(raw)


def test_symbol_parsing_accepts_symbols_env_format_and_bare_symbols():
    assert ms.parse_symbols("TQQQ:NAS,SOXL:NYS") == ["TQQQ", "SOXL"]
    assert ms.parse_symbols(" tqqq , soxl ") == ["TQQQ", "SOXL"]
    assert ms.parse_symbols("BRK.B") == ["BRK.B"]


def _mutated(mutator):
    data, sha, guard = _generated()
    parsed = json.loads(data)
    mutator(parsed)
    return ms.render(parsed), guard


MUTATIONS = {
    "T_nonzero": lambda p: p["TQQQ"].__setitem__("T", 1.0),
    "T_bool": lambda p: p["TQQQ"].__setitem__("T", False),
    "qty_nonzero": lambda p: p["SOXL"].__setitem__("position_qty", 3),
    "qty_none": lambda p: p["SOXL"].__setitem__("position_qty", None),
    "net_invested": lambda p: p["TQQQ"].__setitem__("net_invested", 10.0),
    "status_unresolved": lambda p: p["TQQQ"].__setitem__("net_invested_status", "unresolved"),
    "ledger": lambda p: p["TQQQ"]["settlement_ledger"].__setitem__("x", {}),
    "orders_meta": lambda p: p["TQQQ"]["orders_meta"].__setitem__("o", {}),
    "fence": lambda p: p["TQQQ"].__setitem__("pending_order_intent", {"id": 1}),
    "reverse_active": lambda p: p["TQQQ"].__setitem__("reverse_mode", {"active": True}),
    "watermark": lambda p: p["TQQQ"].__setitem__("last_updated", "2026-01-01T00:00:00+00:00"),
    "unknown_field": lambda p: p["TQQQ"].__setitem__("extra", 1),
    "missing_field": lambda p: p["TQQQ"].pop("close_prices"),
    "missing_symbol": lambda p: p.pop("SOXL"),
    "extra_symbol": lambda p: p.__setitem__("QLD", dict(p["TQQQ"])),
    "no_guard": lambda p: p["TQQQ"].pop("account_guard"),
    "guard_account_changed": lambda p: p["TQQQ"]["account_guard"].__setitem__("account_id", "hmac-sha256:" + "0" * 64),
    "guard_namespace_changed": lambda p: p["SOXL"]["account_guard"].__setitem__("namespace", "v3-kiwoom-demo"),
    "guard_broker_changed": lambda p: p["SOXL"]["account_guard"].__setitem__("broker", "nhplug"),
    "toplevel_not_dict": None,
}


@pytest.mark.parametrize("name", [k for k, v in MUTATIONS.items() if v])
def test_validation_rejects_mutated_state(name):
    data, guard = _mutated(MUTATIONS[name])
    assert ms.validation_problems(data, symbols=SYMBOLS, guard=guard)
    with pytest.raises(ms.ManualStateError):
        ms.require_valid(data, symbols=SYMBOLS, guard=guard)


@pytest.mark.parametrize(
    "payload",
    [
        b"", b"   ", b"[]", b"null", b"{", b"\xff\xfe", b'{"TQQQ": NaN}', b'{"TQQQ": {"T": Infinity}}',
        b'{"TQQQ": {"T": -Infinity}}', b'{"TQQQ": {}, "TQQQ": {}}', b"x" * 2_000_000,
    ],
)
def test_validation_rejects_malformed_payloads(payload):
    assert ms.validation_problems(payload, symbols=SYMBOLS, guard=_guard())


def test_validation_rejects_nan_inside_otherwise_valid_state_and_duplicates():
    data, _sha, guard = _generated()
    text = data.decode().replace('"T": 0.0', '"T": NaN', 1)
    assert ms.validation_problems(text.encode(), symbols=SYMBOLS, guard=guard)
    dup = data.decode().replace('"TQQQ": {', '"TQQQ": {"T": 0.0, "T": 0.0,', 1)
    assert any("중복" in p for p in ms.validation_problems(dup.encode(), symbols=SYMBOLS, guard=guard))


def test_validation_rejects_non_canonical_formatting_and_wrong_guard_and_wrong_hash():
    data, sha, guard = _generated()
    loose = json.dumps(json.loads(data)).encode()  # 같은 내용, 다른 직렬화 → 해시 의미가 달라져 거부
    assert ms.validation_problems(loose, symbols=SYMBOLS, guard=guard)
    for other in (_guard(epoch="3"), _guard(KIWOOM_ACCOUNT_BINDING="acct-B"), _guard(ACCOUNT_FINGERPRINT_SECRET="x")):
        assert ms.validation_problems(data, symbols=SYMBOLS, guard=other)
    assert ms.validation_problems(data, symbols=SYMBOLS, guard=guard, expected_sha256="0" * 64)
    for bad in ("", "abc", sha.upper(), sha[:-1], sha + "0", None and sha):
        if bad is None:
            continue
        assert ms.validation_problems(data, symbols=SYMBOLS, guard=guard, expected_sha256=bad)
    assert ms.validation_problems(data, symbols=["TQQQ"], guard=guard)  # 설정 종목 집합과 불일치(extra)
    assert ms.validation_problems(data, symbols=SYMBOLS + ["QLD"], guard=guard)  # missing


def test_initial_state_keeps_strategy_parameters_untouched():
    """전략 파라미터(시드/분할)는 state 에 넣지 않는다 — effective_seed 는 0 으로 두고 전략이 정한다."""
    data, _sha, _guard_ = _generated()
    for record in json.loads(data).values():
        assert record["effective_seed"] == 0.0
        assert "splits" not in record and "seed" not in record


# ═══════════════ 2. 격리: 주문/브로커/네트워크/.env 불가 ═══════════════
FORBIDDEN_MODULES = {"broker", "market_data", "telegram", "notifier", "trading_bot", "config", "pipeline",
                     "state", "requests", "dotenv", "urllib3", "http.client"}


def test_modules_import_no_broker_config_network_or_dotenv():
    code = (
        "import sys; sys.path.insert(0, %r); import kiwoom_manual_state, runpy; "
        "runpy.run_path(%r, run_name='not_main'); "
        "bad = sorted(m for m in sys.modules if m.split('.')[0] in %r); print('BAD', bad)"
    ) % (str(ROOT / "src"), str(CLI_PATH), sorted(FORBIDDEN_MODULES))
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "BAD []"


def test_static_imports_and_no_order_surface():
    for path in (ROOT / "src" / "kiwoom_manual_state.py", CLI_PATH):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert not (imported & FORBIDDEN_MODULES), (path, imported & FORBIDDEN_MODULES)
        text = path.read_text(encoding="utf-8")
        for token in ("place_order", "cancel_order", "load_dotenv", "KIWOOM_APP_KEY", "app_secret"):
            assert token not in text, (path, token)


def test_cli_does_not_read_dotenv_or_epoch_from_cwd(tmp_path):
    (tmp_path / ".env").write_text("KIWOOM_STATE_EPOCH=99\nKIWOOM_ACCOUNT_BINDING=evil\n", encoding="utf-8")
    out = tmp_path / "s.json"
    result = _cli(["generate", "--symbols", SYMS, "--epoch", EPOCH, "--out", str(out)], cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert ms.validation_problems(out.read_bytes(), symbols=SYMBOLS, guard=_guard()) == []


def test_cli_generate_validate_and_secret_is_never_printed(tmp_path):
    out = tmp_path / "s.json"
    gen = _cli(["generate", "--symbols", SYMS, "--epoch", EPOCH, "--out", str(out)])
    assert gen.returncode == 0, gen.stdout + gen.stderr
    assert SECRET not in gen.stdout + gen.stderr
    sha = ms.sha256_hex(out.read_bytes())
    assert f"sha256={sha}" in gen.stdout
    guard = _guard()
    ok = _cli(["validate", "--file", str(out), *_cli_args(sha, guard)])
    assert ok.returncode == 0 and SECRET not in ok.stdout + ok.stderr
    # 이미 있는 출력 경로는 덮어쓰지 않는다
    again = _cli(["generate", "--symbols", SYMS, "--epoch", EPOCH, "--out", str(out)])
    assert again.returncode == 1 and "이미 존재" in again.stdout
    # 기대 해시/가드/종목/epoch 오류
    assert _cli(["validate", "--file", str(out), *_cli_args("0" * 64, guard)]).returncode == 1
    wrong_epoch = _cli(["validate", "--file", str(out), "--symbols", SYMS, "--epoch", "3", "--expected-sha256", sha])
    assert wrong_epoch.returncode == 1
    wrong_label = _cli(["validate", "--file", str(out), *_cli_args(sha, guard)], env=_env(KIWOOM_ACCOUNT_BINDING="x"))
    assert wrong_label.returncode == 1
    missing_env = _cli(["validate", "--file", str(out), *_cli_args(sha, guard)], env={})
    assert missing_env.returncode == 1
    one_symbol = _cli(["validate", "--file", str(out), "--symbols", "TQQQ:NAS", "--epoch", EPOCH, "--expected-sha256", sha])
    assert one_symbol.returncode == 1


# ═══════════════ 3. 수동 설치 (명시 확인 + no-clobber) ═══════════════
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


def test_install_succeeds_and_installed_bytes_equal_source(tmp_path):
    source, target, sha, guard = _stage(tmp_path)
    assert _install(source, target, sha, guard) == sha
    assert target.read_bytes() == source.read_bytes()
    assert (target.stat().st_mode & 0o777) == 0o600
    assert [p.name for p in target.parent.iterdir()] == [".state.json"]  # 임시 파일 잔존 없음


def test_ack_text_binds_namespace_guard_digest_and_hash():
    data, sha, guard = _generated()
    ack = ms.install_ack_text(guard, sha)
    assert guard["namespace"] in ack and trusted.provenance_digest(guard) in ack and sha in ack
    assert ack != ms.install_ack_text(_guard(epoch="3"), sha)
    assert ack != ms.install_ack_text(_guard(KIWOOM_ACCOUNT_BINDING="b"), sha)
    assert ack != ms.install_ack_text(guard, "0" * 64)


@pytest.mark.parametrize("ack", ["", "yes", "INSTALL", "install v2-kiwoom-demo", None])
def test_install_requires_exact_acknowledgement_and_creates_nothing(tmp_path, ack):
    source, target, sha, guard = _stage(tmp_path)
    target.parent.mkdir()
    with pytest.raises(ms.ManualStateError, match="확인 문구"):
        ms.install_initial_state(str(source), str(target), symbols=SYMBOLS, guard=guard,
                                 expected_sha256=sha, ack=ack)
    assert list(target.parent.iterdir()) == []


def test_install_ack_for_other_epoch_or_hash_is_refused(tmp_path):
    source, target, sha, guard = _stage(tmp_path)
    for ack in (ms.install_ack_text(_guard(epoch="3"), sha), ms.install_ack_text(guard, "1" * 64)):
        with pytest.raises(ms.ManualStateError):
            _install(source, target, sha, guard, ack=ack)
    assert not target.exists()


@pytest.mark.parametrize("name", [k for k, v in MUTATIONS.items() if v])
def test_install_validates_before_creating_anything(tmp_path, name):
    data, guard = _mutated(MUTATIONS[name])
    source = tmp_path / "bad.json"
    source.write_bytes(data)
    target = tmp_path / "t" / ".state.json"
    target.parent.mkdir()
    sha = ms.sha256_hex(data)
    with pytest.raises(ms.ManualStateError):
        ms.install_initial_state(str(source), str(target), symbols=SYMBOLS, guard=guard,
                                 expected_sha256=sha, ack=ms.install_ack_text(guard, sha))
    assert list(target.parent.iterdir()) == []


def test_install_refuses_wrong_hash_wrong_guard_and_bad_source(tmp_path):
    source, target, sha, guard = _stage(tmp_path)
    with pytest.raises(ms.ManualStateError):
        _install(source, target, "0" * 64, guard)
    with pytest.raises(ms.ManualStateError):
        _install(source, target, sha, _guard(epoch="3"))
    link = tmp_path / "link.json"
    link.symlink_to(source)
    with pytest.raises(ms.ManualStateError):
        _install(link, target, sha, guard)  # 소스가 심볼릭 링크
    with pytest.raises(ms.ManualStateError):
        _install(tmp_path / "nope.json", target, sha, guard)
    with pytest.raises(ms.ManualStateError):
        _install(tmp_path, target, sha, guard)  # 디렉터리
    assert not target.exists()


def test_install_refuses_missing_or_linked_parent(tmp_path):
    source, _t, sha, guard = _stage(tmp_path)
    with pytest.raises(ms.ManualStateError):
        ms.install_initial_state(str(source), str(tmp_path / "nodir" / ".state.json"), symbols=SYMBOLS,
                                 guard=guard, expected_sha256=sha, ack=ms.install_ack_text(guard, sha))
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "via").symlink_to(real)
    with pytest.raises(ms.ManualStateError):
        ms.install_initial_state(str(source), str(tmp_path / "via" / ".state.json"), symbols=SYMBOLS,
                                 guard=guard, expected_sha256=sha, ack=ms.install_ack_text(guard, sha))
    assert list(real.iterdir()) == []


def test_install_never_overwrites_existing_target_of_any_kind(tmp_path):
    source, target, sha, guard = _stage(tmp_path)
    target.parent.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")

    target.write_text("existing state", encoding="utf-8")  # 일반 파일
    with pytest.raises(ms.ManualStateError, match="이미 존재"):
        _install(source, target, sha, guard)
    assert target.read_text(encoding="utf-8") == "existing state"
    target.unlink()

    target.symlink_to(outside)  # 살아있는 심볼릭 링크
    with pytest.raises(ms.ManualStateError, match="이미 존재"):
        _install(source, target, sha, guard)
    assert outside.read_text(encoding="utf-8") == "keep" and target.is_symlink()
    target.unlink()

    target.symlink_to(tmp_path / "dangling")  # 끊어진 링크 — 따라가서 새로 만들지 않는다
    with pytest.raises(ms.ManualStateError, match="이미 존재"):
        _install(source, target, sha, guard)
    assert not (tmp_path / "dangling").exists()
    target.unlink()

    target.mkdir()  # 디렉터리
    with pytest.raises(ms.ManualStateError, match="이미 존재"):
        _install(source, target, sha, guard)
    target.rmdir()
    # 실패들이 임시 파일을 남기지 않았다
    assert [p.name for p in target.parent.iterdir()] == []


def test_repeated_install_second_attempt_is_refused_and_bytes_unchanged(tmp_path):
    source, target, sha, guard = _stage(tmp_path)
    _install(source, target, sha, guard)
    before = target.read_bytes()
    for _ in range(3):
        with pytest.raises(ms.ManualStateError, match="이미 존재"):
            _install(source, target, sha, guard)
    assert target.read_bytes() == before


def test_post_failure_mid_write_leaves_no_partial_target(tmp_path, monkeypatch):
    source, target, sha, guard = _stage(tmp_path)
    monkeypatch.setattr(ms.os, "link", MagicMock(side_effect=OSError("boom")))
    with pytest.raises(ms.ManualStateError):
        _install(source, target, sha, guard)
    assert not target.exists() and list(target.parent.iterdir()) == []


_RACE_WORKER = r"""
import sys
sys.path.insert(0, {src!r})
import kiwoom_manual_state as ms, time
epoch, label, source, target, start = sys.argv[1:6]
guard = ms.guard_from_env({{"ACCOUNT_FINGERPRINT_SECRET": {secret!r}, "KIWOOM_ACCOUNT_BINDING": label}}, epoch)
data = ms.read_regular_file(source)
sha = ms.sha256_hex(data)
while time.time() < float(start):
    pass
try:
    ms.install_initial_state(source, target, symbols=["TQQQ", "SOXL"], guard=guard, expected_sha256=sha,
                             ack=ms.install_ack_text(guard, sha))
    print("WON", sha)
except ms.ManualStateError as error:
    print("REFUSED")
"""


def _race(tmp_path, variants):
    import time

    target_dir = tmp_path / "race"
    target_dir.mkdir()
    target = target_dir / ".state.json"
    start = time.time() + 1.5
    code = _RACE_WORKER.format(src=str(ROOT / "src"), secret=SECRET)
    procs = []
    for i, (epoch, label) in enumerate(variants):
        guard = ms.guard_from_env(_env(KIWOOM_ACCOUNT_BINDING=label), epoch)
        data, _sha = ms.generate(SYMBOLS, guard)
        source = tmp_path / f"src{i}.json"
        source.write_bytes(data)
        procs.append(subprocess.Popen(
            [sys.executable, "-I", "-c", code, epoch, label, str(source), str(target), str(start)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
    outs = [p.communicate(timeout=60) for p in procs]
    assert all(p.returncode == 0 for p in procs), outs
    return target, [o[0].strip().splitlines()[-1] for o in outs]


def test_concurrent_same_source_install_has_exactly_one_winner(tmp_path):
    target, results = _race(tmp_path, [(EPOCH, LABEL)] * 8)
    assert sum(r.startswith("WON") for r in results) == 1 and results.count("REFUSED") == 7, results
    assert ms.sha256_hex(target.read_bytes()) == next(r for r in results if r.startswith("WON")).split()[1]
    assert [p.name for p in target.parent.iterdir()] == [".state.json"]


def test_concurrent_different_run_inputs_leave_one_complete_valid_state(tmp_path):
    variants = [("2", "acct-A"), ("3", "acct-A"), ("2", "acct-B"), ("4", "acct-C")] * 2
    target, results = _race(tmp_path, variants)
    assert sum(r.startswith("WON") for r in results) == 1, results
    winner_sha = next(r for r in results if r.startswith("WON")).split()[1]
    assert ms.sha256_hex(target.read_bytes()) == winner_sha  # 섞이거나 부분적인 내용 없음
    assert [p.name for p in target.parent.iterdir()] == [".state.json"]


def test_cli_install_end_to_end_and_each_refusal(tmp_path):
    data, sha, guard = _generated()
    source = tmp_path / "initial.json"
    source.write_bytes(data)
    target_dir = tmp_path / "cache"
    target_dir.mkdir()
    target = target_dir / ".state.json"
    ack = _cli(["ack-text", "--symbols", SYMS, "--epoch", EPOCH, "--expected-sha256", sha]).stdout.strip()
    assert ack == ms.install_ack_text(guard, sha)
    base = ["install", "--source", str(source), "--target", str(target), *_cli_args(sha, guard)]

    assert _cli([*base, "--ack", "no"]).returncode == 1 and not target.exists()
    wrong_digest = ["install", "--source", str(source), "--target", str(target), "--symbols", SYMS,
                    "--epoch", EPOCH, "--expected-sha256", sha, "--expected-guard-digest", "0" * 64, "--ack", ack]
    assert _cli(wrong_digest).returncode == 1 and not target.exists()
    assert _cli([*base, "--ack", ack], env=_env(KIWOOM_ACCOUNT_BINDING="other")).returncode == 1
    assert not target.exists()

    ok = _cli([*base, "--ack", ack])
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert target.read_bytes() == data
    again = _cli([*base, "--ack", ack])
    assert again.returncode == 1 and target.read_bytes() == data


# ═══════════════ 4. 암호화 왕복 + 새 프로세스 복원 검증 ═══════════════
def _gpg(args, passphrase, home):
    return subprocess.run(
        ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback", "--passphrase-fd", "0", *args],
        input=passphrase, env={"GNUPGHOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        capture_output=True, text=True, timeout=120,
    )


@pytest.fixture
def gpg_home(tmp_path):
    import shutil

    if not shutil.which("gpg"):
        pytest.skip("gpg 없음")
    home = tmp_path / "gnupg"
    home.mkdir(mode=0o700)
    return home


def test_encrypted_roundtrip_hash_check_then_fresh_process_restore_verification(tmp_path, gpg_home):
    source, target, sha, guard = _stage(tmp_path)
    _install(source, target, sha, guard)

    enc = tmp_path / "initial.gpg"
    r = _gpg(["--symmetric", "--cipher-algo", "AES256", "--s2k-digest-algo", "SHA256", "--output", str(enc), str(target)],
             "synthetic-passphrase", gpg_home)
    assert r.returncode == 0, r.stderr
    assert enc.stat().st_size > 0
    assert b'"TQQQ"' not in enc.read_bytes() and sha.encode() not in enc.read_bytes()  # 평문 노출 없음

    restored_dir = tmp_path / "restored"  # '새 러너' 작업 디렉터리
    restored_dir.mkdir()
    restored = restored_dir / ".state.json"
    r = _gpg(["--decrypt", "--output", str(restored), str(enc)], "synthetic-passphrase", gpg_home)
    assert r.returncode == 0, r.stderr
    assert restored.read_bytes() == target.read_bytes() and ms.sha256_hex(restored.read_bytes()) == sha

    # 새 프로세스(-I, 최소 환경)에서 hash + 가드 확인
    ok = _cli(["verify-restored", "--file", str(restored), *_cli_args(sha, guard)], cwd=restored_dir)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    # 같은 파일이라도 다른 epoch/라벨/해시로는 통과하지 않는다
    assert _cli(["verify-restored", "--file", str(restored), "--symbols", SYMS, "--epoch", "3",
                 "--expected-sha256", sha, "--expected-guard-digest", trusted.provenance_digest(_guard("3"))]
                ).returncode == 1
    assert _cli(["verify-restored", "--file", str(restored), *_cli_args(sha, guard)],
                env=_env(KIWOOM_ACCOUNT_BINDING="x")).returncode == 1
    assert _cli(["verify-restored", "--file", str(restored), *_cli_args("f" * 64, guard)]).returncode == 1


def test_gpg_wrong_passphrase_and_tampered_ciphertext_fail_closed(tmp_path, gpg_home):
    source, _t, sha, _g = _stage(tmp_path)
    enc = tmp_path / "x.gpg"
    assert _gpg(["--symmetric", "--output", str(enc), str(source)], "right", gpg_home).returncode == 0
    out = tmp_path / "out.json"
    assert _gpg(["--decrypt", "--output", str(out), str(enc)], "wrong", gpg_home).returncode != 0
    assert not out.exists() or out.read_bytes() != source.read_bytes()
    blob = bytearray(enc.read_bytes())
    blob[len(blob) // 2] ^= 0xFF
    enc.write_bytes(bytes(blob))
    out.unlink(missing_ok=True)
    assert _gpg(["--decrypt", "--output", str(out), str(enc)], "right", gpg_home).returncode != 0


def test_verify_restored_rejects_tampered_or_corrupt_restored_files(tmp_path):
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


# ═══════════════ 5. 정기 경로: Kiwoom Demo 는 state 를 만들지 않는다 ═══════════════
def _state_path(tmp_path_factory_state):
    return Path(state._STATE_FILE)


def _write_state(content):
    path = Path(state._STATE_FILE)
    if content is None:
        path.unlink(missing_ok=True)
    elif isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


def _bad_state_variants():
    data, _sha, guard = _generated()
    parsed = json.loads(data)
    only_tqqq = ms.render({"TQQQ": parsed["TQQQ"]})
    other_epoch, _ = ms.generate(SYMBOLS, _guard(epoch="3"))
    other_label, _ = ms.generate(SYMBOLS, _guard(KIWOOM_ACCOUNT_BINDING="acct-B"))
    def both(mutator):
        """두 종목 모두에 변이를 적용한 유효 JSON (NaN 은 json.dumps 가 그대로 내보냄)."""
        doc = json.loads(data)
        for record in doc.values():
            mutator(record)
        return json.dumps(doc, sort_keys=True, indent=2)

    text = data.decode()
    tqqq_rec = json.dumps(parsed["TQQQ"], sort_keys=True)
    soxl_rec = json.dumps(parsed["SOXL"], sort_keys=True)
    return {
        # 유효한 JSON 이지만 운영 필드가 빠졌거나 틀림 — 기본값(T→0, 원장→빈)으로 채우면 안 됨
        "missing_T": both(lambda r: r.pop("T")),
        "missing_net_invested": both(lambda r: r.pop("net_invested")),
        "missing_position_qty": both(lambda r: r.pop("position_qty")),
        "missing_orders_meta": both(lambda r: r.pop("orders_meta")),
        "missing_settlement_ledger": both(lambda r: r.pop("settlement_ledger")),
        "missing_sell_t_effects": both(lambda r: r.pop("sell_t_effects")),
        "missing_reverse_mode": both(lambda r: r.pop("reverse_mode")),
        "missing_fence_intent": both(lambda r: r.pop("pending_order_intent")),
        "missing_fence_batch": both(lambda r: r.pop("pending_order_batch")),
        "T_nan": both(lambda r: r.__setitem__("T", float("nan"))),
        "T_inf": both(lambda r: r.__setitem__("T", float("inf"))),
        "net_invested_nan": both(lambda r: r.__setitem__("net_invested", float("nan"))),
        "nested_nan": both(lambda r: r["orders_meta"].__setitem__("o", {"x": float("nan")})),
        "T_string": both(lambda r: r.__setitem__("T", "3")),
        "T_bool": both(lambda r: r.__setitem__("T", True)),
        "T_null": both(lambda r: r.__setitem__("T", None)),
        "ledger_list": both(lambda r: r.__setitem__("settlement_ledger", [])),
        "ledger_null": both(lambda r: r.__setitem__("settlement_ledger", None)),
        "fence_string": both(lambda r: r.__setitem__("pending_order_batch", "x")),
        "status_bad": both(lambda r: r.__setitem__("net_invested_status", "maybe")),
        "dup_key_in_record": text.replace('"T": 0.0,', '"T": 0.0,\n"T": 0.0,'),
        "dup_symbol_key": '{"TQQQ": %s, "TQQQ": %s, "SOXL": %s}' % (tqqq_rec, tqqq_rec, soxl_rec),
        "bare_NaN_literal": text.replace('"T": 0.0', '"T": NaN'),
        "missing": None,
        "symbol_missing": only_tqqq,
        "corrupt_garbage": "{not json",
        "corrupt_empty": "",
        "corrupt_list": "[]",
        "wrong_epoch": other_epoch,
        "wrong_label": other_label,
    }


BAD_VARIANTS = list(_bad_state_variants())


@pytest.fixture
def kiwoom_demo(monkeypatch, tmp_path):
    _activate(monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUN_LOCK_PATH", str(tmp_path / ".run.lock"))
    monkeypatch.setenv("APPROVALS_DIR", str(tmp_path / "approvals"))
    monkeypatch.setenv("PLAN_DIR", str(tmp_path / "plans"))
    monkeypatch.setattr(trading_bot, "notify", MagicMock())
    return monkeypatch


def _snapshot_dir(path):
    # .run.lock 은 기존 전역 실행 잠금 파일(state 아님)
    return sorted((p.name, p.read_bytes() if p.is_file() else None) for p in Path(path).iterdir()
                  if p.name != ".run.lock")


def _cfg(symbol="TQQQ"):
    return {"symbol": symbol, "exchange": "NAS", "splits": 20, "symbol_type": symbol, "seed": 8000.0,
            "additional_loc_levels": 3}


def _broker():
    broker = MagicMock()
    broker.name = "mock"
    return broker


@pytest.mark.parametrize("variant", BAD_VARIANTS)
@pytest.mark.parametrize("mode", ["DRY", "LIVE"])
def test_regular_load_state_refuses_unusable_state_in_dry_and_live(kiwoom_demo, tmp_path, variant, mode):
    kiwoom_demo.setattr(trading_bot, "TRADE_MODE", mode)
    _write_state(_bad_state_variants()[variant])
    before = _snapshot_dir(tmp_path)
    refused = ["SOXL"] if variant == "symbol_missing" else SYMBOLS
    for symbol in refused:
        with pytest.raises(RuntimeError, match="정기 경로|계좌 분리"):
            state.load_state(symbol)
    assert _snapshot_dir(tmp_path) == before  # 어떤 파일도 만들거나 바꾸지 않음


@pytest.mark.parametrize("variant", BAD_VARIANTS)
@pytest.mark.parametrize("mode", ["DRY", "LIVE"])
def test_regular_settle_entry_refuses_before_any_broker_call_or_write(kiwoom_demo, tmp_path, variant, mode):
    kiwoom_demo.setattr(trading_bot, "TRADE_MODE", mode)
    kiwoom_demo.setenv("RUN_PHASE", "SETTLE")
    _write_state(_bad_state_variants()[variant])
    before = _snapshot_dir(tmp_path)
    broker = _broker()
    symbol = "SOXL" if variant == "symbol_missing" else "TQQQ"
    with pytest.raises(RuntimeError, match="정기 경로|계좌 분리"):
        pipeline.settle_positions(broker, _cfg(symbol), persist=(mode == "LIVE"))
    broker.place_order.assert_not_called()
    assert _snapshot_dir(tmp_path) == before


@pytest.mark.parametrize("variant", BAD_VARIANTS)
def test_regular_preview_input_state_refuses(kiwoom_demo, tmp_path, variant):
    _write_state(_bad_state_variants()[variant])
    with pytest.raises(RuntimeError):
        pipeline.settled_from_state(_cfg("SOXL"))  # 모든 변형에서 SOXL 은 사용 불가


@pytest.mark.parametrize("variant", BAD_VARIANTS)
@pytest.mark.parametrize("mode", ["DRY", "LIVE"])
def test_regular_approve_and_execute_entries_refuse_without_orders(kiwoom_demo, tmp_path, variant, mode):
    """유효 state 로 만든 승인/계획이 있어도, state 가 사라지거나 바뀐 뒤에는 APPROVE/EXECUTE 가 거부된다."""
    from pipeline_flow import execution_now, prepare_approval
    import pipeline_execute

    kiwoom_demo.setattr(trading_bot, "TRADE_MODE", mode)
    kiwoom_demo.setenv("RUN_PHASE", "EXECUTE")
    good, _sha, _g = _generated()
    _write_state(good)
    st = state.load_state("TQQQ")
    orders = [{"comment": "t", "side": "BUY", "quantity": 1, "price": 50.0, "order_type": "LIMIT"}]
    path, _plan, _ev = prepare_approval(tmp_path, st, orders)

    _write_state(_bad_state_variants()[variant])
    before_state = None if not Path(state._STATE_FILE).exists() else Path(state._STATE_FILE).read_bytes()
    broker = _broker()
    with pytest.raises(RuntimeError):
        pipeline_execute.execute_approved_plan(broker, str(path), now=execution_now(), refresh=(mode == "LIVE"))
    broker.place_order.assert_not_called()
    after_state = None if not Path(state._STATE_FILE).exists() else Path(state._STATE_FILE).read_bytes()
    assert after_state == before_state


def test_regular_approve_entry_refuses_when_state_missing(kiwoom_demo, tmp_path):
    from pipeline_flow import prepare_approval  # noqa: F401  (플랜 파일만 필요)

    good, _sha, _g = _generated()
    _write_state(good)
    st = state.load_state("TQQQ")
    st["last_settlement_id"] = "run-x"
    plan = pipeline.OrderPlan(plan_id="", symbol="TQQQ", exchange="NAS", session="", orders=[],
                              state_hash=state.canonical_state_hash(st), plan_hash="",
                              settlement_run_id="run-x", created_at_utc="", expires_at_utc="")
    from pipeline_flow import execution_now
    pipeline._prepare_plan_identity(plan, now=execution_now(), ttl_seconds=32400)
    plan_path = pipeline.write_order_plan(plan, plans_dir=str(tmp_path / "plans")) if hasattr(pipeline, "write_order_plan") else None
    if plan_path is None:
        pytest.skip("write_order_plan 없음")
    _write_state(None)
    with pytest.raises(RuntimeError):
        pipeline._approve_plan_file(plan_path, approvals_dir=str(tmp_path / "approvals"), plans_dir=str(tmp_path / "plans"))
    assert not Path(state._STATE_FILE).exists()


def test_save_paths_never_mint_state_for_kiwoom_demo(kiwoom_demo, tmp_path):
    path = Path(state._STATE_FILE)
    st = {"T": 0.0, "account_guard": _guard()}
    with pytest.raises(RuntimeError):
        state.save_state("TQQQ", st)
    with pytest.raises(RuntimeError):
        state.save_states({"TQQQ": st, "SOXL": st})
    assert not path.exists()
    # 파일은 있지만 종목이 없으면 새 종목 레코드를 만들지 않는다
    only_tqqq = ms.render({"TQQQ": json.loads(_generated()[0])["TQQQ"]})
    _write_state(only_tqqq)
    with pytest.raises(RuntimeError, match="없는 종목"):
        state.save_state("SOXL", st)
    with pytest.raises(RuntimeError, match="없는 종목"):
        state.save_states({"TQQQ": st, "SOXL": st})
    assert path.read_bytes() == only_tqqq
    # 손상된 파일은 덮어쓰지 않는다
    _write_state("{garbage")
    with pytest.raises(RuntimeError):
        state.save_state("TQQQ", st)
    assert path.read_text(encoding="utf-8") == "{garbage"


def test_installed_state_is_adopted_by_regular_load_and_saves_normally(kiwoom_demo, tmp_path):
    kiwoom_demo.setattr(trading_bot, "TRADE_MODE", "DRY")
    data, _sha, _g = _generated()
    _write_state(data)
    for symbol in SYMBOLS:
        loaded = state.load_state(symbol)
        assert "_state_unavailable" not in loaded
        assert loaded["T"] == 0.0 and loaded["position_qty"] == 0 and loaded["net_invested"] == 0.0
        assert loaded["net_invested_status"] == "valid" and loaded["account_guard"] == _guard()
    loaded = state.load_state("TQQQ")
    loaded["T"] = 1.0
    state.save_state("TQQQ", loaded)  # 기존 종목 레코드의 정상 저장은 허용
    assert json.loads(Path(state._STATE_FILE).read_text())["TQQQ"]["T"] == 1.0


def test_installed_state_passes_real_settle_with_mock_broker_and_places_no_order(kiwoom_demo, tmp_path):
    """설치된 초기 state 로 실제 SETTLE(DRY) 파이프라인을 모의 브로커로 통과 — state 거부 없이 정산이 시작된다."""
    from test_pipeline_phases import _make_broker, _fixed_now

    kiwoom_demo.setattr(trading_bot, "TRADE_MODE", "DRY")
    kiwoom_demo.setenv("RUN_PHASE", "SETTLE")
    data, _sha, _g = _generated()
    _write_state(data)
    broker = _make_broker(balance_qty=0, history=[])
    before = Path(state._STATE_FILE).read_bytes()
    settled = pipeline.settle_positions(broker, _cfg("TQQQ"), persist=False, now=_fixed_now())
    assert settled is not None  # state 채택·정산이 예외 없이 끝남
    assert float(settled.state["T"]) == 0.0
    broker.place_order.assert_not_called()
    assert Path(state._STATE_FILE).read_bytes() == before  # DRY 는 저장하지 않음


def test_other_brokers_and_modes_keep_existing_missing_state_behavior(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "NHPLUG_STATE_EPOCH", "2", raising=False)
    monkeypatch.setenv("ACCOUNT_FINGERPRINT_SECRET", SECRET)
    monkeypatch.setenv("NHPLUG_ACCOUNT_BINDING", LABEL)
    monkeypatch.setattr(config, "BROKER_CONFIG", {"app_key": "k", "app_secret": "s", "account_no": "123"}, raising=False)
    for broker, mode in (("kis", "demo"), ("kiwoom", "real"), ("nhplug", "demo"), ("meritz", "real")):
        monkeypatch.setattr(config, "BROKER", broker)
        monkeypatch.setattr(config, "BROKER_MODE", mode)
        Path(state._STATE_FILE).unlink(missing_ok=True)
        loaded = state.load_state("TQQQ")  # 다른 브로커는 기존대로 T=0 + missing 플래그를 돌려준다 (거부하지 않음)
        assert loaded["_state_unavailable"] == "missing" and loaded["T"] == 0.0


def test_kiwoom_demo_bootstrap_machinery_is_gone():
    assert not (ROOT / "src" / "state_bootstrap.py").exists()
    for path in (ROOT / "src" / "pipeline.py", ROOT / "trading_bot.py"):
        assert "state_bootstrap" not in path.read_text(encoding="utf-8")
    base = yaml.safe_load((ROOT / ".github" / "workflows" / "trade_base.yml").read_text(encoding="utf-8"))
    text = json.dumps(base["jobs"])
    assert "BOOTSTRAP_GRANT" not in text  # 봇 단계에 주입하지 않음


# ═══════════════ 6. 워크플로 (정적 — 실행하지 않음) ═══════════════
def _wf():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_workflow_is_manual_only_with_minimal_permissions():
    wf = _wf()
    triggers = wf.get("on") or wf.get(True)
    assert set(triggers) == {"workflow_dispatch"}
    assert wf["permissions"] == {"contents": "read"}
    assert wf["jobs"]["install"]["permissions"] == {"contents": "read", "actions": "read"}
    assert wf["jobs"]["confirm"]["permissions"] == {"contents": "read"}
    assert wf["jobs"]["confirm"]["needs"] == "install"


def test_workflow_has_no_broker_secrets_bot_execution_or_plaintext_upload():
    text = WORKFLOW.read_text(encoding="utf-8")
    for token in ("KIWOOM_APP_KEY", "KIWOOM_APP_SECRET", "_APP_KEY", "_APP_SECRET", "trading_bot.py",
                  "place_order", "TELEGRAM", "FINNHUB", "repository_dispatch", "schedule:"):
        assert token not in text, token
    wf = _wf()
    uploads = [s for j in wf["jobs"].values() for s in j["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact")]
    assert len(uploads) == 1 and uploads[0]["with"]["path"].split() == [
        "initial-state-kiwoom-demo.gpg", "install-record-kiwoom-demo.gpg"]  # 암호화본만
    secrets_used = sorted(set(__import__("re").findall(r"secrets\.([A-Z_]+)", text)))
    assert secrets_used == ["ACCOUNT_FINGERPRINT_SECRET", "STATE_BACKUP_PASSPHRASE"]


def test_workflow_order_cache_check_then_install_then_gpg_then_cache_save_then_fresh_confirm():
    steps = _wf()["jobs"]["install"]["steps"]
    names = [s.get("name", s.get("uses", "")) for s in steps]
    order = ["같은 epoch 캐시 부재 확인", "초기 state 생성·검증·설치", "암호화 및 왕복 검증", "캐시 저장", "암호화본만 업로드"]
    positions = [next(i for i, n in enumerate(names) if n.startswith(o)) for o in order]
    assert positions == sorted(positions)

    check = next(s for s in steps if s.get("name", "").startswith("같은 epoch 캐시 부재"))["run"]
    assert "set -euo pipefail" in check and "actions/caches" in check and 'total_count' in check
    assert '!= "0"' in check and "exit 1" in check  # 0건이 아니거나 해석 불가면 실패

    enc = next(s for s in steps if s.get("name", "").startswith("암호화 및 왕복"))["run"]
    assert "set -euo pipefail" in enc and "cmp .state.json" in enc and "--decrypt" in enc
    assert "IN_SHA256" in enc and "exit 1" in enc

    save = next(s for s in steps if str(s.get("uses", "")).startswith("actions/cache/save"))
    assert save["with"]["key"] == "${{ steps.key.outputs.cache_key }}" and save["with"]["path"] == ".state.json"
    key_step = next(s for s in steps if s.get("id") == "key")
    assert "state-v${KIWOOM_STATE_EPOCH}-kiwoom-demo-${GITHUB_RUN_ID}" in key_step["run"]  # trade_base 키 형식과 같음

    confirm = _wf()["jobs"]["confirm"]["steps"]
    restore = next(s for s in confirm if str(s.get("uses", "")).startswith("actions/cache/restore"))
    assert restore["with"]["fail-on-cache-miss"] is True and "restore-keys" not in restore["with"]
    assert restore["with"]["key"] == "${{ needs.install.outputs.cache_key }}"
    verify = next(s for s in confirm if "verify-restored" in s.get("run", ""))
    assert "--expected-sha256" in verify["run"] and "--expected-guard-digest" in verify["run"]


def test_workflow_cache_key_matches_trade_base_kiwoom_demo_format():
    trade = (ROOT / ".github" / "workflows" / "trade_base.yml").read_text(encoding="utf-8")
    assert "format('state-v{0}-kiwoom-demo-{1}', vars.KIWOOM_STATE_EPOCH, github.run_id)" in trade
    assert "path: .state.json" in trade


def test_workflow_defaults_to_generate_only_and_install_inputs_are_optional():
    inputs = (_wf().get("on") or _wf().get(True))["workflow_dispatch"]["inputs"]
    assert inputs["mode"]["default"] == "generate_only"
    assert inputs["mode"]["options"] == ["generate_only", "install"]
    for name in ("expected_sha256", "expected_guard_digest", "confirm"):
        assert inputs[name]["required"] is False


def test_workflow_generate_only_jobs_persist_nothing():
    wf = _wf()
    assert wf["jobs"]["generate"]["if"] == "inputs.mode == 'generate_only'"
    assert wf["jobs"]["reproduce"]["needs"] == "generate" and "if" not in wf["jobs"]["reproduce"]
    assert wf["jobs"]["generate"]["permissions"] == {"contents": "read", "actions": "read"}
    assert wf["jobs"]["reproduce"]["permissions"] == {"contents": "read"}
    for name in ("generate", "reproduce"):
        steps = wf["jobs"][name]["steps"]
        assert [s["uses"] for s in steps if "uses" in s] == ["actions/checkout@v4"]  # cache/artifact 없음
        runs = "\n".join(s.get("run", "") for s in steps)
        for token in (" install \\", ".state.json .", "--target", "gpg", "-X ", "gh cache"):
            assert token not in runs, token
        assert '"$GITHUB_REF" != "$OPERATIONAL_REF"' in steps[0]["run"]
        assert "STATE_BACKUP_PASSPHRASE" not in str(steps)
    check = [next(s for s in wf["jobs"][j]["steps"] if s.get("name", "").startswith("같은 epoch 캐시 부재"))
             for j in ("generate", "install")]
    for step in check:
        assert '!= "0"' in step["run"] and "exit 1" in step["run"]


def _run_step(job, step_name, cwd, env):
    step = next(s for s in _wf()["jobs"][job]["steps"] if s.get("name", "").startswith(step_name))
    return subprocess.run(["bash", "-c", step["run"]], cwd=cwd, env=env, capture_output=True, text=True)


def test_workflow_generate_only_scripts_reproduce_and_values_are_accepted_by_install(tmp_path):
    runner = tmp_path / "runner"
    runner.mkdir()
    output, summary = tmp_path / "output", tmp_path / "summary"
    env = {"PATH": os.environ["PATH"], "RUNNER_TEMP": str(runner), "GITHUB_OUTPUT": str(output),
           "GITHUB_STEP_SUMMARY": str(summary), "KIWOOM_STATE_EPOCH": "2",
           "ACCOUNT_FINGERPRINT_SECRET": "synthetic-fingerprint-secret",
           "KIWOOM_ACCOUNT_BINDING": "synthetic-label", "IN_SYMBOLS": "TQQQ:NAS,SOXL:NYS",
           "OPERATIONAL_SYMBOLS": ""}
    first = _run_step("generate", "초기 state 생성·검증", ROOT, env)
    assert first.returncode == 0, first.stdout + first.stderr
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    env.update(FIRST_SHA256=values["sha256"], FIRST_DIGEST=values["guard_digest"])
    second = _run_step("reproduce", "새 러너 재생성", ROOT, env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert list(runner.iterdir()) == []  # 임시 state 를 남기지 않음
    ack = next(l for l in summary.read_text().splitlines() if l.startswith("- confirm: "))[len("- confirm: "):]
    assert ack == f"INSTALL v2-kiwoom-demo guard={values['guard_digest']} sha256={values['sha256']}"
    assert "synthetic-fingerprint-secret" not in first.stdout + second.stdout + summary.read_text()

    guard = ms.guard_from_env(env, "2")
    data, sha = ms.generate(["TQQQ", "SOXL"], guard)
    assert sha == values["sha256"] and ms.install_ack_text(guard, sha) == ack

    # 두 번째 러너의 설정이 달라지면 실패하고 설치 입력값을 내지 않음
    for change in ({"KIWOOM_ACCOUNT_BINDING": "other-label"}, {"ACCOUNT_FINGERPRINT_SECRET": "other"},
                   {"FIRST_SHA256": "0" * 64}, {"FIRST_DIGEST": ""}):
        summary.write_text("")
        bad = _run_step("reproduce", "새 러너 재생성", ROOT, {**env, **change})
        assert bad.returncode != 0 and summary.read_text() == "", change
        assert list(runner.iterdir()) == []


# ═══════════════ 7. 절차 문서 (사람 절차 — 기술 보증이 아님) ═══════════════
def test_procedure_doc_lists_required_manual_steps_and_honest_limits():
    text = DOC.read_text(encoding="utf-8")
    required = [
        "동시", "읽기 전용", "generate_only", "재현성", "독립", "승인", "비공개 기록", "설치", "새 러너", "init 종료",
        "운영 시작", "별도 승인", "재초기화", "금지", "탐지", "epoch", "불확실", "자동 재시도",
        "중복 생성", "만료", "독립 보관", "최신", "복구", "초기 state 로 자동", "잔여 위험",
    ]
    missing = [token for token in required if token not in text]
    assert not missing, missing


# ═══════════════ P1: 유효 JSON 이지만 손상된 운영 state / 진행된 정상 state 보존 ═══════════════
def _progressed(monkeypatch_env=None):
    """설치 후 거래가 진행된 것처럼 필드를 채운 정상 state (정상 저장 경로로 기록)."""
    for symbol in SYMBOLS:
        loaded = state.load_state(symbol)
        loaded.update(
            T=7.5, net_invested=1234.5, effective_seed=8000.0, position_qty=12,
            last_updated="2026-10-20T11:14:03+00:00", last_processed_ordno="0000012345",
            orders_meta={"B1": {"side": "BUY", "total_qty": 10, "t_target": 1.0}},
            settlement_ledger={"B1": {"seq": 1, "op": "add", "t": 1.0}},
            reverse_mode={"active": True, "quarter_used": False},
            close_prices=[50.0, 51.25], balance_mismatch={},
            last_settlement_id="run-1", settled_session="2026-10-23", execution_session="2026-10-26",
        )
        state.save_state(symbol, loaded)


@pytest.mark.parametrize("mode", ["DRY", "LIVE"])
def test_valid_progressed_state_is_preserved_by_strict_loader(kiwoom_demo, mode):
    kiwoom_demo.setattr(trading_bot, "TRADE_MODE", mode)
    _write_state(_generated()[0])
    _progressed()
    loaded = state.load_state("SOXL")
    assert loaded["T"] == 7.5 and loaded["net_invested"] == 1234.5 and loaded["position_qty"] == 12
    assert loaded["orders_meta"]["B1"]["total_qty"] == 10 and loaded["settlement_ledger"]["B1"]["seq"] == 1
    assert loaded["reverse_mode"]["active"] is True and loaded["last_settlement_id"] == "run-1"
    assert "_state_unavailable" not in loaded


def test_progressed_state_with_open_fence_and_null_position_qty_is_still_valid(kiwoom_demo):
    _write_state(_generated()[0])
    loaded = state.load_state("TQQQ")
    loaded.update(pending_order_intent={"id": "i1"}, pending_order_batch={"id": "b1"}, position_qty=None)
    state.save_state("TQQQ", loaded)
    again = state.load_state("TQQQ")
    assert again["pending_order_intent"] == {"id": "i1"} and again["position_qty"] is None


def test_strict_loader_is_kiwoom_demo_only_other_brokers_keep_defaults(monkeypatch):
    """다른 브로커는 기존 동작 그대로 — 필드가 빠져도 기본값으로 로드, NaN/중복 키도 기존 json.load 규칙."""
    monkeypatch.setattr(config, "BROKER", "kis")
    monkeypatch.setattr(config, "BROKER_MODE", "demo")
    Path(state._STATE_FILE).write_text('{"TQQQ": {"net_invested_status": "valid"}}', encoding="utf-8")
    loaded = state.load_state("TQQQ")
    assert loaded["T"] == 0.0 and loaded["orders_meta"] == {}
    Path(state._STATE_FILE).write_text('{"TQQQ": {"T": NaN}, "TQQQ": {"T": 2.0}}', encoding="utf-8")
    assert state.load_state("TQQQ")["T"] == 2.0  # 중복 키: 마지막 값 (기존 json.load 동작)


def test_save_refuses_to_overwrite_state_file_with_duplicate_keys_or_nan(kiwoom_demo):
    for payload in ('{"TQQQ": {}, "TQQQ": {}}', '{"TQQQ": {"T": NaN}}'):
        Path(state._STATE_FILE).write_text(payload, encoding="utf-8")
        loaded = {"T": 1.0, "account_guard": _guard()}
        with pytest.raises(RuntimeError):
            state.save_state("TQQQ", loaded)
        assert Path(state._STATE_FILE).read_text(encoding="utf-8") == payload


# ═══════════════ P2: 운영 ref · 운영 SYMBOLS 전체 일치 ═══════════════
def test_symbols_must_match_operational_set_exactly_using_config_rules():
    ok = ms.require_symbols_match_operational
    assert ok("TQQQ:NAS,SOXL:NYS", "TQQQ:NAS,SOXL:NYS") == ["TQQQ", "SOXL"]
    assert ok(" soxl:nys , tqqq:nas ", "TQQQ:NAS,SOXL:NYS") == ["SOXL", "TQQQ"]  # 순서·공백·대소문자 무관
    assert ok("TQQQ:NAS,SOXL:NYS", "") == ["TQQQ", "SOXL"]  # vars.SYMBOLS 비면 Kiwoom 기본값
    assert ok("TQQQ:NAS,SOXL:NYS", "  ,TQQQ:NAS,,SOXL:NYS,") == ["TQQQ", "SOXL"]  # 빈 항목 무시 (config 규칙)
    for given, operational in (
        ("TQQQ:NAS", "TQQQ:NAS,SOXL:NYS"),                     # 부분집합
        ("TQQQ:NAS,SOXL:NYS,QLD:NAS", "TQQQ:NAS,SOXL:NYS"),    # 초과
        ("TQQQ:NAS,SOXL:AMS", "TQQQ:NAS,SOXL:NYS"),            # 거래소 불일치
        ("TQQQ:NAS,SOXL:NYS", "TQQQ:NAS"),
        ("TQQQ:NAS", ""),                                      # 기본값(2종목)의 부분집합
        ("TQQQ,SOXL", "TQQQ:NAS,SOXL:NYS"),                    # 거래소 없는 형식은 config 도 거부
        ("TQQQ:NAS,TQQQ:NAS", "TQQQ:NAS"), ("", "TQQQ:NAS"), ("TQQQ:", "TQQQ:NAS"),
    ):
        with pytest.raises(ms.ManualStateError):
            ok(given, operational)


def test_symbol_rules_match_config_parse_symbols_for_valid_and_invalid_inputs(monkeypatch):
    """config._parse_symbols 가 받아들이는 형식만 같은 결과로 받아들인다 (규칙 드리프트 방지)."""
    monkeypatch.setattr(config, "BROKER", "kiwoom")
    for raw in ("TQQQ:NAS,SOXL:NYS", " tqqq:nas , soxl:nys ", "TQQQ:NAS,,SOXL:NYS"):
        monkeypatch.setenv("SYMBOLS", raw)
        monkeypatch.setenv("TQQQ_SEED", "1")
        monkeypatch.setenv("SOXL_SEED", "1")
        expected = [(c["symbol"], c["exchange"]) for c in config._parse_symbols()]
        assert ms.parse_symbol_pairs(raw) == expected
    monkeypatch.setenv("SYMBOLS", "")
    assert ms.parse_symbol_pairs("", default=ms.KIWOOM_DEFAULT_SYMBOLS) == [
        (c["symbol"], c["exchange"]) for c in config._parse_symbols()
    ]
    for raw in ("TQQQ", "TQQQ:", ":NAS"):
        monkeypatch.setenv("SYMBOLS", raw)
        with pytest.raises(ValueError):
            config._parse_symbols()
        with pytest.raises(ms.ManualStateError):
            ms.parse_symbol_pairs(raw)


def test_cli_check_symbols_subcommand(tmp_path):
    base = ["check-symbols", "--symbols", "TQQQ:NAS,SOXL:NYS"]
    assert _cli([*base, "--operational", "SOXL:NYS,TQQQ:NAS"], env={}).returncode == 0
    assert _cli(base, env={}).returncode == 0  # 운영 vars.SYMBOLS 비어 있음 → 기본값
    bad = _cli(["check-symbols", "--symbols", "TQQQ:NAS", "--operational", "TQQQ:NAS,SOXL:NYS"], env={})
    assert bad.returncode == 1 and "같지 않습니다" in bad.stdout


def _first_cache_or_checkout_index(steps):
    for i, step in enumerate(steps):
        uses = str(step.get("uses", ""))
        run = step.get("run", "")
        if uses.startswith("actions/cache") or "actions/caches" in run or uses.startswith("actions/checkout"):
            return i
    return len(steps)


def test_workflow_enforces_operational_ref_before_any_cache_access_in_both_jobs():
    wf = _wf()
    assert wf["env"]["OPERATIONAL_REF"] == "refs/heads/main"
    for name in ("install", "confirm"):
        steps = wf["jobs"][name]["steps"]
        first = steps[0]
        assert first["name"].startswith("운영 ref 확인")
        assert '"$GITHUB_REF" != "$OPERATIONAL_REF"' in first["run"] and "exit 1" in first["run"]
        assert "if" not in first and "continue-on-error" not in first
        assert _first_cache_or_checkout_index(steps) > 0  # 캐시/checkout 보다 앞
    # 조건은 mode 선택뿐 — confirm 은 needs: install 로만 따라감
    assert wf["jobs"]["install"]["if"] == "inputs.mode == 'install'"
    assert "if" not in wf["jobs"]["confirm"]


def test_workflow_checks_symbols_against_operational_vars_before_cache_in_both_jobs():
    wf = _wf()
    for name in ("install", "confirm"):
        steps = wf["jobs"][name]["steps"]
        idx = next(i for i, st in enumerate(steps) if "check-symbols" in st.get("run", ""))
        assert idx < _first_cache_index(steps)
        run = steps[idx]["run"]
        assert "${OPERATIONAL_SYMBOLS:-}" in run and steps[idx]["env"]["OPERATIONAL_SYMBOLS"] == "${{ vars.SYMBOLS }}"


def _first_cache_index(steps):
    for i, step in enumerate(steps):
        if str(step.get("uses", "")).startswith("actions/cache") or "actions/caches" in step.get("run", ""):
            return i
    return len(steps)


def test_workflow_writes_encrypted_private_record_with_ref_and_code_sha():
    steps = _wf()["jobs"]["install"]["steps"]
    enc = next(s for s in steps if s.get("name", "").startswith("암호화 및 왕복"))
    run = enc["run"]
    for token in ("GITHUB_REF", "GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "CACHE_KEY", "IN_SHA256",
                  "install-record-kiwoom-demo.gpg", "cmp \"$RUNNER_TEMP/install-record.json\""):
        assert token in run, token
    assert "cat " not in run and "echo \"$(" not in run
    upload = next(s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact"))
    paths = upload["with"]["path"].split()
    assert paths == ["initial-state-kiwoom-demo.gpg", "install-record-kiwoom-demo.gpg"]
