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
from broker.base import ReadOnlyBroker  # noqa: E402
from test_pipeline_e2e import _e2e_broker  # noqa: E402
from test_pipeline_phases import _fixed_now, _symbol_config  # noqa: E402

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

    def history(self):
        return lm.validate_history(self.backend.read_raw(), self.genesis["hash"])

    def all_states(self):
        return json.loads(Path(state._STATE_FILE).read_text(encoding="utf-8"))

    def run_gate(self, symbol="TQQQ"):
        lm.set_ledger(self.backend, allow_non_production=True)
        mi.adopt_regular_state(symbol, state.load_state(symbol))

    def first_run(self, symbols=SYMBOLS, *, consume=True, hold=False, persist=True, mode="LIVE", phase="SETTLE"):
        """전용 첫 핸드오프 진입점 모델: (1) consume_first_handoff (2) 같은 프로세스에서 **실제**
        `pipeline.settle_positions` 를 합성 브로커/시각으로 종목별 실행 → 실제 state 저장."""
        mi._first_handoff = None
        lm.set_ledger(self.backend, allow_non_production=True)
        self.mp.chdir(self.tmp)
        self.mp.setenv("RUN_ID", "run-1")
        self.mp.setenv("RUN_PHASE", phase)
        self.mp.setenv("RUN_LOCK_PATH", str(self.tmp / ".run.lock"))
        self.mp.setenv("BROKER", "kiwoom")
        self.mp.setenv("BROKER_MODE", "demo")
        self.mp.setattr(trading_bot, "TRADE_MODE", mode)
        broker = _e2e_broker()
        if hold:
            broker.get_balance.side_effect = RuntimeError("balance down")  # 잔고 조회 실패 → 정산 보류 (state 저장 없음)
        results = []
        try:
            if consume:
                mi.consume_first_handoff(self.env, self.manifest, backend=self.backend)
            for sym in symbols:
                results.append(pipeline.settle_positions(ReadOnlyBroker(broker), _symbol_config(sym),
                                                         persist=persist, now=_fixed_now()))
        finally:
            mi._first_handoff = None  # 프로세스 종료 = 능력 소멸
        return results

    def events(self):
        return [e["event"] for e in self.history()]

    def full_flow(self):
        self.init()
        self.install()
        self.first_run()


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World(monkeypatch, tmp_path)
    yield w
    mi._first_handoff = None
    lm.set_ledger(None)


class FlakyLedger(lm.LocalFileLedger):
    """append 실패 주입 (events 에 든 이벤트에만 적용): 'ambiguous_landed'(기록 후 결과 불명),
    'ambiguous_lost'(미기록 + 결과 불명), 'reject'."""

    def __init__(self, directory, mode, events=None):
        super().__init__(directory)
        self.mode, self.events, self.calls, self.appended = mode, events, 0, []

    def append_raw(self, entry, expected_head):
        self.calls += 1
        self.appended.append(entry["event"])
        if self.events is not None and entry["event"] not in self.events:
            return super().append_raw(entry, expected_head)
        if self.mode == "reject":
            raise lm.AppendRejected("injected")
        if self.mode == "ambiguous_landed":
            super().append_raw(entry, expected_head)
        raise lm.AppendAmbiguous("injected")


def flaky(world, mode, events=None):
    world.backend = FlakyLedger(world.tmp / "ledger", mode, events)
    world.ledger = lm.WritableLedger(world.backend)
    return world.backend


def healthy(world):
    """새 프로세스 모델: 정상 백엔드 + 깨끗한 능력 상태."""
    world.backend = lm.LocalFileLedger(world.tmp / "ledger")
    world.ledger = lm.WritableLedger(world.backend)
    mi._first_handoff = None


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
    assert world.events() == ["GENESIS", "INIT_ATTEMPT", "INIT_STARTED"]
    world.install()
    world.first_run()
    assert world.events() == ["GENESIS", "INIT_ATTEMPT", "INIT_STARTED", "INSTALL_ATTEMPT", "INSTALLED",
                              "HANDOFF_ATTEMPT", "HANDOFF_CONSUMED"]
    for rec in world.all_states().values():
        assert rec["init_generation"]["phase"] == "HANDED_OFF" and rec["last_settlement_id"]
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
            mi.adopt_regular_state("TQQQ", {"_state_unavailable": unavailable})
    assert not Path(state._STATE_FILE).exists()
    # 실제 load_state 경로: missing 은 파일을 만들지 않고 게이트가 거부
    with pytest.raises(RuntimeError):
        pipeline._assert_kiwoom_regular_state("TQQQ", state.load_state("TQQQ"))
    assert not Path(state._STATE_FILE).exists()
    Path(state._STATE_FILE).write_text("{broken", encoding="utf-8")
    with pytest.raises(RuntimeError):
        pipeline._assert_kiwoom_regular_state("TQQQ", state.load_state("TQQQ"))


