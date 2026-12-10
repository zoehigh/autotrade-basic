#!/usr/bin/env python3
"""KIS Demo state installer preflight helpers (no broker/API/token/state writes)."""
import argparse
import json
import re
import subprocess
import sys
from urllib.parse import quote

PER_PAGE = 100
MAX_PAGES = 50
_EPOCH_RE = re.compile(r"^[1-9][0-9]?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class CheckError(Exception):
    pass


def parse_epoch(raw):
    text = "" if raw is None else str(raw)
    if not _EPOCH_RE.fullmatch(text):
        raise CheckError("KIS_STATE_EPOCH(1~99, 앞자리 0·공백 불가)가 없거나 형식이 틀립니다")
    return text


def check_epoch(input_epoch, configured_epoch):
    given = parse_epoch(input_epoch)
    if parse_epoch(configured_epoch) != given:
        raise CheckError("입력 epoch 가 Environment 의 KIS_STATE_EPOCH 와 다릅니다")
    return given


def cache_prefix(epoch):
    return f"state-v{parse_epoch(epoch)}-kis-demo-"


def gh_fetch_page(repo, prefix, page):
    url = f"repos/{repo}/actions/caches?key={quote(prefix, safe='')}&per_page={PER_PAGE}&page={page}"
    try:
        result = subprocess.run(
            ["gh", "api", url], capture_output=True, text=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise CheckError(f"캐시 목록 조회 실패({type(error).__name__})") from None
    if result.returncode != 0:
        raise CheckError(f"캐시 목록 조회 실패(gh 종료 코드 {result.returncode})")
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise CheckError("캐시 목록 응답이 JSON 이 아닙니다") from None


def matching_cache_keys(fetch_page, repo, prefix):
    total = None
    seen = 0
    matches = []
    for page in range(1, MAX_PAGES + 1):
        data = fetch_page(repo, prefix, page)
        if not isinstance(data, dict):
            raise CheckError("캐시 목록 응답 스키마 오류(객체 아님)")
        count = data.get("total_count")
        items = data.get("actions_caches")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0 or not isinstance(items, list):
            raise CheckError("캐시 목록 응답 스키마 오류(total_count/actions_caches)")
        if total is None:
            if count > MAX_PAGES * PER_PAGE:
                raise CheckError("캐시 목록이 조회 상한을 넘어 완전성 확인이 불가능합니다")
            total = count
        elif count != total:
            raise CheckError("조회 중 total_count 가 바뀌었습니다")
        if len(items) != min(PER_PAGE, total - seen):
            raise CheckError("캐시 목록 페이지가 불완전합니다")
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("key"), str):
                raise CheckError("캐시 목록 항목에 key 가 없습니다")
            if item["key"].startswith(prefix):
                matches.append(item["key"])
        seen += len(items)
        if seen >= total:
            return matches
    raise CheckError("캐시 목록 페이지 상한 초과")


def require_no_epoch_cache(fetch_page, repo, epoch):
    if not _REPO_RE.fullmatch(str(repo or "")):
        raise CheckError("저장소 이름(owner/name)이 올바르지 않습니다")
    prefix = cache_prefix(epoch)
    matches = matching_cache_keys(fetch_page, repo, prefix)
    if matches:
        raise CheckError(f"같은 KIS Demo epoch 기존 캐시 {len(matches)}건 — 덮어쓰지 않고 중단합니다")


def run(argv, fetch_page=gh_fetch_page):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    epoch = sub.add_parser("check-epoch")
    epoch.add_argument("--input", required=True)
    epoch.add_argument("--configured", required=True)
    absent = sub.add_parser("cache-absence")
    absent.add_argument("--repo", required=True)
    absent.add_argument("--epoch", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "check-epoch":
        print(f"[epoch 확인] 입력 == 설정 (v{check_epoch(args.input, args.configured)})")
    else:
        require_no_epoch_cache(fetch_page, args.repo, args.epoch)
        print("[캐시 확인] 같은 epoch state 캐시 0건 (페이지 완전성 검증 통과)")
    return 0


def main(argv=None):
    try:
        return run(list(sys.argv[1:] if argv is None else argv))
    except CheckError as error:
        print(f"[KIS 설치 검사][실패] {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
