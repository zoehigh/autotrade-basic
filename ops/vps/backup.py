#!/usr/bin/env python3
"""VPS 백업·복원·독립 대조 (확정 설계 v1.1 §5·§7) — 공개키 암호화, 복구 묶음과 검산 묶음 분리.

운영 VPS 에는 **암호화 공개키만** 둡니다 (복호화 개인키 없음). 두 키쌍은 서로 달라야 합니다.

    복구용 키쌍   개인키는 오프라인. 복구 묶음(`recovery-NNNNNN.tar.gpg`)만 복호화 가능
    검산용 키쌍   개인키는 개발 VPS. 검산 묶음(`evidence-NNNNNN.tar.gpg`)을 복호화하고, 확인 기록(ack)에
                  서명합니다. state 는 복구할 수 없습니다.

백업 디렉터리의 파일 (추가 전용):
    recovery-NNNNNN.tar.gpg   state·head-log·계좌 표식·NHPlug 만료 기록·plans·approvals·account.conf
    evidence-NNNNNN.tar.gpg   정산 근거·최종 스냅샷·주문번호 원장 (+ 실행 결과)
    manifest-NNNNNN.json      **평문·비밀 없음** — generation·hash·seq 사슬 (운영 호스트가 읽고 개발 VPS 가 대조)
    index.jsonl               평문 색인 (파일 이름·hash)

`verify` 는 **다른 호스트(개발 VPS)** 에서 백업 디렉터리의 복사본에 대해 실행합니다. 자기 witness
파일과 대조해 롤백·분기·누락·지연·변조를 찾고, 기대값(계좌 가드 epoch·모드·release)을 근거와 독립적으로
받아 기존 `verify_run.verify_evidence_dir` 로 정산 근거를 다시 검산합니다. 문제가 없으면 개인키로
서명한 ack 를 만듭니다. 운영 호스트는 **hold 해제 때만** 이 ack 를 요구합니다 (정기 실행마다는 아닙니다).

한계: manifest 는 서명하지 않으므로, 운영 호스트가 장악되면 거짓 manifest 를 쓸 수 있습니다 (개발 VPS 의
witness 가 이미 본 generation·hash 와 어긋나는 위조만 드러납니다). 복사본 전송은 이 도구 밖입니다.
"""
import argparse
import base64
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
from collections import namedtuple
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate  # noqa: E402

FORMAT = 2
# 복구 묶음 (state 가 아닌 부속: NHPlug 만료 기록 — src/nhplug_expiry.py 가 `.state.json` 과 같은 디렉터리에 둡니다)
STATE_FILES = ("state/.state.json", "state/.nhplug_expiry.json")
REQUIRED_STATE_FILES = ("state/.state.json",)
# 실행 디렉터리(`runs/<run_id>/`, 봇의 cwd) 파일: 복구용 / 검산용
RECOVERY_RUN_PATTERNS = ("result.json", "outputs", "plans/*.json", "approvals/*.json")
EVIDENCE_RUN_PATTERNS = ("result.json", "outputs", "settlement-*.json", "final-settlement-*.json",
                         "odno-map-*.jsonl")
MAX_FILE_BYTES = 8 << 20
MAX_BUNDLE_BYTES = 64 << 20
RECOVERY_RE = re.compile(r"recovery-(\d{6})\.tar\.gpg")
EVIDENCE_RE = re.compile(r"evidence-(\d{6})\.tar\.gpg")
MANIFEST_RE = re.compile(r"manifest-(\d{6})\.json")
SAFE_NAME = re.compile(r"[A-Za-z0-9._-]+")
FPR_RE = re.compile(r"[0-9A-F]{40}")
OK_RECHECK = ("PASS", "SKIPPED", "NOT_APPLICABLE")
ACK_MAX_AGE_HOURS = 48
BACKUP_MAX_AGE_HOURS = 36
ACCOUNT_ID_RE = re.compile(r"hmac-sha256:[0-9a-f]{64}")

Recipients = namedtuple("Recipients", "recovery_pub recovery_fpr verifier_pub verifier_fpr")


class BackupError(RuntimeError):
    pass


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _now(now=None):
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")


# ── 공개키 암호화 (gpg, 임시 keyring — 운영 호스트에는 개인키가 없습니다) ──────────────


def _normalize_fpr(value):
    fpr = re.sub(r"\s+", "", value or "").upper()
    if not FPR_RE.fullmatch(fpr):
        raise BackupError("키 지문은 40자리 16진수여야 합니다")
    return fpr


def recipients_from_config(config):
    """account.conf 의 공개키 경로·고정 지문을 확인합니다. 둘은 달라야 하고 지문이 실제 키와 같아야 합니다."""
    try:
        values = Recipients(config["BACKUP_RECOVERY_PUBKEY"], _normalize_fpr(config.get("BACKUP_RECOVERY_FPR")),
                            config["BACKUP_VERIFIER_PUBKEY"], _normalize_fpr(config.get("BACKUP_VERIFIER_FPR")))
    except KeyError as error:
        raise BackupError(f"account.conf 에 {error.args[0]} 가 필요합니다") from error
    return check_recipients(values)


def check_recipients(recipients):
    if recipients.recovery_fpr == recipients.verifier_fpr:
        raise BackupError("복구용 키와 검산용 키는 달라야 합니다")
    for path, fpr in ((recipients.recovery_pub, recipients.recovery_fpr),
                      (recipients.verifier_pub, recipients.verifier_fpr)):
        with _public_home(path, fpr):
            pass
    return recipients


def _gpg_run(home, args, data=b"", *, extra_fds=(), timeout=300):
    command = ["gpg", "--homedir", str(home), "--batch", "--yes", "--no-tty", *args]
    return subprocess.run(command, input=data, capture_output=True, timeout=timeout, pass_fds=extra_fds)


@contextmanager
def _public_home(pubkey_path, fpr):
    """공개키 하나만 담은 임시 keyring. 파일에 든 키의 지문이 고정 지문과 달라도, 키가 둘 이상이어도 거부합니다."""
    path = Path(str(pubkey_path))
    try:
        usable = not path.is_symlink() and path.is_file() and path.stat().st_size <= (1 << 20)
    except (OSError, ValueError):
        usable = False
    if not usable:
        raise BackupError("공개키 파일이 없거나 올바르지 않습니다")
    home = tempfile.mkdtemp(prefix="atb-gpg-")
    try:
        os.chmod(home, 0o700)
        data = path.read_bytes()
        # 가져오기 전에 내용을 먼저 봅니다 (개인키를 임시 keyring 에도 들이지 않습니다).
        shown = _gpg_run(home, ["--show-keys", "--with-colons", "--fingerprint"], data)
        shown_lines = shown.stdout.decode("utf-8", "replace").splitlines()
        if shown.returncode != 0 or any(line.startswith(("sec:", "ssb:")) for line in shown_lines):
            raise BackupError("공개키가 아니거나 개인키가 포함된 파일입니다 — 운영 호스트에는 공개키만 둡니다")
        done = _gpg_run(home, ["--import"], data)
        listing = _gpg_run(home, ["--list-keys", "--with-colons", "--fingerprint"])
        if done.returncode != 0 or listing.returncode != 0:
            raise BackupError("공개키를 읽을 수 없습니다")
        lines = listing.stdout.decode("utf-8", "replace").splitlines()
        primaries = [lines[i + 1].split(":")[9].upper() for i, line in enumerate(lines)
                     if line.startswith("pub:") and i + 1 < len(lines) and lines[i + 1].startswith("fpr:")]
        if primaries != [fpr]:
            raise BackupError("공개키의 지문이 고정된 지문과 다릅니다")
        secret = _gpg_run(home, ["--list-secret-keys", "--with-colons"])
        if any(line.startswith(("sec:", "ssb:")) for line in secret.stdout.decode("utf-8", "replace").splitlines()):
            raise BackupError("개인키가 포함된 파일입니다 — 운영 호스트에는 공개키만 둡니다")
        yield home
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _key_ids(home):
    listing = _gpg_run(home, ["--list-keys", "--with-colons"]).stdout.decode("utf-8", "replace")
    return {line.split(":")[4].upper() for line in listing.splitlines()
            if line.startswith(("pub:", "sub:")) and len(line.split(":")) > 4}