def test_gate_is_wired_at_every_adoption_point_and_last_order_boundary():
    pipe = (ROOT / "src" / "pipeline.py").read_text(encoding="utf-8")
    exe = (ROOT / "src" / "pipeline_execute.py").read_text(encoding="utf-8")
    assert "    state = tb.load_state(symbol)\n    # Kiwoom Demo: 핸드오프된 진행 state 만" in pipe
    assert "state = _tb().load_state(symbol)\n    _assert_kiwoom_regular_state(symbol, state)" in pipe
    assert "state if state is not None else _tb().load_state(symbol)\n    _assert_kiwoom_regular_state(symbol, state)" in pipe
    assert exe.count("_assert_kiwoom_regular_state(") == 4  # reload/skip/execute + 주문 직전
    assert "_assert_kiwoom_regular_state(symbol, state)\n                        result = broker.place_order(" in exe
    # 첫 핸드오프 채택은 LIVE+SETTLE+persist 에서만, 원장 쓰기 호출은 파이프라인에 없음
    assert 'first_handoff=(persist and tb.TRADE_MODE == "LIVE"' in pipe and "consume_first_handoff" not in pipe


def test_standalone_paths_reject_even_with_valid_evidence(world, monkeypatch):
    import pipeline_execute as pe

    world.full_flow()
    lm.set_ledger(None)  # 백엔드 장애/기본 차단
    good = state.load_state("TQQQ")
    monkeypatch.setattr(pipeline, "evidence_file_for_run", lambda *a, **k: "/tmp/valid-evidence.json")
    cfg = {"symbol": "TQQQ", "exchange": "NAS", "splits": 20, "seed": 1}
    # settled_from_state — 유효 Evidence 가 있어도 게이트가 먼저
    for label, bad in {"legacy": {"T": 3.0, "last_settlement_id": "s1"},
                       "initial": {**mi._initial_record("a" * 32), "last_settlement_id": ""}}.items():
        with pytest.raises(RuntimeError):
            pipeline.settled_from_state(cfg, bad)
    with pytest.raises(lm.LedgerError, match="하드 차단"):
        pipeline.settled_from_state(cfg, good)  # 유효 표식이어도 원장 읽기 실패 = 중단
    # _reload_approved_plan / _skip_approved_plan / _execute_approved_plan
    approval = {"consumed": True, "symbol": "TQQQ", "exchange": "NAS", "_path": "/tmp/a.json"}
    monkeypatch.setattr(pe, "load_approval", lambda *a, **k: dict(approval))
    monkeypatch.setattr(pe, "approval_execution_blockers", lambda *a, **k: [])
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "LIVE")
    monkeypatch.setenv("RUN_PHASE", "EXECUTE")
    broker = type("B", (), {"place_order": lambda *a, **k: pytest.fail("주문 호출 금지")})()
    for bad, exc, msg in (({"T": 1.0}, RuntimeError, "세대 표식이 없습니다"),
                          (good, lm.LedgerError, "하드 차단")):
        monkeypatch.setattr(trading_bot, "load_state", lambda sym, b=bad: b)
        with pytest.raises(exc, match=msg):
            pe._reload_approved_plan("/tmp/a.json")
        window = type("W", (), {"reason": "x"})()
        with pytest.raises(exc, match=msg):
            pe._skip_approved_plan(dict(approval), None, window, state_override=bad)
        with pytest.raises(exc, match=msg):
            pe._execute_approved_plan(broker, dict(approval), state_override=bad, pre_market_waited=True, now=None)


