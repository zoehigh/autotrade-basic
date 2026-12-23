#!/usr/bin/env bash
# 실행 단계 오케스트레이션 — 게이트, 단일 단계, LIFECYCLE(SETTLE→PREVIEW→APPROVE→EXECUTE→VERIFY).
#
# `.github/workflows/trade_base.yml` 의 '자동매매 봇 실행' 스텝 본문을 그대로 옮긴 파일입니다.
# 아래 본문의 "이 스텝 위의 주석" 은 그 스텝 위의 주석을 가리킵니다.
#
# 호출 계약
#   - 작업 디렉터리는 저장소 루트입니다 (상대경로를 씁니다). 스크립트는 cd 하지 않습니다.
#   - 입력은 환경변수입니다 (스텝의 env: 블록). `GITHUB_OUTPUT` 은 결과를 이어 쓸 파일 경로입니다.
#   - 종료코드와 GITHUB_OUTPUT 의 키가 호출자와의 인터페이스입니다.

set -eo pipefail

# ══ 실행 결과 표식 (설명은 이 스텝 위의 주석) ══
set_out() { printf '%s=%s\n' "$1" "$2" >> "$GITHUB_OUTPUT"; }
set_outcome() { set_out run_outcome "$1"; set_out run_reason "$2"; }
set_out state_may_change false
set_outcome NOT_STARTED "봇 실행 전 중단 (게이트/설정 확인)"
# state 를 바꿀 수 있는 **봇 실행 직전에** 호출합니다.
mark_state_may_change() {
  set_out state_may_change true
  set_outcome FAILED "봇 실행 중 실패/중단"
}

# 이전 실행의 주문번호 원장 제거 (설명은 이 스텝 위의 주석)
rm -f odno-map-*.jsonl

PLAN_DIR_DEFAULT=plans
APPROVALS_DIR_DEFAULT=approvals

# RUN_PHASE 정규화 — 봇(config.read_run_phase)과 같은 규칙(앞뒤 공백 제거 + 대문자).
# dispatch payload 등 외부에서 온 값이므로 항상 인용해 사용합니다 (셸 명령으로 해석 금지).
phase=$(printf '%s' "${RUN_PHASE:-}" \
  | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
  | tr '[:lower:]' '[:upper:]')
export RUN_PHASE="$phase"

# ══ 주문 실행 검증(RUN_PHASE=VERIFY) 도우미 (설명은 이 스텝 위의 주석) ══
order_verify_targets=0
order_verify_pass=0
order_verify_failed=0
order_verify_not_executed=0
order_verify_problem_ids=""
# 검증을 **명시적으로 요청**받았는지 (RUN_PHASE=VERIFY 단독 실행).
# 대상이 0건일 때 "검증 대상이 없어 생략(SKIPPED)"과 "요청받았는데 수행하지 못함(FAIL)"을
# 구분하기 위한 표식입니다 — 조용히 SKIPPED 로 덮으면 검증을 안 하고도 통과처럼 보입니다.
order_verify_required=0
# report_order_verify 가 계산한 종료 판정 (0=정상, 1=FAIL/NOT_EXECUTED/수행 불가)
order_verify_exit=0

# plan_id 하나를 검증합니다 (인자가 비면 상속된 APPROVAL_PLAN_ID 사용).
run_order_verify() {
  local pid="$1"
  local rc=0
  order_verify_targets=$((order_verify_targets + 1))
  echo "[VERIFY] approval_plan_id=${pid:-<환경변수 APPROVAL_PLAN_ID>}"
  if [[ -n "$pid" ]]; then
    RUN_PHASE=VERIFY APPROVAL_PLAN_ID="$pid" uv run python trading_bot.py || rc=$?
  else
    uv run python trading_bot.py || rc=$?
  fi
  case "$rc" in
    0)
      order_verify_pass=$((order_verify_pass + 1))
      ;;
    2)
      # 승인만 되고 실행 기록이 없다 — "검증 통과"와 구분되는 상태입니다.
      order_verify_not_executed=$((order_verify_not_executed + 1))
      order_verify_problem_ids="$order_verify_problem_ids ${pid:-?}"
      echo "::error::주문 실행 검증(VERIFY): 실행 안 됨(exit 2) plan_id=${pid:-?} — 승인만 존재하고 실행 기록이 없습니다 (검증 통과가 아닙니다)"
      ;;
    *)
      order_verify_failed=$((order_verify_failed + 1))
      order_verify_problem_ids="$order_verify_problem_ids ${pid:-?}"
      echo "::error::주문 실행 검증(VERIFY) 실패(exit $rc) plan_id=${pid:-?}"
      ;;
  esac
  return 0
}

# 검증 대상이 없을 때(DRY 미리보기·계획 없음) 상태를 남깁니다.
# job output 은 값이 없으면 "" 이므로, 생략도 명시적으로 기록합니다.
mark_order_verify_skipped() { # $1 = 생략 사유
  echo "::notice::주문 실행 검증(VERIFY) 생략 — $1 (정산 검증은 verify-settlement job 이 별도 수행)"
  echo "order_verify_status=SKIPPED" >> "$GITHUB_OUTPUT"
  echo "order_verify_summary=$1" >> "$GITHUB_OUTPUT"
  return 0
}

