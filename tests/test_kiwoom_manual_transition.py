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
    return {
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
    assert len(uploads) == 1 and uploads[0]["with"]["path"].strip() == "initial-state-kiwoom-demo.gpg"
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


# ═══════════════ 7. 절차 문서 (사람 절차 — 기술 보증이 아님) ═══════════════
def test_procedure_doc_lists_required_manual_steps_and_honest_limits():
    text = DOC.read_text(encoding="utf-8")
    required = [
        "동시", "읽기 전용", "오프라인 생성", "독립", "승인", "비공개 기록", "설치", "새 러너", "init 종료",
        "운영 시작", "별도 승인", "재초기화", "금지", "탐지", "epoch", "불확실", "자동 재시도",
        "중복 생성", "만료", "독립 보관", "최신", "복구", "초기 state 로 자동", "잔여 위험",
    ]
    missing = [token for token in required if token not in text]
    assert not missing, missing