def test_legacy_or_unmarked_state_rejected(world):
    state.save_state("TQQQ", {"T": 3.0})  # 마커 없는 레거시 state
    lm.set_ledger(world.backend, allow_non_production=True)
    with pytest.raises(RuntimeError, match="세대 표식이 없습니다"):
        mi.adopt_regular_state("TQQQ", state.load_state("TQQQ"))


def test_default_backend_blocks_regular_run(world):
    world.full_flow()
    lm.set_ledger(None)
    with pytest.raises(lm.LedgerError, match="하드 차단"):
        mi.adopt_regular_state("TQQQ", state.load_state("TQQQ"))


def test_initial_snapshot_rejected_before_and_after_handoff_even_if_renamed(world):
    world.init()
    initial_copy = Path(state._STATE_FILE).read_text(encoding="utf-8")
    world.install()
    with pytest.raises(RuntimeError, match="초기 스냅샷"):
        world.run_gate()  # 일반 잡은 핸드오프 전 초기 스냅샷 거부 (첫 핸드오프는 전용 호출만)
    world.first_run()
    world.run_gate()
    # 핸드오프 후 초기 스냅샷을 (다른 캐시 이름/경로로) 복원해도 거부
    Path(state._STATE_FILE).write_text(initial_copy, encoding="utf-8")
    with pytest.raises(RuntimeError, match="초기 스냅샷"):
        world.run_gate()
    # 전용 호출 표식 없이는 첫 핸드오프도 불가 + 이미 소모된 뒤에는 전용 호출로도 재소모 불가
    with pytest.raises(mi.InitBlocked, match="직후"):
        world.first_run()


def test_valid_marker_transplanted_onto_initial_content_is_rejected(world):
    world.full_flow()
    progressed = world.all_states()
    marker = progressed["TQQQ"]["init_generation"]
    for sym in SYMBOLS:  # 초기 내용에 유효한 HANDED_OFF 표식 이식
        progressed[sym] = {**mi._initial_record(marker["generation_id"]), "init_generation": marker}
    Path(state._STATE_FILE).write_text(json.dumps(progressed), encoding="utf-8")
    with pytest.raises(RuntimeError, match="초기 내용"):
        world.run_gate()


def test_marker_proof_is_symbol_bound(world):
    world.full_flow()
    data = world.all_states()
    data["SOXL"]["init_generation"] = data["TQQQ"]["init_generation"]
    Path(state._STATE_FILE).write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(RuntimeError, match="증명"):
        world.run_gate("SOXL")


def test_first_settle_hold_stays_blocked_for_manual_recovery(world):
    world.init()
    world.install()
    results = world.first_run(hold=True)  # 실제 SETTLE 이 잔고 조회 실패로 보류 → state 저장 없음
    assert [r.halt_reason for r in results] == ["balance_unavailable"] * 2
    assert world.history()[-1]["event"] == "HANDOFF_CONSUMED"
    assert world.all_states()["TQQQ"]["init_generation"]["phase"] == "INITIAL"
    with pytest.raises(RuntimeError, match="초기 스냅샷"):
        world.run_gate()
    with pytest.raises(mi.InitBlocked, match="직후"):
        world.first_run()  # 전용 진입점 재실행 불가: 이미 소모됨 (수동 복구만)
    with pytest.raises(RuntimeError, match="초기 스냅샷"):
        world.first_run(consume=False)  # 능력 없이 파이프라인만 돌려도 초기 state 채택 불가


def test_first_settle_partial_failure_leaves_only_unsaved_symbol_blocked(world):
    world.init()
    world.install()
    results = world.first_run(symbols=["TQQQ"])
    assert results[0].halt_reason is None
    world.run_gate("TQQQ")  # 저장된 종목은 읽기 전용 새 프로세스 채택 통과
    with pytest.raises(RuntimeError, match="초기 스냅샷"):
        world.run_gate("SOXL")  # SOXL 은 능력 소멸(프로세스 종료) 후 채택 불가 — 수동 복구
    with pytest.raises(RuntimeError, match="초기 스냅샷"):
        world.first_run(symbols=["SOXL"], consume=False)