# 결과 요약 — 주문 실행 검증과 정산 검증을 **구분해서** 보고합니다.
# 판정은 `order_verify_exit` 에 남기므로 호출 측은 이 값만 확인하면 됩니다
# (FAIL·NOT_EXECUTED·"요청했지만 대상 0건"은 모두 1).
report_order_verify() {
  local summary
  order_verify_exit=0
  order_verify_status=""
  summary=""
  if [[ "$order_verify_targets" -eq 0 ]]; then
    if [[ "$order_verify_required" -eq 1 ]]; then
      # VERIFY 를 요청받았는데 검증한 계획이 없습니다 (APPROVAL_PLAN_ID/APPROVAL_FILE
      # 누락·빈 값). 이걸 "생략(SKIPPED)"으로 남기면 검증을 못 했는데도 통과처럼 보입니다.
      order_verify_status="FAIL"
      summary="검증 대상 없음 — RUN_PHASE=VERIFY 를 요청했지만 수행한 계획이 없습니다 (APPROVAL_PLAN_ID/APPROVAL_FILE 확인 필요)"
      order_verify_exit=1
    else
      order_verify_status="SKIPPED"
      summary="검증 대상 없음 (이 실행은 EXECUTE 가 아니어서 주문 실행 검증 대상이 없습니다)"
    fi
  elif [[ "$order_verify_failed" -gt 0 ]]; then
    order_verify_status="FAIL"
    order_verify_exit=1
  elif [[ "$order_verify_not_executed" -gt 0 ]]; then
    order_verify_status="NOT_EXECUTED"
    order_verify_exit=1
  else
    order_verify_status="PASS"
  fi
  if [[ "$order_verify_targets" -gt 0 ]]; then
    summary="통과 ${order_verify_pass}건 / 실패 ${order_verify_failed}건 / 실행안됨 ${order_verify_not_executed}건"
    if [[ -n "$order_verify_problem_ids" ]]; then
      summary="$summary (문제 plan_id:$order_verify_problem_ids)"
    fi
  fi
  order_verify_summary="$summary"
  echo "::group::[주문 실행 검증(VERIFY) 결과]"
  echo "[주문 실행 검증(VERIFY)] ${order_verify_status} — ${order_verify_summary}"
  echo "[정산 검증] 이 job 이 아니라 별도 job(verify-settlement)이 담당합니다 —"
  echo "             두 결과는 서로를 대신하지 않습니다 (합쳐서 '성공'으로 표시하지 않음)."
  echo "::endgroup::"
  echo "::notice::주문 실행 검증(VERIFY) 결과 ${order_verify_status} — ${order_verify_summary}"
  echo "order_verify_status=$order_verify_status" >> "$GITHUB_OUTPUT"
  echo "order_verify_summary=$order_verify_summary" >> "$GITHUB_OUTPUT"
  return 0
}

# ══ 실행 전 안전 게이트 (봇 실행·브로커 호출·state 변경 전) ══════════════════
# 1) 운영 계좌(real) LIVE 사람 검토 표식 (설명은 이 스텝 위의 주석)
bool_on() {
  case "$(printf '%s' "${1:-}" | tr -d '[:space:]' | tr '[:lower:]' '[:upper:]')" in
    1|TRUE|YES|ON|Y) return 0 ;;
    *) return 1 ;;
  esac
}
broker_mode_norm=$(printf '%s' "${BROKER_MODE:-}" | tr -d '[:space:]' | tr '[:lower:]' '[:upper:]')
live_norm=$(printf '%s' "${TRADE_MODE:-}" | tr -d '[:space:]' | tr '[:lower:]' '[:upper:]')

places_orders=0
if [[ "$live_norm" == "LIVE" ]]; then
  case "$phase" in
    # LIFECYCLE 은 내부에서 APPROVE 까지 자동으로 이어집니다 (EXECUTE 게이트 없음).
    LIFECYCLE) places_orders=1 ;;
    EXECUTE) places_orders=1 ;;
    # PREVIEW + AUTO_EXECUTE 는 봇이 승인·실행까지 연쇄합니다.
    PREVIEW) if bool_on "${AUTO_EXECUTE:-}"; then places_orders=1; fi ;;
  esac
fi

if [[ "$broker_mode_norm" == "REAL" && "$places_orders" -eq 1 ]] && ! bool_on "${REVIEWED:-}"; then
  echo "::error::운영 계좌(real) LIVE 주문 경로에는 사람 검토 표식이 필요합니다 — RUN_PHASE=${phase:-레거시}, TRADE_MODE=$live_norm. dispatch payload 에 \"reviewed\":\"true\" 를 넣어 명시(권장: 저녁 dispatch)하거나, 아침에는 run_phase=PREVIEW 로 계획만 만들고 저녁 run_phase=EXECUTE 로 실행하세요. 봇을 실행하지 않고 중단합니다 (브로커 호출·주문·state 변경 없음)."
  exit 1
