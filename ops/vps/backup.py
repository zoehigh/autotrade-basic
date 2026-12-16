#!/usr/bin/env python3
"""VPS 백업·복원·독립 대조 — state·head-log·실행 결과·정산 근거를 한 묶음으로 암호화합니다.

두 개의 키를 분리합니다 (환경변수로만 전달, 서로 달라야 하고 20자 이상).

    BACKUP_RECOVERY_KEY   복구용. 묶음(bundle: state·head-log·result·정산 근거) 복호화
    BACKUP_VERIFIER_KEY   독립 검산용. manifest(generation·hash)만 복호화 — state 는 못 봅니다

백업 디렉터리의 파일 (추가 전용):
    bundle-NNNNNN.tar.gpg      복구용 키로 암호화한 묶음
    manifest-NNNNNN.json.gpg   검산용 키로 암호화한 manifest (seq 사슬, head generation·hash)
    index.jsonl                운영 호스트의 시작 전 확인용 평문 색인 (generation 번호·파일 hash 뿐)

`verify` 는 **다른 호스트(개발 VPS)** 에서 백업 디렉터리의 복사본에 대해 실행합니다. 자기 witness
파일(마지막으로 본 seq·generation·hash)과 대조해 state 와 head-log 의 동시 롤백(generation 감소,
같은 generation 의 다른 hash), 사슬 단절·분기, 누락, 지연, 변조를 찾습니다.

한계: 운영 호스트가 장악되면 검산용 키로 거짓 manifest 를 만들 수 있습니다 (검산용 키를 가진 쪽의
위조). 복사본 전송은 이 도구 밖입니다 (예: rsync). 운영 호스트에서 되돌린 디스크는 개발 VPS 가 이미
본 witness 보다 낮은 generation 으로 드러납니다.
"""
import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate  # noqa: E402

MIN_KEY_LENGTH = 20
FORMAT = 1
# 묶음에 넣는 실행 디렉터리의 파일 (가장 최근 실행 하나)
RUN_FILE_PATTERNS = ("result.json", "outputs", "settlement-*.json", "final-settlement-*.json",
                     "odno-map-*.jsonl")
BUNDLE_RE = re.compile(r"bundle-(\d{6})\.tar\.gpg")
MANIFEST_RE = re.compile(r"manifest-(\d{6})\.json\.gpg")
SAFE_NAME = re.compile(r"[A-Za-z0-9._-]+")


class BackupError(RuntimeError):
    pass


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _now(now=None):
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_keys(recovery, verifier):
    for name, key in (("BACKUP_RECOVERY_KEY", recovery), ("BACKUP_VERIFIER_KEY", verifier)):
        if not key or not MIN_KEY_LENGTH <= len(key) <= 1024 or "\n" in key or "\r" in key:
            raise BackupError(f"{name} 가 없거나 {MIN_KEY_LENGTH}~1024자가 아니거나 줄바꿈이 있습니다")
    if recovery == verifier:
        raise BackupError("복구용 키와 검산용 키는 달라야 합니다")


# ── 암호화 (backup_state.yml 과 같은 gpg 대칭 암호) ───────────────


def _gpg(args, passphrase, data):
    """평문을 디스크에 쓰지 않습니다: 입력은 stdin, 출력은 stdout, 암호문구는 별도 파이프."""
    if not passphrase or len(passphrase) > 1024:
        raise BackupError("암호문구 길이가 올바르지 않습니다")
    read_end, write_end = os.pipe()
    try:
        os.write(write_end, passphrase.encode("utf-8"))
        os.close(write_end)
        write_end = None
        command = ["gpg", "--batch", "--yes", "--pinentry-mode", "loopback", "--passphrase-fd", str(read_end),
                   *args]
        done = subprocess.run(command, input=data, capture_output=True, timeout=300, pass_fds=(read_end,))
    finally:
        os.close(read_end)
        if write_end is not None:
            os.close(write_end)
    if done.returncode != 0 or not done.stdout:
        raise BackupError("gpg 실행 실패 (키 불일치·손상 가능)")
    return done.stdout