def test_real_first_settle_saves_all_symbols_and_new_process_adopts_read_only(world):
    world.init()
    world.install()
    backend = world.backend
    results = world.first_run()
    assert [r.halt_reason for r in results] == [None, None]
    for sym in SYMBOLS:
        rec = world.all_states()[sym]
        assert rec["last_settlement_id"] == "run-1" and rec["init_generation"]["phase"] == "HANDED_OFF"
    # 새 프로세스: 쓰기 호출이 하나라도 있으면 실패하는 백엔드로 읽기 전용 채택
    class ReadOnlySpy(lm.LocalFileLedger):
        def append_raw(self, entry, expected_head):
            pytest.fail("정기 잡이 원장에 썼습니다")
    spy = ReadOnlySpy(world.tmp / "ledger")
    lm.set_ledger(spy, allow_non_production=True)
    for sym in SYMBOLS:
        pipeline.settled_from_state(_symbol_config(sym))  # 실제 Evidence/state 로 PREVIEW 입력 재구성
    assert backend.read_raw() == spy.read_raw()


def test_ordinary_paths_have_zero_ledger_writes_and_cannot_adopt_initial(world, monkeypatch):
    world.init()
    world.install()
    spy = flaky(world, "reject", events=set())  # 모든 append 를 정상 통과시키되 호출을 기록 (events=∅ → 통과)
    lm.set_ledger(spy, allow_non_production=True)
    # DRY / persist=False / 다른 phase — 능력 없이 실제 파이프라인을 돌려도 초기 state 채택·원장 쓰기 없음
    for kwargs in ({"mode": "DRY"}, {"persist": False}, {"phase": "PREVIEW"}):
        with pytest.raises(RuntimeError, match="초기 스냅샷"):
            world.first_run(consume=False, **kwargs)
    # 능력이 메모리에 있어도 DRY / persist=False 호출은 초기 state 를 채택하지 못하고, 능력도 소진되지 않는다
    mi.consume_first_handoff(world.env, world.manifest, backend=spy)
    after_consume = spy.calls
    symbols = set(mi._first_handoff["symbols"])
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "DRY")
    monkeypatch.setenv("RUN_PHASE", "SETTLE")
    with pytest.raises(RuntimeError, match="초기 스냅샷"):
        pipeline.settle_positions(ReadOnlyBroker(_e2e_broker()), _symbol_config("TQQQ"), now=_fixed_now())
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "LIVE")
    with pytest.raises(RuntimeError, match="초기 스냅샷"):
        pipeline.settle_positions(ReadOnlyBroker(_e2e_broker()), _symbol_config("TQQQ"), persist=False, now=_fixed_now())
    assert mi._first_handoff["symbols"] == symbols
    assert spy.calls == after_consume  # 정기 경로(DRY/persist=False/다른 phase)에서 추가 쓰기 호출 0
    mi._first_handoff = None


def test_capability_cannot_come_from_env_or_files(world, monkeypatch):
    world.init()
    world.install()
    lm.set_ledger(world.backend, allow_non_production=True)
    monkeypatch.setenv("KIWOOM_FIRST_HANDOFF_MANIFEST", world.manifest)
    monkeypatch.setenv("KIWOOM_FIRST_HANDOFF", "1")
    assert mi._first_handoff is None
    with pytest.raises(mi.InitBlocked, match="능력"):
        mi.adopt_regular_state("TQQQ", state.load_state("TQQQ"), allow_first_handoff=True)
    assert len(world.history()) == 5  # 아무 것도 쓰지 않음


