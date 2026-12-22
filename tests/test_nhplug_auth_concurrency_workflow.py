"""NHPlug 인증 concurrency 그룹 — 워크플로 YAML **정적** 검사 (PR B).

무엇을 증명하나:
- 같은 저장소에서 NH 자격증명을 쓰는 거래(Demo/Real)와 NH state 캐시를 바꾸는 설치·복구 경로가
  모두 같은 NH 전용 그룹(`trade-nhplug-auth`)으로 직렬화되도록 **설정되어 있음**.
- 다른 브로커(KIS/Kiwoom/LS/Toss/Meritz) 그룹 이름은 이전(`trade-<broker>-<mode>`)과 정확히 같음.
- cancel-in-progress 는 false, `queue:` 같은 추가 큐 설정 없음, generate_only 는 실행별 고유 그룹.

무엇을 증명하지 않나:
- 실제 GitHub hosted 러너에서의 대기/교체 동작(1 running + 1 pending, 새 pending 이 기존 pending 을
  대체할 수 있음)은 GitHub 가 결정합니다. 이 파일은 YAML 설정만 검사하며 workflow 를 dispatch 하지
  않습니다. 다른 저장소·VPS 실행과의 직렬화도 제공하지 않습니다 (docs/agents/brokers.md 참고).
"""
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WF_DIR = ROOT / ".github" / "workflows"
NH_GROUP = "trade-nhplug-auth"


def _load(name):
    return yaml.safe_load((WF_DIR / name).read_text(encoding="utf-8"))


def _text(name):
    return (WF_DIR / name).read_text(encoding="utf-8")


_EXPR_RE = re.compile(
    r"\$\{\{ (?P<lhs>[\w.]+) == '(?P<lit>[\w-]+)' && '(?P<then>[\w-]+)' "
    r"\|\| format\('(?P<fmt>[\w{}-]+)', (?P<args>[\w., ]+)\) \}\}"
)


def _eval_group(expr: str, ctx: dict) -> str:
    """이 저장소가 쓰는 한 가지 모양(`A == 'x' && 'y' || format('...', a, b)`)만 평가합니다."""
    m = _EXPR_RE.fullmatch(expr)
    assert m, f"예상하지 못한 concurrency 표현식: {expr}"
    if ctx[m.group("lhs")] == m.group("lit"):
        return m.group("then")
    args = [ctx[a.strip()] for a in m.group("args").split(",")]
    return m.group("fmt").format(*args)


def _trade_callers():
    """trade_base.yml 을 호출하는 워크플로 → (broker, broker_mode) 목록."""
    callers = {}
    for path in sorted(WF_DIR.glob("*.yml")):
        wf = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in (wf.get("jobs") or {}).values():
            if job.get("uses") == "./.github/workflows/trade_base.yml":
                callers[path.name] = (job["with"]["broker"], job["with"]["broker_mode"])
    return callers


# ── trade_base.yml ────────────────────────────────────────────────────────────

def test_trade_base_groups_nh_together_and_keeps_other_groups_exact():
    conc = _load("trade_base.yml")["jobs"]["run-trade"]["concurrency"]
    assert conc["cancel-in-progress"] is False
    assert set(conc) == {"group", "cancel-in-progress"}   # queue 등 추가 설정 없음
    callers = _trade_callers()
    assert ("nhplug", "demo") in callers.values() and ("nhplug", "real") in callers.values()
    for name, (broker, mode) in callers.items():
        group = _eval_group(conc["group"], {"inputs.broker": broker, "inputs.broker_mode": mode})
        if broker == "nhplug":
            assert group == NH_GROUP, name
        else:
            # 이전 표현식 trade-${{ inputs.broker }}-${{ inputs.broker_mode }} 과 같은 값
            assert group == f"trade-{broker}-{mode}", name


def test_non_nh_trade_groups_are_unchanged_for_every_broker_mode():
    expr = _load("trade_base.yml")["jobs"]["run-trade"]["concurrency"]["group"]
    for broker in ("kis", "kiwoom", "ls", "toss", "meritz"):
        for mode in ("demo", "real"):
            ctx = {"inputs.broker": broker, "inputs.broker_mode": mode}
            assert _eval_group(expr, ctx) == f"trade-{broker}-{mode}"
    for mode in ("demo", "real"):
        assert _eval_group(expr, {"inputs.broker": "nhplug", "inputs.broker_mode": mode}) == NH_GROUP