def encrypt_to(data, pubkey_path, fpr):
    """고정 지문의 공개키 **하나**만 수신자로 암호화합니다. 결과 패킷의 수신자를 다시 확인합니다."""
    with _public_home(pubkey_path, fpr) as home:
        done = _gpg_run(home, ["--trust-model", "always", "--no-default-recipient", "--recipient", fpr,
                               "--cipher-algo", "AES256", "--encrypt"], data)
        if done.returncode != 0 or not done.stdout:
            raise BackupError("gpg 암호화 실패 (공개키 사용 불가: 만료·폐기·암호화 키 없음 가능)")
        packets = _gpg_run(home, ["--list-packets"], done.stdout).stdout.decode("utf-8", "replace")
        recipients = re.findall(r"pubkey enc packet:.*?keyid ([0-9A-Fa-f]{16})", packets)
        if len(recipients) != 1 or recipients[0].upper() not in _key_ids(home):
            raise BackupError("암호문의 수신자가 고정된 공개키와 다릅니다")
        return done.stdout


def _private_run(gnupg_home, args, data, passphrase=None):
    """개인키가 있는 호스트(개발 VPS·오프라인)에서만 쓰는 복호화·서명."""
    if gnupg_home is None or not Path(gnupg_home).is_dir():
        raise BackupError("개인키가 든 gnupg 홈(--gnupg-home)이 필요합니다")
    if passphrase is not None and len(passphrase) > 1024:
        raise BackupError("암호문구 길이가 올바르지 않습니다")
    read_end = write_end = None
    try:
        extra = ["--pinentry-mode", "loopback"]
        fds = ()
        if passphrase:
            read_end, write_end = os.pipe()
            os.write(write_end, passphrase.encode("utf-8"))
            os.close(write_end)
            write_end = None
            extra += ["--passphrase-fd", str(read_end)]
            fds = (read_end,)
        done = _gpg_run(gnupg_home, extra + args, data, extra_fds=fds)
    finally:
        for descriptor in (read_end, write_end):
            if descriptor is not None:
                os.close(descriptor)
    if done.returncode != 0 or not done.stdout:
        raise BackupError("gpg 실행 실패 (개인키 없음·키 불일치·손상 가능)")
    return done.stdout


def decrypt_with(data, gnupg_home, passphrase=None):
    return _private_run(gnupg_home, ["--decrypt"], data, passphrase)


def sign_detached(data, gnupg_home, fpr, passphrase=None):
    return _private_run(gnupg_home, ["--local-user", fpr, "--detach-sign", "--armor"], data, passphrase)


def verify_detached(data, signature, pubkey_path, fpr):
    """분리 서명이 **고정 지문의 키**로 만든 것인지 확인합니다 (VALIDSIG 의 기본 키 지문)."""
    with _public_home(pubkey_path, fpr) as home:
        sig_path = Path(home) / "payload.sig"
        sig_path.write_bytes(signature)
        done = _gpg_run(home, ["--status-fd", "1", "--verify", str(sig_path), "-"], data)
    status = done.stdout.decode("utf-8", "replace").splitlines()
    good = [line.split() for line in status if line.startswith("[GNUPG:] VALIDSIG ")]
    if done.returncode != 0 or len(good) != 1 or good[0][-1].upper() != fpr \
            or any(line.startswith(("[GNUPG:] BADSIG", "[GNUPG:] ERRSIG", "[GNUPG:] REVKEYSIG",
                                    "[GNUPG:] EXPKEYSIG", "[GNUPG:] EXPSIG")) for line in status):
        raise BackupError("서명이 고정된 검산용 키의 것이 아니거나 올바르지 않습니다")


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


def _run_names(account_dir):
    runs = Path(account_dir) / "runs"
    return sorted(p.name for p in runs.iterdir() if p.is_dir() and not p.is_symlink()
                  and SAFE_NAME.fullmatch(p.name)) if runs.is_dir() else []


def _runs_to_include(account_dir, confirmed_run_id):
    """확정된 마지막 실행 + 그 뒤의 모든 실행(미확정·hold 의 근거). 확정 실행이 없으면 전부."""
    names = _run_names(account_dir)
    if confirmed_run_id and confirmed_run_id in names:
        wanted = names[names.index(confirmed_run_id):]
    else:
        wanted = names
    return wanted, (names[-1] if names else "")


def _read_limited(path, label):
    if path.is_symlink() or not path.is_file():
        return None
    if path.stat().st_size > MAX_FILE_BYTES:
        raise BackupError(f"{label} 가 8MiB 를 넘어 묶을 수 없습니다")
    return path.read_bytes()


def _run_files(account_dir, names, patterns):
    files = {}
    for name in names:
        run = Path(account_dir) / "runs" / name
        for pattern in patterns:
            for path in sorted(run.glob(pattern)):
                relative = path.relative_to(run).as_posix()
                data = _read_limited(path, f"{name}/{relative}")
                if data is not None:
                    files[f"runs/{name}/{relative}"] = data
    return files


def _check_total(files, label):
    if sum(len(data) for data in files.values()) > MAX_BUNDLE_BYTES:
        raise BackupError(f"{label} 묶음이 64MiB 를 넘습니다")


def collect(account_dir, confirmed_run_id="", config_bytes=None):
    """(복구 묶음 파일, 검산 묶음 파일, 가장 최근 실행 이름). 심볼릭 링크는 건너뛰고 8MiB 넘는 파일은 실패합니다."""
    account = Path(account_dir)
    recovery = {}
    for relative in STATE_FILES + ("control/head-log", "control/account-key", "control/in-progress"):
        data = _read_limited(account / relative, relative)
        if data is None:
            if relative in REQUIRED_STATE_FILES + ("control/head-log",):
                raise BackupError(f"{relative} 가 없습니다")
            continue
        recovery[relative] = data
    hold = _read_limited(account / "control" / "hold", "control/hold")
    if hold is not None:  # 백업 시점의 hold 사유 (복원은 이것을 hold 로 쓰지 않고 새 hold 를 겁니다)
        recovery["control/hold-at-backup"] = hold
    if config_bytes is not None:
        recovery["account.conf"] = config_bytes
    names, latest = _runs_to_include(account, confirmed_run_id)
    recovery.update(_run_files(account, names, RECOVERY_RUN_PATTERNS))
    evidence = _run_files(account, names, EVIDENCE_RUN_PATTERNS)
    evidence["head-log"] = recovery["control/head-log"]  # 개발 VPS 가 head 항목의 종류·state 를 확인합니다
    _check_total(recovery, "복구")
    _check_total(evidence, "검산")
    return recovery, evidence, latest


def scan_secrets(files, secrets):
    """파일 선별 정책의 보조 방어선: 환경의 실제 비밀값이 묶음 안에 그대로 있으면 실패합니다 (값은 출력하지 않음)."""
    for key, value in sorted((secrets or {}).items()):
        needle = str(value or "").encode("utf-8")
        if len(needle) < 4:
            continue
        for name, data in files.items():
            if needle in data:
                raise BackupError(f"묶음의 {name} 에 비밀값({key})이 들어 있어 백업하지 않습니다")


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
                    or not all(SAFE_NAME.fullmatch(part) for part in parts)
                    or member.size > MAX_FILE_BYTES):
                raise BackupError("묶음에 허용하지 않는 항목이 있습니다")
            files[member.name] = archive.extractfile(member).read()
    return files


def _bundle(files, seq, generation, kind, pubkey, fpr):
    hashes = {name: _sha(data) for name, data in files.items()}
    meta = {"format": FORMAT, "kind": kind, "seq": seq, "head_generation": generation, "files": hashes}
    sealed = encrypt_to(_tar({**files, "meta.json": _canonical(meta)}), pubkey, fpr)
    return sealed, _sha(_canonical(hashes))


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