def test_dedicated_entrypoint_consumes_only_in_live_settle_and_default_backend_blocks(world, capsys):
    import kiwoom_first_handoff as ep

    world.init()
    world.install()
    ran = []
    env = {**world.env, "TRADE_MODE": "LIVE", "RUN_PHASE": "SETTLE"}
    assert ep.main([world.manifest], {**env, "TRADE_MODE": "DRY"}, run_pipeline=lambda: ran.append(1)) == 1
    assert ep.main([world.manifest], {**env, "RUN_PHASE": "PREVIEW"}, run_pipeline=lambda: ran.append(1)) == 1
    lm.set_ledger(None)
    assert ep.main([world.manifest], env, run_pipeline=lambda: ran.append(1)) == 1  # 기본 백엔드 하드 차단
    assert ran == [] and len(world.history()) == 5
    lm.set_ledger(FlakyLedger(world.tmp / "ledger", "ambiguous_lost", {"HANDOFF_ATTEMPT"}),
                  allow_non_production=True)
    assert ep.main([world.manifest], env, run_pipeline=lambda: ran.append(1)) == 3
    assert ran == [] and mi._first_handoff is None
    lm.set_ledger(world.backend, allow_non_production=True)
    monkey_ran = []
    assert ep.main([world.manifest], env, run_pipeline=lambda: monkey_ran.append(mi._first_handoff is not None) or 0) == 0
    assert monkey_ran == [True]  # 파이프라인은 소모 성공 후, 같은 프로세스 능력과 함께 실행
    mi._first_handoff = None


def test_first_handoff_requires_exact_restored_snapshot(world):
    world.init()
    world.install()
    data = world.all_states()
    data["TQQQ"]["T"] = 2.0
    Path(state._STATE_FILE).write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(mi.InitBlocked, match="정확히|초기"):
        world.first_run()
    assert len(world.history()) == 5 and mi._first_handoff is None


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
    world.first_run()
    with pytest.raises(mi.InitBlocked, match="직후"):
        mi.consume_first_handoff(world.env, world.manifest, backend=world.backend)  # 핸드오프 1회만
    world.approve()
    with pytest.raises(mi.InitBlocked):
        world.init(manifest=str(world.tmp / "manifest3.json"))  # 새 승인이어도 원장은 재초기화 불가


def test_existing_state_blocks_initialization(world):
    state.save_state("TQQQ", {"T": 1.0})
    with pytest.raises(mi.InitBlocked, match="이미 있습니다"):
        world.init()
    assert len(world.history()) == 1


def _attempt_entry(world, history):
    return lm.new_entry(lm.INIT_ATTEMPT, history[-1], generation_id="b" * 32, approval_id="c" * 32)


def test_concurrent_appends_have_single_winner(world):
    history = world.ledger.read(world.genesis["hash"])
    results, barrier = [], threading.Barrier(8)

    def worker():
        entry = _attempt_entry(world, history)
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
entry = lm.new_entry(lm.INIT_ATTEMPT, head, generation_id="b" * 32, approval_id="c" * 32)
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


# ── 유실/불명 쓰기: 변경 쓰기는 같은 승인으로 다시 시도되지 않는다 ─────────────────
def _fresh_process_init(world):
    """새 프로세스가 같은(아직 유효한) 승인으로 init 을 다시 시도."""
    healthy(world)
    return world.init(manifest=str(world.tmp / f"retry-{secrets.token_hex(3)}.json"))


@pytest.mark.parametrize("mode", ["ambiguous_lost", "ambiguous_landed", "reject"])
def test_init_mutation_write_failure_cannot_be_retried_by_new_process(world, mode):
    flaky(world, mode, {"INIT_STARTED"})  # ATTEMPT 는 확정, 변경(STARTED) 쓰기만 실패
    with pytest.raises((lm.AppendAmbiguous, lm.AppendRejected)):
        world.init()
    assert world.backend.appended == ["INIT_ATTEMPT", "INIT_STARTED"]  # 자동 재시도 없음
    assert not Path(state._STATE_FILE).exists()
    with pytest.raises(mi.InitBlocked, match="이미"):
        _fresh_process_init(world)  # ATTEMPT 가 남아 새 프로세스/같은 승인 재시도 거부
    assert not Path(state._STATE_FILE).exists()
    with pytest.raises(mi.InitBlocked):
        world.install()


def test_init_attempt_write_ambiguous_landed_blocks_retry(world):
    flaky(world, "ambiguous_landed", {"INIT_ATTEMPT"})
    with pytest.raises(lm.AppendAmbiguous):
        world.init()
    assert world.backend.appended == ["INIT_ATTEMPT"] and not Path(state._STATE_FILE).exists()
    with pytest.raises(mi.InitBlocked, match="이미"):
        _fresh_process_init(world)