fi

# 1-b) 수동 승인 경로의 계획 해시 바인딩 (설명은 이 스텝 위의 주석)
manual_approve=0
case "$phase" in
  APPROVE|EXECUTE) manual_approve=1 ;;
esac
plan_hashes=()
if [[ -n "${REVIEWED_PLAN_HASH:-}" ]]; then
  while IFS= read -r one_hash; do
    one_hash=$(printf '%s' "$one_hash" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
    [[ -z "$one_hash" ]] && continue
    if ! printf '%s' "$one_hash" | grep -Eq '^[0-9a-f]{64}$'; then
      echo "::error::plan_hash 형식이 올바르지 않습니다 (64자리 hex 필요, 입력 앞 12자: ${one_hash:0:12}…) — PREVIEW 로그/plans/*.json 의 plan_hash 를 그대로 넣으세요. 봇을 실행하지 않고 중단합니다."
      exit 1
    fi
    plan_hashes+=("$one_hash")
  done < <(printf '%s\n' "$REVIEWED_PLAN_HASH" | tr ',' '\n')
fi
if [[ "$broker_mode_norm" == "REAL" && "$live_norm" == "LIVE" && "$manual_approve" -eq 1 ]]; then
  if [[ "${#plan_hashes[@]}" -eq 0 ]]; then
    echo "::error::운영 계좌(real) LIVE 수동 승인(RUN_PHASE=$phase)에는 사람이 검토한 plan_hash 가 필요합니다 — dispatch 입력 plan_hash 에 PREVIEW 로그/plans/*.json 의 plan_hash 를 넣으세요 (다중 대상은 쉼표로 같은 개수). reviewed=true 만으로는 무엇을 검토했는지 증명되지 않습니다. 봇을 실행하지 않고 중단합니다 (브로커 호출·주문·state 변경 없음)."
    exit 1
  fi
fi
# LIFECYCLE(완전 자동)에는 바인딩할 사람 검토 값이 없습니다 — 남아 있는 값을
# 그대로 쓰면 의미 없는 불일치로 자동 체인이 실패하므로 비웁니다.
if [[ "$phase" == "LIFECYCLE" && "${#plan_hashes[@]}" -gt 0 ]]; then
  echo "::notice::RUN_PHASE=LIFECYCLE 은 완전 자동 경로라 plan_hash 입력을 사용하지 않습니다 (사람 검토 바인딩 없음). 수동 승인은 run_phase=APPROVE/EXECUTE + plan_hash 로 실행하세요."
  plan_hashes=()
fi

# 2) 주문 대상 세션 판정 + hosted 대기 시간 예산 (설명은 이 스텝 위의 주석)
window_state=""
gate_out=""
gate_value() { printf '%s\n' "$gate_out" | sed -n "s/^$1=//p" | head -n 1; }
if [[ "$live_norm" == "LIVE" && ( "$phase" == "LIFECYCLE" || "$phase" == "EXECUTE" ) ]]; then
  if ! gate_out=$(uv run python ops/session_gate.py); then
    echo "::error::주문 대상 세션을 판정하지 못했습니다 (캘린더/state 파일 오류). 정상 SKIP 으로 처리하지 않고 봇 실행 전에 중단합니다."
    set_outcome NOT_STARTED "세션 게이트 판정 실패"
    exit 1
  fi
  window_state=$(gate_value window)
  wait_seconds=$(gate_value wait_seconds)
  case "$window_state" in
    open | closed) ;;
    *) window_state="" ;;
  esac
  case "$wait_seconds" in
    '' | *[!0-9]*) window_state="" ;;
  esac
  if [[ -z "$window_state" ]]; then
    echo "::error::세션 게이트 출력이 올바르지 않습니다 — 봇 실행 전에 중단합니다."
    set_outcome NOT_STARTED "세션 게이트 출력 오류"
    exit 1
  fi
  echo "[세션 게이트] window=$window_state 대상=$(gate_value session) 직전 마감=$(gate_value settled_session) 정산 가능=$(gate_value settlement_due)"
  echo "[세션 게이트] $(gate_value reason)"
  if [[ "$window_state" == "open" && "${RUNNER_ENVIRONMENT:-}" != "self-hosted" ]]; then
    wait_max="${LIFECYCLE_MAX_WAIT_SECONDS:-14400}"
    case "$wait_max" in
      '' | *[!0-9]*) wait_max=14400 ;;
    esac
    echo "[시간 예산] RUN_PHASE=$phase 프리장 대기 예상=$((wait_seconds / 60))분 (허용 $((wait_max / 60))분, 러너=${RUNNER_ENVIRONMENT:-unknown})"
    if [[ "$wait_seconds" -gt "$wait_max" ]]; then
      echo "::error::RUN_PHASE=$phase 를 지금 시작하면 프리장 개장까지 약 $((wait_seconds / 60))분을 기다립니다 (허용 $((wait_max / 60))분). GitHub hosted 러너는 6시간에서 강제 종료되어 Evidence·검증 단계가 실행되지 않습니다. **저녁(KST 17시 이후) dispatch 로 실행**하거나, 아침에는 run_phase=PREVIEW 로 계획만 만드세요. 봇을 실행하지 않고 중단합니다."
      set_outcome NOT_STARTED "프리장 대기 시간 예산 초과"
      exit 1
    fi
  fi