FILE_KEYS = (("manifest_file", "manifest_sha256"), ("recovery_file", "recovery_sha256"),
             ("evidence_file", "evidence_sha256"))


def _entry_files_problem(backup_dir, entry):
    """색인이 가리키는 파일이 있고 hash 가 같은지 (평문 색인만 믿지 않습니다)."""
    for name_key, sha_key in FILE_KEYS:
        name = entry.get(name_key)
        path = Path(backup_dir) / name if isinstance(name, str) and SAFE_NAME.fullmatch(name) else None
        if path is None or not path.is_file() or path.is_symlink():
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


def _numbered(backup_dir, pattern):
    return {int(m.group(1)): p for p in Path(backup_dir).iterdir() if (m := pattern.fullmatch(p.name))}


def _recover_orphans(account_dir, backup_dir, index):
    """게시 도중 중단된 흔적을 정리합니다: manifest 없는 묶음은 치워 두고(삭제하지 않음), manifest·묶음이 완전하면 색인만 잇습니다."""
    last = index[-1]["seq"] if index else 0
    recoveries = _numbered(backup_dir, RECOVERY_RE)
    evidences = _numbered(backup_dir, EVIDENCE_RE)
    manifests = _numbered(backup_dir, MANIFEST_RE)
    for seq in sorted(set(recoveries) | set(evidences) | set(manifests)):
        if seq <= last:
            continue
        if seq in manifests:
            if seq not in recoveries or seq not in evidences:
                raise BackupError(f"manifest {seq} 만 있고 묶음이 없습니다 — 사람이 확인해야 합니다")
            raw = manifests[seq].read_bytes()
            try:
                manifest = json.loads(raw)
            except ValueError as error:
                raise BackupError(f"중단된 게시 {seq} 의 manifest 를 읽을 수 없습니다") from error
            if (manifest.get("seq") != seq
                    or _sha(recoveries[seq].read_bytes()) != manifest.get("recovery_sha256")
                    or _sha(evidences[seq].read_bytes()) != manifest.get("evidence_sha256")
                    or manifest.get("prev_manifest_sha256") != (index[-1]["manifest_sha256"] if index else "")):
                raise BackupError(f"중단된 게시 {seq} 의 manifest 와 묶음이 맞지 않습니다 — 사람이 확인해야 합니다")
            entry = _index_entry(manifest, _sha(raw))
            recorded = _latest_record(account_dir)
            if recorded is None or seq >= recorded["seq"]:
                _record_latest(account_dir, entry)  # 새 백업과 같은 순서: 최신 기록 → 색인
            _append_index(backup_dir, entry)
            index.append(entry)
            last = seq
        else:  # manifest 가 없으면 아직 아무도 본 적 없는 미완성 게시 — 지우지 않고 치워 둡니다
            for table in (recoveries, evidences):
                if seq in table:
                    target = table[seq].with_name(f"orphan-{table[seq].name}.{time.time_ns()}")
                    while target.exists():
                        target = target.with_name(target.name + "x")
                    os.rename(table[seq], target)
            gate._fsync_dir(Path(backup_dir))
    return index