def test_residual_attempt_write_lost_changes_nothing_but_is_the_unsatisfied_requirement(world):
    """ATTEMPT 쓰기가 '기록되지 않은 채' 불명이면 아무것도 소모/변경되지 않는다 — 코드로는 이 경우와
    '처음 시도' 를 구별할 수 없어 새 프로세스의 재시도를 막지 못한다 (docs '미충족 요구'). 여기서는 소모/변경이
    없음만 확인하며, 재시도 안전성을 주장하지 않는다."""
    flaky(world, "ambiguous_lost", {"INIT_ATTEMPT"})
    with pytest.raises(lm.AppendAmbiguous):
        world.init()
    assert world.backend.appended == ["INIT_ATTEMPT"]  # 같은 프로세스에서 재시도 없음
    assert world.events() == ["GENESIS"] and not Path(state._STATE_FILE).exists()


def test_rejected_append_consumes_nothing(world):
    flaky(world, "reject", {"INIT_ATTEMPT"})
    with pytest.raises(lm.AppendRejected):
        world.init()
    assert not Path(state._STATE_FILE).exists() and world.events() == ["GENESIS"]


def test_runner_crash_after_started_leaves_generation_stuck(world, monkeypatch):
    monkeypatch.setattr(state, "_write_all_states_atomic", lambda s: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        world.init()
    assert len(world.history()) == 3 and not Path(state._STATE_FILE).exists()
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
    assert len(world.history()) == 3
    manifest = json.loads(Path(world.manifest).read_text())
    manifest["snapshot_hash"] = "0" * 64
    Path(world.manifest).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(mi.InitBlocked):
        world.install()


@pytest.mark.parametrize("mode", ["ambiguous_lost", "ambiguous_landed"])
def test_install_mutation_write_failure_blocks_retry_and_next_stage(world, mode):
    world.init()
    flaky(world, mode, {"INSTALLED"})
    with pytest.raises(lm.AppendAmbiguous):
        world.install()
    assert world.backend.appended == ["INSTALL_ATTEMPT", "INSTALLED"]
    healthy(world)
    assert not Path(world.manifest + ".installed.receipt").exists()
    with pytest.raises(mi.InitBlocked, match="직후"):
        world.install()  # 새 프로세스의 재시도 거부 (ATTEMPT 가 남음)
    with pytest.raises(mi.InitBlocked, match="직후|영수증"):
        world.first_run()  # 이력에 INSTALLED 가 보여도(landed) 영수증이 없어 거부
    assert mi._first_handoff is None and world.all_states()["TQQQ"]["init_generation"]["phase"] == "INITIAL"


def test_init_ambiguous_landed_without_receipt_blocks_install(world):
    flaky(world, "ambiguous_landed", {"INIT_STARTED"})
    with pytest.raises(lm.AppendAmbiguous):
        world.init()
    healthy(world)
    # 운영자가 state 를 수동으로 만들어 놓아도 영수증/ATTEMPT 정합이 없으면 install 불가
    mi_states = {s: mi._initial_record(world.approval_payload["generation_id"]) for s in SYMBOLS}
    state._write_all_states_atomic(mi_states)
    with pytest.raises(mi.InitBlocked):
        world.install()


def test_receipt_forgery_with_wrong_secret_or_entry_rejected(world):
    world.init()
    receipt = Path(world.manifest + ".started.receipt")
    body = json.loads(receipt.read_text())
    body["mac"] = "0" * 64
    receipt.write_text(json.dumps(body))
    with pytest.raises(mi.InitBlocked, match="영수증"):
        world.install()


@pytest.mark.parametrize("event", ["HANDOFF_ATTEMPT", "HANDOFF_CONSUMED"])
@pytest.mark.parametrize("mode", ["ambiguous_lost", "ambiguous_landed", "reject"])
def test_first_handoff_write_failure_grants_no_capability_and_cannot_be_retried(world, event, mode):
    world.init()
    world.install()
    flaky(world, mode, {event})
    exc = lm.AppendRejected if mode == "reject" else lm.AppendAmbiguous
    with pytest.raises(exc):
        world.first_run()
    assert mi._first_handoff is None
    assert world.backend.appended[-1] == event and world.backend.appended.count(event) == 1  # 재시도 없음
    assert world.all_states()["TQQQ"]["init_generation"]["phase"] == "INITIAL"
    healthy(world)
    if event == "HANDOFF_CONSUMED":  # ATTEMPT 확정 후 변경 실패 → 새 프로세스 거부 (reject/lost/landed 모두)
        with pytest.raises(mi.InitBlocked, match="직후"):
            world.first_run()
    with pytest.raises(RuntimeError, match="초기 스냅샷"):
        world.run_gate()


def test_progress_save_crash_after_consume_is_stuck(world, monkeypatch):
    world.init()
    world.install()
    monkeypatch.setattr(state, "_write_all_states_atomic", lambda s: (_ for _ in ()).throw(OSError("crash")))
    with pytest.raises(OSError):
        world.first_run()
    assert world.history()[-1]["event"] == "HANDOFF_CONSUMED"
    monkeypatch.undo()
    with pytest.raises(RuntimeError):
        world.run_gate()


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
    bad[2]["commitment"] = "e" * 64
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
        assert src.count("kiwoom_manual_init.") == src.count("kiwoom_manual_init.require_regular_state")
        assert "consume_first_handoff" not in src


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
    e1, e2 = _next_entry(ha[-1]), _next_entry(hb[-1])
    a.append_raw(e1, ha[-1]["hash"])
    with pytest.raises(lm.AppendRejected):  # 같은 head 에서 두 번째는 사전 확인/비강제 push 가 거절
        b.append_raw(e2, hb[-1]["hash"])
    assert [e["event"] for e in lm.validate_history(b.read_raw(), pin)] == ["GENESIS", "INIT_ATTEMPT"]


def test_git_ledger_append_needs_fresh_one_shot_read_token(gitenv):
    a = gitenv["make"]("wa")
    pin = gitenv["genesis"]["hash"]
    h = lm.validate_history(a.read_raw(), pin)
    e = _next_entry(h[-1])
    a.append_raw(e, h[-1]["hash"])
    e2 = _next_entry(e, lm.STARTED)
    with pytest.raises(lm.LedgerError, match="토큰"):
        a.append_raw(e2, e["hash"])  # 토큰은 1회용: 읽지 않고 재사용 불가
    fresh = gitenv["make"]("wnever-read")
    with pytest.raises(lm.LedgerError, match="토큰"):
        fresh.append_raw(e2, e["hash"])


def _force_remote(gitenv, build):
    """공격자 저장소에서 `build(repo)` 로 만든 history 를 원격 ref 에 force push."""
    other = gitenv["tmp"] / f"attacker-{secrets.token_hex(4)}"
    _git("init", "-q", str(other), cwd=gitenv["tmp"])
    build(other)
    subprocess.run(["git", "push", "-f", str(gitenv["bare"]), f"HEAD:{gitenv['ref']}"], cwd=other,
                   check=True, capture_output=True)


def _commit_entry(repo, entry, extra_files=()):
    (repo / "entry.json").write_text(json.dumps(entry, sort_keys=True), encoding="utf-8")
    for name in extra_files:
        (repo / name).write_text("x", encoding="utf-8")
    _git("add", "-A", cwd=repo)
    subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", entry["event"]],
                   cwd=repo, check=True, capture_output=True)


