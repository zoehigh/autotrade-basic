"""Kiwoom Demo 수동 초기화 소모 기록(공개 원장) — 불투명 기록만 담는 append-only 이력.

공개 기록에는 **무작위 ID · salt 로 가린 커밋먼트 · 이력 링크(prev/hash)** 만 들어갑니다.
지문/계좌/키/잔고/전략/승인(grant)/salt 는 절대 넣지 않습니다 (`_FIELDS` 화이트리스트가
검증 단계에서 강제). salt 와 원문 해시는 비공개 manifest 에만 있습니다.

이력 모양: GENESIS → [INIT_ATTEMPT → INIT_STARTED] → [INSTALL_ATTEMPT → INSTALLED] → [HANDOFF_ATTEMPT → HANDOFF_CONSUMED] (각 1회, 한 세대).
원장 1개 = 초기화 1회. 재초기화/환불 경로는 없습니다 (새 계좌·새 epoch = 새 원장 + 새 genesis 핀).

백엔드는 `read_raw()` 와 `append_raw()` 두 개뿐입니다. 쓰기는 자동 재시도하지 않고, 결과가
불분명하면 `AppendAmbiguous` 로 중단합니다 (나중에 이력에서 내 기록이 보여도 성공으로 재해석하지 않음).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
import tempfile

GENESIS, STARTED, INSTALLED, HANDOFF = "GENESIS", "INIT_STARTED", "INSTALLED", "HANDOFF_CONSUMED"
# 변경 단계마다 앞에 ATTEMPT 표식을 먼저 확정 기록합니다. 표식이 확정된 뒤 변경 쓰기가 유실/불명이면 이력에
# ATTEMPT 만 남아 다음 프로세스가 같은 승인으로 변경을 다시 시도할 수 없습니다 (수동 복구만).
INIT_ATTEMPT, INSTALL_ATTEMPT, HANDOFF_ATTEMPT = "INIT_ATTEMPT", "INSTALL_ATTEMPT", "HANDOFF_ATTEMPT"
_ORDER = [GENESIS, INIT_ATTEMPT, STARTED, INSTALL_ATTEMPT, INSTALLED, HANDOFF_ATTEMPT, HANDOFF]
_ALLOWED_REF_PREFIXES = ("refs/heads/kiwoom-init-ledger/", "refs/kiwoom-init/")
_HEX = re.compile(r"^[0-9a-f]{32,64}$")
# 공개 필드 화이트리스트 — 여기 없는 키가 있으면 이력 전체를 거부합니다.
_BASE = {"seq", "prev", "event", "nonce", "hash"}
_FIELDS = {
    GENESIS: _BASE | {"ledger_id", "commitment"},
    INIT_ATTEMPT: _BASE | {"generation_id", "approval_id"},
    STARTED: _BASE | {"generation_id", "approval_id", "commitment"},
    INSTALL_ATTEMPT: _BASE | {"generation_id"},
    INSTALLED: _BASE | {"generation_id", "commitment"},
    HANDOFF_ATTEMPT: _BASE | {"generation_id"},
    HANDOFF: _BASE | {"generation_id", "commitment"},
}


class LedgerError(RuntimeError):
    """원장 이력/백엔드 오류 (fail-closed)."""


class AppendRejected(LedgerError):
    """쓰기가 명확히 거절됨 (CAS 실패 등) — 아무것도 기록되지 않음."""


class AppendAmbiguous(LedgerError):
    """쓰기 결과를 알 수 없음 — 재시도 금지, 수동 확인 필요."""


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def entry_hash(entry: dict) -> str:
    return hashlib.sha256(canonical({k: v for k, v in entry.items() if k != "hash"})).hexdigest()


def commit(salt: str, label: str, value: str) -> str:
    """salt 로 가린 불투명 커밋먼트 (salt 를 모르면 값을 추정할 수 없음)."""
    return hashlib.sha256(f"{label}|{salt}|{value}".encode("utf-8")).hexdigest()


def new_entry(event, prev_entry, *, commitment=None, **fields) -> dict:
    """호출마다 새 무작위 nonce 를 가진 기록 (재사용/재시도 시 같은 기록이 생기지 않음)."""
    entry = {
        "seq": 0 if prev_entry is None else prev_entry["seq"] + 1,
        "prev": "" if prev_entry is None else prev_entry["hash"],
        "event": event,
        "nonce": secrets.token_hex(16),
        **fields,
    }
    if commitment is not None:
        entry["commitment"] = commitment
    entry["hash"] = entry_hash(entry)
    return entry


def validate_history(entries, pinned_genesis_hash) -> list:
    """핀된 genesis 부터 전체 이력을 검증합니다 (링크·해시·순서·공개 필드·세대 일관성)."""
    if not isinstance(entries, list) or not entries or len(entries) > len(_ORDER):
        raise LedgerError("원장 이력이 비었거나 형식이 올바르지 않습니다")
    pin = str(pinned_genesis_hash or "").strip().lower()
    if not _HEX.fullmatch(pin):
        raise LedgerError("원장 genesis 핀이 없거나 형식이 틀립니다")
    prev = None
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or entry.get("event") != _ORDER[index]:
            raise LedgerError(f"원장 이벤트 순서 위반 (index {index})")
        if set(entry) != _FIELDS[entry["event"]]:
            raise LedgerError("원장 기록에 허용되지 않은/누락된 필드가 있습니다")
        for key, value in entry.items():
            if key == "seq":
                if isinstance(value, bool) or not isinstance(value, int):
                    raise LedgerError("원장 seq 형식 오류")
            elif not isinstance(value, str) or (not value and key != "prev"):
                raise LedgerError(f"원장 필드 형식 오류: {key}")
        if entry["seq"] != index or entry["hash"] != entry_hash(entry):
            raise LedgerError("원장 seq/hash 불일치 (변조 의심)")
        if entry["prev"] != (prev["hash"] if prev else ""):
            raise LedgerError("원장 prev 링크 불일치")
        for key in ("commitment", "nonce"):
            if key in entry and not _HEX.fullmatch(entry[key]):
                raise LedgerError(f"원장 {key} 형식 오류")
        if prev is not None:
            for key in ("generation_id", "approval_id"):
                if key in entry and key in prev and entry[key] != prev[key]:
                    raise LedgerError("원장 세대 ID 불일치")
        prev = entry
    if entries[0]["hash"] != pin:
        raise LedgerError("원장 genesis 가 핀과 다릅니다")
    return entries


class BlockedLedger:
    """기본 백엔드 — 모든 접근을 거부합니다 (= 활성화 하드 차단)."""

    production_backend = False

    def read_raw(self):
        raise LedgerError("원장 백엔드가 설정되지 않았습니다 — 활성화 하드 차단")

    def append_raw(self, entry, expected_head):
        raise LedgerError("원장 백엔드가 설정되지 않았습니다 — 활성화 하드 차단")


class LocalFileLedger:
    """**테스트/로컬 모델 전용** — seq 별 O_EXCL 파일. 같은 호스트 프로세스 간 단일 승자만 모델링."""

    production_backend = False

    def __init__(self, directory):
        self.directory = str(directory)

    def _path(self, seq):
        return os.path.join(self.directory, f"{int(seq):04d}.json")

    def read_raw(self):
        entries = []
        seq = 0
        while os.path.exists(self._path(seq)):
            try:
                with open(self._path(seq), "r", encoding="utf-8") as f:
                    entries.append(json.load(f))
            except (OSError, ValueError) as error:
                raise LedgerError(f"원장 파일을 읽을 수 없습니다: {type(error).__name__}") from error
            seq += 1
        return entries

    def append_raw(self, entry, expected_head):
        os.makedirs(self.directory, exist_ok=True)
        try:
            fd = os.open(self._path(entry["seq"]), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            raise AppendRejected("다른 실행이 먼저 기록했습니다") from None
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(entry, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())


class GitRefLedger:
    """git ref 비강제(non-force) push CAS 어댑터 — **구현만 있고 활성화는 차단**.

    기록 1개 = 커밋 1개 (트리에는 `entry.json` 하나만). push 는 fast-forward 만 가능하므로
    읽은 커밋 OID 를 정확한 부모로 쓰고 쓰기 직전 원격 head 가 그 OID 인지 재확인합니다(경합/재작성/롤백 거절).
    자동 재시도는 없습니다. 한계: 보호 설정 없이 force 로 **앞선 유효 접두 이력으로 롤백**된 뒤 새로 읽는 것은
    코드로 구별할 수 없으므로 force/삭제 차단 보호가 활성화 필수 조건입니다.
    `production_backend` 는 항상 False 입니다: 보호 설정/권한 E2E(main 등 다른 브랜치 쓰기 거부
    포함)는 이 저장소 밖에서 별도 승인으로 검증되어야 하며, 환경변수로 선언할 수 없습니다.
    활성화 조건은 docs/kiwoom-demo-state-epoch.md 참고.
    """

    production_backend = False

    def __init__(self, remote, ref, workdir, *, runner=None, timeout=60):
        if not ref.startswith(_ALLOWED_REF_PREFIXES):  # main/develop 등 다른 브랜치로는 쓰지 않음
            raise LedgerError("원장 ref 가 허용되지 않습니다")
        self.remote, self.ref, self.workdir, self.timeout = remote, ref, str(workdir), timeout
        self._run = runner or self._default_run
        self._read_oid = self._read_tip = None

    def _default_run(self, args, input_text=None):
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "ledger",
               "GIT_AUTHOR_EMAIL": "ledger@invalid", "GIT_COMMITTER_NAME": "ledger",
               "GIT_COMMITTER_EMAIL": "ledger@invalid"}
        return subprocess.run(["git", *args], cwd=self.workdir, input=input_text, env=env,
                              capture_output=True, text=True, timeout=self.timeout)

    def _git(self, *args, input_text=None):
        result = self._run(list(args), input_text)
        if result.returncode != 0:
            raise LedgerError(f"git {args[0]} 실패")
        return result.stdout

    def _ensure_repo(self):
        os.makedirs(self.workdir, exist_ok=True)
        if not os.path.isdir(os.path.join(self.workdir, ".git")):
            self._git("init", "-q")

    def read_raw(self):
        """원격 head 를 읽고 **그 커밋 OID 를 토큰으로 보관**합니다 (append 는 이 OID 를 정확한 부모로 씀).

        원격 ref 는 재작성될 수 있으므로 로컬 ref 의 fast-forward 가정에 기대지 않습니다. 매번 head 를 새로
        받아 선형(부모 ≤ 1, 루트 1개) 이력과 트리 모양을 직접 검사하고, 내용은 핀된 genesis 부터 검증됩니다.
        """
        self._ensure_repo()
        self._read_oid = self._read_tip = None
        self._git("fetch", "-q", "--no-tags", self.remote, self.ref)
        head = self._git("rev-parse", "FETCH_HEAD").strip()
        parents = {}
        for line in self._git("rev-list", "--parents", head).splitlines():
            commit_id, *parent_ids = line.split()
            if len(parent_ids) > 1:
                raise LedgerError("원장 이력에 병합 커밋(부모 2개 이상)이 있습니다")
            parents[commit_id] = parent_ids[0] if parent_ids else None
        chain, cursor = [], head
        while cursor is not None:
            if cursor not in parents or cursor in chain:
                raise LedgerError("원장 이력이 선형 조상 사슬이 아닙니다")
            chain.append(cursor)
            cursor = parents[cursor]
        if len(chain) != len(parents):
            raise LedgerError("원장 이력이 선형 조상 사슬이 아닙니다")
        entries = []
        for commit_id in reversed(chain):
            tree = self._git("ls-tree", "-r", "--name-only", commit_id).split()
            if tree != ["entry.json"]:
                raise LedgerError("원장 커밋 트리에 entry.json 외 파일이 있습니다")
            try:
                entries.append(json.loads(self._git("show", f"{commit_id}:entry.json")))
            except ValueError as error:
                raise LedgerError("원장 entry.json 이 JSON 이 아닙니다") from error
        self._read_oid = head
        self._read_tip = entries[-1].get("hash") if entries and isinstance(entries[-1], dict) else None
        return entries

    def append_raw(self, entry, expected_head):
        self._ensure_repo()
        oid, tip = self._read_oid, self._read_tip
        self._read_oid = self._read_tip = None  # 토큰은 1회용 — 결과와 무관하게 재사용 불가
        if expected_head and (not oid or tip != expected_head):
            raise LedgerError("직전 읽기 토큰(커밋 OID)이 없거나 head 와 다릅니다 — 다시 읽어야 합니다")
        if expected_head:
            # 쓰기 전 사전 확인(쓰기 없음): 읽은 뒤 원격이 재작성/롤백/전진했으면 거절
            remote_head = self._git("ls-remote", self.remote, self.ref).split()
            if remote_head[:1] != [oid]:
                raise AppendRejected("원격 head 가 읽은 시점과 다릅니다 (재작성/롤백/경합)")
        blob = self._git("hash-object", "-w", "--stdin", input_text=json.dumps(entry, sort_keys=True)).strip()
        tree = self._git("mktree", input_text=f"100644 blob {blob}\tentry.json\n").strip()
        args = ["commit-tree", tree, "-m", f"ledger {entry['seq']}"] + (["-p", oid] if expected_head else [])
        commit_id = self._git(*args).strip()
        try:
            result = self._run(["push", "--porcelain", self.remote, f"{commit_id}:{self.ref}"], None)
        except Exception as error:  # 시간초과/연결 끊김 = 결과 불명
            raise AppendAmbiguous(f"push 결과 불명: {type(error).__name__}") from error
        text = (result.stdout or "") + (result.stderr or "")
        if result.returncode == 0:
            return
        if "rejected" in text or "non-fast-forward" in text or "fetch first" in text:
            raise AppendRejected("push 가 거절되었습니다 (비강제 CAS 실패)")
        raise AppendAmbiguous("push 가 실패했지만 거절 사유가 불분명합니다")


_ledger = BlockedLedger()


def set_ledger(ledger, *, allow_non_production=False):
    """원장 백엔드 주입. production_backend 가 아니면 allow_non_production=True 필수 (테스트 전용).

    이 저장소의 어떤 백엔드도 production_backend=True 가 아니며 env 로 바꿀 수 없습니다.
    """
    global _ledger
    if ledger is None:
        _ledger = BlockedLedger()
        return
    if not getattr(ledger, "production_backend", False) and not allow_non_production:
        raise LedgerError("운영 백엔드가 아닌 원장은 allow_non_production=True 없이 주입할 수 없습니다")
    _ledger = ledger


def get_ledger():
    return _ledger


class ReadOnlyLedger:
    """일반(정기) 잡용 읽기 전용 뷰 — append 를 노출하지 않습니다."""

    def __init__(self, backend):
        self._backend = backend

    def read(self, pinned_genesis_hash):
        return validate_history(self._backend.read_raw(), pinned_genesis_hash)


class WritableLedger(ReadOnlyLedger):
    """전용 init/handoff 쓰기 잡 전용. 기록 전에 이력을 검증하고, 재시도하지 않습니다."""

    def append(self, entry, pinned_genesis_hash, history):
        head = history[-1]
        if entry["prev"] != head["hash"] or entry["seq"] != head["seq"] + 1:
            raise LedgerError("기록이 현재 head 를 잇지 않습니다")
        validate_history([*history, entry], pinned_genesis_hash)
        self._backend.append_raw(entry, head["hash"])
