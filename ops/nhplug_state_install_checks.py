#!/usr/bin/env python3
"""NHPlug Demo 수동 state 설치 워크플로의 보조 검사 — 표준 라이브러리만, 브로커 API·토큰·주문 경로 없음.

  check-epoch    입력 epoch 와 설정된 NHPLUG_STATE_EPOCH 가 같은 1~99 정수인지 확인
  cache-absence  같은 epoch 의 state-v{epoch}-nhplug-demo- / expiry-v{epoch}-nhplug-demo- 캐시가
                 **둘 다 0건**인지 Actions 캐시 목록(페이지네이션)으로 확인 (읽기 전용)

캐시 목록 조회는 GitHub Actions REST(`gh api`)만 씁니다. 조회 오류·권한 오류·페이지/스키마 이상·
total_count 불일치는 모두 실패(fail-closed)입니다. 캐시를 복원·삭제·변경하지 않습니다 (expiry 캐시 포함).
"""
import argparse
import json
import re
import subprocess
import sys
from urllib.parse import quote

PER_PAGE = 100
MAX_PAGES = 50  # 5000건 초과는 완전 검증을 포기하고 실패
_EPOCH_RE = re.compile(r"^[1-9][0-9]?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class CheckError(Exception):
    pass


def parse_epoch(raw) -> str:
    text = "" if raw is None else str(raw)
    if not _EPOCH_RE.fullmatch(text):
        raise CheckError("NHPLUG_STATE_EPOCH(1~99, 앞자리 0·공백 불가)가 없거나 형식이 틀립니다")
    return text


def check_epoch(input_epoch, configured_epoch) -> str:
    given = parse_epoch(input_epoch)
    if parse_epoch(configured_epoch) != given:
        raise CheckError("입력 epoch 가 Environment 의 NHPLUG_STATE_EPOCH 와 다릅니다")
    return given


def cache_prefixes(epoch) -> list[str]:
    epoch = parse_epoch(epoch)
    return [f"state-v{epoch}-nhplug-demo-", f"expiry-v{epoch}-nhplug-demo-"]


def gh_fetch_page(repo, prefix, page) -> dict:
    """`gh api` 로 캐시 목록 한 페이지를 읽습니다 (GH_TOKEN 은 환경에서 gh 가 직접 사용)."""
    url = f"repos/{repo}/actions/caches?key={quote(prefix, safe='')}&per_page={PER_PAGE}&page={page}"
    try:
        done = subprocess.run(["gh", "api", url], capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise CheckError(f"캐시 목록 조회 실패(실행 오류: {type(error).__name__})") from None
    if done.returncode != 0:
        raise CheckError(f"캐시 목록 조회 실패(gh 종료 코드 {done.returncode}) — 권한/서비스 오류")
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise CheckError("캐시 목록 응답이 JSON 이 아닙니다") from None


def matching_cache_keys(fetch_page, repo, prefix) -> list[str]:
    """prefix 로 시작하는 캐시 키 목록. 전체 페이지를 total_count 와 대조해 완전하지 않으면 예외."""
    total = None
    seen = 0
    matches: list[str] = []
    for page in range(1, MAX_PAGES + 1):
        data = fetch_page(repo, prefix, page)
        if not isinstance(data, dict):
            raise CheckError("캐시 목록 응답 스키마 오류(객체 아님)")
        count, items = data.get("total_count"), data.get("actions_caches")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0 or not isinstance(items, list):
            raise CheckError("캐시 목록 응답 스키마 오류(total_count/actions_caches)")
        if total is None:
            if count > MAX_PAGES * PER_PAGE:
                raise CheckError(f"캐시 {count}건 — 조회 상한({MAX_PAGES * PER_PAGE})을 넘어 완전 검증 불가")
            total = count
        elif count != total:
            raise CheckError("조회 중 total_count 가 바뀌었습니다 — 완전성 검증 불가")
        if len(items) != min(PER_PAGE, total - seen):
            raise CheckError(f"캐시 목록 페이지 {page} 가 불완전합니다 (항목 {len(items)}건)")
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("key"), str):
                raise CheckError("캐시 목록 항목 스키마 오류(key 없음)")
            if item["key"].startswith(prefix):
                matches.append(item["key"])
        seen += len(items)
        if seen >= total:
            return matches
    raise CheckError("캐시 목록 페이지 상한 초과 — 완전 검증 불가")


def require_no_epoch_caches(fetch_page, repo, epoch) -> None:
    """두 접두사를 각각 독립 조회하고, 하나라도 기존 캐시가 있으면 실패."""
    if not _REPO_RE.fullmatch(str(repo or "")):
        raise CheckError("저장소 이름(owner/name)이 올바르지 않습니다")
    found = {}
    for prefix in cache_prefixes(epoch):
        matches = matching_cache_keys(fetch_page, repo, prefix)
        if matches:
            found[prefix] = len(matches)
    if found:
        detail = ", ".join(f"{prefix} {n}건" for prefix, n in found.items())
        raise CheckError(f"같은 epoch 의 기존 캐시가 있습니다 ({detail}) — 덮어쓰지 않고 중단합니다")


def run(argv, fetch_page=gh_fetch_page) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("check-epoch")
    e.add_argument("--input", required=True)
    e.add_argument("--configured", required=True)
    c = sub.add_parser("cache-absence")
    c.add_argument("--repo", required=True)
    c.add_argument("--epoch", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "check-epoch":
        print(f"[epoch 확인] 입력 == 설정 (v{check_epoch(args.input, args.configured)})")
    else:
        require_no_epoch_caches(fetch_page, args.repo, args.epoch)
        print("[캐시 확인] 같은 epoch 의 state/expiry 캐시 0건 (페이지 완전성 검증 통과)")
    return 0


def main(argv=None) -> int:
    try:
        return run(list(sys.argv[1:] if argv is None else argv))
    except CheckError as error:
        print(f"[NHPlug 설치 검사][실패] {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