fi

# 이전 실행의 보류 표식이 state 에 남아 있으면 정상 SKIP 으로 숨기지 않고 실패합니다.
require_no_state_hold() {
  local hold
  hold=$(gate_value state_hold)
  if [[ -n "$hold" ]]; then
    echo "::error::state 에 이전 실행의 보류 표식이 남아 있어 정상 SKIP 으로 처리하지 않습니다 (${hold}). 브로커 이력과 대조해 확인하세요. 봇을 실행하지 않았고 state 는 바꾸지 않았습니다."
    set_outcome NOT_STARTED "보류 상태 잔존: $hold"
    exit 1
  fi
}
# state 를 바꾸지 않았고 정산도 실행하지 않은 **정상 SKIP** (캐시 저장·정산 검증 없음).
finish_normal_skip() { # $1 = 사유
  local reason="$1" w
  w=$(gate_value state_warning)
  [[ -z "$w" ]] || { echo "::warning::$w"; set_out state_warning "$w"; reason+=" (state 확인 필요)"; }
  echo "::notice::정상 SKIP — $reason"
  set_out state_may_change false
  set_out settlement_status SKIPPED
  set_outcome SKIPPED "$reason"
  mark_order_verify_skipped "$reason"
  exit 0
}
# 봇이 휴장일이라 정산까지 건너뛰었는지(DRY·레거시) 확인하는 표식 파일
run_legacy_bot() {
  local marker
  marker=$(mktemp)
  RUN_PHASE= RUN_SKIP_MARKER="$marker" uv run python trading_bot.py
  if [[ -s "$marker" ]]; then
    set_out settlement_status SKIPPED
    set_outcome SKIPPED "$(head -n 1 "$marker")"
    mark_order_verify_skipped "$(head -n 1 "$marker")"
  else
    set_outcome COMPLETED "TRADE_MODE=${TRADE_MODE:-} 미리보기 완료 (주문 없음)"
    mark_order_verify_skipped "TRADE_MODE=${TRADE_MODE:-} (DRY 미리보기 — 승인·실행이 없어 검증 대상 없음)"
  fi
  rm -f "$marker"
}
# ══ 게이트 끝 ══════════════════════════════════════════════════════════════