def encrypt(data, passphrase):
    return _gpg(["--symmetric", "--cipher-algo", "AES256", "--s2k-digest-algo", "SHA256"], passphrase, data)


def decrypt(data, passphrase):
    return _gpg(["--decrypt"], passphrase, data)


def _write_new(path, data):
    """덮어쓰지 않고(추가 전용) 원자적으로 만듭니다."""
    path = Path(path)
    if path.exists():
        raise BackupError(f"{path.name} 가 이미 있습니다")
    temporary = path.with_name(f".{path.name}.tmp")
    with open(temporary, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    gate._fsync_dir(path.parent)


# ── 수집 ─────────────────────────────────────────────────────────


def _run_dirs(account_dir, confirmed_run_id):
    """묶음에 넣을 실행 디렉터리: head 가 확정한 실행 + (다르면) 가장 최근 실행(미확정·hold 근거)."""
    runs = Path(account_dir) / "runs"
    names = sorted(p.name for p in runs.iterdir() if p.is_dir() and not p.is_symlink()) if runs.is_dir() else []
    wanted = []
    if confirmed_run_id and SAFE_NAME.fullmatch(confirmed_run_id) and confirmed_run_id in names:
        wanted.append(confirmed_run_id)
    if names and names[-1] not in wanted:
        wanted.append(names[-1])
    return [runs / name for name in wanted], names[-1] if names else ""


def collect(account_dir, confirmed_run_id=""):
    """묶음에 넣을 {경로: bytes}. 심볼릭 링크와 8MiB 넘는 파일은 허용하지 않고 실패합니다."""
    account = Path(account_dir)
    files = {}
    for relative in ("state/.state.json", "control/head-log", "control/account-key"):
        path = account / relative
        if path.is_symlink() or not path.is_file():
            if relative == "control/account-key":
                continue
            raise BackupError(f"{relative} 가 없습니다")
        files[relative] = path.read_bytes()
    directories, latest = _run_dirs(account, confirmed_run_id)
    for run in directories:
        for pattern in RUN_FILE_PATTERNS:
            for path in sorted(run.glob(pattern)):
                if path.is_symlink() or not path.is_file():
                    continue
                if path.stat().st_size > 8 << 20:
                    raise BackupError(f"{run.name}/{path.name} 가 8MiB 를 넘어 묶을 수 없습니다")
                files[f"runs/{run.name}/{path.name}"] = path.read_bytes()
    return files, latest


def _tar(files):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name in sorted(files):
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(files[name]), 0, 0o600
            archive.addfile(info, io.BytesIO(files[name]))
    return buffer.getvalue()


def _untar(data):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r") as archive:
        for member in archive.getmembers():
            parts = Path(member.name).parts
            if (not member.isfile() or member.name.startswith("/") or ".." in parts
                    or not all(SAFE_NAME.fullmatch(part) for part in parts)):
                raise BackupError("묶음에 허용하지 않는 항목이 있습니다")
            files[member.name] = archive.extractfile(member).read()
    return files


# ── 색인 ─────────────────────────────────────────────────────────


def read_index(backup_dir):
    path = Path(backup_dir) / "index.jsonl"
    if not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    if text and not text.endswith("\n"):
        raise BackupError("index.jsonl 이 줄바꿈으로 끝나지 않습니다")
    entries, previous = [], 0
    for number, line in enumerate(text.splitlines(), 1):
        try:
            entry = json.loads(line)
        except ValueError as error:
            raise BackupError(f"index.jsonl {number}행을 해석할 수 없습니다") from error
        if not isinstance(entry, dict) or not isinstance(entry.get("seq"), int) or entry["seq"] <= previous:
            raise BackupError(f"index.jsonl {number}행이 순번과 맞지 않습니다")
        previous = entry["seq"]
        entries.append(entry)
    return entries


def _entry_files_problem(backup_dir, entry):
    """색인이 가리키는 파일이 있고 hash 가 같은지 (평문 색인만 믿지 않습니다)."""
    for name_key, sha_key in (("manifest_file", "manifest_sha256"), ("bundle_file", "bundle_sha256")):
        name = entry.get(name_key)
        path = Path(backup_dir) / name if isinstance(name, str) and SAFE_NAME.fullmatch(name) else None
        if path is None or not path.is_file():
            return f"{name_key} 가 없습니다"
        if _sha(path.read_bytes()) != entry.get(sha_key):
            return f"{name_key} 의 hash 가 색인과 다릅니다"
    return ""


def _repair_index_tail(backup_dir):
    """쓰다 만 마지막 색인 줄은 버립니다 (그 항목은 확정 전이었습니다)."""
    path = Path(backup_dir) / "index.jsonl"
    if path.exists():
        text = path.read_text(encoding="utf-8")
        if text and not text.endswith("\n"):
            gate._write_atomic(path, text[: text.rfind("\n") + 1])


def _recover_orphans(backup_dir, index, verifier_key):
    """게시 도중 중단된 흔적을 정리합니다: manifest 없는 bundle 은 지우고, manifest·bundle 이 완전하면 색인만 잇습니다."""
    last = index[-1]["seq"] if index else 0
    bundles = {int(m.group(1)): p for p in Path(backup_dir).iterdir() if (m := BUNDLE_RE.fullmatch(p.name))}
    manifests = {int(m.group(1)): p for p in Path(backup_dir).iterdir() if (m := MANIFEST_RE.fullmatch(p.name))}
    for seq in sorted(set(bundles) | set(manifests)):
        if seq <= last:
            continue
        if seq in manifests and seq in bundles:
            sealed = manifests[seq].read_bytes()
            manifest = json.loads(decrypt(sealed, verifier_key))
            if manifest.get("seq") != seq or _sha(bundles[seq].read_bytes()) != manifest.get("bundle_sha256") \
                    or manifest.get("prev_manifest_sha256") != (index[-1]["manifest_sha256"] if index else ""):
                raise BackupError(f"중단된 게시 {seq} 의 manifest 와 bundle 이 맞지 않습니다 — 사람이 확인해야 합니다")
            entry = _index_entry(manifest, _sha(sealed))
            _append_index(backup_dir, entry)
            index.append(entry)
            last = seq
        elif seq in bundles:  # manifest 가 없으면 아직 아무도 본 적 없는 미완성 게시 — 지우지 않고 치워 둡니다
            target = bundles[seq].with_name(f"orphan-{bundles[seq].name}.{time.time_ns()}")
            while target.exists():
                target = target.with_name(target.name + "x")
            os.rename(bundles[seq], target)
            gate._fsync_dir(Path(backup_dir))
        else:
            raise BackupError(f"manifest {seq} 만 있고 bundle 이 없습니다 — 사람이 확인해야 합니다")
    return index


def _index_entry(manifest, manifest_sha):
    seq = manifest["seq"]
    return {"seq": seq, "head_generation": manifest["head_generation"],
            "head_last_line_sha256": manifest["head_last_line_sha256"],
            "fingerprint": manifest.get("fingerprint", ""), "consistent": bool(manifest.get("consistent")),
            "manifest_file": f"manifest-{seq:06d}.json.gpg", "manifest_sha256": manifest_sha,
            "bundle_file": f"bundle-{seq:06d}.tar.gpg", "bundle_sha256": manifest["bundle_sha256"],
            "created_at": manifest["created_at"]}


def _append_index(backup_dir, entry):
    descriptor = os.open(Path(backup_dir) / "index.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(descriptor, (json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    gate._fsync_dir(Path(backup_dir))


def _head_summary(control):
    """(항목 수, 마지막 줄 sha256, 마지막 항목의 state sha256, head-log 전체 sha256, 줄별 sha256 목록, 마지막 run_id)."""
    entries = control.read_head()
    lines = control._raw_lines()
    if not entries:
        raise BackupError("head-log 가 비어 있습니다 (gate.py init 필요)")
    line_hashes = [_sha(line.encode("utf-8")) for line in lines]
    return (len(entries), line_hashes[-1], entries[-1]["state_sha256"], gate.sha256_file(control.head_log),
            line_hashes, entries[-1].get("run_id", "") if entries[-1].get("kind") == "run" else "")


# ── 백업 ─────────────────────────────────────────────────────────


def create(account_dir, backup_dir, recovery_key, verifier_key, *, locked=False, now=None):
    """현재 확정 상태를 백업합니다. 같은 generation 이 이미 백업돼 있으면 새로 만들지 않습니다.

    ACCOUNT_DIR 잠금 아래에서 읽습니다 (`locked=True` 는 호출자가 이미 잡은 경우)."""
    check_keys(recovery_key, verifier_key)
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(mode=0o700, exist_ok=True)
    descriptor = None if locked else _lock(account_dir)
    try:
        return _create_locked(Path(account_dir), backup_dir, recovery_key, verifier_key, now)
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _lock(account_dir):
    try:
        return gate.lock_account_dir(account_dir)
    except gate.GateRefused as error:
        raise BackupError(str(error)) from error


def _create_locked(account, backup_dir, recovery_key, verifier_key, now):
    control = gate.Control(account)
    try:
        generation, last_line, head_state, head_log_sha, line_hashes, run_id = _head_summary(control)
    except gate.GateRefused as error:
        raise BackupError(f"head-log 이상: {error}") from error
    _repair_index_tail(backup_dir)
    index = _recover_orphans(backup_dir, read_index(backup_dir), verifier_key)
    files, latest_run = collect(account, run_id)
    if (_sha(files["control/head-log"]) != head_log_sha):
        raise BackupError("읽는 도중 head-log 가 바뀌었습니다")
    holding = control.hold_reason() is not None
    marker = control.in_progress.exists() or control.in_progress.is_symlink()
    fingerprint = _sha(json.dumps([latest_run, holding, marker], ensure_ascii=False).encode("utf-8"))
    if index and index[-1].get("head_generation") == generation and index[-1].get("head_last_line_sha256") == last_line \
            and index[-1].get("fingerprint") == fingerprint:
        problem = _entry_files_problem(backup_dir, index[-1])
        if problem:
            raise BackupError(f"기존 백업 {index[-1]['seq']} 이상: {problem}")
        # 일관성·무결성은 평문 색인이 아니라 manifest 로 확인합니다 (일관되지 않았으면 다시 백업).
        previous, problem = _checked_manifest(backup_dir, index[-1], verifier_key, generation, last_line)
        if problem:
            raise BackupError(f"기존 {problem}")
        if previous.get("consistent") is True:
            return {"status": "ALREADY_BACKED_UP", "seq": index[-1]["seq"], "head_generation": generation}
    state_sha = _sha(files["state/.state.json"])
    seq = (index[-1]["seq"] if index else 0) + 1
    result_hash = next((_sha(d) for n, d in sorted(files.items()) if n == f"runs/{run_id}/result.json"), "")
    # 확정된 실행이면 그 실행의 result 가 있어야 일관됩니다.
    consistent = (state_sha == head_state and not marker and (not run_id or bool(result_hash)))
    hashes = {name: _sha(data) for name, data in files.items()}
    meta = {"format": FORMAT, "seq": seq, "head_generation": generation, "state_sha256": state_sha,
            "files": hashes}
    bundle = encrypt(_tar({**files, "meta.json": json.dumps(meta, sort_keys=True).encode("utf-8")}), recovery_key)
    manifest = {
        "format": FORMAT, "seq": seq, "created_at": _now(now),
        "prev_manifest_sha256": index[-1]["manifest_sha256"] if index else "",
        "account_key_sha256": hashes.get("control/account-key", ""),
        "head_generation": generation, "head_last_line_sha256": last_line, "head_log_sha256": head_log_sha,
        "head_line_hashes": line_hashes,
        "state_sha256": state_sha, "run_id": run_id, "result_sha256": result_hash,
        # 파일 이름(종목 포함)은 검산용 manifest 에 넣지 않고 전체 hash 만 둡니다.
        "files_sha256": _sha(json.dumps(hashes, sort_keys=True).encode("utf-8")), "file_count": len(hashes),
        "consistent": consistent, "hold": holding, "in_progress": marker, "fingerprint": fingerprint,
        "bundle_sha256": _sha(bundle),
    }
    sealed = encrypt(json.dumps(manifest, sort_keys=True).encode("utf-8"), verifier_key)
    # 왕복 확인: 복호화한 내용이 원본과 같아야 게시합니다.
    if _untar(decrypt(bundle, recovery_key)).get("meta.json") is None or \
            json.loads(decrypt(sealed, verifier_key)) != manifest:
        raise BackupError("암호화 왕복 확인 실패")
    _write_new(backup_dir / f"bundle-{seq:06d}.tar.gpg", bundle)
    _write_new(backup_dir / f"manifest-{seq:06d}.json.gpg", sealed)
    _append_index(backup_dir, _index_entry(manifest, _sha(sealed)))  # 색인 추가가 확정 시점입니다
    return {"status": "BACKED_UP", "seq": seq, "head_generation": generation, "consistent": consistent}


def _checked_manifest(backup_dir, entry, verifier_key, generation, last_line):
    """색인 항목이 가리키는 manifest 를 복호화해 순번·head·bundle hash 를 확인합니다. (manifest, 문제 문구)."""
    try:
        manifest = json.loads(decrypt((Path(backup_dir) / entry["manifest_file"]).read_bytes(), verifier_key))
        bundle_sha = _sha((Path(backup_dir) / entry["bundle_file"]).read_bytes())
    except (BackupError, ValueError, OSError, KeyError):
        return None, f"백업 {entry.get('seq')} 의 manifest 를 확인할 수 없습니다"
    if (manifest.get("seq") != entry.get("seq") or manifest.get("head_generation") != generation
            or manifest.get("head_last_line_sha256") != last_line):
        return None, f"백업 {entry.get('seq')} 의 manifest 가 색인·현재 head 와 다릅니다"
    if bundle_sha != manifest.get("bundle_sha256"):
        return None, f"백업 {entry.get('seq')} 의 bundle 이 manifest 와 다릅니다"
    return manifest, ""


def check_fresh(account_dir, backup_dir, verifier_key=None):
    """운영 호스트의 시작 전 확인: 마지막 확정 generation 이 **일관된 상태로** 백업돼 있어야 합니다. 아니면 GateRefused.

    `verifier_key` 가 있으면 색인이 아니라 manifest 의 내용(generation·head·일관성)으로 확인합니다."""
    control = gate.Control(account_dir)
    try:
        index = read_index(backup_dir)
        generation, last_line = _head_summary(control)[:2]
    except (BackupError, gate.GateRefused) as error:
        raise gate.GateRefused(f"백업 확인 불가: {error}") from error
    if not index:
        raise gate.GateRefused("백업이 없습니다 — `backup.py create` 가 필요합니다")
    last = index[-1]
    if last.get("head_generation") == generation and last.get("head_last_line_sha256") == last_line:
        problem = _entry_files_problem(backup_dir, last)
        if problem:
            raise gate.GateRefused(f"마지막 백업 {last.get('seq')} 이상: {problem}")
        if verifier_key:
            manifest, problem = _checked_manifest(backup_dir, last, verifier_key, generation, last_line)
            if problem:
                raise gate.GateRefused(f"마지막 {problem}")
            if not manifest.get("consistent"):
                raise gate.GateRefused(f"마지막 백업 {last.get('seq')} 는 일관되지 않은 상태입니다 — 다시 백업해야 합니다")
        elif last.get("consistent") is not True:
            raise gate.GateRefused(f"마지막 백업 {last.get('seq')} 는 일관되지 않은 상태입니다 — 다시 백업해야 합니다")
        return last
    if isinstance(last.get("head_generation"), int) and last["head_generation"] > generation:
        raise gate.GateRefused("백업이 현재 head 보다 앞서 있습니다 — state·head-log 롤백 의심")
    raise gate.GateRefused(f"마지막 확정 generation {generation} 이 백업되지 않았습니다")


# ── 독립 대조 (개발 VPS) ──────────────────────────────────────────


def _witness_read(path):
    path = Path(path)
    if not path.exists():
        return {"seq": 0, "last_manifest_sha256": "", "head_generation": 0, "head_last_line_sha256": "",
                "state_sha256": "", "account_key_sha256": ""}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise BackupError("witness 파일을 읽을 수 없습니다") from error
    if not isinstance(value, dict) or not isinstance(value.get("seq"), int):
        raise BackupError("witness 파일 형식 오류")
    return value


BLOCKING = ("TAMPERED", "FORK", "ROLLBACK", "DIVERGED", "BUNDLE_MISSING", "BUNDLE_MISMATCH",
            "ACCOUNT_CHANGED", "GAP", "BACKUP_SET_ROLLBACK")


def verify(backup_dir, verifier_key, witness_path, *, max_age_hours=36, now=None):
    """백업 디렉터리 복사본을 witness 와 대조합니다. (발견 목록, 새 witness). 발견이 없으면 정상.

    - witness 는 변조·롤백 계열 발견이 없을 때만 앞으로 나아갑니다 (witness 파일 잠금 아래).
    - 이미 본 항목도 매번 bundle 존재·hash 를 다시 확인합니다.
    - 마지막 manifest 의 hold·INCONSISTENT 상태는 이미 본 항목이어도 매번 보고합니다."""
    import fcntl

    if not verifier_key or len(verifier_key) < MIN_KEY_LENGTH:
        raise BackupError("BACKUP_VERIFIER_KEY 가 없거나 짧습니다")
    backup_dir = Path(backup_dir)
    lock = os.open(str(witness_path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _verify_locked(backup_dir, verifier_key, witness_path, max_age_hours, now)
    finally:
        os.close(lock)


def _verify_locked(backup_dir, verifier_key, witness_path, max_age_hours, now):
    witness = _witness_read(witness_path)
    findings = []
    manifests = sorted(
        (int(m.group(1)), p) for p in backup_dir.iterdir() if (m := MANIFEST_RE.fullmatch(p.name))
    ) if backup_dir.is_dir() else []
    seqs = [seq for seq, _ in manifests]
    if seqs and seqs != list(range(1, len(seqs) + 1)):
        findings.append("GAP: manifest 순번이 연속이 아닙니다")
    if len(seqs) < witness["seq"]:
        findings.append(f"BACKUP_SET_ROLLBACK: 백업 {len(seqs)}건 < 이미 확인한 {witness['seq']}건")
    state = dict(witness)
    previous, manifest = "", None
    for seq, path in manifests:
        data = path.read_bytes()
        try:
            manifest = json.loads(decrypt(data, verifier_key))
        except (BackupError, ValueError):
            findings.append(f"TAMPERED: manifest {seq} 를 복호화할 수 없습니다")
            break
        if manifest.get("seq") != seq or manifest.get("prev_manifest_sha256") != previous:
            findings.append(f"FORK: manifest {seq} 의 사슬이 맞지 않습니다")
            break
        previous = _sha(data)
        bundle = backup_dir / f"bundle-{seq:06d}.tar.gpg"
        if not bundle.is_file():
            findings.append(f"BUNDLE_MISSING: bundle {seq} 가 없습니다")
            break
        if _sha(bundle.read_bytes()) != manifest.get("bundle_sha256"):
            findings.append(f"BUNDLE_MISMATCH: bundle {seq} 의 hash 가 manifest 와 다릅니다")
            break
        if seq <= witness["seq"]:
            if seq == witness["seq"] and previous != witness["last_manifest_sha256"]:
                findings.append(f"FORK: 이미 확인한 manifest {seq} 의 내용이 달라졌습니다")
                break
            continue
        if state["account_key_sha256"] and manifest.get("account_key_sha256") != state["account_key_sha256"]:
            findings.append(f"ACCOUNT_CHANGED: manifest {seq} 의 계좌가 이전과 다릅니다")
            break
        generation = manifest.get("head_generation")
        hashes = manifest.get("head_line_hashes")
        if not isinstance(generation, int) or not isinstance(hashes, list) or len(hashes) != generation:
            findings.append(f"TAMPERED: manifest {seq} 의 head 정보가 올바르지 않습니다")
            break
        if generation < state["head_generation"]:
            findings.append(f"ROLLBACK: manifest {seq} 의 head generation {generation} < 이미 확인한 {state['head_generation']}")
            break
        seen = state["head_generation"]
        # 이미 본 head 가 새 head-log 의 같은 위치에 그대로 있어야 합니다 (같은 generation 의 다른 hash, 분기 포함).
        if seen and hashes[seen - 1] != state["head_last_line_sha256"]:
            findings.append(f"DIVERGED: manifest {seq} 의 head-log 가 이미 확인한 generation {seen} 을 포함하지 않습니다")
            break
        if generation == seen and seen and manifest.get("state_sha256") != state["state_sha256"] \
                and manifest.get("consistent"):
            findings.append(f"DIVERGED: manifest {seq} 가 같은 generation {generation} 에서 다른 state 를 가집니다")
            break
        if not manifest.get("consistent"):
            findings.append(f"INCONSISTENT: manifest {seq} 시점의 state·head·실행 근거가 일치하지 않거나 실행이 미확정")
        state.update(seq=seq, last_manifest_sha256=previous, account_key_sha256=manifest["account_key_sha256"],
                     created_at=manifest.get("created_at", ""))
        if manifest.get("consistent"):
            state.update(head_generation=generation, head_last_line_sha256=hashes[-1],
                         state_sha256=manifest["state_sha256"])
    if manifest is not None and not any(f.split(":")[0] in BLOCKING for f in findings):
        if manifest.get("hold"):
            findings.append("HOLD: 운영 호스트가 hold 상태입니다 (마지막 백업 시점)")
        if not manifest.get("consistent") and not any(f.startswith("INCONSISTENT") for f in findings):
            findings.append("INCONSISTENT: 마지막 백업이 일관되지 않습니다")
        try:
            last_at = datetime.strptime(manifest["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        except (KeyError, ValueError):
            last_at = None
        if last_at is None or (now or datetime.now(timezone.utc)) - last_at > timedelta(hours=max_age_hours):
            findings.append(f"STALE: 마지막 백업이 {max_age_hours}시간보다 오래됐거나 시각을 알 수 없습니다")
    if not manifests:
        findings.append("MISSING: manifest 가 없습니다")
    if not any(f.split(":")[0] in BLOCKING for f in findings):
        state["verified_at"] = _now(now)
        gate._write_atomic(witness_path, json.dumps(state, sort_keys=True, indent=2) + "\n")
    return findings, state


# ── 복원 ─────────────────────────────────────────────────────────


def restore(bundle_path, recovery_key, target_dir, *, min_generation=0):
    """묶음을 **새 디렉터리**에 풀고 hold 를 겁니다. 운영 ACCOUNT_DIR 을 덮어쓰지 않습니다.

    같은 부모 아래 임시 디렉터리에 풀어 검산·hold 까지 끝낸 뒤 한 번에 이름을 바꿉니다 (중간에 죽어도
    hold 없는 대상이 남지 않습니다). 사람이 브로커와 대사한 뒤 `gate.py release` 해야 시작합니다.
    `min_generation`(witness 의 generation)보다 낮은 묶음은 거부합니다 (롤백 복원 방지)."""
    if not recovery_key or len(recovery_key) < MIN_KEY_LENGTH:
        raise BackupError("BACKUP_RECOVERY_KEY 가 없거나 짧습니다")
    target = Path(target_dir)
    if target.is_symlink() or (target.exists() and (not target.is_dir() or any(target.iterdir()))):
        raise BackupError("복원 대상은 존재하지 않거나 빈 디렉터리(심볼릭 링크 아님)여야 합니다")
    files = _untar(decrypt(Path(bundle_path).read_bytes(), recovery_key))
    try:
        meta = json.loads(files.pop("meta.json"))
    except (KeyError, ValueError) as error:
        raise BackupError("묶음에 meta.json 이 없거나 손상됐습니다") from error
    if set(files) != set(meta.get("files", {})) or any(_sha(d) != meta["files"][n] for n, d in files.items()):
        raise BackupError("묶음의 파일 hash 가 meta 와 다릅니다")
    if meta.get("head_generation", 0) < min_generation:
        raise BackupError(f"묶음의 generation {meta.get('head_generation')} < 요구 {min_generation} — 롤백 복원 거부")
    target.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=f".restore-{target.name}-", dir=target.parent))
    try:
        for name, data in files.items():
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o600)
        control = gate.Control(stage)
        try:
            entries = control.read_head()
        except gate.GateRefused as error:
            raise BackupError(f"복원된 head-log 이상: {error}") from error
        if (not entries or len(entries) != meta["head_generation"]
                or entries[-1]["state_sha256"] != gate.sha256_file(control.state)):
            raise BackupError("복원된 state 와 head-log 가 서로 맞지 않습니다")
        gate._write_atomic(control.hold, json.dumps(
            {"reason": "백업 복원 직후 — 브로커와 대사한 뒤 gate.py release 로 풀어야 합니다",
             "at": _now(), "backup_seq": meta["seq"]}, ensure_ascii=False, indent=2) + "\n")
        if target.exists():
            target.rmdir()
        os.rename(stage, target)
        gate._fsync_dir(target.parent)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return {"seq": meta["seq"], "head_generation": meta["head_generation"], "files": sorted(files)}


# ── CLI ──────────────────────────────────────────────────────────


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    item = sub.add_parser("create")
    item.add_argument("--config", required=True, help="account.conf 절대경로 (ACCOUNT_DIR·BACKUP_DIR)")
    item = sub.add_parser("verify")
    item.add_argument("--backup-dir", required=True)
    item.add_argument("--witness", required=True)
    item.add_argument("--max-age-hours", type=int, default=36)
    item = sub.add_parser("restore")
    item.add_argument("--bundle", required=True)
    item.add_argument("--target", required=True)
    item.add_argument("--min-generation", type=int, default=0)
    args = parser.parse_args(argv)
    env = os.environ
    try:
        if args.cmd == "create":
            import launcher

            config = launcher.read_config(args.config)
            if not config.get("BACKUP_DIR") or not config.get("ACCOUNT_DIR"):
                raise BackupError("account.conf 에 ACCOUNT_DIR 와 BACKUP_DIR 가 필요합니다")
            result = create(config["ACCOUNT_DIR"], config["BACKUP_DIR"],
                            env.get("BACKUP_RECOVERY_KEY", ""), env.get("BACKUP_VERIFIER_KEY", ""))
        elif args.cmd == "verify":
            findings, state = verify(args.backup_dir, env.get("BACKUP_VERIFIER_KEY", ""), args.witness,
                                     max_age_hours=args.max_age_hours)
            result = {"findings": findings, "seq": state["seq"], "head_generation": state["head_generation"]}
            print(json.dumps(result, ensure_ascii=False))
            return 1 if findings else 0
        else:
            result = restore(args.bundle, env.get("BACKUP_RECOVERY_KEY", ""), args.target,
                             min_generation=args.min_generation)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except BackupError as error:
        print(f"[백업] 거부: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
