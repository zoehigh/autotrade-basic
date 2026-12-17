#!/usr/bin/env python3
"""실행 게이트 — state 확정 이력(head-log)과 hold.

`ACCOUNT_DIR/control/` 의 파일로 "이 state 는 우리가 마지막으로 확정한 것인가"를 확인합니다.

    head-log      추가 전용 JSON 줄. 확정된 state 의 sha256 과 이전 줄의 sha256 사슬
    in-progress   실행 중 표식. 실행이 끝나 확정되기 전에는 남아 있습니다
    hold          사람이 풀기 전까지 다음 실행을 막는 표식 (사유 포함)

실행 전 확인(`preflight`): hold 없음 → in-progress 없음 → head-log 사슬 정상 → state sha256 이
마지막 head 와 같음 → state 의 계좌 가드(epoch·계좌 지문)가 기대값과 같음. 어긋나면 시작하지
않고, 이상 징후(미확정 실행·사슬 이상·state 불일치)는 hold 로 남깁니다.

실행이 끝났다고 확정하는 조건은 좁습니다 (`decide`). 중단·timeout·signal·재부팅·검산 실패·완료
여부 불명은 head 를 갱신하지 않고 hold 로 남깁니다. 자동 해제는 없으며, hold 는 브로커와
대사한 사람이 `release` 로 사유를 남기고 현재 state sha256 을 확인할 때만 풉니다 (잔존 in-progress 는 그때 해제
항목에 내용을 남기고 치웁니다).

한계: state 와 head-log 가 **함께** 과거로 되돌려지면(디스크 롤백) 이 호스트 안에서는 알 수
없습니다. 외부 증인(백업 manifest 의 generation 대조)은 백업 작업에서 다룹니다.
"""
import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
GUARD_KEYS = ("namespace", "broker", "broker_mode", "account_id")
# 확정하더라도 미해결 fence 가 state 에 남아 있으면 hold 입니다 (ops/session_gate.py HOLD_KEYS).
FENCE_KEYS = ("pending_order_intent", "pending_order_batch", "balance_mismatch")
HEX64 = re.compile(r"[0-9a-f]{64}")
MIN_RELEASE_REASON = 10
# ops/run_lifecycle.sh 가 종료코드 0 으로 끝낼 때 남기는 결과 (그 밖의 값은 손상으로 봅니다).
SUCCESS_OUTCOMES = ("SKIPPED", "COMPLETED", "SETTLE_ONLY", "ORDERS_EXECUTED")