# ══ NH 인증 임시 저장소 (NH 전용 — 설명: docs/agents/brokers.md 'NH 인증 임시 파일 저장소') ══
# 이 스크립트 실행 하나 = NH LIFECYCLE 하나입니다. SETTLE/PREVIEW/APPROVE/EXECUTE/VERIFY 는 서로 다른
# 프로세스라서, 토큰 발급 POST 상한(LIFECYCLE 전체 2회)을 지키려면 예산·토큰·latch 를 파일로 공유해야 합니다.
#  - 저장소는 `$RUNNER_TEMP/nhplug-auth-<run>-<attempt>-<job>/` (0700, 파일 0600) 이고 **여기서 한 번만** 만듭니다.
#    같은 키로 다시 만들려 하면(재실행·중복 호출) 실패합니다 — 발급 횟수가 되돌려지지 않게 하기 위함입니다.
#  - 봇 프로세스에는 **경로 하나(NHPLUG_AUTH_STORE_DIR)** 만 넘깁니다. 토큰은 env·로그·output 에 나오지 않습니다.
#  - 정상/실패/INT·TERM·HUP 종료 때 지웁니다. SIGKILL·러너 강제 종료는 즉시 삭제를 보장하지 않습니다
#    (러너 임시 디렉터리 정리 + 다음 init 의 stale 정리가 근거; 즉시 삭제로 간주하지 마세요).
#  - NH 가 아니거나 TRADE_MODE=REPAIR 이면 만들지 않고 기존 동작 그대로입니다.
nh_auth_dir=""
nh_auth_lease_fd=""
nh_auth_close() {
  local dir="$nh_auth_dir"
  [[ -n "$dir" ]] || return 0
  nh_auth_dir=""
  # 정상 경로: 안전 삭제 (디렉터리 삭제 성공 시에만 claim 표식 `.init` 도 지움). 실패하면 이름 규칙을 확인한 뒤 직접 지웁니다.
  if ! uv run python ops/nhplug_auth_store.py close "$dir" 2>/dev/null; then
    case "$dir" in
      "${RUNNER_TEMP:-/nonexistent}"/nhplug-auth-*)
        if [[ -d "$dir" && ! -L "$dir" ]]; then
          rm -rf --one-file-system -- "$dir" 2>/dev/null || true
          # 디렉터리가 실제로 사라진 경우에만, 안전한 claim(본인 소유 빈 일반 파일, 심볼릭 링크 아님)을 지웁니다.
          # 삭제 실패면 claim 을 남겨 재초기화를 계속 막습니다(fail-closed).
          if [[ ! -e "$dir" && ! -L "$dir" && -f "$dir.init" && ! -L "$dir.init" && -O "$dir.init" && ! -s "$dir.init" ]]; then
            rm -f -- "$dir.init" 2>/dev/null || true
          fi
        fi ;;
    esac
  fi
}
broker_norm=$(printf '%s' "${BROKER:-}" | tr -d '[:space:]' | tr '[:upper:]' '[:lower:]')
if [[ "$broker_norm" == "nhplug" && "$live_norm" != "REPAIR" ]]; then
  trap 'rc=$?; nh_auth_close; exit $rc' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  nh_auth_fail() {
    echo "::error::NH 인증 임시 저장소를 준비하지 못했습니다 ($1) — 직접 발급으로 우회하지 않고 봇 실행 전에 중단합니다 (브로커 호출·주문·state 변경 없음)."
    set_outcome NOT_STARTED "NH 인증 저장소 준비 실패"
    exit 1
  }
  [[ -z "${NHPLUG_AUTH_STORE_DIR:-}" ]] || nh_auth_fail "NHPLUG_AUTH_STORE_DIR 가 이미 설정됨(재초기화 금지)"
  [[ -n "${RUNNER_TEMP:-}" ]] || nh_auth_fail "RUNNER_TEMP 없음"
  command -v flock >/dev/null 2>&1 || nh_auth_fail "flock 없음"
  if [[ -n "${GITHUB_RUN_ID:-}" ]]; then
    nh_auth_key="${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT:-0}-${GITHUB_JOB:-job}"
  else
    nh_auth_key="${RUN_ID:-}-${RETRY_NUM:-0}"
  fi
  nh_auth_dir=$(uv run python ops/nhplug_auth_store.py init --base "$RUNNER_TEMP" --key "$nh_auth_key") \
    || { nh_auth_dir=""; nh_auth_fail "init 실패"; }
  # lease: 이 셸(과 자식)이 살아 있는 동안 flock 을 쥐어, 다른 실행의 stale 정리가 지우지 못하게 합니다.
  exec {nh_auth_lease_fd}<"$nh_auth_dir/lease" || nh_auth_fail "lease 열기 실패"
  flock -n "$nh_auth_lease_fd" || nh_auth_fail "lease 잠금 실패"
  export NHPLUG_AUTH_STORE_DIR="$nh_auth_dir"
  echo "[NH 인증] lifecycle 임시 저장소 준비 완료 (토큰 발급 POST 상한 2회, 경로 비공개)"
fi