def _index_entry(manifest, manifest_sha):
    seq = manifest["seq"]
    return {"seq": seq, "head_generation": manifest["head_generation"],
            "head_last_line_sha256": manifest["head_last_line_sha256"],
            "fingerprint": manifest.get("fingerprint", ""), "consistent": bool(manifest.get("consistent")),
            "manifest_file": f"manifest-{seq:06d}.json", "manifest_sha256": manifest_sha,
            "recovery_file": f"recovery-{seq:06d}.tar.gpg", "recovery_sha256": manifest["recovery_sha256"],
            "evidence_file": f"evidence-{seq:06d}.tar.gpg", "evidence_sha256": manifest["evidence_sha256"],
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
    """head-log 요약: 항목 수, 마지막 줄 sha256, 마지막 항목의 state sha256, 전체 sha256, 줄별 sha256,
    확정된 마지막 실행 id, 그 실행의 release, 마지막 항목이 실행인지."""
    entries = control.read_head()
    lines = control._raw_lines()
    if not entries:
        raise BackupError("head-log 가 비어 있습니다 (gate.py init 필요)")
    line_hashes = [_sha(line.encode("utf-8")) for line in lines]
    runs = [entry for entry in entries if entry.get("kind") == "run"]
    last_run = runs[-1] if runs else {}
    return {"generation": len(entries), "last_line": line_hashes[-1], "state": entries[-1]["state_sha256"],
            "log_sha": gate.sha256_file(control.head_log), "line_hashes": line_hashes,
            "run_id": last_run.get("run_id", ""), "release": last_run.get("release", ""),
            "last_is_run": entries[-1].get("kind") == "run"}


def _hold_sha(control):
    if control.hold.is_symlink() or not control.hold.exists():
        return ""
    return _sha(control.hold.read_bytes())


# ── 백업 ─────────────────────────────────────────────────────────


def create(account_dir, backup_dir, recipients, *, config_path=None, secrets=None, locked=False, now=None,
           refresh=False):
    """현재 확정 상태를 백업합니다. 같은 generation·상태가 이미 백업돼 있으면 새로 만들지 않습니다.

    ACCOUNT_DIR 잠금 아래에서 읽습니다 (`locked=True` 는 호출자가 이미 잡은 경우).
    `refresh=True` 는 같은 generation·상태여도 새 순번을 만듭니다 (오래된 hold 백업의 시각 갱신용).
    `config_path` 의 account.conf 는 허용 항목 검증을 통과해야 묶음에 들어갑니다. `secrets` 는 비밀값 스캔용입니다."""
    check_recipients(recipients)
    config_bytes = _read_config_bytes(config_path)
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(mode=0o700, exist_ok=True)
    descriptor = None if locked else _lock(account_dir)
    try:
        return _create_locked(Path(account_dir), backup_dir, recipients, config_bytes, secrets, now, refresh)
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _read_config_bytes(config_path):
    if config_path is None:
        return None
    path = Path(config_path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > (64 << 10):
        raise BackupError("account.conf 를 읽을 수 없습니다")
    import launcher  # 순환 import 를 피해 필요할 때만 가져옵니다

    try:
        launcher.read_config(path)  # 허용하지 않는 항목(비밀값 등)이 있으면 거부
    except launcher.Refused as error:
        raise BackupError(f"account.conf 검증 실패: {error}") from error
    return path.read_bytes()


def _lock(account_dir):
    try:
        return gate.lock_account_dir(account_dir)
    except gate.GateRefused as error:
        raise BackupError(str(error)) from error


def _create_locked(account, backup_dir, recipients, config_bytes, secrets, now, refresh=False):
    control = gate.Control(account)
    try:
        head = _head_summary(control)
    except gate.GateRefused as error:
        raise BackupError(f"head-log 이상: {error}") from error
    _repair_index_tail(backup_dir)
    index = _recover_orphans(account, backup_dir, read_index(backup_dir))
    _check_not_behind(account, index)  # 되돌려진 백업 디렉터리에는 새 순번을 만들지 않습니다
    recovery, evidence, latest_run = collect(account, head["run_id"], config_bytes)
    if _sha(recovery["control/head-log"]) != head["log_sha"]:
        raise BackupError("읽는 도중 head-log 가 바뀌었습니다")
    scan_secrets({**recovery, **{f"(검산){n}": d for n, d in evidence.items()}}, secrets)
    holding = control.hold_reason() is not None
    hold_sha = _hold_sha(control)
    restore_hold = control.hold_reason() is not None and control.hold_requires_ack(strict=True)
    marker = control.in_progress.exists() or control.in_progress.is_symlink()
    fingerprint = _sha(_canonical([latest_run, holding, hold_sha, marker, _sha(_canonical(
        {n: _sha(d) for n, d in sorted({**recovery, **evidence}.items())}))]))
    last = index[-1] if index else None
    if last and not refresh and last.get("head_generation") == head["generation"] \
            and last.get("head_last_line_sha256") == head["last_line"] and last.get("fingerprint") == fingerprint:
        problem = _entry_files_problem(backup_dir, last)
        if problem:
            raise BackupError(f"기존 백업 {last['seq']} 이상: {problem}")
        previous, problem = _checked_manifest(backup_dir, last, head["generation"], head["last_line"])
        if problem:
            raise BackupError(f"기존 {problem}")
        if previous.get("consistent") is True:
            _record_latest(account, last)
            return {"status": "ALREADY_BACKED_UP", "seq": last["seq"], "head_generation": head["generation"]}
    state_sha = _sha(recovery["state/.state.json"])
    seq = (last["seq"] if last else 0) + 1
    result_name = f"runs/{head['run_id']}/result.json"
    result_hash = _sha(evidence[result_name]) if head["run_id"] and result_name in evidence else ""
    consistent = (state_sha == head["state"] and not marker and (not head["last_is_run"] or bool(result_hash)))
    recovery_blob, recovery_files_sha = _bundle(recovery, seq, head["generation"], "recovery",
                                                recipients.recovery_pub, recipients.recovery_fpr)
    evidence_blob, evidence_files_sha = _bundle(evidence, seq, head["generation"], "evidence",
                                                recipients.verifier_pub, recipients.verifier_fpr)
    manifest = {
        "format": FORMAT, "seq": seq, "created_at": _now(now),
        "prev_manifest_sha256": last["manifest_sha256"] if last else "",
        "account_key_sha256": _sha(recovery["control/account-key"]) if "control/account-key" in recovery else "",
        "head_generation": head["generation"], "head_last_line_sha256": head["last_line"],
        "head_log_sha256": head["log_sha"], "head_line_hashes": head["line_hashes"],
        "state_sha256": state_sha, "run_id": head["run_id"], "release": head["release"],
        "result_sha256": result_hash,
        "recovery_files_sha256": recovery_files_sha, "evidence_files_sha256": evidence_files_sha,
        "consistent": consistent, "hold": holding, "hold_sha256": hold_sha, "restore_hold": restore_hold,
        "in_progress": marker,
        "fingerprint": fingerprint,
        "recovery_sha256": _sha(recovery_blob), "evidence_sha256": _sha(evidence_blob),
        "recovery_fpr": recipients.recovery_fpr, "verifier_fpr": recipients.verifier_fpr,
    }
    raw = _canonical(manifest) + b"\n"
    _write_new(backup_dir / f"recovery-{seq:06d}.tar.gpg", recovery_blob)
    _write_new(backup_dir / f"evidence-{seq:06d}.tar.gpg", evidence_blob)
    _write_new(backup_dir / f"manifest-{seq:06d}.json", raw)
    entry = _index_entry(manifest, _sha(raw))
    _record_latest(account, entry)  # 색인보다 먼저: 사이에 죽으면 해제는 거부되고 `create` 가 색인을 잇습니다
    _append_index(backup_dir, entry)  # 색인 추가가 확정 시점입니다
    return {"status": "BACKED_UP", "seq": seq, "head_generation": head["generation"], "consistent": consistent}


def _load_manifest(backup_dir, entry):
    return json.loads((Path(backup_dir) / entry["manifest_file"]).read_bytes())


def _checked_manifest(backup_dir, entry, generation, last_line):
    """색인 항목이 가리키는 manifest 의 순번·head·묶음 hash 를 확인합니다. (manifest, 문제 문구)."""
    try:
        manifest = _load_manifest(backup_dir, entry)
        recovery = _sha((Path(backup_dir) / entry["recovery_file"]).read_bytes())
        evidence = _sha((Path(backup_dir) / entry["evidence_file"]).read_bytes())
    except (ValueError, OSError, KeyError):
        return None, f"백업 {entry.get('seq')} 의 manifest 를 확인할 수 없습니다"
    if (not isinstance(manifest, dict) or manifest.get("seq") != entry.get("seq")
            or manifest.get("head_generation") != generation or manifest.get("head_last_line_sha256") != last_line):
        return None, f"백업 {entry.get('seq')} 의 manifest 가 색인·현재 head 와 다릅니다"
    if recovery != manifest.get("recovery_sha256") or evidence != manifest.get("evidence_sha256"):
        return None, f"백업 {entry.get('seq')} 의 묶음이 manifest 와 다릅니다"
    return manifest, ""


def _loose_seqs(backup_dir, last_seq):
    """색인에 없는 더 최신 순번의 파일 (색인 끝이 잘렸거나 게시 중단)."""
    return sorted(seq for pattern in (RECOVERY_RE, EVIDENCE_RE, MANIFEST_RE)
                  for seq in _numbered(backup_dir, pattern) if seq > last_seq)


def _latest_record(account_dir):
    """ACCOUNT_DIR 에 남긴 마지막 백업 (순번·manifest hash). 없으면 None, 읽을 수 없으면 BackupError (fail-closed)."""
    path = Path(account_dir) / "control" / "backup-latest"
    if not path.exists() and not path.is_symlink():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value["seq"], int) and isinstance(value["manifest_sha256"], str):
            return {"seq": value["seq"], "manifest_sha256": value["manifest_sha256"]}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise BackupError("control/backup-latest 를 읽을 수 없습니다 — 사람이 확인해야 합니다")


def _record_latest(account_dir, entry):
    """마지막 백업 기록은 앞으로만 갑니다. 낮은 순번이나 같은 순번의 다른 hash 는 거부합니다."""
    value = {"seq": entry["seq"], "manifest_sha256": entry["manifest_sha256"]}
    recorded = _latest_record(account_dir)
    if recorded == value:
        return
    if recorded and value["seq"] <= recorded["seq"]:
        raise BackupError(f"백업 {value['seq']} 이 마지막 백업 기록 {recorded['seq']} 과 맞지 않습니다 "
                          "(순번 역행·hash 충돌 — 백업 디렉터리 되돌림 의심, 사람이 확인해야 합니다)")
    gate._write_atomic(Path(account_dir) / "control" / "backup-latest", json.dumps(value, sort_keys=True) + "\n")


def _check_not_behind(account_dir, index):
    """색인이 마지막 백업 기록까지 이어지고, 그 순번의 hash 가 기록과 같은지."""
    recorded = _latest_record(account_dir)
    if recorded is None:
        return
    same = [e for e in index if e["seq"] == recorded["seq"]]
    if not same or same[0].get("manifest_sha256") != recorded["manifest_sha256"]:
        raise BackupError(f"백업 디렉터리가 마지막 백업 기록 {recorded['seq']} 과 다릅니다 "
                          "(순번 역행·hash 충돌 — 되돌림 의심, 사람이 확인해야 합니다)")


def check_fresh(account_dir, backup_dir):
    """운영 호스트의 시작 전 확인: 마지막 확정 generation 이 **일관된 상태로** 백업돼 있어야 합니다. 아니면 GateRefused.

    평문 manifest 의 내용(generation·head·일관성·묶음 hash)으로 확인합니다 — 키가 필요 없습니다."""
    control = gate.Control(account_dir)
    try:
        index = read_index(backup_dir)
        head = _head_summary(control)
    except (BackupError, gate.GateRefused) as error:
        raise gate.GateRefused(f"백업 확인 불가: {error}") from error
    if not index:
        raise gate.GateRefused("백업이 없습니다 — `backup.py create` 가 필요합니다")
    last = index[-1]
    loose = _loose_seqs(backup_dir, last.get("seq", 0))
    if loose:  # 색인 끝이 잘렸거나 게시 중단 — 더 최신 백업이 있을 수 있으니 `create` 로 정리하기 전에는 시작하지 않습니다.
        raise gate.GateRefused(f"색인에 없는 백업 {loose[0]} 이 있습니다 — `backup.py create` 로 정리해야 합니다")
    if last.get("head_generation") == head["generation"] and last.get("head_last_line_sha256") == head["last_line"]:
        problem = _entry_files_problem(backup_dir, last)
        if problem:
            raise gate.GateRefused(f"마지막 백업 {last.get('seq')} 이상: {problem}")
        manifest, problem = _checked_manifest(backup_dir, last, head["generation"], head["last_line"])
        if problem:
            raise gate.GateRefused(f"마지막 {problem}")
        if not manifest.get("consistent"):
            raise gate.GateRefused(f"마지막 백업 {last.get('seq')} 는 일관되지 않은 상태입니다 — 다시 백업해야 합니다")
        try:
            recorded = _latest_record(account_dir)
        except BackupError as error:
            raise gate.GateRefused(f"백업 확인 불가: {error}") from error
        if recorded != {"seq": last.get("seq"), "manifest_sha256": last.get("manifest_sha256")}:
            raise gate.GateRefused("마지막 백업이 이 계좌의 마지막 백업 기록과 다릅니다 (되돌림 의심)")
        return last
    if isinstance(last.get("head_generation"), int) and last["head_generation"] > head["generation"]:
        raise gate.GateRefused("백업이 현재 head 보다 앞서 있습니다 — state·head-log 롤백 의심")
    raise gate.GateRefused(f"마지막 확정 generation {head['generation']} 이 백업되지 않았습니다")


# ── hold 해제 확인 (운영 호스트) ────────────────────────────────────


def check_release_ack(account_dir, backup_dir, recipients, ack_path, *, max_age_hours=ACK_MAX_AGE_HOURS, now=None):
    """hold 해제에 필요한 개발 VPS 의 서명 ack 를 확인합니다. 하나라도 어긋나면 GateRefused.

    ack 는 계좌·generation·head·state hash·manifest hash·hold 파일 hash·재검산 결과·시각에 묶입니다.
    해제하면 head 가 늘어나므로 같은 ack 는 다시 쓸 수 없고, 사용한 ack 의 hash 는 해제 항목에 남습니다.
    ack 는 이전 hold 의 것이 아니라 **지금 hold 파일**의 hash 에 묶여 있어야 합니다. ack 는 브로커 대사를 대신하지 않습니다."""
    try:
        return _check_release_ack(account_dir, backup_dir, recipients, ack_path, max_age_hours, now)
    except (BackupError, OSError, ValueError, KeyError, TypeError) as error:
        raise gate.GateRefused(f"hold 해제 확인(ack) 실패: {error}") from error


def _check_release_ack(account_dir, backup_dir, recipients, ack_path, max_age_hours, now):
    path = Path(ack_path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > (1 << 20):
        raise BackupError("ack 파일이 없거나 올바르지 않습니다")
    raw = path.read_bytes()
    envelope = json.loads(raw)
    payload = _canonical(envelope["payload"])
    verify_detached(payload, base64.b64decode(envelope["signature"]), recipients.verifier_pub, recipients.verifier_fpr)
    ack = envelope["payload"]
    control = gate.Control(account_dir)
    head = _head_summary(control)
    if ack.get("format") != FORMAT or ack.get("kind") != "ack":
        raise BackupError("ack 형식이 올바르지 않습니다")
    hold_sha = _hold_sha(control)
    if not hold_sha or ack.get("hold_sha256") != hold_sha:
        raise BackupError("ack 가 현재 hold 에 대한 것이 아닙니다 (hold 이후 새로 백업·검산해야 합니다)")
    key_file = Path(account_dir) / "control" / "account-key"
    if not key_file.is_file() or ack.get("account_key_sha256") != _sha(key_file.read_bytes()):
        raise BackupError("ack 의 계좌가 이 계좌와 다릅니다")
    if (ack.get("head_generation") != head["generation"] or ack.get("head_last_line_sha256") != head["last_line"]):
        raise BackupError("ack 의 head generation·hash 가 현재와 다릅니다")
    if not control.state_ok() or ack.get("state_sha256") != gate.sha256_file(control.state):
        raise BackupError("ack 의 state hash 가 현재 state 와 다릅니다")
    if ack.get("recheck") not in OK_RECHECK:
        raise BackupError(f"독립 재검산 결과가 통과가 아닙니다: {ack.get('recheck')}")
    index = read_index(backup_dir)
    if not index or _loose_seqs(backup_dir, index[-1]["seq"]):
        raise BackupError("최신 백업을 확정할 수 없습니다 (`backup.py create` 로 정리해야 합니다)")
    latest = index[-1]
    if ack.get("manifest_seq") != latest["seq"] or ack.get("manifest_sha256") != latest.get("manifest_sha256"):
        raise BackupError("ack 가 최신 manifest 에 대한 것이 아닙니다 (최신 백업을 다시 검산해야 합니다)")
    if _latest_record(account_dir) != {"seq": latest["seq"], "manifest_sha256": latest.get("manifest_sha256")}:
        raise BackupError("백업 디렉터리의 최신 백업이 이 계좌가 마지막으로 만든 백업과 다릅니다 "
                          "(되돌림 의심 — `create --refresh` 후 다시 검산해야 합니다)")
    problem = _entry_files_problem(backup_dir, latest)
    if problem:
        raise BackupError(problem)
    manifest, problem = _checked_manifest(backup_dir, latest, head["generation"], head["last_line"])
    if problem:
        raise BackupError(problem)
    if manifest.get("hold_sha256") != hold_sha or manifest.get("state_sha256") != ack["state_sha256"]:
        raise BackupError("ack 가 가리키는 manifest 가 현재 hold·state 와 다릅니다")
    if (manifest.get("run_id") != head["run_id"] or ack.get("run_id") != head["run_id"]
            or manifest.get("release") != head["release"]
            or (ack["recheck"] == "NOT_APPLICABLE") != (not head["run_id"])):
        raise BackupError("ack·manifest 의 검산 대상 실행이 현재 head 의 마지막 실행과 다릅니다")
    try:
        at = datetime.strptime(ack["verified_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        made = datetime.strptime(manifest["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (KeyError, ValueError) as error:
        raise BackupError("ack 시각을 알 수 없습니다") from error
    current = now or datetime.now(timezone.utc)
    if made > current + timedelta(minutes=5) or current - made > timedelta(hours=BACKUP_MAX_AGE_HOURS):
        raise BackupError(f"백업이 {BACKUP_MAX_AGE_HOURS}시간보다 오래됐습니다 (`create --refresh` 후 다시 검산해야 합니다)")
    if at < made or at > current + timedelta(minutes=5) or current - at > timedelta(hours=max_age_hours):
        raise BackupError("ack 의 확인 시각이 오래됐거나 올바르지 않습니다")
    ack_sha = _sha(raw)
    if any(entry.get("ack_sha256") == ack_sha for entry in control.read_head()):
        raise BackupError("이미 사용한 ack 입니다")
    return {"ack_sha256": ack_sha, "ack_manifest_seq": ack["manifest_seq"], "ack_recheck": ack["recheck"]}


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
            "ACCOUNT_CHANGED", "GAP", "BACKUP_SET_ROLLBACK", "RECHECK_FAILED")
# ack 를 만들 수 없는 발견 (INCONSISTENT·HOLD 는 hold 중에는 정상입니다)
NO_ACK = BLOCKING + ("STALE", "MISSING")


class Expect:
    """개발 VPS 가 근거와 독립적으로 가진 기대값: 계좌 설정(account.conf 형식)과 release 디렉터리 묶음."""

    def __init__(self, config, releases_dir, account_id, python=None):
        self.config, self.releases_dir, self.python = config, Path(releases_dir), python or sys.executable
        self.account_id = account_id


def load_expect(config_path, releases_dir, account_id, python=None):
    import launcher

    try:
        config = launcher.read_config(config_path)
    except launcher.Refused as error:
        raise BackupError(f"기대값 설정 오류: {error}") from error
    for key in ("BROKER", "BROKER_MODE", "TRADE_MODE", "NHPLUG_STATE_EPOCH"):
        if not config.get(key):
            raise BackupError(f"기대값 설정에 {key} 가 필요합니다")
    if not ACCOUNT_ID_RE.fullmatch(account_id or ""):
        raise BackupError("기대 계좌 지문(--expect-account-id, hmac-sha256:<64자리 16진수>)이 필요합니다")
    return Expect(config, releases_dir, account_id, python)


def verify(backup_dir, witness_path, *, max_age_hours=36, now=None, expect=None, gnupg_home=None,
           passphrase=None, ack=None):
    """백업 디렉터리 복사본을 witness 와 대조합니다. (발견 목록, 새 witness). 발견이 없으면 정상.

    - witness 는 변조·롤백·재검산 실패가 없을 때만 앞으로 나아갑니다 (witness 파일 잠금 아래).
    - 이미 본 항목도 매번 묶음 존재·hash 를 다시 확인합니다.
    - `expect`(와 `gnupg_home`)가 있으면 새 실행마다 기존 verify_run 으로 정산 근거를 다시 검산합니다.
    - `ack` = (출력 디렉터리, 검산용 지문): 발견에 ack 를 막는 항목이 없으면 마지막 manifest 에 서명한 ack 를 만듭니다."""
    import fcntl

    backup_dir = Path(backup_dir)
    lock = os.open(str(witness_path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _verify_locked(backup_dir, witness_path, max_age_hours, now, expect, gnupg_home, passphrase, ack)
    finally:
        os.close(lock)


def _verify_locked(backup_dir, witness_path, max_age_hours, now, expect, gnupg_home, passphrase, ack):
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
    previous, manifest, last_raw_sha = "", None, ""
    rechecked = dict(witness.get("rechecked", {}))
    for seq, path in manifests:
        data = path.read_bytes()
        try:
            manifest = json.loads(data)
            if not isinstance(manifest, dict):
                raise ValueError
        except ValueError:
            findings.append(f"TAMPERED: manifest {seq} 를 읽을 수 없습니다")
            break
        if manifest.get("seq") != seq or manifest.get("prev_manifest_sha256") != previous:
            findings.append(f"FORK: manifest {seq} 의 사슬이 맞지 않습니다")
            break
        previous = _sha(data)
        last_raw_sha = previous
        problem = _bundle_problem(backup_dir, manifest, seq)
        if problem:
            findings.append(problem)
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
    recheck = "NOT_RUN"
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
        if expect is not None:
            recheck = _recheck_new_runs(backup_dir, manifests, state, rechecked, expect, gnupg_home, passphrase,
                                        findings, witness["seq"])
    if not manifests:
        findings.append("MISSING: manifest 가 없습니다")
    if not any(f.split(":")[0] in BLOCKING for f in findings):
        state["verified_at"] = _now(now)
        state["rechecked"] = rechecked
        gate._write_atomic(witness_path, json.dumps(state, sort_keys=True, indent=2) + "\n")
    state["recheck"] = recheck
    if ack and manifest is not None and not any(f.split(":")[0] in NO_ACK for f in findings):
        state["ack_file"] = _write_ack(ack, manifest, last_raw_sha, recheck, gnupg_home, passphrase, now)
    return findings, state


def _bundle_problem(backup_dir, manifest, seq):
    for pattern, key in (("recovery-{:06d}.tar.gpg", "recovery_sha256"), ("evidence-{:06d}.tar.gpg", "evidence_sha256")):
        bundle = backup_dir / pattern.format(seq)
        if not bundle.is_file() or bundle.is_symlink():
            return f"BUNDLE_MISSING: {bundle.name} 가 없습니다"
        if _sha(bundle.read_bytes()) != manifest.get(key):
            return f"BUNDLE_MISMATCH: {bundle.name} 의 hash 가 manifest 와 다릅니다"
    return ""


# ── 정산 근거 독립 재검산 (기존 verify_run 재사용) ──────────────────────


def _expect_id(expect):
    values = {key: expect.config.get(key, "") for key in RECHECK_ENV + ("RELEASE_REVISION",)}
    return _sha(_canonical({**values, "account_id": expect.account_id}))


def _recheck_new_runs(backup_dir, manifests, state, rechecked, expect, gnupg_home, passphrase, findings, seen_seq):
    """새로 본 manifest 의 확정 실행(run_id)을 검산 묶음을 풀어 verify_run 으로 다시 검산합니다.
    결과 캐시는 (run_id, release, 기대값, 그 실행의 근거 파일 hash)에 묶이므로 근거나 기대값이 달라지면 다시 검산합니다.
    마지막 manifest 의 결과를 돌려줍니다 (PASS·SKIPPED·NOT_APPLICABLE·FAIL, 못 정하면 NOT_RUN)."""
    expect_id = _expect_id(expect)
    last = "NOT_RUN"
    final_seq = state["seq"]
    # 근거 파일이 없는 경우(init 만 있음·복원한 SKIP)에도 기대 계좌가 아니면 통과시키지 않습니다.
    # 계좌 표식은 launcher.account_key 와 같은 지문 앞 32자리입니다.
    expected_key = _sha(f"nhplug-{expect.account_id.rsplit(':', 1)[-1][:32]}\n".encode("utf-8"))
    if state.get("account_key_sha256") != expected_key:
        findings.append("RECHECK_FAILED: 백업의 계좌가 개발 VPS 의 기대 계좌 지문과 다릅니다")
        return "FAIL"
    for seq, path in manifests:
        if seq > final_seq:
            break
        manifest = json.loads(path.read_bytes())
        run_id = manifest.get("run_id") or ""
        if not run_id:
            last = "NOT_APPLICABLE"
            continue
        key = f"{run_id}@{manifest.get('release', '')}@{expect_id}"
        # 새 항목은 모두, 이미 본 항목은 마지막 것만(이 manifest·기대값으로 아직 검산하지 않았을 때) 검산합니다.
        # 나머지 이미 본 항목은 묶음 hash 로만 다시 확인합니다 (_bundle_problem).
        done = state.get("rechecked_manifest") or {}
        if seq == final_seq and seq <= seen_seq and done.get("seq") == seq and done.get("expect_id") == expect_id:
            last = done.get("result", "NOT_RUN")
            continue
        if seq > seen_seq or seq == final_seq:
            outcome, note, record = recheck_run(backup_dir, seq, manifest, expect, gnupg_home, passphrase,
                                                rechecked.get(key))
            if outcome == "FAIL":
                findings.append(f"RECHECK_FAILED: 실행 {run_id} 의 정산 근거 재검산 실패 — {note}")
                return "FAIL"
            rechecked[key] = record
        last = rechecked.get(key, {}).get("result", "NOT_RUN")
        if seq == final_seq:
            state["rechecked_manifest"] = {"seq": seq, "expect_id": expect_id, "result": last}
    if final_seq and not (state.get("rechecked_manifest") or {}).get("seq") == final_seq:
        state["rechecked_manifest"] = {"seq": final_seq, "expect_id": expect_id, "result": last}
    return last


RECHECK_ENV = ("BROKER", "BROKER_MODE", "TRADE_MODE", "NHPLUG_STATE_EPOCH")
EVIDENCE_PREFIXES = ("settlement-", "final-settlement-", "odno-map-")


def _read_outputs_text(data):
    values = {}
    for line in data.decode("utf-8", "replace").splitlines():
        if "=" in line:
            name, value = line.split("=", 1)
            values[name] = value
    return values


def _normal_skip(mine, manifest, expect):
    """런처가 검산을 건너뛰는 정상 SKIP 과 같은 조건 — outputs 한 줄만으로는 인정하지 않습니다."""
    if any(name.startswith("settlement-") for name in mine):
        return False
    if _read_outputs_text(mine.get("outputs", b"")).get("settlement_status") != "SKIPPED":
        return False
    raw = mine.get("result.json")
    try:
        result = json.loads(raw)
    except (TypeError, ValueError):
        return False
    return (isinstance(result, dict) and _sha(raw) == manifest.get("result_sha256")
            and result.get("run_id") == manifest["run_id"] and result.get("lifecycle_rc") == 0
            and result.get("exit_code") == 0 and result.get("settlement") == "SKIPPED"
            and result.get("verify") == "skipped" and result.get("revision") == manifest.get("release")
            and result.get("trade_mode") == expect.config.get("TRADE_MODE"))


def _guard_problem(mine, expect):
    """정산 근거·최종 스냅샷의 계좌 가드가 개발 VPS 가 따로 가진 계좌 지문·epoch 와 같은지."""
    src = str(Path(__file__).resolve().parents[2] / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    import account_namespace

    namespace = account_namespace.explicit_nhplug_demo_namespace(expect.config.get("NHPLUG_STATE_EPOCH"))
    for name, data in sorted(mine.items()):
        if not name.startswith(("settlement-", "final-settlement-")):
            continue
        document = json.loads(data)
        if not isinstance(document, dict):
            return f"{name} 형식 오류"
        if name.startswith("settlement-"):
            guards = [document.get(account_namespace.GUARD_FIELD)]
        else:
            states, symbols = document.get("states"), document.get("symbols")
            if not (isinstance(states, dict) and isinstance(symbols, list) and symbols
                    and all(isinstance(s, str) and s in states for s in symbols)
                    and all(isinstance(record, dict) for record in states.values())):
                return f"{name} 의 종목 상태를 확인할 수 없습니다"
            guards = [record.get(account_namespace.GUARD_FIELD) for record in states.values()]
        for guard in guards:
            problems = account_namespace.guard_problems(
                guard, broker=expect.config.get("BROKER"), broker_mode=expect.config.get("BROKER_MODE"),
                expected_account_id=expect.account_id, expected_namespace=namespace)
            if problems:
                return f"{name}: {problems[0]}"
    return ""


def _verified_context(manifest):
    """PASS 를 확인한 manifest 의 계좌·head·state. 일관된 manifest 만 (witness 가 head·state 를 확정하는 조건)."""
    hashes = manifest.get("head_line_hashes")
    if not manifest.get("consistent") or not isinstance(hashes, list) or not hashes:
        return None
    return {"account_key_sha256": manifest.get("account_key_sha256"), "head_generation": len(hashes),
            "head_last_line_sha256": hashes[-1], "state_sha256": manifest.get("state_sha256")}


def _head_entries(data, manifest):
    """검산 묶음의 head-log. manifest 의 줄 hash 와 같고, run_id 가 마지막 실행 항목과 같아야 합니다. 아니면 None."""
    try:
        lines = data.decode("utf-8").split("\n")[:-1]
        entries = [json.loads(line) for line in lines]
        runs = [entry for entry in entries if entry.get("kind") == "run"]
        if [_sha(line.encode("utf-8")) for line in lines] != manifest.get("head_line_hashes"):
            return None
        if (runs[-1].get("run_id", "") if runs else "") != manifest.get("run_id"):
            return None
    except (AttributeError, ValueError):
        return None
    return entries


def _extends(base, current, manifest, entries):
    """`current` 가 검산을 확인한 `base` 와 같은 계좌·state 이고, head 에 늘어난 항목이 (있다면) 같은 state 의 해제 기록뿐인지."""
    if not base or not current or any(base[k] != current[k] for k in ("account_key_sha256", "state_sha256")):
        return False
    generation = base["head_generation"]
    return (current["head_generation"] >= generation
            and manifest["head_line_hashes"][generation - 1] == base["head_last_line_sha256"]
            and all(entry.get("kind") == "release" and entry.get("state_sha256") == base["state_sha256"]
                    for entry in entries[generation:]))


def _may_inherit(record, manifest, entries):
    """근거가 없는 묶음이 witness 에 남은 PASS 를 이어받을 수 있는지.

    첫 승계: 복원 hold 의 manifest 이고 **그 PASS 를 확인한 것과 같은 계좌·head·state** 여야 합니다
    (`restore_hold` 플래그만으로는 안 됩니다). 승계한 뒤에는 그 head 에 해제 기록만 이어진 경우를 인정합니다."""
    base, current = record.get("verified"), _verified_context(manifest)
    if not _extends(base, current, manifest, entries):
        return False
    if record.get("inherited"):
        return True
    return manifest.get("restore_hold") is True and current["head_generation"] == base["head_generation"]


def recheck_run(backup_dir, seq, manifest, expect, gnupg_home, passphrase, cached=None):
    """(결과, 설명, witness 에 남길 검산 기록). 근거 묶음의 hash·기대값(계좌 지문·epoch·모드·release)을 근거와
    독립적으로 대조한 뒤 verify_run 을 실행합니다. 이미 같은 근거를 검산했다면 그 결과를 씁니다. 근거가 새 묶음에
    없으면 `_may_inherit` 를 만족할 때만(복원된 호스트) 이전 검산 결과를 이어받습니다."""
    import launcher

    run_id, release = manifest["run_id"], manifest.get("release", "")
    try:
        blob = (Path(backup_dir) / f"evidence-{seq:06d}.tar.gpg").read_bytes()
        files = _untar(decrypt_with(blob, gnupg_home, passphrase))
        meta = json.loads(files.pop("meta.json"))
        hashes = {name: _sha(data) for name, data in files.items()}
        if (hashes != meta.get("files") or _sha(_canonical(hashes)) != manifest.get("evidence_files_sha256")
                or meta.get("seq") != seq):
            return "FAIL", "검산 묶음이 meta·manifest 와 다릅니다", {}
        entries = _head_entries(files.get("head-log", b""), manifest)
        if entries is None:
            return "FAIL", "검산 묶음의 head-log 가 manifest 의 head·run_id 와 다릅니다", {}
        prefix = f"runs/{run_id}/"
        mine = {n[len(prefix):]: d for n, d in files.items() if n.startswith(prefix)}
        picked = {n: _sha(d) for n, d in mine.items() if n.startswith(EVIDENCE_PREFIXES)}
        evidence_sha = _sha(_canonical(picked))

        def record(result, inherited=False, verified=None):
            return {"result": result, "evidence_sha256": evidence_sha,
                    "verified": verified or _verified_context(manifest), "inherited": inherited}
        # PASS 만 캐시로 이어받습니다 (SKIPPED 는 outputs·result.json 이 바뀔 수 있어 매번 다시 판단).
        # 근거가 없는 묶음은 hash 가 같아도 그대로 쓰지 않고, 계좌·head·state 를 다시 대조합니다.
        if cached and cached.get("result") == "PASS":
            base = cached.get("verified")
            if picked and base and cached.get("evidence_sha256") == evidence_sha:
                # 확인한 계좌·head·state 는 해제 기록만 이어졌을 때에만 앞으로 옮깁니다.
                moved = _extends(base, _verified_context(manifest), manifest, entries)
                return "PASS", "이전 검산 결과를 이어받음", record("PASS", verified=None if moved else base)
            if not picked and _may_inherit(cached, manifest, entries):
                return "PASS", "복원된 호스트 — 이전 검산 결과를 이어받음", record("PASS", inherited=True)
        pins = [item.strip() for item in (expect.config.get("RELEASE_REVISION") or "").split(",") if item.strip()]
        if pins and release not in pins:
            return "FAIL", "manifest 의 release 가 개발 VPS 가 기대하는 release 와 다릅니다", {}
        problem = _guard_problem(mine, expect)
        if problem:
            return "FAIL", f"계좌 가드 불일치 — {problem}", {}
        if _normal_skip(mine, manifest, expect):
            return "SKIPPED", "정상 SKIP — 런처와 같이 건너뜁니다", record("SKIPPED")
        release_dir = expect.releases_dir / release
        revision = (release_dir / "REVISION").read_text(encoding="utf-8").strip() \
            if re.fullmatch(r"[0-9a-f]{40}", release) and (release_dir / "REVISION").is_file() else ""
        if not revision or revision != release:
            return "FAIL", "manifest 의 release 에 해당하는 검증 코드(release 디렉터리)가 개발 VPS 에 없습니다", {}
        if not all(expect.config.get(key) for key in RECHECK_ENV):
            return "FAIL", "기대값 설정이 부족합니다", {}
        with tempfile.TemporaryDirectory(prefix="atb-recheck-") as work:
            os.chmod(work, 0o700)
            for name, data in mine.items():
                if SAFE_NAME.fullmatch(name):
                    Path(work, name).write_bytes(data)
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "HOME": work,
                   "LAUNCH_RELEASE": str(release_dir), "LAUNCH_RUN_DIR": work, "RUN_ID": run_id, "RETRY_NUM": "0",
                   "CODE_VERSION": release, **{key: expect.config[key] for key in RECHECK_ENV}}
            done = subprocess.run([expect.python, "-I", "-c", launcher.VERIFY_CODE], env=env, cwd=work,
                                  capture_output=True, text=True, timeout=600)
            if done.returncode != 0:
                lines = (done.stdout + done.stderr).strip().splitlines()
                return "FAIL", (lines[-1][:300] if lines else "verify_run 실패"), {}
        return "PASS", "verify_run 통과", record("PASS")
    except (BackupError, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        return "FAIL", f"재검산을 수행하지 못했습니다: {type(error).__name__}", {}


def _write_ack(ack, manifest, manifest_sha, recheck, gnupg_home, passphrase, now):
    out_dir, fpr = Path(ack[0]), _normalize_fpr(ack[1])
    payload = {
        "format": FORMAT, "kind": "ack", "manifest_seq": manifest["seq"], "manifest_sha256": manifest_sha,
        "account_key_sha256": manifest.get("account_key_sha256", ""),
        "head_generation": manifest["head_generation"], "head_last_line_sha256": manifest["head_last_line_sha256"],
        "state_sha256": manifest["state_sha256"], "hold_sha256": manifest.get("hold_sha256", ""),
        "run_id": manifest.get("run_id", ""), "recheck": recheck, "verified_at": _now(now),
        "nonce": os.urandom(8).hex(),
    }
    signature = sign_detached(_canonical(payload), gnupg_home, fpr, passphrase)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"ack-{manifest['seq']:06d}-{payload['nonce']}.json"
    _write_new(target, json.dumps({"payload": payload, "signature": base64.b64encode(signature).decode("ascii")},
                                  sort_keys=True, indent=2).encode("utf-8") + b"\n")
    return str(target)


# ── 복원 ─────────────────────────────────────────────────────────


def restore(bundle_path, target_dir, *, gnupg_home, passphrase=None, min_generation=0):
    """복구 묶음을 **새 디렉터리**에 풀고 hold 를 겁니다. 운영 ACCOUNT_DIR 을 덮어쓰지 않습니다.

    복구용 개인키(오프라인)가 필요합니다. 같은 부모 아래 임시 디렉터리에 풀어 검산·hold 까지 끝낸 뒤 한 번에
    이름을 바꿉니다 (중간에 죽어도 hold 없는 대상이 남지 않습니다). 풀린 `account.conf` 는 참고용 사본입니다.
    hold 는 새 백업 → 개발 VPS 검산 → 서명 ack → 브로커 대사 후 `gate.py release --ack` 로만 풉니다.
    `min_generation`(witness 의 generation)보다 낮은 묶음은 거부합니다 (롤백 복원 방지)."""
    target = Path(target_dir)
    if target.is_symlink() or (target.exists() and (not target.is_dir() or any(target.iterdir()))):
        raise BackupError("복원 대상은 존재하지 않거나 빈 디렉터리(심볼릭 링크 아님)여야 합니다")
    files = _untar(decrypt_with(Path(bundle_path).read_bytes(), gnupg_home, passphrase))
    try:
        meta = json.loads(files.pop("meta.json"))
    except (KeyError, ValueError) as error:
        raise BackupError("묶음에 meta.json 이 없거나 손상됐습니다") from error
    if meta.get("kind") != "recovery":
        raise BackupError("복구 묶음이 아닙니다")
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
            {"reason": "백업 복원 직후 — 새 백업·개발 VPS 검산(ack)·브로커 대사 뒤 gate.py release --ack 로 풀어야 합니다",
             "at": _now(), "backup_seq": meta["seq"], "requires_ack": True}, ensure_ascii=False, indent=2) + "\n")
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
    item.add_argument("--config", required=True, help="account.conf 절대경로 (ACCOUNT_DIR·BACKUP_DIR·공개키)")
    item.add_argument("--refresh", action="store_true", help="같은 상태여도 새 순번으로 다시 백업 (오래된 hold 백업 갱신)")
    item = sub.add_parser("verify")
    item.add_argument("--backup-dir", required=True)
    item.add_argument("--witness", required=True)
    item.add_argument("--max-age-hours", type=int, default=36)
    item.add_argument("--gnupg-home", help="검산용 개인키가 있는 gnupg 홈 (재검산·ack 서명)")
    item.add_argument("--expect-config", help="개발 VPS 가 따로 가진 기대값(account.conf 형식)")
    item.add_argument("--releases-dir", help="<release SHA> 디렉터리들이 있는 위치 (verify_run 코드)")
    item.add_argument("--expect-account-id", help="개발 VPS 가 따로 가진 계좌 지문 (hmac-sha256:...)")
    item.add_argument("--ack-dir", help="발견이 없으면 서명한 ack 를 이 디렉터리에 씁니다")
    item.add_argument("--verifier-fpr", help="ack 서명에 쓸 검산용 키 지문")
    item = sub.add_parser("restore")
    item.add_argument("--bundle", required=True)
    item.add_argument("--target", required=True)
    item.add_argument("--gnupg-home", required=True, help="복구용 개인키가 있는 gnupg 홈 (오프라인)")
    item.add_argument("--min-generation", type=int, default=0)
    args = parser.parse_args(argv)
    env = os.environ
    passphrase = env.get("BACKUP_GPG_PASSPHRASE") or None
    try:
        if args.cmd == "create":
            import launcher

            try:
                config = launcher.read_config(args.config)
            except launcher.Refused as error:
                raise BackupError(f"account.conf: {error}") from error
            if not config.get("BACKUP_DIR") or not config.get("ACCOUNT_DIR"):
                raise BackupError("account.conf 에 ACCOUNT_DIR 와 BACKUP_DIR 가 필요합니다")
            secrets = {key: env[key] for key in launcher.REQUIRED_SECRETS + launcher.OPTIONAL_SECRETS if env.get(key)}
            result = create(config["ACCOUNT_DIR"], config["BACKUP_DIR"], recipients_from_config(config),
                            config_path=args.config, secrets=secrets, refresh=args.refresh)
        elif args.cmd == "verify":
            expect = None
            if args.expect_config or args.releases_dir or args.expect_account_id:
                if not (args.expect_config and args.releases_dir and args.expect_account_id and args.gnupg_home):
                    raise BackupError("재검산에는 --expect-config, --releases-dir, --expect-account-id, --gnupg-home 이 "
                                      "모두 필요합니다")
                expect = load_expect(args.expect_config, args.releases_dir, args.expect_account_id)
            if args.ack_dir and not (expect and args.verifier_fpr):
                raise BackupError("ack 에는 재검산 입력과 --verifier-fpr 가 필요합니다")
            findings, state = verify(args.backup_dir, args.witness, max_age_hours=args.max_age_hours,
                                     expect=expect, gnupg_home=args.gnupg_home, passphrase=passphrase,
                                     ack=(args.ack_dir, args.verifier_fpr) if args.ack_dir else None)
            result = {"findings": findings, "seq": state["seq"], "head_generation": state["head_generation"],
                      "recheck": state.get("recheck"), "ack": state.get("ack_file")}
            print(json.dumps(result, ensure_ascii=False))
            return 1 if findings else 0
        else:
            result = restore(args.bundle, args.target, gnupg_home=args.gnupg_home, passphrase=passphrase,
                             min_generation=args.min_generation)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except BackupError as error:
        print(f"[백업] 거부: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