class GateRefused(RuntimeError):
    """실행을 시작하지 않습니다."""


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fsync_dir(directory):
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_atomic(path, text):
    path = Path(path)
    temporary = path.with_name(f".{path.name}.tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    _fsync_dir(path.parent)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Control:
    def __init__(self, account_dir):
        self.dir = Path(account_dir) / "control"
        self.head_log = self.dir / "head-log"
        self.in_progress = self.dir / "in-progress"
        self.hold = self.dir / "hold"
        self.state = Path(account_dir) / "state" / ".state.json"

    def state_ok(self):
        return self.state.is_file() and not self.state.is_symlink()

    # ── hold ──
    def hold_reason(self):
        """hold 가 없으면 None. 읽을 수 없는 hold 도 hold 입니다."""
        if not self.hold.exists() and not self.hold.is_symlink():
            return None
        try:
            return str(json.loads(self.hold.read_text(encoding="utf-8")).get("reason", ""))
        except (OSError, ValueError, AttributeError):
            return "hold 파일을 읽을 수 없음"

    def hold_requires_ack(self, strict=False):
        """복원이 건 hold 는 `requires_ack` 가 있습니다. 읽을 수 없으면 해제 쪽에서는 요구하는 것으로 보고(기본),
        복원 증거로 쓸 때(strict)는 요구하지 않는 것으로 봅니다."""
        try:
            value = json.loads(self.hold.read_text(encoding="utf-8")).get("requires_ack")
        except (OSError, ValueError, AttributeError):
            return not strict
        # 증거로는 정확히 true 만 인정하고, 해제 쪽은 키가 있는데 true 가 아닌 값(문자열 등)도 요구로 봅니다.
        return value is True if strict else value is not None and value is not False

    def set_hold(self, reason, **details):
        """이미 hold 가 있으면 덮어쓰지 않습니다 (최초 사유 보존)."""
        if self.hold_reason() is not None:
            return
        _write_atomic(self.hold, json.dumps(
            {"reason": reason, "at": _now(), **details}, ensure_ascii=False, indent=2) + "\n")

    # ── head-log ──
    def _raw_lines(self):
        if not self.head_log.exists():
            return []
        try:
            text = self.head_log.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise GateRefused("head-log 를 읽을 수 없습니다") from error
        if not text:
            return []
        if not text.endswith("\n"):
            raise GateRefused("head-log 가 줄바꿈으로 끝나지 않습니다 (쓰기 중단 흔적)")
        return text.split("\n")[:-1]

    def read_head(self):
        """사슬을 검증하며 모든 항목을 읽습니다. 비정상이면 GateRefused."""
        entries, previous = [], ""
        for number, line in enumerate(self._raw_lines(), 1):
            try:
                entry = json.loads(line)
            except ValueError as error:
                raise GateRefused(f"head-log {number}행을 해석할 수 없습니다") from error
            valid = (
                isinstance(entry, dict)
                and entry.get("generation") == number
                and isinstance(entry.get("state_sha256"), str)
                and HEX64.fullmatch(entry["state_sha256"]) is not None
                and entry.get("prev_line_sha256") == previous
                and entry.get("kind") in ("init", "run", "release")
            )
            if not valid:
                raise GateRefused(f"head-log {number}행이 사슬과 맞지 않습니다")
            entries.append(entry)
            previous = _sha256_text(line)
        return entries

    def append_head(self, kind, state_sha256, **fields):
        entries = self.read_head()
        lines = self._raw_lines()
        entry = {
            "generation": len(entries) + 1,
            "kind": kind,
            "state_sha256": state_sha256,
            "prev_state_sha256": entries[-1]["state_sha256"] if entries else "",
            "prev_line_sha256": _sha256_text(lines[-1]) if lines else "",
            "at": _now(),
            **fields,
        }
        descriptor = os.open(self.head_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(descriptor, (json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        _fsync_dir(self.dir)
        return entry


def check_account_guard(control, secrets, epoch, symbols):
    """state 의 모든 설정 종목 기록이 기대 계좌 가드(epoch·계좌 지문)와 같아야 합니다."""
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    import nhplug_manual_state

    try:
        expected = nhplug_manual_state.expected_guard(secrets, epoch)
        data = json.loads(control.state.read_text(encoding="utf-8"))
    except Exception as error:
        raise GateRefused("계좌 가드를 확인할 수 없습니다") from error
    wanted = [item.split(":")[0].strip().upper() for item in symbols.split(",") if item.strip()]
    if not wanted or not isinstance(data, dict):
        raise GateRefused("계좌 가드를 확인할 종목이 없습니다")
    for symbol in wanted:
        record = data.get(symbol)
        guard = record.get("account_guard") if isinstance(record, dict) else None
        if not isinstance(guard, dict) or any(guard.get(key) != expected[key] for key in GUARD_KEYS):
            raise GateRefused(f"{symbol} state 의 계좌 가드가 기대값(epoch·계좌)과 다릅니다")


def preflight(account_dir, secrets, epoch, symbols):
    """실행 시작 전 확인. 통과하면 (control, 현재 state sha256) 을 돌려줍니다."""
    control = Control(account_dir)
    reason = control.hold_reason()
    if reason is not None:
        raise GateRefused(f"hold 상태입니다: {reason}")
    if control.in_progress.exists() or control.in_progress.is_symlink():
        control.set_hold("이전 실행이 확정되지 않았습니다 (in-progress 잔존: 중단·재부팅·완료 여부 불명)")
        raise GateRefused("이전 실행이 확정되지 않아 hold 로 전환했습니다")
    try:
        entries = control.read_head()
    except GateRefused as error:
        control.set_hold(f"head-log 이상: {error}")
        raise
    if not entries:
        raise GateRefused("head-log 가 없습니다 — 사람이 state 를 확인한 뒤 `gate.py init` 이 필요합니다")
    if not control.state_ok():
        raise GateRefused("state 파일이 없습니다")
    current = sha256_file(control.state)
    if current != entries[-1]["state_sha256"]:
        control.set_hold(
            "state 가 마지막 확정 head 와 다릅니다 (복원·수동 변경·미확정 변경 의심)",
            head_generation=entries[-1]["generation"],
        )
        raise GateRefused("state 가 마지막 확정 head 와 달라 hold 로 전환했습니다")
    last = entries[-1]
    if last.get("kind") == "run":
        problem = _run_result_problem(control, last)
        if problem:
            control.set_hold(f"마지막 확정 실행의 result.json 이상: {problem}", run_id=last.get("run_id", ""))
            raise GateRefused(f"마지막 확정 실행의 result.json 이상({problem}) — hold 로 전환했습니다")
    check_account_guard(control, secrets, epoch, symbols)
    fence = _unresolved_fence(control.state)
    if fence:
        raise GateRefused(f"미해결 fence 가 있는 state 는 시작할 수 없습니다: {fence}")
    return control, current


def _run_result_problem(control, entry):
    run_id = entry.get("run_id")
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", run_id):
        return "run_id 없음"
    path = control.dir.parent / "runs" / run_id / "result.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "없음 또는 손상"
    if not isinstance(data, dict) or data.get("run_id") != run_id or data.get("gate") != "commit":
        return "내용 불일치"
    return ""


def mark_in_progress(control, run_id, state_sha256, release_revision):
    _write_atomic(control.in_progress, json.dumps(
        {"run_id": run_id, "state_sha256": state_sha256, "release": release_revision, "at": _now()},
        ensure_ascii=False) + "\n")


def _unresolved_fence(state_path):
    try:
        data = json.loads(Path(state_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "state 를 읽을 수 없음"
    if not isinstance(data, dict):
        return "state 형식 오류"
    for symbol, record in data.items():
        if not isinstance(record, dict):
            return f"{symbol} 기록 형식 오류"
        for key in FENCE_KEYS:
            if record.get(key):
                return f"{symbol} 에 미해결 {key}"
    return ""


def decide(control, before_sha256, result):
    """실행 결과로 head 를 확정할지 hold 로 둘지 정합니다. (결정, 사유)."""
    if not control.state_ok():
        return "hold", "실행 뒤 state 를 확인할 수 없음"
    after = sha256_file(control.state)
    if result.get("stopped"):
        return "hold", f"실행이 {result['stopped']} 로 중단됨 (완료 여부 불명)"
    if result["exit_code"] == 0:
        # 종료코드 0 이어도 lifecycle 출력이 없거나 손상됐거나 결과를 알 수 없으면 확정하지 않습니다.
        skipped = result.get("settlement") == "SKIPPED"
        if (result.get("outputs_ok") is not True
                or result.get("outcome") not in SUCCESS_OUTCOMES
                or result.get("state_may_change") not in ("true", "false")
                or result.get("settlement") not in ("", "SKIPPED", "ATTEMPTED")
                or skipped != (result.get("outcome") == "SKIPPED")):
            return "hold", "성공(종료코드 0)이지만 lifecycle 출력이 누락·손상·불일치하여 확정할 수 없음"
        fence = _unresolved_fence(control.state)
        if fence:
            return "hold", f"성공했지만 {fence}"
        return "commit", ""
    # 실패: state 가 그대로이고 정산을 시도하지 않았으며 fence 도 없는 NOT_STARTED(봇 시작 전 거부)만
    # '아무 일도 없었음'입니다. 확정 head 는 늘리지 않고 표식만 치웁니다 ("clear").
    # lifecycle 출력이 온전하고(잘림·손상 없음) state_may_change=false 가 명시돼 있으며 구체적인 거부
    # 사유가 있을 때만 NOT_STARTED 로 믿습니다. 출력이 잘리면 시작된 실행이 NOT_STARTED 로 보일 수 있습니다.
    if (result.get("outcome") == "NOT_STARTED" and not result.get("settlement")
            and not (result.get("outputs_ok") is True
                     and result.get("state_may_change") == "false"
                     and result.get("reason_specific") is True)):
        return "hold", "봇 시작 전 거부로 보이지만 lifecycle 출력이 불완전하거나 state 변경 가능성을 배제할 수 없음"
    if result.get("outcome") == "NOT_STARTED" and not result.get("settlement"):
        if after != before_sha256:
            return "hold", "봇 시작 전 거부인데 state 가 바뀜"
        fence = _unresolved_fence(control.state)
        if fence:
            return "hold", f"봇 시작 전 거부 — {fence}"
        # 정산을 시도하지 않았으니 검산할 근거가 없는 것은 정상이지만, 최종 스냅샷은 만들어져야 합니다.
        if not result.get("snapshot_ok"):
            return "hold", "봇 시작 전 거부 — 최종 스냅샷을 만들지 못함"
        return "clear", ""
    return "hold", f"실행 실패({result.get('outcome', '?')}) — state 변경 또는 주문 여부를 확인해야 함"


def finish(control, before_sha256, result, release_revision, persist=None):
    """결정을 정하고, **result 를 먼저 영속화**한 뒤 head 확정·hold·in-progress 제거를 합니다.

    순서: decide → persist(result.json, fsync) → head/hold → in-progress 제거. 어느 지점에서 죽어도
    in-progress 가 남아 다음 시작이 hold 로 막힙니다 (result 없이 head 만 앞서가지 않음).
    """
    decision, reason = decide(control, before_sha256, result)
    result["gate"] = decision
    if decision == "hold":
        result["exit_code"] = 1
        result["reason"] = (result.get("reason", "") + " " if result.get("reason") else "") + f"[hold: {reason}]"
    if persist is not None:
        persist(result)
    if decision == "commit":
        control.append_head("run", sha256_file(control.state), run_id=result["run_id"],
                            release=release_revision)
    elif decision == "hold":
        control.set_hold(reason, run_id=result["run_id"])
    try:
        control.in_progress.unlink()
        _fsync_dir(control.dir)
    except FileNotFoundError:
        pass
    return decision, reason


# ── 사람이 쓰는 도구 ──────────────────────────────────────────────


def init(account_dir, secrets, epoch, symbols, release_revision, lock_dir=None):
    """첫 head 기록. state 와 계좌 가드를 확인한 뒤에만 합니다 (이미 있으면 거부)."""
    control = Control(account_dir)
    control.dir.mkdir(exist_ok=True)
    if lock_dir is not None:
        import launcher

        key = launcher.account_key(secrets, epoch)
        lock_fds = _take_locks(lock_dir, key, account_dir)  # 가드 확인·바인딩·기록 모두 잠금 안에서 합니다.
        try:
            if control.head_log.exists():
                raise GateRefused("head-log 가 이미 있습니다")
            if not control.state_ok():
                raise GateRefused("state 파일이 없습니다")
            check_account_guard(control, secrets, epoch, symbols)  # 가드가 맞는 계좌만 ACCOUNT_DIR 에 묶습니다.
            fence = _unresolved_fence(control.state)
            if fence:
                raise GateRefused(f"미해결 fence 가 있는 state 는 확정(init)할 수 없습니다: {fence}")
            marker = Path(account_dir) / "control" / "account-key"
            newly_bound = not marker.exists()
            try:
                launcher.bind_account_dir(Path(account_dir), key)
            except launcher.Refused as error:
                raise GateRefused(str(error)) from error
            try:
                return control.append_head("init", sha256_file(control.state), release=release_revision)
            except BaseException:
                if newly_bound and not control.head_log.exists():
                    marker.unlink(missing_ok=True)  # 기록하지 못한 init 이 계좌 묶음만 남기지 않게 합니다.
                raise
        finally:
            for descriptor in lock_fds:
                os.close(descriptor)
    if control.head_log.exists():
        raise GateRefused("head-log 가 이미 있습니다")
    if not control.state_ok():
        raise GateRefused("state 파일이 없습니다")
    check_account_guard(control, secrets, epoch, symbols)
    fence = _unresolved_fence(control.state)
    if fence:
        raise GateRefused(f"미해결 fence 가 있는 state 는 확정(init)할 수 없습니다: {fence}")
    return control.append_head("init", sha256_file(control.state), release=release_revision)


def lock_account_dir(account_dir):
    """ACCOUNT_DIR 자체의 잠금 — LOCK_DIR 설정이 달라도 같은 디렉터리의 실행·해제를 직렬화합니다."""
    import fcntl

    path = Path(account_dir) / "control" / "gate.lock"
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise GateRefused("이 ACCOUNT_DIR 의 실행·해제가 이미 진행 중입니다") from None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _take_locks(lock_dir, key, account_dir):
    """계좌 잠금(LOCK_DIR)과 ACCOUNT_DIR 잠금을 함께 잡습니다. 어느 실패에서도 fd 를 남기지 않습니다."""
    import launcher

    try:
        first = launcher.lock_account(lock_dir, key)
    except launcher.Refused as error:
        raise GateRefused(str(error)) from error
    try:
        return first, lock_account_dir(account_dir)
    except BaseException:
        os.close(first)
        raise


def _account_lock(lock_dir, secrets, epoch, account_dir):
    """대상 계좌의 잠금을 잡고 ACCOUNT_DIR 가 그 계좌의 것인지 확인합니다."""
    import launcher

    key = launcher.account_key(secrets, epoch)
    marker = Path(account_dir) / "control" / "account-key"
    try:
        bound = marker.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise GateRefused("ACCOUNT_DIR 의 계좌 표식(account-key)을 읽을 수 없습니다") from error
    if bound != key:
        raise GateRefused("이 ACCOUNT_DIR 는 입력한 자격증명의 계좌가 아닙니다")
    return _take_locks(lock_dir, key, account_dir)


def release_hold(account_dir, reason, state_sha256, secrets, epoch, symbols, lock_dir, before_release=None):
    """브로커와 대사한 사람이 hold 를 풉니다. 대상 계좌 잠금 아래에서 state sha256·계좌 가드·미해결
    fence 를 확인한 뒤에만 풉니다. 잠금을 잡지 못하면(실행 중) 거부합니다.

    `before_release(control)` 은 잠금 안에서 마지막으로 호출되는 추가 확인입니다 (백업이 있는 계좌의 개발 VPS ack).
    GateRefused 를 내면 풀지 않고, 돌려준 dict 는 해제 항목에 함께 기록합니다."""
    control = Control(account_dir)
    if control.hold_reason() is None:
        raise GateRefused("hold 가 없습니다")
    if len((reason or "").strip()) < MIN_RELEASE_REASON:
        raise GateRefused(f"해제 사유(대사 결과)를 {MIN_RELEASE_REASON}자 이상 적어야 합니다")
    if not HEX64.fullmatch(state_sha256 or ""):
        raise GateRefused("확인한 state sha256(64자리 hex)이 필요합니다")
    lock_fds = _account_lock(lock_dir, secrets, epoch, account_dir)
    try:
        return _release_locked(control, reason, state_sha256, secrets, epoch, symbols, before_release)
    finally:
        for descriptor in lock_fds:
            os.close(descriptor)


def _release_locked(control, reason, state_sha256, secrets, epoch, symbols, before_release=None):
    if control.hold_reason() is None:  # 잠금 대기 중에 다른 해제가 끝났을 수 있습니다.
        raise GateRefused("hold 가 없습니다")
    if not control.state_ok():
        raise GateRefused("state 파일이 없습니다")
    if sha256_file(control.state) != state_sha256:
        raise GateRefused("현재 state 의 sha256 과 입력값이 다릅니다")
    check_account_guard(control, secrets, epoch, symbols)
    fence = _unresolved_fence(control.state)
    if fence:
        raise GateRefused(f"미해결 fence 가 남아 있어 해제할 수 없습니다: {fence}")
    control.read_head()  # 사슬이 깨졌으면 해제하지 않습니다.
    extra = before_release(control) if before_release else {}
    if control.hold_requires_ack() and not (extra or {}).get("ack_sha256"):
        raise GateRefused("복원으로 생긴 hold 는 백업 설정(BACKUP_DIR·공개키)과 개발 VPS 의 서명 ack 로만 풉니다")
    # 잔존 in-progress(중단·재부팅)는 해제 항목에 내용을 남기고 치웁니다 (계좌 잠금을 잡았으므로
    # 실행 중인 launcher 는 없습니다).
    has_marker = control.in_progress.exists() or control.in_progress.is_symlink()
    fields = {"reason": reason.strip(), **(extra or {})}
    if has_marker:
        try:
            marker = json.loads(control.in_progress.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = None
        fields["cleared_in_progress"] = marker if isinstance(marker, dict) else {"unreadable": True}
    if sha256_file(control.state) != state_sha256:
        raise GateRefused("해제 직전에 state 가 바뀌었습니다")
    entry = control.append_head("release", state_sha256, **fields)
    if has_marker:
        control.in_progress.unlink()
    control.hold.unlink()
    _fsync_dir(control.dir)
    return entry


def status(account_dir):
    control = Control(account_dir)
    entries = control.read_head() if control.head_log.exists() else []
    return {
        "hold": control.hold_reason(),
        "in_progress": control.in_progress.exists() or control.in_progress.is_symlink(),
        "generation": entries[-1]["generation"] if entries else 0,
        "head_state_sha256": entries[-1]["state_sha256"] if entries else "",
        "state_sha256": sha256_file(control.state) if control.state_ok() else "",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("init", "release", "status"):
        item = sub.add_parser(name)
        item.add_argument("--config", required=True, help="account.conf 절대경로")
        if name == "release":
            item.add_argument("--reason", required=True)
            item.add_argument("--state-sha256", required=True)
            item.add_argument("--ack", help="개발 VPS 가 서명한 ack 파일 (BACKUP_DIR 이 있는 계좌는 필수)")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import launcher

    try:
        config = launcher.read_config(args.config)
        launcher.check_config(config)
        account_dir = Path(config["ACCOUNT_DIR"]).resolve()
        if args.cmd == "status":
            print(json.dumps(status(account_dir), ensure_ascii=False, indent=2))
            return 0
        secrets = {k: os.environ[k] for k in launcher.REQUIRED_SECRETS if os.environ.get(k)}
        lock_dir = config["LOCK_DIR"]
        symbols = config.get("SYMBOLS", launcher.BOT_DEFAULTS["SYMBOLS"])
        if args.cmd == "init":
            entry = init(account_dir, secrets, config["NHPLUG_STATE_EPOCH"], symbols,
                         config.get("RELEASE_REVISION", ""), lock_dir=lock_dir)
        else:
            check = None
            if config.get("BACKUP_DIR"):  # 백업이 있는 계좌는 hold 를 풀 때 개발 VPS 의 서명 ack 가 필요합니다.
                import backup

                if not args.ack:
                    raise GateRefused("백업이 설정된 계좌의 hold 해제에는 --ack(개발 VPS 서명)가 필요합니다")
                try:
                    recipients = backup.recipients_from_config(config)
                except backup.BackupError as error:
                    raise GateRefused(f"백업 키: {error}") from error

                def check(control):
                    return backup.check_release_ack(account_dir, config["BACKUP_DIR"], recipients, args.ack)
            entry = release_hold(account_dir, args.reason, args.state_sha256, secrets,
                                 config["NHPLUG_STATE_EPOCH"], symbols, lock_dir, before_release=check)
            if config.get("BACKUP_DIR"):  # 해제로 head 가 늘었으니 바로 백업합니다 (아니면 다음 시작이 막힙니다).
                try:
                    backup.create(account_dir, config["BACKUP_DIR"], recipients, config_path=args.config,
                                  secrets=secrets)
                except backup.BackupError as error:
                    print(f"[게이트] 해제 후 백업 실패 — backup.py create 가 필요합니다: {error}", file=sys.stderr)
        print(json.dumps(entry, ensure_ascii=False))
        return 0
    except (GateRefused, launcher.Refused) as error:
        print(f"[게이트] 거부: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
