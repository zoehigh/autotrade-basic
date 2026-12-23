"""NHPlug Demo 초기 state 캐시 설치 워크플로 — 합성 fixture·mock 테스트.

실제 Actions 캐시·`gh`/GitHub API·브로커 API·토큰·주문·운영 state/비밀값은 쓰지 않습니다 (conftest 가 HTTP/소켓 차단).
- 캐시 목록은 가짜 fetcher 로, gpg 는 임시 PATH 의 shim 으로 대체합니다.
- 워크플로 YAML 의 `run:` 스크립트를 임시 디렉터리에서 그대로 실행해 단계 로직(생성→설치→암호화 왕복→복원 확인)을 검증합니다.
- 이 테스트는 실제 Actions 캐시 save/restore E2E 를 증명하지 않습니다.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import nhplug_manual_state as ms  # noqa: E402
import nhplug_state_install_checks as checks  # noqa: E402

WORKFLOW = ROOT / ".github" / "workflows" / "nhplug_manual_state_install.yml"
SECRET = "unit-test-fingerprint-secret"
ACCT = "000-00-000001"  # 합성 계좌번호
EPOCH = "3"
SYMS = "TQQQ:NAS,SOXL:AMS"
REPO = "owner/repo"


# ── 워크플로 로딩/단계 추출 ──────────────────────────────────────
def _wf():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps(job):
    return _wf()["jobs"][job]["steps"]


def _step(job, needle):
    found = [s for s in _steps(job) if needle in s.get("name", "")]
    assert len(found) == 1, (job, needle, [s.get("name") for s in _steps(job)])
    return found[0]


def _index(job, needle):
    return _steps(job).index(_step(job, needle))


# ── 가짜 캐시 목록 API ───────────────────────────────────────────
def fake_api(all_keys, *, per_page=checks.PER_PAGE, mutate=None):
    """GitHub 캐시 목록처럼 prefix 필터 + 페이지네이션. mutate(page, data) 로 이상 응답을 주입."""
    calls = []

    def fetch(repo, prefix, page):
        calls.append((repo, prefix, page))
        keys = [k for k in all_keys if k.startswith(prefix)]
        chunk = keys[(page - 1) * per_page: page * per_page]
        data = {"total_count": len(keys), "actions_caches": [{"key": k, "id": i} for i, k in enumerate(chunk)]}
        if mutate:
            data = mutate(page, data)
        return data

    fetch.calls = calls
    return fetch


STATE_P = f"state-v{EPOCH}-nhplug-demo-"
EXPIRY_P = f"expiry-v{EPOCH}-nhplug-demo-"


# ── 같은 epoch 캐시 부재 확인 ────────────────────────────────────
def test_absence_passes_and_checks_both_prefixes_independently():
    fetch = fake_api(["state-v4-nhplug-demo-1", "state-v3-kiwoom-demo-9", "state-nhplug-demo-5"])
    checks.require_no_epoch_caches(fetch, REPO, EPOCH)
    assert {c[1] for c in fetch.calls} == {STATE_P, EXPIRY_P}


@pytest.mark.parametrize("existing", [f"{STATE_P}100", f"{EXPIRY_P}100"])
def test_existing_same_epoch_cache_fails_closed_each_family(existing):
    with pytest.raises(checks.CheckError, match="기존 캐시"):
        checks.require_no_epoch_caches(fake_api([existing]), REPO, EPOCH)


def test_epoch_prefix_does_not_collide_with_longer_epoch():
    # v1 과 v11 은 다른 네임스페이스 — v11 캐시가 epoch 1 설치를 막지 않음
    checks.require_no_epoch_caches(fake_api(["state-v11-nhplug-demo-1", "expiry-v11-nhplug-demo-1"]), REPO, "1")


def test_existing_cache_found_on_later_page():
    keys = [f"{STATE_P}{i}" for i in range(150)]
    with pytest.raises(checks.CheckError, match="150건"):
        checks.require_no_epoch_caches(fake_api(keys), REPO, EPOCH)


def test_full_pagination_walks_all_pages_when_service_ignores_key_filter():
    others = [f"state-v9-kiwoom-demo-{i}" for i in range(230)]

    def unfiltered(repo, prefix, page):
        chunk = others[(page - 1) * 100: page * 100]
        return {"total_count": len(others), "actions_caches": [{"key": k} for k in chunk]}

    seen = []
    checks.matching_cache_keys(lambda r, p, n: (seen.append(n), unfiltered(r, p, n))[1], REPO, STATE_P)
    assert seen == [1, 2, 3]


@pytest.mark.parametrize("label,mutate", [
    ("short page", lambda page, d: {**d, "actions_caches": d["actions_caches"][:-1]} if page == 1 else d),
    ("empty page", lambda page, d: {**d, "actions_caches": []} if page == 2 else d),
    ("total changes", lambda page, d: {**d, "total_count": d["total_count"] + 1} if page == 2 else d),
    ("total missing", lambda page, d: {"actions_caches": d["actions_caches"]}),
    ("total string", lambda page, d: {**d, "total_count": str(d["total_count"])}),
    ("total bool", lambda page, d: {**d, "total_count": True}),
    ("items not list", lambda page, d: {**d, "actions_caches": None}),
    ("item no key", lambda page, d: {**d, "actions_caches": [{"id": 1}] * len(d["actions_caches"])}),
    ("not an object", lambda page, d: []),
    ("extra items", lambda page, d: {**d, "actions_caches": d["actions_caches"] + [{"key": "x"}]}),
])
def test_pagination_incompleteness_and_schema_errors_fail_closed(label, mutate):
    other = [f"state-v9-kiwoom-demo-{i}" for i in range(150)]  # 필터 무시 서비스 가정: 2페이지 필요

    def unfiltered(repo, prefix, page):
        chunk = other[(page - 1) * 100: page * 100]
        return mutate(page, {"total_count": len(other), "actions_caches": [{"key": k} for k in chunk]})

    with pytest.raises(checks.CheckError):
        checks.matching_cache_keys(unfiltered, REPO, STATE_P)


def test_zero_total_with_items_and_over_limit_fail_closed():
    with pytest.raises(checks.CheckError):
        checks.matching_cache_keys(lambda r, p, n: {"total_count": 0, "actions_caches": [{"key": "k"}]}, REPO, STATE_P)
    with pytest.raises(checks.CheckError, match="상한"):
        checks.matching_cache_keys(lambda r, p, n: {"total_count": 10**6, "actions_caches": []}, REPO, STATE_P)


def test_fetch_exception_propagates_so_install_stops():
    def boom(repo, prefix, page):
        raise checks.CheckError("403")

    with pytest.raises(checks.CheckError):
        checks.require_no_epoch_caches(boom, REPO, EPOCH)


@pytest.mark.parametrize("repo", ["", "no-slash", "a/b/c", "a b/c", None])
def test_bad_repo_name_rejected_before_any_request(repo):
    fetch = fake_api([])
    with pytest.raises(checks.CheckError):
        checks.require_no_epoch_caches(fetch, repo, EPOCH)
    assert fetch.calls == []


def test_gh_fetch_page_errors_are_failures_and_uses_only_gh_api_get(monkeypatch):
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "HTTP 403")

    monkeypatch.setattr(checks.subprocess, "run", fake_run)
    with pytest.raises(checks.CheckError, match="권한/서비스"):
        checks.gh_fetch_page(REPO, STATE_P, 1)
    assert seen[0][:2] == ["gh", "api"] and len(seen[0]) == 3  # -X/--method/--input 같은 변경 옵션 없음
    monkeypatch.setattr(checks.subprocess, "run", lambda c, **k: subprocess.CompletedProcess(c, 0, "not json", ""))
    with pytest.raises(checks.CheckError, match="JSON"):
        checks.gh_fetch_page(REPO, STATE_P, 1)


def test_main_reports_failure_exit_code(monkeypatch):
    monkeypatch.setattr(checks.subprocess, "run", lambda c, **k: subprocess.CompletedProcess(c, 1, "", ""))
    assert checks.main(["cache-absence", "--repo", REPO, "--epoch", EPOCH]) == 1
    assert checks.run(["cache-absence", "--repo", REPO, "--epoch", EPOCH], fetch_page=fake_api([])) == 0


@pytest.mark.parametrize("given,configured", [("3", "4"), ("03", "3"), ("0", "0"), ("3", ""), ("", "3"), ("100", "100"), (" 3", "3")])
def test_epoch_mismatch_or_bad_format_rejected(given, configured):
    with pytest.raises(checks.CheckError):
        checks.check_epoch(given, configured)
    assert checks.check_epoch("3", "3") == "3"


# ── 워크플로 정적 계약 ──────────────────────────────────────────
def test_triggers_are_workflow_dispatch_only_with_explicit_mode():
    wf = _wf()
    on = wf.get("on", wf.get(True))
    assert set(on) == {"workflow_dispatch"}
    inputs = on["workflow_dispatch"]["inputs"]
    assert inputs["mode"]["options"] == ["generate_only", "install"] and inputs["mode"]["default"] == "generate_only"
    assert {"symbols", "epoch", "expected_sha256", "expected_guard_digest", "confirm"} <= set(inputs)
    assert wf["env"]["OPERATIONAL_REF"] == "refs/heads/main"
    assert wf["permissions"] == {"contents": "read"}


def test_all_protected_jobs_use_environment_and_main_ref_guard_first():
    jobs = _wf()["jobs"]
    pre = jobs["preflight"]
    assert "environment" not in pre and pre["permissions"] == {}
    assert "OPERATIONAL_REF" in pre["steps"][0]["run"]
    for name in ("generate", "reproduce", "install", "confirm"):
        job = jobs[name]
        assert job["environment"] == "nhplug-demo", name
        assert "OPERATIONAL_REF" in job["steps"][0]["run"] and "exit 1" in job["steps"][0]["run"], name
        assert job["permissions"].get("contents") == "read"
        assert not (set(job["permissions"]) - {"contents", "actions"}), name
    for name in ("generate", "install"):
        assert "preflight" in jobs[name]["needs"]
    assert jobs["generate"]["if"] == "inputs.mode == 'generate_only'" and jobs["install"]["if"] == "inputs.mode == 'install'"
    assert jobs["install"]["needs"] == "preflight" and jobs["confirm"]["needs"] == "install"
    assert jobs["reproduce"]["needs"] == "generate"
    assert jobs["generate"]["permissions"]["actions"] == "read" and jobs["install"]["permissions"]["actions"] == "read"
    assert "actions" not in jobs["confirm"]["permissions"]


def _group_for(mode, run_id="777"):
    """워크플로 수준 concurrency.group 표현식(`A && 'x' || format('y-{0}', github.run_id)`)을 mode 별로 평가."""
    expr = _wf()["concurrency"]["group"]
    m = re.fullmatch(r"\$\{\{ inputs\.mode == '(\w+)' && '([\w-]+)' \|\| format\('([\w-]+\{0\})', github\.run_id\) \}\}", expr)
    assert m, expr
    return m.group(2) if mode == m.group(1) else m.group(3).format(run_id)


def test_install_lock_covers_whole_run_including_confirm_without_cancel():
    wf = _wf()
    # 락은 workflow 수준 하나뿐 — install 잡이 끝나도 confirm 이 끝날 때까지 유지된다
    assert wf["concurrency"]["cancel-in-progress"] is False
    for name, job in wf["jobs"].items():
        assert "concurrency" not in job, name  # job 수준 락은 잡 종료 시 풀리므로 쓰지 않는다
    assert _group_for("install") == "trade-nhplug-auth"
    # generate_only 는 실행별 고유 그룹: 거래 그룹과 충돌하지 않고, 서로 다른 실행끼리도 충돌하지 않는다
    gen = _group_for("generate_only")
    assert gen != "trade-nhplug-auth" and gen != _group_for("generate_only", "778")
    assert _group_for("install", "778") == "trade-nhplug-auth"  # 설치 실행끼리는 같은 그룹 → 직렬화
    # confirm 은 install 에 의존하는 같은 실행의 잡이다 (같은 workflow 락 아래)
    assert wf["jobs"]["confirm"]["needs"] == "install"
    assert "cancel-in-progress: true" not in WORKFLOW.read_text(encoding="utf-8")
    base = (ROOT / ".github" / "workflows" / "trade_base.yml").read_text(encoding="utf-8")
    # nhplug(Demo/Real) → trade-nhplug-auth, 그 외 브로커 → trade-<broker>-<mode> (tests/test_nhplug_auth_concurrency_workflow.py)
    assert "group: ${{ inputs.broker == 'nhplug' && 'trade-nhplug-auth' || format('trade-{0}-{1}', inputs.broker, inputs.broker_mode) }}" in base
    assert "cancel-in-progress: false" in base


def test_generate_only_persists_nothing():
    jobs = _wf()["jobs"]
    for name in ("generate", "reproduce"):
        for step in jobs[name]["steps"]:
            assert not str(step.get("uses", "")).startswith(("actions/cache", "actions/upload-artifact")), (name, step)
            assert "GITHUB_ENV" not in step.get("run", "") and ".gpg" not in step.get("run", "")
    # 생성 파일은 RUNNER_TEMP 임시 경로 + trap 삭제만 사용
    run = _step("generate", "초기 state 생성")["run"]
    assert "$RUNNER_TEMP/generate-only.state.json" in run and "trap 'rm -f" in run


def test_no_run_script_interpolates_expressions_and_no_broker_credentials():
    # 금지하는 것은 '행위'입니다. expiry 접두사 문자열은 읽기 전용 부재 확인(helper)의 필수 메타데이터라 금지하지 않습니다.
    wf = _wf()
    assert set(wf.get("on", wf.get(True))) == {"workflow_dispatch"}  # push/PR/schedule/dispatch 트리거 없음
    for job in wf["jobs"].values():
        for step in job["steps"]:
            run, uses, with_ = step.get("run", ""), str(step.get("uses", "")), step.get("with", {})
            env = " ".join(str(v) for v in step.get("env", {}).items())
            assert "${{" not in run, step.get("name")
            # 브로커 자격증명·거래 봇·주문 경로 없음
            assert "NHPLUG_APP_KEY" not in env and "NHPLUG_APP_SECRET" not in env and "TRADE_MODE" not in env, step.get("name")
            assert not re.search(r"trading_bot|pipeline\.py|place_order|\buv run\b", run), step.get("name")
            # 캐시 변경/삭제 경로 없음 (gh cache delete, REST DELETE, 변경 메서드)
            assert not re.search(r"gh\s+cache|gh\s+api\b[^\n]*(-X|--method|-f\b|-F\b|--input)|\bDELETE\b|curl\b", run), step.get("name")
            # expiry 캐시를 복원·저장하는 actions/cache 사용 없음
            if uses.startswith("actions/cache"):
                assert "expiry" not in str(with_), step.get("name")
    cache_steps = [s for j in wf["jobs"].values() for s in j["steps"] if str(s.get("uses", "")).startswith("actions/cache")]
    assert [s["uses"].split("@")[0] for s in cache_steps] == ["actions/cache/save", "actions/cache/restore"]
    # expiry 접두사는 helper 에서만 읽기 전용 조회에 쓰인다
    assert checks.cache_prefixes(EPOCH) == [STATE_P, EXPIRY_P]


def test_cache_contract_exact_key_single_path_no_restore_keys_and_trade_prefix_compatible():
    install = _wf()["jobs"]["install"]
    save = _step("install", "캐시 저장")
    assert save["uses"].startswith("actions/cache/save@")
    assert save["with"] == {"path": ".state.json", "key": "${{ steps.key.outputs.cache_key }}"}
    for job in _wf()["jobs"].values():
        for step in job["steps"]:
            assert "restore-keys" not in step.get("with", {})
    key_run = _step("install", "입력·epoch")["run"]
    assert 'cache_key=state-v${IN_EPOCH}-nhplug-demo-${GITHUB_RUN_ID}' in key_run
    # trade_base.yml 이 복원하는 접두사 `state-v{epoch}-nhplug-demo-` 와 같은 패밀리
    base = (ROOT / ".github" / "workflows" / "trade_base.yml").read_text(encoding="utf-8")
    assert "format('state-v{0}-nhplug-demo-{1}', vars.NHPLUG_STATE_EPOCH, github.run_id)" in base
    restore = _step("confirm", "정확한 키로 복원")
    assert restore["uses"].startswith("actions/cache/restore@")
    assert restore["with"]["fail-on-cache-miss"] is True and restore["with"]["key"] == "${{ needs.install.outputs.cache_key }}"
    assert restore["with"]["path"] == ".state.json" and "restore-keys" not in restore["with"]
    assert install["outputs"]["cache_key"] == "${{ steps.key.outputs.cache_key }}"


def test_install_step_order_validations_before_upload_and_save():
    names = [s.get("name", "") for s in _steps("install")]  # checkout 단계는 이름이 없다
    order = lambda frag: next(i for i, n in enumerate(names) if frag in n)  # noqa: E731
    assert (order("입력·epoch") < order("같은 epoch") < order("독립 재생성") < order("암호화 및 왕복")
            < order("암호화본만 업로드") < order("저장 직전") < order("캐시 저장"))
    for step in _steps("install")[:-1]:
        assert "continue-on-error" not in step and "if" not in step  # 앞 단계 실패 시 저장 단계에 도달 못함
    assert "continue-on-error" not in _step("install", "캐시 저장") and "if" not in _step("install", "캐시 저장")
    # 저장 후 단계 없음: 실패 시 자동 삭제/재시도/덮어쓰기 경로 자체가 없다
    assert names[-1].startswith("캐시 저장")
    for step in _steps("confirm"):
        assert "cache/save" not in str(step.get("uses", "")) and "delete" not in step.get("run", "").lower()


# ── 단계 스크립트 실행 (합성 입력, 임시 디렉터리) ───────────────
class Sandbox:
    def __init__(self, tmp_path, *, symbols=SYMS, epoch=EPOCH, operational=SYMS, acct=ACCT, secret=SECRET):
        tmp_path.mkdir(parents=True, exist_ok=True)
        self.cwd = tmp_path / "work"
        self.cwd.mkdir()
        self.runner_temp = tmp_path / "rt"
        self.runner_temp.mkdir()
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        (self.cwd / "ops").symlink_to(ROOT / "ops")
        (self.cwd / "src").symlink_to(ROOT / "src")
        self.output = tmp_path / "github_output"
        self.output.write_text("")
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(tmp_path), "RUNNER_TEMP": str(self.runner_temp),
            "GITHUB_OUTPUT": str(self.output), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "GITHUB_REF": "refs/heads/main", "GITHUB_SHA": "0" * 40, "GITHUB_RUN_ID": "777", "GITHUB_RUN_ATTEMPT": "1",
            "OPERATIONAL_REF": "refs/heads/main", "NHPLUG_STATE_EPOCH": EPOCH, "IN_EPOCH": epoch,
            "ACCOUNT_FINGERPRINT_SECRET": secret, "NHPLUG_ACCT_NO": acct,
            "IN_SYMBOLS": symbols, "OPERATIONAL_SYMBOLS": operational,
        }

    def run(self, job, needle, **extra):
        env = {**self.env, **extra}
        return subprocess.run(["bash", "-c", _step(job, needle)["run"]], cwd=self.cwd, env=env,
                              capture_output=True, text=True, timeout=60)

    def outputs(self):
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines() if "=" in line)

    def install_gpg_shim(self, *, corrupt_decrypt=False):
        shim = self.bin / "gpg"
        shim.write_text(
            '#!/bin/bash\ncat >/dev/null\nout=""; mode=enc; a=("$@")\n'
            'for ((i=0;i<$#;i++)); do case "${a[i]}" in --output) out="${a[i+1]}";; --decrypt) mode=dec;; esac; done\n'
            'in="${a[$(($#-1))]}"\ncp "$in" "$out"\n'
            + ('[[ "$mode" == dec ]] && printf x >> "$out"\n' if corrupt_decrypt else "")
            + "exit 0\n")
        shim.chmod(shim.stat().st_mode | stat.S_IEXEC)

    def files(self):
        return sorted(p.name for p in self.cwd.iterdir() if p.name not in ("ops", "src"))


def _approved(sb):
    """generate 단계로 승인 후보 sha/digest/ack 를 얻는다 (generate_only 경로)."""
    res = sb.run("generate", "초기 state 생성")
    assert res.returncode == 0, res.stdout + res.stderr
    out = sb.outputs()
    ack = ms.install_ack_text(ms.expected_guard({"ACCOUNT_FINGERPRINT_SECRET": SECRET, "NHPLUG_ACCT_NO": ACCT}, EPOCH), out["sha256"])
    return out["sha256"], out["guard_digest"], ack


def test_generate_only_step_leaves_no_state_cache_or_artifact_files(tmp_path):
    sb = Sandbox(tmp_path)
    sha, digest, _ = _approved(sb)
    assert re.fullmatch(r"[0-9a-f]{64}", sha) and re.fullmatch(r"[0-9a-f]{64}", digest)
    assert sb.files() == [] and list(sb.runner_temp.iterdir()) == []
    assert sha not in (res := sb.run("generate", "초기 state 생성")).stderr and res.returncode == 0
    assert ACCT not in res.stdout and SECRET not in res.stdout


def test_generate_only_validates_symbols_epoch_and_guard(tmp_path):
    ok = Sandbox(tmp_path / "a")
    assert ok.run("generate", "입력 종목·epoch").returncode == 0
    cases = [({"symbols": "TQQQ:NAS"}, {}), ({}, {"OPERATIONAL_SYMBOLS": "TQQQ:NAS,SOXL:AMS,UPRO:AMS"}),
             ({}, {"IN_EPOCH": "4"}), ({}, {"NHPLUG_STATE_EPOCH": ""})]
    for n, (kw, env) in enumerate(cases):
        sb = Sandbox(tmp_path / f"b{n}", **kw)
        res = sb.run("generate", "입력 종목·epoch", **env)
        assert res.returncode != 0, (kw, env)
    for n, extra in enumerate(({"ACCOUNT_FINGERPRINT_SECRET": ""}, {"NHPLUG_ACCT_NO": ""})):
        sb = Sandbox(tmp_path / f"c{n}")
        assert sb.run("generate", "초기 state 생성", **extra).returncode != 0
        assert sb.files() == []


def test_install_success_then_fresh_runner_restore_check(tmp_path):
    sb = Sandbox(tmp_path)
    sha, digest, ack = _approved(sb)
    sb.install_gpg_shim()
    inst = dict(IN_SHA256=sha, IN_DIGEST=digest, IN_CONFIRM=ack)
    res = sb.run("install", "독립 재생성", **inst)
    assert res.returncode == 0, res.stdout + res.stderr
    assert ms.sha256_hex((sb.cwd / ".state.json").read_bytes()) == sha
    enc = sb.run("install", "암호화 및 왕복", PASSPHRASE="synthetic-pass", CACHE_KEY="state-v3-nhplug-demo-777", WORKFLOW_REF="w", **inst)
    assert enc.returncode == 0, enc.stdout + enc.stderr
    assert {"initial-state-nhplug-demo.gpg", "install-record-nhplug-demo.gpg"} <= set(sb.files())
    record = json.loads((sb.runner_temp / "install-record.json").read_text()) if (sb.runner_temp / "install-record.json").exists() else None
    assert record is None  # 평문 설치 기록은 남기지 않는다
    # 별도(fresh) 러너: 같은 바이트를 복원했다고 가정하고 hash+가드 확인
    fresh = Sandbox(tmp_path / "fresh")
    shutil.copy(sb.cwd / ".state.json", fresh.cwd / ".state.json")
    ok = fresh.run("confirm", "복원본 hash", IN_SHA256=sha, IN_DIGEST=digest)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    # 복원본이 변조되었거나 다른 계좌/epoch 면 실패
    (fresh.cwd / ".state.json").write_bytes((fresh.cwd / ".state.json").read_bytes() + b" ")
    assert fresh.run("confirm", "복원본 hash", IN_SHA256=sha, IN_DIGEST=digest).returncode != 0
    shutil.copy(sb.cwd / ".state.json", fresh.cwd / ".state.json")
    other = Sandbox(tmp_path / "other", acct="000-00-999999")
    shutil.copy(sb.cwd / ".state.json", other.cwd / ".state.json")
    assert other.run("confirm", "복원본 hash", IN_SHA256=sha, IN_DIGEST=digest).returncode != 0


@pytest.mark.parametrize("label", ["hash", "digest", "ack", "epoch", "symbols_partial", "symbols_extra", "acct", "secret"])
def test_install_rejects_mismatched_approval_and_creates_no_state(tmp_path, label):
    base = Sandbox(tmp_path / "base")
    sha, digest, ack = _approved(base)
    kw, env = {}, dict(IN_SHA256=sha, IN_DIGEST=digest, IN_CONFIRM=ack)
    if label == "hash":
        env["IN_SHA256"] = "0" * 64
    elif label == "digest":
        env["IN_DIGEST"] = "f" * 64
    elif label == "ack":
        env["IN_CONFIRM"] = ack.replace("INSTALL", "INSTALL ").strip() + "0"
    elif label == "epoch":
        kw["epoch"] = "4"
        env["NHPLUG_STATE_EPOCH"] = "4"
    elif label == "symbols_partial":
        kw["symbols"] = "TQQQ:NAS"
    elif label == "symbols_extra":
        kw["symbols"] = "TQQQ:NAS,SOXL:AMS,UPRO:AMS"
    elif label == "acct":
        kw["acct"] = "000-00-999999"
    elif label == "secret":
        kw["secret"] = "other-secret"
    sb = Sandbox(tmp_path / "run", **kw)
    res = sb.run("install", "독립 재생성", **env)
    assert res.returncode != 0, label
    assert not (sb.cwd / ".state.json").exists(), label


def test_install_refuses_existing_or_symlinked_destination_without_clobber(tmp_path):
    sb = Sandbox(tmp_path)
    sha, digest, ack = _approved(sb)
    inst = dict(IN_SHA256=sha, IN_DIGEST=digest, IN_CONFIRM=ack)
    (sb.cwd / ".state.json").write_text("existing")
    assert sb.run("install", "독립 재생성", **inst).returncode != 0
    assert (sb.cwd / ".state.json").read_text() == "existing"
    (sb.cwd / ".state.json").unlink()
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    (sb.cwd / ".state.json").symlink_to(target)
    assert sb.run("install", "독립 재생성", **inst).returncode != 0
    assert target.read_text() == "keep"


def _ready_for_encrypt(tmp_path, **shim):
    sb = Sandbox(tmp_path)
    sha, digest, ack = _approved(sb)
    sb.install_gpg_shim(**shim)
    inst = dict(IN_SHA256=sha, IN_DIGEST=digest, IN_CONFIRM=ack)
    assert sb.run("install", "독립 재생성", **inst).returncode == 0
    return sb, inst


def test_encryption_roundtrip_failure_blocks_following_steps(tmp_path):
    sb, inst = _ready_for_encrypt(tmp_path, corrupt_decrypt=True)
    res = sb.run("install", "암호화 및 왕복", PASSPHRASE="synthetic-pass", CACHE_KEY="k", WORKFLOW_REF="w", **inst)
    assert res.returncode != 0  # cmp 불일치 → set -e 로 실패 → 이후 업로드/저장 단계 미도달(순서·무조건 계약은 위 정적 테스트)
    assert not any("install-record" in f for f in sb.files())


def test_encryption_hash_mismatch_and_missing_passphrase_fail(tmp_path):
    sb, inst = _ready_for_encrypt(tmp_path)
    bad = {**inst, "IN_SHA256": "1" * 64}
    assert sb.run("install", "암호화 및 왕복", PASSPHRASE="p", CACHE_KEY="k", WORKFLOW_REF="w", **bad).returncode != 0
    assert sb.run("install", "암호화 및 왕복", PASSPHRASE="", CACHE_KEY="k", WORKFLOW_REF="w", **inst).returncode != 0
    assert "install-record-nhplug-demo.gpg" not in sb.files()


def test_preflight_rejects_non_main_ref_bad_epoch_and_bad_install_inputs(tmp_path):
    good = dict(MODE="install", IN_EPOCH="3", IN_SHA256="a" * 64, IN_DIGEST="b" * 64, GITHUB_REF="refs/heads/main", OPERATIONAL_REF="refs/heads/main")

    def go(**over):
        env = {**os.environ, **good, **over}
        return subprocess.run(["bash", "-c", _step("preflight", "운영 ref")["run"]], env=env, capture_output=True, text=True).returncode

    assert go() == 0 and go(MODE="generate_only", IN_SHA256="", IN_DIGEST="") == 0
    assert go(GITHUB_REF="refs/heads/feature") != 0 and go(GITHUB_REF="refs/tags/v1") != 0
    assert go(MODE="repair") != 0 and go(IN_EPOCH="0") != 0 and go(IN_EPOCH="100") != 0
    assert go(IN_SHA256="A" * 64) != 0 and go(IN_DIGEST="short") != 0


def test_confirm_requires_exact_cache_hit_before_verification():
    restore = _step("confirm", "정확한 키로 복원")
    assert restore["id"] == "restore"
    gate = _step("confirm", "cache-hit")
    assert gate["env"] == {"CACHE_HIT": "${{ steps.restore.outputs.cache-hit }}"}  # 식은 env 로만 전달
    assert "${{" not in gate["run"]
    assert _index("confirm", "정확한 키로 복원") < _index("confirm", "cache-hit") < _index("confirm", "복원본 hash")
    for step in _steps("confirm"):
        assert "continue-on-error" not in step and "if" not in step


@pytest.mark.parametrize("hit,ok", [("true", True), ("false", False), ("", False), ("partial", False), ("True", False), ("true ", False)])
def test_cache_hit_gate_rejects_partial_or_non_exact_hit(hit, ok):
    run = _step("confirm", "cache-hit")["run"]
    res = subprocess.run(["bash", "-c", run], env={**os.environ, "CACHE_HIT": hit}, capture_output=True, text=True)
    assert (res.returncode == 0) is ok, (hit, res.stdout, res.stderr)


# ── 브로커/주문 경로 부재, 기존 거래 캐시 계약 보존 ─────────────
def test_helper_module_has_no_broker_or_order_imports():
    import ast
    tree = ast.parse((ROOT / "ops" / "nhplug_state_install_checks.py").read_text(encoding="utf-8"))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert imported <= {"argparse", "json", "re", "subprocess", "sys", "urllib"}
    source = (ROOT / "ops" / "nhplug_state_install_checks.py").read_text(encoding="utf-8")
    assert "place_order" not in source and "requests" not in source


def test_main_and_kiwoom_workflow_untouched_contract():
    base = (ROOT / ".github" / "workflows" / "trade_base.yml").read_text(encoding="utf-8")
    assert "expiry-v${{ vars.NHPLUG_STATE_EPOCH }}-nhplug-demo-${{ github.run_id }}" in base
    assert "state-v{0}-nhplug-demo-" in base
    kiwoom = (ROOT / ".github" / "workflows" / "kiwoom_manual_state_install.yml").read_text(encoding="utf-8")
    assert "nhplug" not in kiwoom.lower()