# ── 단일 단계 / 레거시 실행 ───────────────────────────────────
# RUN_PHASE 가 비어 있으면 레거시 통합 실행입니다 (DRY 미리보기 전용 — LIVE 는 봇이 차단).
# 단일 단계(APPROVE/EXECUTE/VERIFY)는 대상이 여러 개면 쉼표로 구분해 순서대로 실행합니다.
if [[ "$phase" != "LIFECYCLE" ]]; then
  refs=""
  case "$phase" in
    APPROVE) refs="${PLAN_ID:-}" ;;
    EXECUTE|VERIFY) refs="${APPROVAL_PLAN_ID:-}" ;;
  esac
  if [[ "$phase" == "VERIFY" ]]; then
    # 검증을 명시적으로 요청했습니다 — 대상이 0건이면 "생략"이 아니라 실패로 기록합니다.
    order_verify_required=1
  fi
  # 검토 해시 개수는 대상 개수와 같아야 합니다 (VERIFY 는 주문이 없어 제외).
  if [[ "$phase" != "VERIFY" && "${#plan_hashes[@]}" -gt 0 ]]; then
    ref_count=0
    while IFS= read -r one; do
      [[ -n "$(printf '%s' "$one" | tr -d '[:space:]')" ]] && ref_count=$((ref_count + 1))
    done < <(printf '%s\n' "$refs" | tr ',' '\n')
    if [[ "$ref_count" -ne "${#plan_hashes[@]}" ]]; then
      echo "::error::plan_hash 개수(${#plan_hashes[@]})가 승인 대상 개수($ref_count)와 다릅니다 — 대상과 같은 순서로 쉼표 구분해 넘기세요. 봇을 실행하지 않고 중단합니다 (브로커 호출·주문·state 변경 없음)."
      exit 1
    fi
  fi
  # 주문 창이 닫힌 EXECUTE 도 봇을 실행합니다 — 승인 파일 존재·재사용·검토 해시는
  # 봇이 확인해야 하며, 통과한 대상만 SKIP 표식을 남깁니다 (주문·state 저장 없음).
  skip_marker=""
  if [[ "$phase" == "EXECUTE" && "$window_state" == "closed" ]]; then
    require_no_state_hold
    skip_marker=$(mktemp)
    export RUN_SKIP_MARKER="$skip_marker"
  fi
  if [[ -z "$phase" ]]; then
    mark_state_may_change
    run_legacy_bot
    exit 0
  fi
  mark_state_may_change
  case "$phase" in
    SETTLE) set_out settlement_status ATTEMPTED ;;
    EXECUTE) set_outcome PARTIAL_FAILURE "EXECUTE 단계 실패 (주문 접수 여부는 VERIFY·로그 확인)" ;;
  esac
  failed=0
  if [[ "$refs" == *,* ]]; then
    idx=0
    while IFS= read -r one <&3; do
      one=$(printf '%s' "$one" | tr -d '[:space:]')
      [[ -z "$one" ]] && continue
      # 대상과 같은 순서의 사람 검토 해시를 그대로 봇에 넘깁니다.
      one_hash=""
      if [[ "$phase" != "VERIFY" ]]; then
        one_hash="${plan_hashes[$idx]:-}"
      fi
      echo "[RUN_PHASE=$phase] 대상=$one (검토 plan_hash=${one_hash:0:12}${one_hash:+…})"
      if [[ "$phase" == "APPROVE" ]]; then
        REVIEWED_PLAN_HASH="$one_hash" PLAN_ID="$one" uv run python trading_bot.py || failed=$((failed + 1))
      elif [[ "$phase" == "EXECUTE" ]]; then
        REVIEWED_PLAN_HASH="$one_hash" APPROVAL_PLAN_ID="$one" uv run python trading_bot.py || failed=$((failed + 1))
      elif [[ "$phase" == "VERIFY" ]]; then
        # VERIFY 는 종료코드(0=통과 / 1=실패 / 2=승인만·실행 안 됨)를 **집계**해야
        # 하므로 run_order_verify 를 씁니다. `|| failed=...` 로 뭉개면
        # "실행 안 됨"과 "검증 실패"를 구분해 보고할 수 없습니다.
        run_order_verify "$one"
      else
        APPROVAL_PLAN_ID="$one" uv run python trading_bot.py || failed=$((failed + 1))
      fi
      idx=$((idx + 1))
    done 3< <(printf '%s\n' "$refs" | tr ',' '\n')
  elif [[ "$phase" == "EXECUTE" ]]; then
    # EXECUTE 는 실패해도 아래 주문 실행 검증(VERIFY)을 실행해 결과를 남깁니다
    # (실패 원인과 "실행이 검증됐는지"는 다른 정보이므로 뭉개지 않습니다).
    REVIEWED_PLAN_HASH="${plan_hashes[0]:-}" uv run python trading_bot.py || failed=$((failed + 1))
  elif [[ "$phase" == "VERIFY" ]]; then
    # VERIFY 는 주문이 없어 검토 해시를 쓰지 않습니다.
    # `set -e` 로 스크립트를 죽이면 **상태 기록 전에** 종료되어 job output 이 빈 값이
    # 되므로(downstream 은 "미완료"인지 "실패"인지 알 수 없음), run_order_verify 로
    # 종료코드를 집계한 뒤 아래에서 결과를 기록하고 종료합니다.
    run_order_verify "$(printf '%s' "$refs" | tr -d '[:space:]')"
  else
    REVIEWED_PLAN_HASH="${plan_hashes[0]:-}" uv run python trading_bot.py
  fi
  # VERIFY 는 실패해도 **상태를 먼저 기록**한 뒤 종료합니다 — 기록 전에 exit 하면
  # downstream(verify-settlement 표시)이 빈 값만 보게 됩니다.
  if [[ "$failed" -ne 0 && "$phase" != "EXECUTE" && "$phase" != "VERIFY" ]]; then
    echo "::error::RUN_PHASE=$phase 실패 ${failed}건"
    exit 1
  fi

  # 닫힌 창에서 **모든 대상**이 검증을 통과해 SKIP 했으면 정상 SKIP 입니다.
  if [[ -n "$skip_marker" && "$failed" -eq 0 ]]; then
    ref_total=$(printf '%s\n' "$refs" | tr ',' '\n' | grep -c '[^[:space:]]' || true)
    skip_total=$(grep -c . "$skip_marker" || true)
    if [[ "$ref_total" -gt 0 && "$skip_total" -eq "$ref_total" ]]; then
      finish_normal_skip "$(gate_value reason) (RUN_PHASE=EXECUTE — 주문 미실행)"
    fi
  fi

  # EXECUTE 단독 실행도 끝나면 주문 실행 검증(RUN_PHASE=VERIFY)을 자동 수행합니다.
  # 같은 job·같은 작업 디렉터리라 승인 파일·정산 근거가 그대로 있습니다.
  if [[ "$phase" == "EXECUTE" ]]; then
    echo "::group::[RUN_PHASE=EXECUTE → 주문 실행 검증(VERIFY)]"
    if [[ "$refs" == *,* ]]; then
      while IFS= read -r one <&3; do
        one=$(printf '%s' "$one" | tr -d '[:space:]')
        [[ -z "$one" ]] && continue
        run_order_verify "$one"
      done 3< <(printf '%s\n' "$refs" | tr ',' '\n')
    else
      run_order_verify "$(printf '%s' "$refs" | tr -d '[:space:]')"
    fi
    echo "::endgroup::"
    report_order_verify
    if [[ "$order_verify_exit" -ne 0 ]]; then
      failed=$((failed + 1))
    fi
  elif [[ "$phase" == "VERIFY" ]]; then
    # 단독 VERIFY 결과 기록 (설명은 이 스텝 위의 주석)
    report_order_verify
    if [[ "$order_verify_exit" -ne 0 ]]; then
      echo "::error::RUN_PHASE=VERIFY 실패 — 주문 실행 검증 결과 ${order_verify_status} (${order_verify_summary})"
      exit 1
    fi
  else
    mark_order_verify_skipped "RUN_PHASE=$phase 단독 실행 (EXECUTE 가 아니므로 주문 실행 검증 대상 없음)"
  fi

  if [[ "$failed" -ne 0 ]]; then
    echo "::error::RUN_PHASE=$phase 실패 ${failed}건"
    exit 1
  fi
  case "$phase" in
    SETTLE) set_outcome SETTLE_ONLY "RUN_PHASE=SETTLE 정산 완료" ;;
    EXECUTE) set_outcome ORDERS_EXECUTED "RUN_PHASE=EXECUTE 실행·주문 실행 검증 통과" ;;
    *) set_outcome COMPLETED "RUN_PHASE=$phase 완료" ;;
  esac
  exit 0