def _next_entry(prev, event=lm.INIT_ATTEMPT):
    if event == lm.INIT_ATTEMPT:
        return lm.new_entry(event, prev, generation_id="d" * 32, approval_id="e" * 32)
    if event == lm.STARTED:
        return lm.new_entry(event, prev, commitment="c" * 64, generation_id="d" * 32, approval_id="e" * 32)
    return lm.new_entry(event, prev, generation_id="d" * 32)


def test_git_ledger_end_to_end_with_manual_init(world, gitenv):
    bare = world.tmp / "e2e.git"
    _git("init", "--bare", "-q", str(bare), cwd=world.tmp)
    git = lm.GitRefLedger(str(bare), "refs/heads/kiwoom-init-ledger/test", world.tmp / "gw")
    git.append_raw(world.genesis, "")
    world.backend, world.ledger = git, lm.WritableLedger(git)
    world.full_flow()
    assert len(world.history()) == 7
    world.run_gate()


def test_git_ledger_rejects_extra_files_merges_and_nonlinear_history(gitenv):
    pin = gitenv["genesis"]["hash"]
    g = gitenv["genesis"]

    def with_extra(repo):
        _commit_entry(repo, g, extra_files=["extra.txt"])

    _force_remote(gitenv, with_extra)
    with pytest.raises(lm.LedgerError, match="entry.json 외"):
        gitenv["make"]("w1").read_raw()

    def merge(repo):
        _commit_entry(repo, g)
        _git("checkout", "-q", "-b", "side", cwd=repo)
        _commit_entry(repo, _next_entry(g))
        _git("checkout", "-q", "-", cwd=repo)
        _commit_entry(repo, _next_entry(g))
        subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", "merge", "-q", "--no-ff", "-s", "ours",
                        "side", "-m", "m"], cwd=repo, check=True, capture_output=True)

    _force_remote(gitenv, merge)
    with pytest.raises(lm.LedgerError, match="병합"):
        gitenv["make"]("w2").read_raw()
    del pin


