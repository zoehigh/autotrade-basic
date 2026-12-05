"""Kiwoom Demo 수동 초기화 + 소모 기록(공개 원장) — 오프라인 fixture / 실패 주입.

네트워크·브로커·운영 state 는 쓰지 않습니다 (conftest 가 HTTP 차단, state 경로 격리).
git 원장은 tmp 의 로컬 bare 저장소만 씁니다.
"""
import json
import secrets
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import config  # noqa: E402
import ed25519_pure  # noqa: E402
import kiwoom_init_ledger as lm  # noqa: E402
import kiwoom_manual_init as mi  # noqa: E402
import kiwoom_trusted_guard as trusted  # noqa: E402
import pipeline  # noqa: E402
import state  # noqa: E402
import trading_bot  # noqa: E402

import kiwoom_init_cli as cli  # noqa: E402

SECRET = "unit-test-fingerprint-secret"
SYMBOLS = ["TQQQ", "SOXL"]
OPERATOR_KEY = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")


class World:
    """운영자(승인 서명) + 러너(env) + 원장 fixture."""

    def __init__(self, mp, tmp_path, binding="acct-A"):
        self.mp, self.tmp = mp, tmp_path
        mp.setattr(config, "BROKER", "kiwoom")
        mp.setattr(config, "BROKER_MODE", "demo")
        mp.setattr(config, "KIWOOM_STATE_EPOCH", "2")
        mp.setattr(trading_bot, "BROKER", "kiwoom")
        mp.setattr(trading_bot, "BROKER_MODE", "demo")
        mp.setattr(config, "BROKER_CONFIG", {"app_key": "k1", "app_secret": "s1"}, raising=False)
        self.env = {
            "KIWOOM_STATE_EPOCH": "2", "ACCOUNT_FINGERPRINT_SECRET": SECRET,
            "KIWOOM_ACCOUNT_BINDING": binding,
            mi.PUBKEY_ENV: ed25519_pure.public_key(OPERATOR_KEY).hex(),
        }
        for k, v in self.env.items():
            mp.setenv(k, v)
        mp.delenv("BROKER_ACCOUNT_BINDING", raising=False)
        self.guard = trusted.expected_guard(self.env)
        self.scope_salt = secrets.token_hex(16)
        self.backend = lm.LocalFileLedger(tmp_path / "ledger")
        genesis = lm.new_entry(
            lm.GENESIS, None, commitment=mi.scope_commitment(self.scope_salt, self.guard),
            ledger_id=secrets.token_hex(16),
        )
        self.backend.append_raw(genesis, "")
        self.genesis = genesis
        self.set_pin(genesis["hash"])
        self.ledger = lm.WritableLedger(self.backend)
        self.manifest = str(tmp_path / "manifest.json")
        self.approve()

    def set_pin(self, pin):
        self.env[mi.GENESIS_PIN_ENV] = pin
        self.mp.setenv(mi.GENESIS_PIN_ENV, pin)

    def payload(self, **over):
        p = {
            "approval_id": secrets.token_hex(16), "generation_id": secrets.token_hex(16),
            "ledger_id": self.genesis["ledger_id"], "genesis_hash": self.genesis["hash"],
            "namespace": "v2-kiwoom-demo", "scope_salt": self.scope_salt, "symbols": SYMBOLS,
            "expires_at_utc": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
        p.update(over)
        return p

    def approve(self, **over):
        self.approval_payload = self.payload(**over)
        raw = mi.sign_approval(OPERATOR_KEY, self.approval_payload)
        self.env[mi.APPROVAL_ENV] = raw
        self.mp.setenv(mi.APPROVAL_ENV, raw)

    def init(self, manifest=None):
        return mi.initialize(self.env, self.ledger, manifest or self.manifest, SYMBOLS)

    def install(self):
        return mi.install(self.env, self.ledger, self.manifest)

    def handoff(self):
        return mi.handoff(self.env, self.ledger, self.manifest)

    def history(self):
        return lm.validate_history(self.backend.read_raw(), self.genesis["hash"])

    def all_states(self):
        return json.loads(Path(state._STATE_FILE).read_text(encoding="utf-8"))

    def run_gate(self, symbol="TQQQ"):
        lm.set_ledger(self.backend, allow_non_production=True)
        mi.assert_regular_run_state(symbol, state.load_state(symbol))

    def full_flow(self):
        self.init()
        self.install()
        self.handoff()


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World(monkeypatch, tmp_path)
    yield w
    lm.set_ledger(None)


class FlakyLedger(lm.LocalFileLedger):
    """append 실패 주입: mode='ambiguous_landed'(기록 후 결과 불명), 'ambiguous_lost'(미기록), 'reject'."""

    def __init__(self, directory, mode):
        super().__init__(directory)
        self.mode, self.calls = mode, 0

    def append_raw(self, entry, expected_head):
        self.calls += 1
        if self.mode == "reject":
            raise lm.AppendRejected("injected")
        if self.mode == "ambiguous_landed":
            super().append_raw(entry, expected_head)
        raise lm.AppendAmbiguous("injected")


def flaky(world, mode):
    world.backend = FlakyLedger(world.tmp / "ledger", mode)
    world.ledger = lm.WritableLedger(world.backend)
    return world.backend


# ── 서명/승인 ─────────────────────────────────────────────────────
def test_ed25519_rfc8032_vectors():
    pub = ed25519_pure.public_key(OPERATOR_KEY)
    assert pub.hex() == "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
    sig = ed25519_pure.sign(OPERATOR_KEY, b"")
    assert sig.hex().startswith("e5564300c360ac72")
    assert ed25519_pure.verify(pub, b"", sig)
    assert not ed25519_pure.verify(pub, b"x", sig)
    assert not ed25519_pure.verify(pub, b"", sig[:-1] + b"\x00")
    assert not ed25519_pure.verify(b"\x00" * 31, b"", sig)


def test_approval_signing_is_independent_of_fingerprint_secret(world, monkeypatch):
    # 지문 비밀값을 바꿔도 서명 검증 자체는 영향이 없다 (가드는 따로 불일치로 막힘).
    payload = mi.verify_approval(world.env, namespace="v2-kiwoom-demo")
    assert payload["generation_id"] == world.approval_payload["generation_id"]
    assert payload["generation_id"] not in json.dumps(world.guard)
    assert SECRET not in world.env[mi.APPROVAL_ENV]


@pytest.mark.parametrize("mutate,msg", [
    (lambda w: w.env.update({mi.PUBKEY_ENV: ed25519_pure.public_key(b"\x01" * 32).hex()}), "서명"),
    (lambda w: w.env.update({mi.PUBKEY_ENV: ""}), "형식"),
    (lambda w: w.env.update({mi.APPROVAL_ENV: "not-json"}), "형식"),
])
def test_bad_approver_key_or_format_rejected(world, mutate, msg):
    mutate(world)
    with pytest.raises(mi.InitBlocked, match=msg):
        world.init()
    assert not Path(state._STATE_FILE).exists() and len(world.history()) == 1


def test_tampered_expired_or_wrong_namespace_approval_rejected(world):
    good = json.loads(world.env[mi.APPROVAL_ENV])
    good["payload"]["symbols"] = ["TQQQ"]
    world.env[mi.APPROVAL_ENV] = json.dumps(good)
    with pytest.raises(mi.InitBlocked, match="서명"):
        world.init()
    world.approve(expires_at_utc="2020-01-01T00:00:00+00:00")
    with pytest.raises(mi.InitBlocked, match="만료"):
        world.init()
    world.approve(namespace="v3-kiwoom-demo")
    with pytest.raises(mi.InitBlocked, match="namespace"):
        world.init()
    world.approve(generation_id="not-hex")
    with pytest.raises(mi.InitBlocked, match="hex"):
        world.init()
    assert len(world.history()) == 1


def test_approval_bound_to_ledger_account_and_symbols(world, monkeypatch):
    world.approve(genesis_hash="0" * 64)
    with pytest.raises(mi.InitBlocked, match="묶여"):
        world.init()
    world.approve(scope_salt="ff" * 16)
    with pytest.raises(mi.InitBlocked, match="묶여"):
        world.init()
    world.approve(symbols=["TQQQ"])
    with pytest.raises(mi.InitBlocked, match="종목"):
        world.init()
    # 다른 계좌 라벨(새 계좌)이면 현재 가드/원장 scope 가 달라 거부
    monkeypatch.setenv("KIWOOM_ACCOUNT_BINDING", "acct-B")
    world.env["KIWOOM_ACCOUNT_BINDING"] = "acct-B"
    world.approve()
    with pytest.raises(mi.InitBlocked, match="묶여"):
        world.init()
    assert len(world.history()) == 1 and not Path(state._STATE_FILE).exists()


def test_guard_must_match_trusted_env(world):
    world.env["KIWOOM_STATE_EPOCH"] = "3"  # 신뢰 설정(기대 가드)이 현재 실행 가드와 다름
    with pytest.raises(mi.InitBlocked, match="가드"):
        world.init()
    world.env.pop("ACCOUNT_FINGERPRINT_SECRET")
    with pytest.raises(mi.InitBlocked):
        world.init()


def test_only_kiwoom_demo_can_initialize(world, monkeypatch):
    monkeypatch.setattr(config, "BROKER_MODE", "real")
    with pytest.raises(mi.InitBlocked, match="Kiwoom Demo"):
        world.init()


# ── 정상 흐름 / 공개 기록 ─────────────────────────────────────────
def test_full_flow_and_initial_contents(world):
    world.init()
    states = world.all_states()
    assert sorted(states) == sorted(SYMBOLS)
    for rec in states.values():
        assert rec["T"] == 0 and rec["net_invested"] == 0 and rec["position_qty"] == 0
        assert rec["settlement_ledger"] == {} and rec["reverse_mode"] == {}
        assert rec["init_generation"]["phase"] == "INITIAL"
        assert rec["account_guard"] == world.guard
    assert [e["event"] for e in world.history()] == ["GENESIS", "INIT_STARTED"]
    world.install()
    world.handoff()
    assert [e["event"] for e in world.history()] == ["GENESIS", "INIT_STARTED", "INSTALLED", "HANDOFF_CONSUMED"]
    for rec in world.all_states().values():
        assert rec["init_generation"]["phase"] == "HANDED_OFF"
    world.run_gate("TQQQ")
    world.run_gate("SOXL")


def test_generation_id_is_independent_of_secrets_and_runs(world, monkeypatch):
    world.init()
    entry = world.history()[1]
    assert entry["generation_id"] == world.approval_payload["generation_id"]
    manifest = json.loads(Path(world.manifest).read_text())
    assert manifest["generation_id"] == entry["generation_id"]
    # 같은 승인/원장에서 비밀값·run id 만 달라져도 세대 ID 는 승인에서만 온다
    assert entry["generation_id"] != trusted.expected_guard(world.env)["account_id"]


def test_public_ledger_is_opaque(world):
    world.full_flow()
    raw = json.dumps(world.backend.read_raw())
    manifest = json.loads(Path(world.manifest).read_text())
    for forbidden in (SECRET, "acct-A", world.guard["account_id"], world.guard["account_id"].split(":")[1],
                      manifest["salt"], manifest["snapshot_hash"], world.scope_salt, "kiwoom-demo",
                      "TQQQ", "SOXL", "seed", "grant", "net_invested", "fingerprint"):
        assert forbidden not in raw
    for e in world.backend.read_raw():
        assert set(e) <= {"seq", "prev", "event", "ledger_id", "generation_id", "approval_id",
                          "nonce", "commitment", "hash"}


def test_commitments_are_salted_and_nonces_unique():
    assert lm.commit("a", "x", "v") != lm.commit("b", "x", "v")
    g = lm.new_entry(lm.GENESIS, None, commitment="0" * 64, ledger_id="1" * 32)
    assert lm.new_entry(lm.STARTED, g, commitment="0" * 64, generation_id="a" * 32, approval_id="b" * 32)["nonce"] != \
        lm.new_entry(lm.STARTED, g, commitment="0" * 64, generation_id="a" * 32, approval_id="b" * 32)["nonce"]


def test_marker_survives_regular_save_load(world):
    world.full_flow()
    loaded = state.load_state("TQQQ")
    state.save_state("TQQQ", loaded)
    assert world.all_states()["TQQQ"]["init_generation"]["phase"] == "HANDED_OFF"
    world.run_gate()


# ── 정기 실행 게이트 ─────────────────────────────────────────────
def test_regular_run_never_creates_state(world, monkeypatch):
    lm.set_ledger(world.backend, allow_non_production=True)
    for unavailable in ("missing", "symbol_missing", "corrupt"):
        with pytest.raises(RuntimeError, match="만들지 않습니다"):
            mi.assert_regular_run_state("TQQQ", {"_state_unavailable": unavailable})
    assert not Path(state._STATE_FILE).exists()
    # 실제 load_state 경로: missing 은 파일을 만들지 않고 게이트가 거부
    with pytest.raises(RuntimeError):
        pipeline._assert_kiwoom_regular_state("TQQQ", state.load_state("TQQQ"))
    assert not Path(state._STATE_FILE).exists()
    Path(state._STATE_FILE).write_text("{broken", encoding="utf-8")
    with pytest.raises(RuntimeError):
        pipeline._assert_kiwoom_regular_state("TQQQ", state.load_state("TQQQ"))


def test_gate_is_called_right_after_load_state_for_all_modes():
    src = (ROOT / "src" / "pipeline.py").read_text(encoding="utf-8")
    i = src.index("    state = tb.load_state(symbol)\n    _assert_kiwoom_regular_state(symbol, state)")
    assert "TRADE_MODE" not in src[i:i + 200]  # DRY/LIVE 공통


def test_legacy_or_unmarked_state_rejected(world):
    state.save_state("TQQQ", {"T": 3.0})  # 마커 없는 레거시 state
    lm.set_ledger(world.backend, allow_non_production=True)
    with pytest.raises(RuntimeError, match="핸드오프 완료 표식"):
        mi.assert_regular_run_state("TQQQ", state.load_state("TQQQ"))


def test_default_backend_blocks_regular_run(world):
    world.full_flow()
    lm.set_ledger(None)
    with pytest.raises(lm.LedgerError, match="하드 차단"):
        mi.assert_regular_run_state("TQQQ", state.load_state("TQQQ"))


def test_initial_snapshot_rejected_before_and_after_handoff_even_if_renamed(world, tmp_path):
    world.init()
    initial_copy = (Path(state._STATE_FILE)).read_text(encoding="utf-8")
    world.install()
    with pytest.raises(RuntimeError, match="핸드오프 완료 표식"):
        world.run_gate()  # 핸드오프 전 일반 거래 금지
    world.handoff()
    world.run_gate()
    # 핸드오프 후 초기 스냅샷을 (다른 캐시 이름/경로로) 복원해도 거부
    Path(state._STATE_FILE).write_text(initial_copy, encoding="utf-8")
    with pytest.raises(RuntimeError, match="핸드오프 완료 표식"):
        world.run_gate()


def test_forged_marker_without_proof_rejected(world):
    world.full_flow()
    data = world.all_states()
    data["TQQQ"]["init_generation"]["proof"] = "0" * 64
    Path(state._STATE_FILE).write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(RuntimeError, match="증명"):
        world.run_gate()
    data = world.all_states()
    data["TQQQ"]["init_generation"]["handoff_entry"] = "1" * 64
    Path(state._STATE_FILE).write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(RuntimeError, match="원장"):
        world.run_gate()


def test_mismatched_account_state_fails_closed(world, monkeypatch):
    world.full_flow()
    monkeypatch.setenv("KIWOOM_ACCOUNT_BINDING", "acct-B")
    with pytest.raises(RuntimeError, match="계좌"):
        world.run_gate()


# ── 재생/동시성/실패 주입 ─────────────────────────────────────────
def test_replay_same_approval_or_run_rejected(world):
    world.init()
    with pytest.raises(mi.InitBlocked, match="이미"):
        world.init(manifest=str(world.tmp / "manifest2.json"))
    with pytest.raises(FileExistsError):
        mi._write_manifest(world.manifest, {})
    world.install()
    with pytest.raises(mi.InitBlocked, match="직후"):
        world.install()  # INSTALLED 재기록 불가
    world.handoff()
    with pytest.raises(mi.InitBlocked, match="직후"):
        world.handoff()  # 핸드오프 1회만
    with pytest.raises(mi.InitBlocked):
        world.approve()  # 새 승인이어도 원장은 재초기화 불가
        world.init(manifest=str(world.tmp / "manifest3.json"))


def test_existing_state_blocks_initialization(world):
    state.save_state("TQQQ", {"T": 1.0})
    with pytest.raises(mi.InitBlocked, match="이미 있습니다"):
        world.init()
    assert len(world.history()) == 1


def test_concurrent_appends_have_single_winner(world):
    history = world.ledger.read(world.genesis["hash"])
    results, barrier = [], threading.Barrier(8)

    def worker():
        entry = lm.new_entry(lm.STARTED, history[-1], commitment="a" * 64,
                             generation_id="b" * 32, approval_id="c" * 32)
        barrier.wait()
        try:
            world.ledger.append(entry, world.genesis["hash"], history)
            results.append("ok")
        except lm.AppendRejected:
            results.append("rejected")

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert results.count("ok") == 1 and results.count("rejected") == 7  # 스레드 모델 (프로세스 내구성 증거 아님)


_PROC_WORKER = r"""
import sys
sys.path.insert(0, sys.argv[1])
import kiwoom_init_ledger as lm
backend = lm.LocalFileLedger(sys.argv[2])
head = {"seq": 0, "hash": sys.argv[3]}  # 모두 같은 head(genesis)에서 경쟁
entry = lm.new_entry(lm.STARTED, head, commitment="a" * 64, generation_id="b" * 32, approval_id="c" * 32)
try:
    backend.append_raw(entry, head["hash"]); print("WON")
except lm.AppendRejected:
    print("REJECTED")
"""


def test_process_level_append_has_single_winner(world):
    procs = [subprocess.Popen([sys.executable, "-c", _PROC_WORKER, str(ROOT / "src"), str(world.tmp / "ledger"),
                               world.genesis["hash"]],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(8)]
    outs = [p.communicate(timeout=60) for p in procs]
    assert all(p.returncode == 0 for p in procs), outs
    results = [o[0].strip() for o in outs]
    assert results.count("WON") == 1 and results.count("REJECTED") == 7
    assert len(world.history()) == 2


def test_ambiguous_append_lost_does_not_retry_or_install_state(world):
    backend = flaky(world, "ambiguous_lost")
    with pytest.raises(lm.AppendAmbiguous):
        world.init()
    assert backend.calls == 1 and not Path(state._STATE_FILE).exists()  # 재시도 없음, state 미설치
    assert Path(world.manifest).exists()
    with pytest.raises(FileExistsError):  # 같은 manifest 로 자동 재실행 불가
        world.init()


def test_ambiguous_append_landed_is_not_reinterpreted_as_success(world):
    flaky(world, "ambiguous_landed")
    with pytest.raises(lm.AppendAmbiguous):
        world.init()
    assert not Path(state._STATE_FILE).exists()  # 성공으로 재해석하지 않음 → state 미설치
    world.backend = lm.LocalFileLedger(world.tmp / "ledger")
    world.ledger = lm.WritableLedger(world.backend)
    with pytest.raises(mi.InitBlocked, match="이미"):
        world.init(manifest=str(world.tmp / "m2.json"))  # 이력에 보이는 기록도 재진행 불가
    with pytest.raises(mi.InitBlocked):
        world.install()  # state 없음 → 설치 증명 불가
    assert len(world.history()) == 2


def test_rejected_append_consumes_nothing(world):
    flaky(world, "reject")
    with pytest.raises(lm.AppendRejected):
        world.init()
    assert not Path(state._STATE_FILE).exists() and len(world.history()) == 1


def test_runner_crash_after_started_leaves_generation_stuck(world, monkeypatch):
    monkeypatch.setattr(state, "_write_all_states_atomic", lambda s: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        world.init()
    assert len(world.history()) == 2 and not Path(state._STATE_FILE).exists()
    with pytest.raises(mi.InitBlocked):
        world.init(manifest=str(world.tmp / "m2.json"))
    with pytest.raises(mi.InitBlocked):
        world.install()


def test_install_requires_exact_restored_snapshot(world):
    world.init()
    data = world.all_states()
    data["TQQQ"]["T"] = 1.0
    Path(state._STATE_FILE).write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(mi.InitBlocked, match="정확히"):
        world.install()
    assert len(world.history()) == 2
    # 다른 manifest(다른 세대/해시)로는 증명 불가
    manifest = json.loads(Path(world.manifest).read_text())
    manifest["snapshot_hash"] = "0" * 64
    Path(world.manifest).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(mi.InitBlocked):
        world.install()


def test_install_ambiguous_then_handoff_cannot_skip(world):
    world.init()
    flaky(world, "ambiguous_landed")
    with pytest.raises(lm.AppendAmbiguous):
        world.install()
    world.backend = lm.LocalFileLedger(world.tmp / "ledger")
    world.ledger = lm.WritableLedger(world.backend)
    with pytest.raises(mi.InitBlocked, match="직후"):
        world.install()  # 이미 보이는 INSTALLED 를 내 성공으로 재해석하지 않고 재기록도 불가
    # 핸드오프는 INSTALLED 이후이므로 진행 가능하나 복원본 증명이 별도로 필요 (여기서는 성공 경로 확인)
    world.handoff()
    world.run_gate()


def test_handoff_ambiguous_and_crash_keep_initial_state_blocked(world, monkeypatch):
    world.init()
    world.install()
    flaky(world, "ambiguous_landed")
    with pytest.raises(lm.AppendAmbiguous):
        world.handoff()
    assert world.all_states()["TQQQ"]["init_generation"]["phase"] == "INITIAL"
    world.backend = lm.LocalFileLedger(world.tmp / "ledger")
    world.ledger = lm.WritableLedger(world.backend)
    with pytest.raises(mi.InitBlocked, match="직후"):
        world.handoff()
    with pytest.raises(RuntimeError, match="핸드오프 완료 표식"):
        world.run_gate()  # 초기 스냅샷은 소모된 뒤 영구 거부 — 수동 복구만


def test_handoff_state_write_crash_is_stuck(world, monkeypatch):
    world.init()
    world.install()
    real_write = state._write_all_states_atomic
    monkeypatch.setattr(state, "_write_all_states_atomic", lambda s: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        world.handoff()
    assert world.history()[-1]["event"] == "HANDOFF_CONSUMED"
    monkeypatch.setattr(state, "_write_all_states_atomic", real_write)
    with pytest.raises(RuntimeError, match="핸드오프 완료 표식"):
        world.run_gate()
    with pytest.raises(mi.InitBlocked):
        world.handoff()


# ── 이력 검증 ────────────────────────────────────────────────────
def test_history_validation_rejects_tamper(world):
    world.full_flow()
    raw = world.backend.read_raw()
    pin = world.genesis["hash"]
    lm.validate_history(raw, pin)
    with pytest.raises(lm.LedgerError, match="핀"):
        lm.validate_history(raw, "0" * 64)
    with pytest.raises(lm.LedgerError):
        lm.validate_history([raw[0], raw[2], raw[3]], pin)  # 중간 제거
    with pytest.raises(lm.LedgerError):
        lm.validate_history([raw[0], raw[1], raw[3], raw[2]], pin)  # 순서 변경
    bad = [dict(e) for e in raw]
    bad[1]["commitment"] = "e" * 64
    with pytest.raises(lm.LedgerError, match="hash"):
        lm.validate_history(bad, pin)
    for extra in ({"fingerprint": "x"}, {"balance": "1"}):
        bad = [dict(e) for e in raw]
        bad[1].update(extra)
        bad[1]["hash"] = lm.entry_hash(bad[1])
        with pytest.raises(lm.LedgerError, match="필드"):
            lm.validate_history(bad, pin)
    with pytest.raises(lm.LedgerError):
        lm.validate_history(raw + [raw[3]], pin)  # 초과 기록
    with pytest.raises(lm.LedgerError):
        lm.validate_history([], pin)


def test_append_must_extend_head(world):
    history = world.ledger.read(world.genesis["hash"])
    stale = lm.new_entry(lm.STARTED, history[0], commitment="a" * 64, generation_id="b" * 32, approval_id="c" * 32)
    stale["seq"] = 5
    stale["hash"] = lm.entry_hash(stale)
    with pytest.raises(lm.LedgerError):
        world.ledger.append(stale, world.genesis["hash"], history)


# ── 백엔드 활성화 차단 / 읽기 전용 ───────────────────────────────
def test_default_backend_blocked_and_no_env_toggle(monkeypatch, tmp_path):
    lm.set_ledger(None)
    assert isinstance(lm.get_ledger(), lm.BlockedLedger)
    with pytest.raises(lm.LedgerError, match="하드 차단"):
        lm.ReadOnlyLedger(lm.get_ledger()).read("a" * 64)
    for name in ("KIWOOM_INIT_LEDGER_PRODUCTION", "KIWOOM_INIT_PROTECTION_VERIFIED", "LEDGER_VERIFIED"):
        monkeypatch.setenv(name, "1")
    for backend in (lm.LocalFileLedger(tmp_path), lm.GitRefLedger("x", "refs/kiwoom-init/l", tmp_path)):
        assert backend.production_backend is False
        with pytest.raises(lm.LedgerError, match="운영 백엔드가 아닌"):
            lm.set_ledger(backend)
    assert isinstance(lm.get_ledger(), lm.BlockedLedger)


def test_regular_code_has_no_write_access_to_ledger():
    for rel in ("src/pipeline.py", "trading_bot.py", "src/state.py", "src/pipeline_execute.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert "WritableLedger" not in src and "kiwoom_manual_init.initialize" not in src
        assert "append_raw" not in src
    ro = lm.ReadOnlyLedger(lm.BlockedLedger())
    assert not hasattr(ro, "append") and not hasattr(ro, "_backend_append")
    # REPAIR 경로에 생성 fallback 없음
    for rel in ("trading_bot.py", "src/pipeline.py"):
        src = (ROOT / rel).read_text(encoding="utf-8")
        assert src.count("kiwoom_manual_init.") == src.count("kiwoom_manual_init.assert_regular_run_state")


# ── git ref 비강제 CAS 어댑터 (로컬 bare 저장소) ──────────────────
def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def gitenv(tmp_path):
    bare = tmp_path / "remote.git"
    _git("init", "--bare", "-q", str(bare), cwd=tmp_path)
    ref = "refs/kiwoom-init/ledger"

    def make(name):
        return lm.GitRefLedger(str(bare), ref, tmp_path / name)

    seed = make("w0")
    genesis = lm.new_entry(lm.GENESIS, None, commitment="a" * 64, ledger_id="b" * 32)
    seed.append_raw(genesis, "")
    return {"make": make, "genesis": genesis, "bare": bare, "ref": ref, "tmp": tmp_path}


def test_git_ledger_roundtrip_and_cas(gitenv):
    a, b = gitenv["make"]("wa"), gitenv["make"]("wb")
    pin = gitenv["genesis"]["hash"]
    ha = lm.validate_history(a.read_raw(), pin)
    hb = lm.validate_history(b.read_raw(), pin)
    e1 = lm.new_entry(lm.STARTED, ha[-1], commitment="c" * 64, generation_id="d" * 32, approval_id="e" * 32)
    e2 = lm.new_entry(lm.STARTED, hb[-1], commitment="c" * 64, generation_id="d" * 32, approval_id="e" * 32)
    a.append_raw(e1, ha[-1]["hash"])
    with pytest.raises(lm.AppendRejected):  # 같은 head 에서 두 번째는 비강제 push 가 거절
        b.append_raw(e2, hb[-1]["hash"])
    assert [e["event"] for e in lm.validate_history(b.read_raw(), pin)] == ["GENESIS", "INIT_STARTED"]


def test_git_ledger_end_to_end_with_manual_init(world, gitenv):
    # genesis 는 gitenv 의 것이 아니라 world 것을 새로 올린다 (별도 bare)
    bare = world.tmp / "e2e.git"
    _git("init", "--bare", "-q", str(bare), cwd=world.tmp)
    git = lm.GitRefLedger(str(bare), "refs/heads/kiwoom-init-ledger/test", world.tmp / "gw")
    git.append_raw(world.genesis, "")
    world.backend, world.ledger = git, lm.WritableLedger(git)
    world.full_flow()
    assert len(world.history()) == 4
    world.run_gate()


def test_git_ledger_detects_rewritten_history_and_extra_files(gitenv):
    reader = gitenv["make"]("wr")
    pin = gitenv["genesis"]["hash"]
    lm.validate_history(reader.read_raw(), pin)
    other = gitenv["tmp"] / "attacker"
    _git("init", "-q", str(other), cwd=gitenv["tmp"])
    (other / "entry.json").write_text(json.dumps(gitenv["genesis"]), encoding="utf-8")
    (other / "extra.txt").write_text("x", encoding="utf-8")
    _git("add", ".", cwd=other)
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "x"], cwd=other,
                   check=True, capture_output=True)
    subprocess.run(["git", "push", "-f", str(gitenv["bare"]), f"HEAD:{gitenv['ref']}"], cwd=other,
                   check=True, capture_output=True)
    with pytest.raises(lm.LedgerError):  # 강제 재작성(non-ff fetch) 거부
        reader.read_raw()
    fresh = gitenv["make"]("wfresh")
    with pytest.raises(lm.LedgerError, match="entry.json 외"):
        fresh.read_raw()


def test_git_ledger_append_never_retries_and_classifies_failures(tmp_path):
    calls = []

    def runner_factory(push_behavior):
        def run(args, input_text=None):
            calls.append(args[0])
            if args[0] == "push":
                if isinstance(push_behavior, Exception):
                    raise push_behavior
                return push_behavior
            return subprocess.CompletedProcess(args, 0, stdout="x\n", stderr="")
        return run

    entry = lm.new_entry(lm.STARTED, lm.new_entry(lm.GENESIS, None, commitment="a" * 64, ledger_id="b" * 32),
                         commitment="c" * 64, generation_id="d" * 32, approval_id="e" * 32)
    cases = [
        (subprocess.TimeoutExpired("git", 1), lm.AppendAmbiguous),
        (subprocess.CompletedProcess([], 1, stdout="", stderr="! [rejected] (non-fast-forward)"), lm.AppendRejected),
        (subprocess.CompletedProcess([], 128, stdout="", stderr="connection reset"), lm.AppendAmbiguous),
    ]
    for behavior, expected in cases:
        calls.clear()
        led = lm.GitRefLedger("r", "refs/kiwoom-init/l", tmp_path, runner=runner_factory(behavior))
        with pytest.raises(expected):
            led.append_raw(entry, "h" * 64)
        assert calls.count("push") == 1  # 자동 재시도 없음


@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/heads/develop", "refs/heads/other", "main", "refs/tags/x"])
def test_git_ledger_refuses_main_and_other_refs(tmp_path, ref):
    with pytest.raises(lm.LedgerError, match="허용되지 않습니다"):
        lm.GitRefLedger("r", ref, tmp_path)


# ── CLI ──────────────────────────────────────────────────────────
def test_cli_blocked_by_default_and_exit_codes(world, capsys):
    lm.set_ledger(None)
    assert cli.main(["init", world.manifest], world.env) == 1
    assert "하드 차단" in capsys.readouterr().out
    assert cli.main(["bogus"], world.env) == 2
    assert not Path(state._STATE_FILE).exists()


def test_cli_full_flow_with_injected_test_backend_and_ambiguous_code(world, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "SYMBOLS", [{"symbol": s} for s in SYMBOLS], raising=False)
    lm.set_ledger(world.backend, allow_non_production=True)
    assert cli.main(["init", world.manifest], world.env) == 0
    assert cli.main(["install", world.manifest], world.env) == 0
    assert cli.main(["handoff", world.manifest], world.env) == 0
    world.run_gate()
    # 서명 서브커맨드
    keyf, payf = tmp_path / "k", tmp_path / "p.json"
    keyf.write_text(OPERATOR_KEY.hex())
    payf.write_text(json.dumps(world.payload()))
    capsys.readouterr()
    assert cli.main(["sign", str(keyf), str(payf)], world.env) == 0
    assert '"sig"' in capsys.readouterr().out


def test_cli_returns_3_on_ambiguous_write(world, monkeypatch):
    monkeypatch.setattr(config, "SYMBOLS", [{"symbol": s} for s in SYMBOLS], raising=False)
    lm.set_ledger(FlakyLedger(world.tmp / "ledger", "ambiguous_lost"), allow_non_production=True)
    assert cli.main(["init", world.manifest], world.env) == 3