fi

# ── LIFECYCLE: SETTLE → PREVIEW → APPROVE → EXECUTE → VERIFY (설명은 이 스텝 위의 주석) ──
if [[ "${TRADE_MODE:-}" != "LIVE" ]]; then
  echo "::notice::RUN_PHASE=LIFECYCLE + TRADE_MODE=${TRADE_MODE:-} → DRY 미리보기만 실행합니다 (APPROVE/EXECUTE/VERIFY 는 LIVE 전용)"
  mark_state_may_change
  run_legacy_bot
  exit 0
fi

# 주문 창이 닫힘(휴장/마감 후): 주문 단계는 정상 SKIP. 정산이 가능하면 SETTLE 만 실행합니다.
if [[ "$window_state" == "closed" ]]; then
  closed_reason=$(gate_value reason)
  settled_session=$(gate_value settled_session)
  if [[ "$(gate_value settlement_due)" != "true" ]]; then
    require_no_state_hold
    finish_normal_skip "$closed_reason; 직전 세션 ${settled_session} 은 애프터아워 종료 전이라 다음 실행에서 정산합니다"
  fi
  mark_state_may_change
  set_out settlement_status ATTEMPTED
  echo "::group::[LIFECYCLE 1/5] SETTLE (주문 SKIP: $closed_reason)"
  RUN_PHASE=SETTLE uv run python trading_bot.py
  echo "::endgroup::"
  echo "::notice::주문 SKIP — $closed_reason (SETTLE 만 실행, 직전 마감 세션 ${settled_session})"
  mark_order_verify_skipped "$closed_reason (주문 미실행)"
  set_outcome SETTLE_ONLY "$closed_reason — 정산(${settled_session})만 실행, 주문 없음"
  exit 0
fi

mkdir -p "$PLAN_DIR_DEFAULT" "$APPROVALS_DIR_DEFAULT"
# self-hosted runner 작업 디렉터리 재사용에 대비해, PREVIEW 전후 계획 파일 목록을
# 비교해 **이번 실행이 만든 계획**만 APPROVE 대상으로 삼습니다.
plans_before=$(mktemp)
ls -1 "$PLAN_DIR_DEFAULT" 2>/dev/null | sort > "$plans_before"

mark_state_may_change
set_out settlement_status ATTEMPTED
echo "::group::[LIFECYCLE 1/5] SETTLE"
RUN_PHASE=SETTLE uv run python trading_bot.py
echo "::endgroup::"
# 이 뒤의 실패는 정산이 끝난 상태의 실패입니다 (주문이 일부 접수됐을 수 있음).
set_outcome PARTIAL_FAILURE "SETTLE 이후 단계 실패 (주문 접수 여부는 VERIFY·로그 확인)"

echo "::group::[LIFECYCLE 2/5] PREVIEW"
# AUTO_EXECUTE 는 이 경로에서 쓰지 않습니다 (승인·실행은 아래 단계가 담당).
RUN_PHASE=PREVIEW AUTO_EXECUTE=false uv run python trading_bot.py
echo "::endgroup::"