def test_verify_settlement_job_does_not_use_nh_credentials():
    """정산 검증 job 은 브로커 API 를 부르지 않으므로 NH 그룹에 넣지 않아도 됩니다."""
    text = _text("verify.yml")
    assert "NHPLUG_APP_KEY" not in text and "NHPLUG_APP_SECRET" not in text


# ── NH 자격증명/NH state 를 다루는 다른 워크플로 ─────────────────────────────

def test_only_trade_base_injects_nh_api_credentials():
    """NH API 자격증명을 실제로 주입하는 워크플로는 trade_base.yml 하나뿐입니다 (감사)."""
    users = sorted(
        path.name
        for path in WF_DIR.glob("*.yml")
        if re.search(r"secrets\.NHPLUG_APP_(KEY|SECRET)", path.read_text(encoding="utf-8"))
    )
    assert users == ["trade_base.yml"]


def test_nh_manual_install_shares_nh_group_and_generate_only_stays_unique():
    wf = _load("nhplug_manual_state_install.yml")
    conc = wf["concurrency"]
    assert conc["cancel-in-progress"] is False and set(conc) == {"group", "cancel-in-progress"}
    install = _eval_group(conc["group"], {"inputs.mode": "install", "github.run_id": "1"})
    assert install == NH_GROUP
    assert _eval_group(conc["group"], {"inputs.mode": "install", "github.run_id": "2"}) == NH_GROUP
    gen1 = _eval_group(conc["group"], {"inputs.mode": "generate_only", "github.run_id": "1"})
    gen2 = _eval_group(conc["group"], {"inputs.mode": "generate_only", "github.run_id": "2"})
    assert gen1 != gen2 and NH_GROUP not in (gen1, gen2)
    assert not gen1.startswith("trade-")
    # 설치 보호(workflow 수준 락, job 수준 락 없음)는 유지됩니다
    for name, job in wf["jobs"].items():
        assert "concurrency" not in job, name


def test_repair_rewind_nh_uses_nh_group_and_other_brokers_keep_previous_group():
    jobs = _load("repair_reverse_ledger_rewind.yml")["jobs"]
    brokers = _load("repair_reverse_ledger_rewind.yml")[True]["workflow_dispatch"]["inputs"]["broker"]["options"]
    assert "nhplug" in brokers
    for name in ("preview", "apply"):
        conc = jobs[name]["concurrency"]
        assert conc["cancel-in-progress"] is False and set(conc) == {"group", "cancel-in-progress"}
        for broker in brokers:
            group = _eval_group(conc["group"], {"inputs.broker": broker})
            assert group == (NH_GROUP if broker == "nhplug" else f"trade-{broker}-demo"), (name, broker)
    # 백업 잡은 캐시를 읽기만 하므로 거래 그룹에 넣지 않습니다 (기존 보호 유지)
    assert "concurrency" not in jobs["backup"]


def test_backup_state_workflow_neither_uses_nh_auth_nor_saves_cache():
    """backup_state.yml 은 캐시 복원+암호화 백업만 합니다 — NH 인증·캐시 저장 없음 → 변경 불필요."""
    text = _text("backup_state.yml")
    assert "NHPLUG_APP" not in text and "trading_bot.py" not in text
    assert "actions/cache/save" not in text and "actions/cache@" not in text


@pytest.mark.parametrize("name", sorted(p.name for p in WF_DIR.glob("*.yml")))
def test_no_cancel_or_queue_and_no_legacy_nh_groups(name):
    text = _text(name)
    assert "cancel-in-progress: true" not in text
    assert not re.search(r"^\s*queue\s*:", text, re.M)
    # 이전 NH 그룹 이름이 남아 있으면 NH 실행끼리 직렬화가 갈라집니다
    assert "'trade-nhplug-demo'" not in text and "'trade-nhplug-real'" not in text
    assert "group: trade-nhplug-demo" not in text and "group: trade-nhplug-real" not in text


def test_nh_state_mutating_workflows_all_use_nh_group():
    """NH state 캐시를 저장(cache/save)할 수 있는 워크플로는 모두 NH 그룹 표현식을 씁니다."""
    mutators = []
    for path in sorted(WF_DIR.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        if "actions/cache/save" in text and "nhplug" in text:
            mutators.append(path.name)
            assert NH_GROUP in text, path.name
    assert set(mutators) == {
        "trade_base.yml", "nhplug_manual_state_install.yml", "repair_reverse_ledger_rewind.yml",
    }