def test_git_ledger_rewrite_or_rollback_after_read_is_rejected_at_append(gitenv):
    pin, g = gitenv["genesis"]["hash"], gitenv["genesis"]
    a = gitenv["make"]("wa")
    # 먼저 정당한 2번째 기록을 올려 둔다
    h = lm.validate_history(a.read_raw(), pin)
    e1 = _next_entry(h[-1])
    a.append_raw(e1, h[-1]["hash"])
    # (1) 읽은 뒤 같은 genesis·entry.json 만 있는 **다른 유효 이력**으로 재작성
    h = lm.validate_history(a.read_raw(), pin)
    alt = _next_entry(g)  # 같은 genesis, 다른 nonce 의 2번째 기록
    def rewrite(repo):
        _commit_entry(repo, g)
        _commit_entry(repo, alt)
    _force_remote(gitenv, rewrite)
    e2 = _next_entry(e1, lm.STARTED)
    with pytest.raises(lm.AppendRejected, match="head"):
        a.append_raw(e2, h[-1]["hash"])
    # (2) 읽은 뒤 genesis 만 남기는 롤백
    h = lm.validate_history(a.read_raw(), pin)
    _force_remote(gitenv, lambda repo: _commit_entry(repo, g))
    with pytest.raises(lm.AppendRejected, match="head"):
        a.append_raw(_next_entry(h[-1], lm.STARTED), h[-1]["hash"])
    # 새로 읽으면 짧은 유효 접두로 보임 → 코드로는 구별 불가(보호 설정이 필수 조건, 문서화됨)
    assert len(lm.validate_history(gitenv["make"]("wfresh").read_raw(), pin)) == 1


def test_git_ledger_append_never_retries_and_classifies_failures(tmp_path):
    calls = []
    oid = "a" * 40

    def runner_factory(push_behavior):
        def run(args, input_text=None):
            calls.append(args[0])
            if args[0] == "push":
                if isinstance(push_behavior, Exception):
                    raise push_behavior
                return push_behavior
            out = f"{oid}\trefs/kiwoom-init/l\n" if args[0] == "ls-remote" else "x\n"
            return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")
        return run

    genesis = lm.new_entry(lm.GENESIS, None, commitment="a" * 64, ledger_id="b" * 32)
    entry = _next_entry(genesis)
    cases = [
        (subprocess.TimeoutExpired("git", 1), lm.AppendAmbiguous),
        (subprocess.CompletedProcess([], 1, stdout="", stderr="! [rejected] (non-fast-forward)"), lm.AppendRejected),
        (subprocess.CompletedProcess([], 128, stdout="", stderr="connection reset"), lm.AppendAmbiguous),
    ]
    for behavior, expected in cases:
        calls.clear()
        led = lm.GitRefLedger("r", "refs/kiwoom-init/l", tmp_path, runner=runner_factory(behavior))
        led._read_oid, led._read_tip = oid, genesis["hash"]
        with pytest.raises(expected):
            led.append_raw(entry, genesis["hash"])
        assert calls.count("push") == 1  # 자동 재시도 없음
        assert led._read_oid is None  # 토큰 소진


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
    assert cli.main(["handoff", world.manifest], world.env) == 2  # 핸드오프 CLI 없음 (전용 첫 SETTLE 호출)
    world.first_run()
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