plans_after=$(mktemp)
ls -1 "$PLAN_DIR_DEFAULT" 2>/dev/null | sort > "$plans_after"
new_plans=$(mktemp)
comm -13 "$plans_before" "$plans_after" > "$new_plans" || true
if [[ ! -s "$new_plans" ]]; then
  echo "::notice::PREVIEW 가 새 계획을 만들지 않았습니다 (이번 세션 주문 없음) — APPROVE/EXECUTE/VERIFY 생략"
  mark_order_verify_skipped "PREVIEW 가 새 계획을 만들지 않음 (이번 세션 주문 없음)"
  set_outcome SETTLE_ONLY "PREVIEW 가 새 계획을 만들지 않음 (이번 세션 주문 없음)"
  exit 0
fi

# 계획 파일에서 plan_id 를 읽는 도우미 (jq 의존 없이 uv 파이썬 사용)
plan_id_reader=$(mktemp)
cat > "$plan_id_reader" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as fh:
    print(json.load(fh).get("plan_id", ""))
PY

echo "::group::[LIFECYCLE 3/5] APPROVE"
approved=$(mktemp)
approve_failed=0
while IFS= read -r plan_file <&3; do
  [[ -z "$plan_file" ]] && continue
  plan_id=$(uv run python "$plan_id_reader" "$PLAN_DIR_DEFAULT/$plan_file")
  if [[ -z "$plan_id" ]]; then
    echo "::error::계획 파일에서 plan_id 를 읽지 못했습니다: $plan_file"
    approve_failed=$((approve_failed + 1))
    continue
  fi
  echo "[APPROVE] plan_id=$plan_id (file=$plan_file)"
  # LIFECYCLE 은 완전 자동 경로입니다 — 사람 검토 해시 바인딩을 쓰지 않으므로
  # env 의 REVIEWED_PLAN_HASH 를 비웁니다 (자동 체인이 불일치로 막히지 않게).
  if REVIEWED_PLAN_HASH= RUN_PHASE=APPROVE PLAN_ID="$plan_id" uv run python trading_bot.py; then
    if [[ -f "$APPROVALS_DIR_DEFAULT/$plan_id.json" ]]; then
      printf '%s\n' "$plan_id" >> "$approved"
    else
      echo "::notice::$plan_id 는 승인 파일이 만들어지지 않았습니다 (주문 0건) — EXECUTE 제외"
    fi
  else
    echo "::error::$plan_id APPROVE 실패 — EXECUTE 에서 제외합니다"
    approve_failed=$((approve_failed + 1))
  fi
done 3< "$new_plans"
echo "::endgroup::"

echo "::group::[LIFECYCLE 4/5] EXECUTE"
execute_failed=0
if [[ ! -s "$approved" ]]; then
  echo "::notice::승인된 계획이 없어 EXECUTE 를 생략합니다"
else
  while IFS= read -r plan_id <&3; do
    [[ -z "$plan_id" ]] && continue
    echo "[EXECUTE] approval_plan_id=$plan_id"
    if ! REVIEWED_PLAN_HASH= RUN_PHASE=EXECUTE APPROVAL_PLAN_ID="$plan_id" uv run python trading_bot.py; then
      echo "::error::$plan_id EXECUTE 실패 — 다음 종목은 계속 진행합니다"
      execute_failed=$((execute_failed + 1))
    fi
  done 3< "$approved"
fi
echo "::endgroup::"

# ── 5/5: 주문 실행 검증 (설명은 이 스텝 위의 주석)
echo "::group::[LIFECYCLE 5/5] VERIFY (주문 실행 검증)"
if [[ ! -s "$approved" ]]; then
  echo "::notice::승인된 계획이 없어 주문 실행 검증(VERIFY)을 생략합니다"
else
  while IFS= read -r plan_id <&3; do
    [[ -z "$plan_id" ]] && continue
    run_order_verify "$plan_id"
  done 3< "$approved"
fi
echo "::endgroup::"

approved_count=$(grep -c . "$approved" || true)
rm -f "$plans_before" "$plans_after" "$new_plans" "$plan_id_reader" "$approved"

# 주문 실행 검증 결과를 정산 검증과 구분해 보고합니다 (job output 포함).
report_order_verify

if [[ "$approve_failed" -ne 0 || "$execute_failed" -ne 0 \
      || "$order_verify_exit" -ne 0 ]]; then
  echo "::error::라이프사이클 실패 — APPROVE ${approve_failed}건, EXECUTE ${execute_failed}건, 주문 실행 검증(VERIFY) 실패 ${order_verify_failed}건 / 실행안됨 ${order_verify_not_executed}건 (정산 검증은 별도 job 이며 이 결과와 합치지 않습니다)"
  set_outcome PARTIAL_FAILURE "APPROVE ${approve_failed}건 / EXECUTE ${execute_failed}건 / 주문 검증 실패 ${order_verify_failed}건 · 실행안됨 ${order_verify_not_executed}건"
  exit 1
fi
if [[ "$approved_count" -eq 0 ]]; then
  set_outcome SETTLE_ONLY "승인된 계획 없음 (주문 없음)"
else
  set_outcome ORDERS_EXECUTED "승인 계획 ${approved_count}건 실행·주문 실행 검증 통과"
fi
