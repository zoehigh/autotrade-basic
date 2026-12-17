"""
무인 실행 결과 전용 검증 도구 (read-only — 주문/상태 변경 없음).

    python ops/verify_run.py [YYYYMMDD]

검사 항목
  1) 해당 날짜의 실행 로그 — 모드, exit code, 실행 결과 집계
  2) 브로커 — 실제로 접수된 주문 (수량·가격), 체결
  3) state — T / 순투입 / 보유 / fence
  4) 정합성 — 매도 합계 = 보유량, 매수 가격 중복 없음, 주문 수 일치
"""
import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

APP_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_DIR / "src"))
os.chdir(APP_DIR)

from broker.meritz.adapter import MeritzBroker  # noqa: E402
from state import load_state  # noqa: E402
from state_path import require_state_file  # noqa: E402
import account_namespace  # noqa: E402

KST = ZoneInfo("Asia/Seoul")
problems: list[str] = []
notes: list[str] = []


def problem(msg):
    problems.append(msg)
    print(f"  [!! ] {msg}")


def note(msg):
    notes.append(msg)
    print(f"  [참고] {msg}")


def ok(msg):
    print(f"  [OK ] {msg}")


# 정산 근거 파일명: settlement-{symbol}-{UTC초}[-N].json
# (src/pipeline.py `_write_settlement_evidence` / `_unique_evidence_path` — 같은 초면 -2, -3 …)
_EVIDENCE_NAME_RE = re.compile(
    r"^settlement-(?P<symbol>.+?)-(?P<stamp>\d{8}T\d{6}Z)(?:-(?P<index>\d+))?\.json$"
)
# 확정 근거 scope — src/pipeline.py `_is_authoritative_evidence` 와 같아야 합니다.
_AUTHORITATIVE_SCOPES = ("", "settlement_summary")


def _evidence_entry(path):
    """근거 파일 1개를 읽어 선택에 필요한 정보를 돌려줍니다.

    읽기 실패·손상 파일도 **항목으로 남깁니다** — 목록에서 빼면 최신 파일이 손상됐을 때
    이전 파일이 조용히 최신으로 취급됩니다. 파일명 순서(`order`)는 문자열 정렬이 아니라
    (기록 시각, 순번)입니다: 문자열 정렬은 `…Z-2.json` 을 `…Z.json` 앞에 둡니다.
    """
    match = _EVIDENCE_NAME_RE.match(path.name)
    entry = {
        "path": path,
        "name_symbol": match.group("symbol").upper() if match else "",
        "symbol": "",
        "order": (
            (match.group("stamp"), int(match.group("index") or 1)) if match else None
        ),
        "data": None,
        "error": "",
    }
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        entry["error"] = f"파싱 실패 — {error}"
        return entry
    if not isinstance(data, dict):
        entry["error"] = "정산 근거 형식 오류 (dict 아님)"
        return entry
    entry["data"] = data
    symbol = str(data.get("symbol") or "").upper()
    if not symbol:
        entry["error"] = "정산 근거에 symbol 필드가 없습니다"
    elif entry["name_symbol"] and symbol != entry["name_symbol"]:
        entry["error"] = (
            f"파일명 종목({entry['name_symbol']})과 근거 symbol({symbol}) 불일치"
        )
    else:
        entry["symbol"] = symbol
    return entry


def _latest_evidence_entry(entries):
    """같은 종목의 근거 중 **가장 나중에 기록된** 항목을 돌려줍니다.

    Returns:
        tuple: (entry 또는 None, 식별 불가 사유)
    """
    if len(entries) == 1:
        return entries[0], ""
    unordered = sorted(e["path"].name for e in entries if e["order"] is None)
    if unordered:
        return None, "파일명으로 기록 순서를 알 수 없습니다: " + ", ".join(unordered)
    newest = max(e["order"] for e in entries)
    latest = [e for e in entries if e["order"] == newest]
    if len(latest) != 1:
        names = ", ".join(sorted(e["path"].name for e in latest))
        return None, f"최신 순번이 겹칩니다: {names}"
    return latest[0], ""


def _evidence_authority_problems(evidence, mode):
    """선택된 최신 근거가 정산 **확정** 근거인지 검사합니다."""
    found = []
    scope = str(evidence.get("scope") or "").strip()
    if scope not in _AUTHORITATIVE_SCOPES:
        found.append(
            f"최신 근거가 확정 요약 근거가 아닙니다 (scope={scope}) — "
            "이전 근거로 대체하지 않습니다"
        )
    # DRY 는 state 를 저장하지 않으므로 committed 가 False 인 것이 정상입니다.
    if str(mode or "").upper() == "LIVE" and evidence.get("committed") is not True:
        found.append(
            "최신 근거가 확정(committed)되지 않았습니다 — 이전 근거로 대체하지 않습니다"
        )
    return found


def _load_settlement_evidence(symbol, run_id, *, mode="LIVE"):
    """
    **검증 대상 실행의** 최신 확정 정산 근거를 읽습니다 (없으면 None).

    가장 최신 파일을 무조건 쓰면 다른 실행(예: 이후 DRY)의 근거로 잘못 검증할 수 있으므로
    실행 식별자(run_id)가 정확히 일치하는 파일 중에서 고릅니다. 그 최신 파일이 확정
    근거가 아니거나, 그보다 나중에(또는 순서를 알 수 없게) 기록된 식별 불가 파일이
    있으면 이전 근거로 물러서지 않고 사유를 기록한 뒤 None 을 돌려줍니다.
    """
    if not run_id:
        return None
    entries = [
        _evidence_entry(path)
        for path in Path(".").glob(f"settlement-{symbol}-*.json")
    ]
    own, unidentified = [], []
    for entry in entries:
        entry_run_id = str((entry["data"] or {}).get("run_id") or "")
        if entry["error"] or not entry_run_id:
            unidentified.append(entry)
        elif entry_run_id == run_id:
            own.append(entry)

    latest, reason = _latest_evidence_entry(own) if own else (None, "")
    if latest is not None:
        suspects = sorted(
            e["path"].name
            for e in unidentified
            if e["order"] is None
            or latest["order"] is None
            or e["order"] >= latest["order"]
        )
        if suspects:
            reason = "더 최신일 수 있는 손상·식별 불가 근거가 있습니다: " + ", ".join(suspects)
        else:
            reason = " / ".join(_evidence_authority_problems(latest["data"], mode))
    elif unidentified:
        reason = "손상·식별 불가 근거만 있습니다: " + ", ".join(
            sorted(e["path"].name for e in unidentified)
        )
    if reason:
        problem(f"{symbol} 정산 근거를 사용할 수 없습니다 — {reason}")
        return None
    return latest["data"] if latest else None


def _classify_sell_ratio(ratio: float) -> float:
    """정산 로직과 같은 분류 규칙 (독립 구현)."""
    if ratio >= 1.0:
        return 0.0
    if ratio >= 0.5:
        return 0.25
    return 0.75


def _ledger_entries(ledger):
    """원장 항목을 seq 순서로 반환합니다 (형식 오류는 호출부에서 검사)."""
    entries = (ledger or {}).get("entries") or []
    return sorted(entries, key=lambda e: int(e.get("seq", 0) or 0))


def _replay_ledger(ledger, default_start=None):
    """
    순서 원장을 **독립적으로** 재생합니다 (정산 헬퍼 미사용).

    - sell: T *= factor
    - buy/adjust/reverse_*: T += delta
    """
    entries = _ledger_entries(ledger)
    if ledger and "start_T" in ledger:
        t_value = float(ledger.get("start_T") or 0.0)
    else:
        t_value = float(default_start or 0.0)
    for entry in entries:
        kind = entry.get("kind")
        if kind == "sell":
            t_value *= float(entry.get("factor", 1.0) or 0.0)
        elif kind in ("buy", "adjust", "reverse_sell", "reverse_buy"):
            t_value += float(entry.get("delta", 0.0) or 0.0)
    return t_value


def _as_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def _as_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return int(default)


def _parse_qty_marker(meta):
    """`processed_filled_qty` 마커를 엄격히 판정합니다 (state.py 와 **독립 구현**).

    검증기는 정산 코드를 재사용하지 않습니다 (같은 오류를 그대로 통과시키지 않기 위해).
    - 키 누락·None·bool·파싱 불가·음수·소수(float) 는 무효입니다.
    - 명시적이고 유효한 0 이상 정수만 유효 마커로 인정합니다.

    Returns:
        tuple: (유효 여부, 반영 수량 — 무효면 0)
    """
    if not isinstance(meta, dict) or "processed_filled_qty" not in meta:
        return False, 0
    raw = meta.get("processed_filled_qty")
    if raw is None or isinstance(raw, bool):
        return False, 0
    try:
        if isinstance(raw, float) and not raw.is_integer():
            # 0.5 를 0 으로 절삭하면 "미반영"으로 오인되어 이중 가산됩니다.
            return False, 0
        value = int(raw)
    except (TypeError, ValueError, OverflowError):
        return False, 0
    if value < 0:
        return False, 0
    return True, value


def _pending_marker_odnos(evidence):
    """마커 누락·무효로 **정산이 보류된** 주문번호 목록을 읽습니다."""
    raw = (evidence or {}).get("pending_marker_odnos") or []
    if isinstance(raw, (str, bytes)):
        raw = [raw]
    result = []
    for value in raw:
        if value is None:
            continue
        odno = str(value)
        if odno and odno not in result:
            result.append(odno)
    return result


def _adjustment_is_explicit(entry):
    """T-only 복구처럼 근거가 기록된 adjust 인지 확인합니다."""
    target = entry.get("target_T", entry.get("target"))
    before = entry.get("before_T", entry.get("before", entry.get("replay_T")))
    return (
        str(entry.get("kind")) == "adjust"
        and bool(entry.get("source") or entry.get("type") or entry.get("reason"))
        and target is not None
        and before is not None
        and bool(entry.get("applied_at") or entry.get("at") or entry.get("timestamp"))
    )


def _fill_after_watermark(fill, evidence):
    watermark = str(evidence.get("watermark_before") or "")
    if not watermark:
        return True
    ts = str(fill.get("ts") or "")
    if not ts:
        return True
    if ts > watermark:
        return True
    if ts < watermark:
        return False
    odno = str(fill.get("odno") or "")
    last_ordno = str(evidence.get("last_processed_ordno_before") or "")
    if not last_ordno:
        return True
    try:
        return int(odno) > int(last_ordno)
    except (TypeError, ValueError):
        return odno > last_ordno


def _verifier_side(value):
    """브로커 표기(BUY/SELL/매수/매도)를 검증기 내부 표기로 정규화합니다."""
    text = str(value or "").strip().upper()
    if text in ("BUY", "매수", "B"):
        return "매수"
    if text in ("SELL", "매도", "S"):
        return "매도"
    return ""


def _verifier_meta_session(meta):
    """등록 메타의 제출 미국 세션(YYYYMMDD)을 독립 계산합니다 (state.py 와 별도 구현).

    `submitted_session`(미국 영업일)을 우선하고, 없으면 KST `submitted_at`
    (YYYYMMDDHHMMSS)을 ET로 환산합니다. 둘 다 없으면 None.
    """
    if not isinstance(meta, dict):
        return None
    # 적용 주문 근거(_settlement_deltas)에는 ord_dt 가 담겨 있습니다.
    # 등록 메타의 submitted_session 보다 주문 자신의 원본 날짜를 우선해
    # 번호 재사용 시 인스턴스를 확정합니다 (구버전 메타는 submitted_session 사용).
    ord_dt = str(meta.get("ord_dt") or "")
    if len(ord_dt) == 8 and ord_dt.isdigit():
        if meta.get("_ord_dt_is_kst_date"):
            ord_tmd = str(meta.get("ord_tmd") or "")
            if ord_tmd:
                try:
                    kst_dt = datetime.strptime(
                        ord_dt + ord_tmd.zfill(6), "%Y%m%d%H%M%S"
                    ).replace(tzinfo=KST)
                    return kst_dt.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d")
                except ValueError:
                    pass
            return None
        return ord_dt
    session = str(meta.get("submitted_session") or "").replace("-", "")
    if len(session) == 8 and session.isdigit():
        return session
    text = str(meta.get("submitted_at") or "")
    if len(text) >= 14 and text[:14].isdigit():
        try:
            kst_dt = datetime.strptime(text[:14], "%Y%m%d%H%M%S").replace(tzinfo=KST)
            return kst_dt.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d")
        except ValueError:
            return None
    return None


def _verifier_fill_session(fill):
    """이력 행의 미국 세션(YYYYMMDD)을 독립 계산합니다.

    - `ord_dt`(브로커 원본)가 있으면 이를 우선합니다. KIS/LS/키움/NHPlug 는
      미국 영업일이고, 메리츠/TOSS(`_ord_dt_is_kst_date`)는 KST 날짜이므로
      `ord_tmd` 로 ET 세션을 환산합니다 (시각 없으면 확정 불가 None).
    - 구버전 Evidence 처럼 `ord_dt` 가 없으면 `ts` 날짜로 폴백합니다
      (호환용 `ord_datetime_utc` 는 세션보다 하루 앞설 수 있어 마지막 수단).
    """
    if not isinstance(fill, dict):
        return None
    # 브로커 원본 날짜를 우선합니다. `ts`(= ord_datetime_utc)는 상태 호환상
    # ord_dt 를 KST 로 해석한 값이라 KIS/LS/키움 새벽 주문에서는 미국 세션보다
    # 하루 앞설 수 있습니다 (docs/agents/brokers.md). ord_dt 가 있는 근거에서는
    # 절대 ts 날짜로 세션을 추정하지 않습니다.
    ord_dt = str(fill.get("ord_dt") or "")
    if len(ord_dt) == 8 and ord_dt.isdigit():
        if fill.get("_ord_dt_is_kst_date"):
            ord_tmd = str(fill.get("ord_tmd") or "")
            if ord_tmd:
                try:
                    kst_dt = datetime.strptime(
                        ord_dt + ord_tmd.zfill(6), "%Y%m%d%H%M%S"
                    ).replace(tzinfo=KST)
                    return kst_dt.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d")
                except ValueError:
                    pass
            return None
        return ord_dt
    ts = str(fill.get("ts") or "")
    if len(ts) >= 10 and ts[4:5] == "-" and ts[7:8] == "-":
        return ts[:10].replace("-", "")
    return None


def _order_instance_matches(fill, meta):
    """같은 주문번호의 이력 행과 메타가 **같은 주문 인스턴스**인지 판정합니다.

    Returns:
        True: 같은 인스턴스 / False: 다른 인스턴스(마커 차용 금지) /
        None: 식별 근거 부족(기존 동작 유지)
    """
    if not isinstance(fill, dict) or not isinstance(meta, dict):
        return None
    fill_side = _verifier_side(fill.get("side") or meta.get("side"))
    meta_side = _verifier_side(meta.get("side"))
    if fill_side and meta_side and fill_side != meta_side:
        return False
    fill_session = _verifier_fill_session(fill)
    meta_session = _verifier_meta_session(meta)
    if fill_session and meta_session:
        if fill_session == meta_session:
            return True
        # 구버전 Evidence 는 `_ord_dt_is_kst_date` 가 없습니다. 메리츠/TOSS 처럼
        # ord_dt 가 KST 날짜인 행은 메타의 KST 제출일과 ord_dt 가 같고, ord_tmd 로
        # 환산한 ET 세션이 메타 세션과 일치하면 같은 인스턴스로 인정합니다.
        ord_dt = str(fill.get("ord_dt") or "")
        ord_tmd = str(fill.get("ord_tmd") or "")
        meta_kst = str(meta.get("submitted_at") or "")[:8]
        if len(ord_dt) == 8 and ord_dt.isdigit() and ord_tmd and ord_dt == meta_kst:
            try:
                kst_dt = datetime.strptime(
                    ord_dt + ord_tmd.zfill(6), "%Y%m%d%H%M%S"
                ).replace(tzinfo=KST)
                if (
                    kst_dt.astimezone(ZoneInfo("America/New_York")).strftime("%Y%m%d")
                    == meta_session
                ):
                    return True
            except ValueError:
                pass
        return False
    return None


def _delta_identity_problems(order, fill):
    """적용 delta의 명시적 식별 정보를 원시 체결과 독립 대조합니다.

    정산 처리기가 기록한 주문 행의 세션·원본 날짜·시각·날짜 컨벤션이
    검증기가 보는 원시 체결과 다르면 다른 주문을 적용한 것입니다.
    식별 정보가 없는 구버전 delta는 여기서 판정하지 않습니다.
    """
    if not isinstance(order, dict) or not isinstance(fill, dict):
        return []
    problems = []
    for key in ("ord_dt", "ord_tmd", "ord_datetime_utc"):
        expected = str(order.get(key) or "")
        if not expected:
            continue
        actual = str(fill.get(key) or "")
        if key == "ord_datetime_utc" and not actual:
            actual = str(fill.get("ts") or "")
        if not actual:
            # 구버전 Evidence 의 fills 에는 원본 날짜가 없습니다. 대조 근거가
            # 없으면 여기서 판정하지 않고 인스턴스 확정 경로에 맡깁니다.
            continue
        if key == "ord_dt":
            expected = expected.replace("-", "")[:8]
            actual = actual.replace("-", "")[:8]
        if expected != actual:
            problems.append(
                f"적용 주문의 {key} 가 원시 체결과 다릅니다 "
                f"(기록 {expected!r} vs 이력 {actual!r})"
            )
    if (
        "_ord_dt_is_kst_date" in order
        and bool(order.get("_ord_dt_is_kst_date"))
        != bool(fill.get("_ord_dt_is_kst_date"))
    ):
        problems.append("적용 주문의 날짜 컨벤션(_ord_dt_is_kst_date)이 원시 체결과 다릅니다")
    return problems


def _instance_key(odno, side, session):
    """주문 인스턴스 집계 키 — (주문번호, 방향, 미국 세션)."""
    return (str(odno), _verifier_side(side), str(session or ""))


def _fill_index_by_odno(fills):
    """주문번호 → 이력 행 목록 (같은 번호 재사용을 보존합니다)."""
    index = {}
    for fill in fills or []:
        if not isinstance(fill, dict):
            continue
        index.setdefault(str(fill.get("odno") or ""), []).append(fill)
    return index


def _match_fill_for_meta(odno, meta, fill_index):
    """메타가 가리키는 주문 인스턴스의 이력 행을 찾습니다.

    같은 인스턴스의 부분체결이 여러 행이면 누적 체결이 가장 큰 행을 씁니다.
    식별 근거가 없으면(None) 기존 last-wins 로 되돌려 하위 호환을 유지하고,
    명시적으로 다른 인스턴스만 있으면 None 을 반환해 마커 차용을 막습니다.
    """
    candidates = (fill_index or {}).get(str(odno)) or []
    if not candidates:
        return None
    results = [_order_instance_matches(fill, meta) for fill in candidates]
    matched = [fill for fill, result in zip(candidates, results) if result is True]
    if matched:
        return max(
            matched,
            key=lambda fill: (_as_int(fill.get("qty")), _as_float(fill.get("amount"))),
        )
    # 단일 후보이고 식별 근거가 없으면 다른 인스턴스와 혼동될 여지가 없으므로
    # 레거시 Evidence 호환을 위해 그 행을 씁니다. 그 외(명시적 불일치 또는
    # 복수 후보의 식별 불가)는 모호하므로 fail-closed 합니다.
    if len(candidates) == 1 and results[0] is None:
        return candidates[0]
    return None


def _meta_for_fill(odno, fill, pre_meta, order_by_odno=None, fill_index=None):
    """이력 행에 **대응하는 주문 인스턴스**의 메타만 합칩니다.

    다른 인스턴스(다른 날짜·다른 방향)의 마커는 절대 차용하지 않습니다.
    식별 근거가 없고 같은 번호의 후보가 여럿이면 모호하므로 차용하지 않습니다.
    단일 후보의 레거시 근거만 혼동 가능성이 없어 호환됩니다.
    """
    def _usable(candidate):
        result = _order_instance_matches(fill, candidate)
        if result is True:
            return True
        if result is None:
            others = (fill_index or {}).get(str(odno)) or []
            return len(others) <= 1
        return False

    meta = {}
    order = (order_by_odno or {}).get(str(odno))
    if isinstance(order, dict) and _usable(order):
        meta.update(order)
    base = (pre_meta or {}).get(str(odno))
    if isinstance(base, dict) and _usable(base):
        meta.update(base)
    return meta


def _unregistered_expected_shares(orders, fills):
    """미등록 매수의 T 기여분을 **건수 폴백**으로 독립 배분합니다.

    정산은 orders_meta 에 없는 정상매수를 주문일(ord_dt) 단위로 묶어
    건수 2건 이상이면 +1.0, 1건이면 +0.5 를 수량 비례로 나눕니다.
    검증기는 정산이 기록한 t_target/t_delta 를 신뢰하지 않고 이 규칙을
    다시 계산해 배분 오류를 검출합니다.
    """
    fill_index = _fill_index_by_odno(fills)
    groups = {}
    for order in orders or []:
        if not order.get("unregistered") or order.get("reverse"):
            continue
        odno = str(order.get("odno") or "")
        day = str(order.get("ord_dt") or "")
        if not day:
            fill = _match_fill_for_meta(odno, order, fill_index) or {}
            ts = str(fill.get("ts") or "")
            day = ts[:10]
        groups.setdefault(day, []).append(order)

    shares = {}
    for group in groups.values():
        total_delta = 1.0 if len(group) >= 2 else 0.5
        total_qty = sum(_as_int(order.get("qty_delta")) for order in group)
        remaining = total_delta
        for idx, order in enumerate(group):
            qty = _as_int(order.get("qty_delta"))
            if idx == len(group) - 1:
                share = round(remaining, 4)
            else:
                share = (
                    round((qty / total_qty) * total_delta, 4)
                    if total_qty else 0.0
                )
                remaining = round(remaining - share, 4)
            shares[str(order.get("odno") or "")] = share
    return shares


def _independent_odno_hash(odno, salt_hex):
    """공개 로그용 주문번호 가명 식별자 (state.mask_odno 와 **독립 구현**).

    `ord#` + HMAC-SHA256(salt, odno) 앞 10자리. salt 는 Evidence 의 `log_salt` 입니다.
    """
    import hashlib
    import hmac

    text = "" if odno is None else str(odno)
    if not text:
        return "ord#-"
    return "ord#" + hmac.new(
        bytes.fromhex(salt_hex), text.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:10]


def _evidence_salt_hex(evidence):
    """Evidence 의 log_salt(16바이트 hex)를 읽습니다. 없거나 형식이 틀리면 None."""
    raw = (evidence or {}).get("log_salt")
    if not isinstance(raw, str) or len(raw) != 32:
        return None
    try:
        bytes.fromhex(raw)
    except ValueError:
        return None
    return raw


def _collect_evidence_odnos(evidence):
    """Evidence 안의 모든 주문번호(원문)를 모읍니다 — 출력 마스킹 대상 목록."""
    found = set()

    def add(value):
        if value is not None and str(value):
            found.add(str(value))

    for key in ("fills", "orders", "skipped_unverified", "skipped_fills"):
        for item in evidence.get(key) or []:
            if isinstance(item, dict):
                add(item.get("odno"))
    for key in ("orders_meta_before", "orders_meta_after", "sell_t_effects", "sell_t_effects_before"):
        block = evidence.get(key)
        if isinstance(block, dict):
            for odno in block:
                add(odno)
    for key in ("pending_marker_odnos", "pending_amount_odnos"):
        for odno in evidence.get(key) or []:
            add(odno)
    add(evidence.get("last_processed_ordno_before"))
    return found


def _mask_problem_messages(problems, evidence):
    """검증 결과 메시지의 원문 주문번호를 가명 식별자로 바꿉니다 (공개 Actions 로그 보호).

    Evidence 자체(암호화 artifact)는 원문을 유지하므로 독립 검증은 영향받지 않습니다.
    salt 가 없으면 이번 실행의 임시 salt 를 씁니다 (대조는 불가, 노출은 차단).
    """
    salt = _evidence_salt_hex(evidence) or os.urandom(16).hex()
    odnos = sorted(_collect_evidence_odnos(evidence), key=len, reverse=True)
    masked = []
    for message in problems:
        text = str(message)
        for odno in odnos:
            text = re.sub(
                rf"(?<![\w.#]){re.escape(odno)}(?![\w.])",
                _independent_odno_hash(odno, salt),
                text,
            )
        masked.append(text)
    return masked


def _legacy_zero_marker_unproven(meta):
    """등록 메타의 수량 마커가 유효한 0 이면서 '미반영 증명'(버전+금액 0.0)이 없는지 판정합니다."""
    valid, qty = _parse_qty_marker(meta)
    if not valid or qty != 0:
        return False
    if meta.get("fill_marker_version") != 1:
        return True
    raw = meta.get("processed_filled_amount")
    if raw is None or isinstance(raw, bool):
        return True
    try:
        return abs(float(raw)) >= 1e-9
    except (TypeError, ValueError):
        return True


def _verify_skipped_unverified(evidence):
    """증명 불가로 '건너뛴' 과거 주문 감사 내역(skipped_unverified)을 독립 검증합니다.

    건너뛰기는 에러 없이 지나가므로 정당성과 누락을 따로 확인하지 않으면
    (1) 정상 신규 체결을 잘못 건너뛰거나 (2) 건너뛰었다고 적고 실제로는 반영하거나
    (3) 건너뛰지도 반영하지도 않은 주문이 조용히 사라질 수 있습니다.

    - 각 항목: 해시 일치, 사유 토큰, 워터마크 이전, 등록 메타의 레거시 0 마커(증명 불가),
      이력 체결수량 일치, 반영(orders)에 없음, 마커 불변
    - 누락: 같은 조건의 과거 체결이 건너뜀 목록에도 반영 목록에도 없으면 실패
    - 반영: 증명 불가 과거 주문이 반영됐으면 실패 (72건 재반영 사고의 직접 검출)
    """
    problems = []
    skipped = evidence.get("skipped_unverified") or []
    if not isinstance(skipped, list):
        return ["skipped_unverified 형식 오류 (목록이 아님)"]
    pre_meta = evidence.get("orders_meta_before")
    post_meta = evidence.get("orders_meta_after")
    if not isinstance(pre_meta, dict):
        # 구버전 근거: 판정 근거가 없으므로 건너뛴 항목이 있을 때만 검증 불가로 처리합니다.
        return ["skipped_unverified 검증 불가 (orders_meta_before 없음)"] if skipped else []
    salt = _evidence_salt_hex(evidence)
    if salt is None:
        if skipped:
            return ["log_salt 가 없거나 형식 오류입니다 (건너뜀 감사 해시 대조 불가 — 검증 불가)"]
        salt = os.urandom(16).hex()  # 건너뜀 항목이 없으면 메시지 라벨용 임시 salt 만 필요
    fill_index = _fill_index_by_odno(evidence.get("fills") or [])
    applied = {
        str(o.get("odno")) for o in (evidence.get("orders") or []) if o.get("odno") is not None
    }
    listed = set()
    for entry in skipped:
        odno = str(entry.get("odno", "")) if isinstance(entry, dict) else ""
        if not odno:
            problems.append("skipped_unverified 항목에 odno 가 없습니다")
            continue
        label = _independent_odno_hash(odno, salt)
        listed.add(odno)
        if entry.get("odno_hash") != label:
            problems.append(f"{label} 건너뜀 항목의 odno_hash 가 주문번호와 일치하지 않습니다")
        if entry.get("reason") != "legacy_zero_marker_unproven":
            problems.append(f"{label} 건너뜀 사유가 알 수 없는 값입니다: {entry.get('reason')!r}")
        candidates = fill_index.get(odno) or []
        fill = None
        if len(candidates) == 1:
            fill = candidates[0]
        elif candidates:
            # 번호 재사용: 건너뜀 항목의 시각·체결수량으로 인스턴스를 확정합니다.
            entry_ts = str(entry.get("ts") or "")
            matched = [row for row in candidates if str(row.get("ts") or "") == entry_ts]
            if not matched:
                matched = [
                    row for row in candidates
                    if _as_int(row.get("qty")) == _as_int(entry.get("filled_qty"))
                ]
            if len(matched) == 1:
                fill = matched[0]
        if fill is None:
            if candidates:
                problems.append(
                    f"{label} 건너뜀 주문의 인스턴스를 확정할 수 없습니다 (주문번호 재사용 — 검증 불가)"
                )
            else:
                problems.append(f"{label} 건너뜀 주문이 이력(fills)에 없습니다")
            continue
        if _fill_after_watermark(fill, evidence):
            problems.append(f"{label} 건너뜀 주문이 워터마크 이후 신규 체결입니다 (잘못된 건너뛰기)")
        if not _legacy_zero_marker_unproven(pre_meta.get(odno)):
            problems.append(f"{label} 건너뜀 주문의 반영 전 마커가 레거시 0 마커가 아닙니다")
        if _as_int(entry.get("filled_qty")) != _as_int(fill.get("qty")):
            problems.append(
                f"{label} 건너뜀 체결수량 불일치: 기록 {entry.get('filled_qty')} vs 이력 {fill.get('qty')}"
            )
        if odno in applied:
            problems.append(f"{label} 건너뛰었다고 기록됐지만 반영 내역(orders)에도 있습니다")
        if isinstance(post_meta, dict) and post_meta.get(odno) != pre_meta.get(odno):
            problems.append(f"{label} 건너뛴 주문의 마커가 변경됐습니다")

    for odno, candidates in fill_index.items():
        for fill in candidates:
            meta = _meta_for_fill(odno, fill, pre_meta, fill_index=fill_index)
            if odno in listed or not isinstance(meta, dict) or not meta:
                continue
            if _fill_after_watermark(fill, evidence):
                continue
            if not _legacy_zero_marker_unproven(meta) or _as_int(fill.get("qty")) <= 0:
                continue
            # 리버스 주문·금액 미확정은 다른 경로(reconcile / 금액 확정 대기)가 담당합니다.
            if fill.get("reverse_action") or meta.get("reverse_action"):
                continue
            if not fill.get("amount_confirmed", True):
                continue
            label = _independent_odno_hash(odno, salt)
            if odno in applied:
                problems.append(
                    f"{label} 증명 불가 과거 주문(레거시 0 마커)이 재반영됐습니다 (이중 가산 의심)"
                )
            else:
                problems.append(
                    f"{label} 증명 불가 과거 주문이 건너뜀 목록에도 반영 내역에도 없습니다 (감사 누락)"
                )
    return problems


def _verify_fill_markers(evidence):
    """체결 마커(processed_filled_qty/amount) 무결성을 검사합니다.

    - 마커는 절대값이므로 이번 실행에서 적용된 주문은
      `max(반영 전 마커, 실제 누적 체결)` 로만 전진해야 합니다.
    - 적용되지 않은 주문의 마커가 바뀌면 이중 가산/변조입니다.
    - 브로커 누적금액이 역행한 경우 정산은 차감하지 않으므로
      마커도 역행하면 안 됩니다 (차감 누락/이중 차감 검출).
    - **적용된 주문의 마커가 누락·무효면 실패**입니다. 마커가 없을 때 0 으로
      읽으면 "미반영"으로 오인되어 이중 가산을 통과시킵니다.
    - 마커 누락·무효로 정산이 **보류된** 주문이 있으면 통과시키지 않습니다.
    """
    problems = []
    pending_marker = _pending_marker_odnos(evidence)
    if pending_marker:
        # 보류는 "검증할 것이 없다"가 아니라 "이 실행의 정산을 신뢰할 수 없다"입니다.
        problems.append(
            f"마커 누락·무효 주문 {len(pending_marker)}건"
            f"({', '.join(pending_marker[:5])})이 있어 정산이 보류됐습니다 (검증 불가)"
        )
    post_meta = evidence.get("orders_meta_after")
    if not isinstance(post_meta, dict):
        # 구버전 근거에는 after 스냅샷이 없습니다 — 검증 불가로 실패시키지 않습니다.
        return problems
    pre_meta = evidence.get("orders_meta_before")
    if not isinstance(pre_meta, dict):
        pre_meta = {}
    fill_index = _fill_index_by_odno(evidence.get("fills") or [])
    applied = {
        str(order.get("odno"))
        for order in (evidence.get("orders") or [])
        if order.get("odno") is not None
    }
    # 미등록 매수는 orders_meta 자체가 없으므로 마커 요구 대상이 아닙니다.
    unregistered = {
        str(order.get("odno"))
        for order in (evidence.get("orders") or [])
        if order.get("unregistered") and order.get("odno") is not None
    }

    for odno, after_meta in post_meta.items():
        odno = str(odno)
        if not isinstance(after_meta, dict):
            problems.append(f"{odno} 정산 후 체결 마커 형식 오류")
            continue
        before_meta = pre_meta.get(odno)
        if not isinstance(before_meta, dict):
            before_meta = {}
        marker_valid, before_qty = _parse_qty_marker(before_meta)
        before_amount = _as_float(before_meta.get("processed_filled_amount"))
        after_qty = _as_int(after_meta.get("processed_filled_qty"))
        after_amount = _as_float(after_meta.get("processed_filled_amount"))

        if after_qty < before_qty:
            problems.append(
                f"{odno} 체결 수량 마커가 역행했습니다 "
                f"(반영 전 {before_qty} → 후 {after_qty})"
            )
            continue
        if after_amount < before_amount - 0.005:
            problems.append(
                f"{odno} 체결 금액 마커가 역행했습니다 "
                f"(반영 전 ${before_amount:.2f} → 후 ${after_amount:.2f})"
            )
            continue

        fill = _match_fill_for_meta(odno, after_meta, fill_index)
        if fill is None and (fill_index.get(odno) or []):
            # 같은 번호가 다른 날짜·방향으로 재사용됐지만 이 메타의 인스턴스가
            # 이력에 없습니다. 다른 주문의 체결로 마커를 대조하지 않습니다.
            if after_qty != before_qty or abs(after_amount - before_amount) > 0.005:
                problems.append(
                    f"{odno} 주문 인스턴스를 확정할 수 없어 체결 마커를 대조할 수 없습니다 "
                    f"(주문번호 재사용 — 검증 불가)"
                )
            continue
        if fill is None:
            if after_qty != before_qty or abs(after_amount - before_amount) > 0.005:
                problems.append(
                    f"{odno} 이력에 없는 주문의 체결 마커가 변경됐습니다 "
                    f"(이중 가산/변조 의심)"
                )
            continue

        raw_qty = _as_int(fill.get("qty"))
        raw_amount = _as_float(fill.get("amount"))
        if odno not in applied:
            if (
                after_qty != before_qty
                or abs(after_amount - before_amount) > 0.005
            ):
                problems.append(
                    f"{odno} 적용되지 않은 주문의 체결 마커가 변경됐습니다 "
                    f"(이중 가산/변조 의심)"
                )
            continue
        expected_qty = max(before_qty, raw_qty)
        expected_amount = max(before_amount, raw_amount)
        if odno not in unregistered and odno in pre_meta and not marker_valid:
            # 마커 없음/무효를 0 으로 읽으면 "미반영"으로 오인되어
            # 이미 반영된 체결을 다시 가산하도록 통과시킵니다.
            # (orders_meta_before 에 항목 자체가 없는 경우는 미등록 매수이거나
            #  스냅샷 누락이라, 필수 체결 전량 대조가 보수적으로 검출합니다)
            problems.append(
                f"{odno} 적용된 주문의 체결 수량 마커"
                f"(orders_meta_before.processed_filled_qty="
                f"{before_meta.get('processed_filled_qty')!r}) 가 누락·무효입니다 "
                f"(반영 여부 판정 불가 — 검증 불가)"
            )
            continue
        if after_qty != expected_qty:
            problems.append(
                f"{odno} 체결 수량 마커 불일치: 기대 {expected_qty}주 vs 기록 {after_qty}주 "
                f"(이중 가산/누락)"
            )
        if abs(after_amount - expected_amount) > 0.02:
            problems.append(
                f"{odno} 체결 금액 마커 불일치: 기대 ${expected_amount:.2f} "
                f"vs 기록 ${after_amount:.2f} (이중 가산/누락)"
            )
        # 레거시 마커가 실제 누적 체결보다 큰 경우는 제외하고, 새로 초과하는 것만 봅니다.
        if after_qty > max(before_qty, raw_qty):
            problems.append(
                f"{odno} 체결 수량 마커가 실제 누적 체결 {raw_qty}주를 초과합니다"
            )
        if after_amount > max(before_amount, raw_amount) + 0.02:
            problems.append(
                f"{odno} 체결 금액 마커가 실제 누적금액 ${raw_amount:.2f}를 초과합니다"
            )
    return problems


def _required_settlement_fills(evidence):
    """원시 이력 + 정산 전 마커 + 워터마크로 이번에 **반드시 처리해야 할 체결**을 확정합니다.

    `min(주장수량, 잔량)` 같은 축소 계산을 하지 않습니다. 주문 근거가 적게
    주장하더라도 필수 체결 전체가 반영됐는지 비교합니다.

    Returns:
        tuple: (problems, required_list, expected_money)
    """
    problems = []
    mode = evidence.get("settlement_mode") or evidence.get("mode")
    fills = list(evidence.get("fills") or [])
    pre_meta = evidence.get("orders_meta_before") or {}
    orders = evidence.get("orders") or []
    order_by_odno = {}
    for order in orders:
        order_by_odno.setdefault(str(order.get("odno")), order)
    effects_before = evidence.get("sell_t_effects_before") or {}
    unreg_shares = _unregistered_expected_shares(orders, fills)
    pending_marker = _pending_marker_odnos(evidence)
    pending_marker_set = set(pending_marker)
    fill_index = _fill_index_by_odno(fills)

    def _sort_key(fill):
        return (str(fill.get("ts") or ""), str(fill.get("odno") or ""))

    required = []
    for fill in sorted(fills, key=_sort_key):
        odno = str(fill.get("odno") or "")
        raw_qty = _as_int(fill.get("qty"))
        raw_amount = _as_float(fill.get("amount"))
        # 같은 번호가 다른 날짜·방향으로 재사용되면 다른 주문의 마커를 차용하지 않습니다.
        # 인스턴스가 확정되지 않으면 워터마크·원장 등 독립 근거로 판단합니다.
        meta = _meta_for_fill(odno, fill, pre_meta, order_by_odno, fill_index)
        side = str(fill.get("side") or meta.get("side") or "")
        if side in ("BUY", "SELL"):
            side = "매수" if side == "BUY" else "매도"
        if not side and "sll_buy_dvsn_cd_name" in meta:
            side = meta.get("sll_buy_dvsn_cd_name", "")
        if mode == "full_reinference":
            req_qty = raw_qty
            req_amount = raw_amount
        else:
            pre_qty = _as_int(meta.get("processed_filled_qty"))
            amount_marker = "processed_filled_amount" in meta
            pre_amount = _as_float(meta.get("processed_filled_amount"))
            watermark = str(evidence.get("watermark_before") or "")
            ts = str(fill.get("ts") or "")
            if (
                watermark
                and ts
                and ts > watermark
                and pre_qty > 0
                and pre_qty >= raw_qty
            ):
                problems.append(
                    f"{odno} 마커가 워터마크 이후 체결을 이미 반영한 것으로 기록됐습니다 "
                    f"(마커 앞당김 의심: {pre_qty}/{raw_qty})"
                )
            if pre_qty > 0 or pre_amount > 0:
                req_qty = max(0, raw_qty - pre_qty)
                if amount_marker:
                    req_amount = max(0.0, raw_amount - pre_amount)
                elif raw_qty > 0:
                    req_amount = raw_amount * (req_qty / raw_qty)
                else:
                    req_amount = 0.0
            elif _fill_after_watermark(fill, evidence):
                req_qty = raw_qty
                req_amount = raw_amount if amount_marker or "processed_filled_amount" not in meta else max(0.0, raw_amount - pre_amount)
            else:
                req_qty = 0
                req_amount = 0.0
        if req_qty <= 0 and req_amount <= 1e-9:
            required.append({
                "odno": odno, "side": side, "req_qty": 0, "req_amount": 0.0,
                "kind": None, "expects_entry": False,
                "pending_marker": odno in pending_marker_set,
            })
            continue

        is_additional = bool(meta.get("is_additional"))
        reverse_action = meta.get("reverse_action") or (
            "sell" if fill.get("reverse") and side == "매도" else
            "buy" if fill.get("reverse") and side == "매수" else ""
        )
        total_qty = _as_int(meta.get("total_qty") or raw_qty)
        t_target = _as_float(meta.get("t_target"))
        expected_delta = 0.0
        rule2_fraction_delta = 0.0
        rule2_splits = 0
        expected_factor = None
        kind = None
        expects_entry = False
        if side == "매수":
            if meta.get("unregistered"):
                # 미등록 매수는 정산 기록값이 아니라 건수 폴백 배분으로 검증합니다.
                expected_delta = unreg_shares.get(odno, 0.0)
                kind = "buy"
            elif reverse_action == "buy":
                applied = min(1.0, max(0.0, _as_float(meta.get("applied_fill_fraction"))))
                observed = (raw_qty / total_qty) if total_qty else applied
                effective = max(applied, min(1.0, observed))
                expected_delta = round(
                    _as_float(meta.get("reverse_t_target")) * max(0.0, effective - applied), 4
                )
                if (
                    _as_int(meta.get("reverse_t_rule")) == 2
                    and applied <= 1e-12
                    and effective > 1e-12
                ):
                    # 쿼터매수 T 효과는 '직전 T'(첫 체결 반영 시점) 기준이라 이 목록의 메타(계획값)로는
                    # 기대치를 알 수 없습니다. 원장 재생 기반 검사(기대 원장·T 재계산)가 독립 계산합니다.
                    expected_delta = None
                    rule2_fraction_delta = max(0.0, effective - applied)
                    rule2_splits = _as_int(meta.get("reverse_splits"))
                kind = "reverse_buy"
            elif not is_additional and total_qty > 0 and t_target:
                expected_delta = round((req_qty / total_qty) * t_target, 4)
                kind = "buy"
            expects_entry = expected_delta is None or abs(expected_delta) > 1e-9
        elif side == "매도":
            if reverse_action == "sell":
                applied = min(1.0, max(0.0, _as_float(meta.get("applied_fill_fraction"))))
                observed = (raw_qty / total_qty) if total_qty else applied
                effective = max(applied, min(1.0, observed))
                base_t = _as_float(meta.get("reverse_base_t"))
                factor = _as_float(meta.get("reverse_t_factor", 1.0))
                expected_delta = round(
                    -base_t * (1.0 - factor) * max(0.0, effective - applied), 4
                )
                kind = "reverse_sell"
                expects_entry = abs(expected_delta) > 1e-9
            else:
                marker = effects_before.get(odno) or {}
                basis = _as_int(marker.get("basis"))
                expected_factor = _classify_sell_ratio(
                    (raw_qty / basis) if basis else 0.0
                )
                old_factor = _as_float(marker.get("factor", 1.0))
                kind = "sell"
                expects_entry = req_qty > 0 or abs(expected_factor - old_factor) > 1e-9
        item = {
            "odno": odno,
            "side": side,
            "instance_key": _instance_key(odno, side, _verifier_fill_session(fill)),
            "req_qty": req_qty,
            "req_amount": req_amount,
            "kind": kind,
            "expected_delta": expected_delta,
            "rule2_fraction_delta": rule2_fraction_delta,
            "rule2_splits": rule2_splits,
            "expected_factor": expected_factor,
            "expects_entry": expects_entry,
            "meta": meta,
            "raw_qty": raw_qty,
            "raw_amount": raw_amount,
            "ts": fill.get("ts"),
        }
        if odno in pending_marker_set:
            # 마커 누락·무효로 **보류된** 주문은 이번 실행에서 반영되면 안 됩니다.
            # 루프 상단에서 통째로 걸러내면 필수 체결 집합 자체가 달라져
            # 순보유/순투입 기대가 왜곡되므로, 항목은 남기고 기대만 무력화합니다.
            item.update({
                "req_qty": 0,
                "req_amount": 0.0,
                "kind": None,
                "expected_delta": 0.0,
                "expected_factor": None,
                "expects_entry": False,
                "pending_marker": True,
            })
        required.append(item)

    # 보류(마커 누락·무효) 주문은 반영되지 않아야 합니다 — 둘 다면 판정 불가입니다.
    applied_odnos = {str(order.get("odno")) for order in orders}
    for odno in pending_marker:
        if odno in applied_odnos:
            problems.append(
                f"{odno} 마커 누락·무효 보류 주문인데 적용 내역이 있습니다 "
                f"(보류와 적용이 동시에 존재 — 검증 불가)"
            )

    # 보유 궤적·기준선·순투입금은 **필수 체결을 시간순으로** 적용해 독립 계산합니다.
    position = None
    if mode == "full_reinference":
        position = 0
    else:
        balance = evidence.get("balance_qty")
        if isinstance(balance, int):
            net_required = 0
            for item in required:
                q = item["req_qty"]
                net_required += q if item["side"] == "매수" else -q
            position = balance - net_required
    money = 0.0 if mode == "full_reinference" else _as_float(
        evidence.get("net_invested_before")
    )
    before_sell_odnos = {
        str(e.get("odno"))
        for e in (evidence.get("ledger_before") or {}).get("entries") or []
        if e.get("kind") == "sell"
    }
    if mode == "full_reinference":
        before_sell_odnos = set()
    for item in required:
        if item["req_qty"] <= 0 and item["req_amount"] <= 1e-9:
            continue
        side = item["side"]
        if side == "매도" and item["kind"] == "sell":
            marker = effects_before.get(item["odno"]) or {}
            basis = _as_int(marker.get("basis"))
            if basis <= 0 and position is not None:
                basis = position
            item["basis"] = basis
            item["expected_factor"] = _classify_sell_ratio(
                (item["raw_qty"] / basis) if basis else 0.0
            )
            old_factor = _as_float(marker.get("factor", 1.0))
            if (
                marker
                and item["odno"] not in before_sell_odnos
                and abs(item["expected_factor"] - old_factor) < 1e-9
            ):
                # 레거시 마커만 있고 같은 분류 — 이미 반영된 효과를 다시 곱하지 않으므로
                # 새 원장 항목을 요구하지 않습니다.
                item["expects_entry"] = False
            else:
                item["expects_entry"] = True
        position_after = None
        if position is not None:
            position_after = (
                position + item["req_qty"] if side == "매수"
                else max(0, position - item["req_qty"])
            )
        if side == "매수":
            money += item["req_amount"]
        else:
            factor = item.get("expected_factor")
            if (
                item["kind"] == "sell"
                and factor is not None
                and abs(factor) < 1e-12
                and position_after == 0
            ):
                # 실제 보유 0인 전량매도만 사이클 종료(순투입 0)
                money = 0.0
            else:
                money -= item["req_amount"]
        if position_after is not None:
            position = position_after

    # ── 필수 체결 vs 주장된 적용 내역 (수량·금액 전부) ──
    # 번호만으로 합치면 재사용된 주문끼리 누락·과다가 상쇄됩니다.
    # (번호, 방향, 세션) 단위로 집계해 인스턴스별로 대조합니다.
    req_qty_by_key = {}
    req_amt_by_key = {}
    for item in required:
        key = item.get("instance_key") or _instance_key(
            item["odno"], item["side"], item.get("ts")
        )
        req_qty_by_key[key] = req_qty_by_key.get(key, 0) + item["req_qty"]
        req_amt_by_key[key] = req_amt_by_key.get(key, 0.0) + item["req_amount"]
    act_qty_by_key = {}
    act_amt_by_key = {}
    for index, order in enumerate(orders):
        odno = str(order.get("odno"))
        side = _verifier_side(order.get("side"))
        session = _verifier_fill_session(order) or _verifier_meta_session(order)
        matched = _match_fill_for_meta(odno, order, fill_index)
        if matched is not None:
            # delta에 명시적으로 기록된 인스턴스 식별 정보를 원시 체결과 독립 대조합니다.
            problems.extend(_delta_identity_problems(order, matched))
        if not session:
            if matched is not None:
                session = _verifier_fill_session(matched)
            else:
                # 구버전 근거에는 적용 주문에 ord_dt 가 없습니다. 같은 번호의
                # 후보 중 방향이 일치하는 행이 하나뿐이면 그 세션을 씁니다
                # (다른 인스턴스와 혼동될 여지가 없을 때만 레거시 호환).
                same_side = [
                    row for row in (fill_index or {}).get(odno) or []
                    if _verifier_side(row.get("side")) == side
                ]
                if len(same_side) == 1:
                    session = _verifier_fill_session(same_side[0])
        candidates = (fill_index or {}).get(odno) or []
        if (
            session
            and len(candidates) == 1
            and not _verifier_fill_session(candidates[0])
        ):
            # 구버전 fill 에 날짜가 없고 후보가 하나뿐이면 인스턴스가 유일하므로
            # 레거시 키("")로 맞춰 호환합니다 (후보가 여럿이면 fail-closed 유지).
            session = ""
        key = _instance_key(odno, side, session)
        if session is None and len(candidates) > 1:
            # 후보가 여럿인데 식별 불가 — 다른 인스턴스와 상쇄되지 않도록
            # 항목별로 고유화합니다 (단일 후보 레거시는 기존 키 유지).
            key = key + (str(order.get("ledger_seq") or index),)
        act_qty_by_key[key] = act_qty_by_key.get(key, 0) + _as_int(order.get("qty_delta"))
        act_amt_by_key[key] = act_amt_by_key.get(key, 0.0) + _as_float(order.get("amount_delta"))
    for key in sorted(set(req_qty_by_key) | set(act_qty_by_key), key=str):
        req_qty = req_qty_by_key.get(key, 0)
        req_amount = req_amt_by_key.get(key, 0.0)
        act_qty = act_qty_by_key.get(key, 0)
        act_amount = act_amt_by_key.get(key, 0.0)
        if act_qty != req_qty or abs(act_amount - req_amount) > 0.02:
            problems.append(
                f"{key[0]} 필수 체결 불일치: 반드시 처리 {req_qty}주/${req_amount:.2f} "
                f"vs 적용 {act_qty}주/${act_amount:.2f} (누락/부분반영/과다)"
            )

    # ── 기대 T효과가 있는데 원장 항목이 없거나, 기대에 없는 원장 항목 ──
    before_seqs = {str(e.get("seq")) for e in (evidence.get("ledger_before") or {}).get("entries") or []}
    if mode == "full_reinference":
        before_seqs = set()
    after_entries = (evidence.get("ledger_after") or {}).get("entries") or []
    new_entries = [e for e in after_entries if str(e.get("seq")) not in before_seqs]
    for item in required:
        if not item.get("expects_entry"):
            continue
        odno = item["odno"]
        kind = item.get("kind")
        if kind == "sell":
            entry = next(
                (e for e in after_entries
                 if e.get("kind") == "sell" and str(e.get("odno")) == odno),
                None,
            )
            if entry is None:
                problems.append(f"{odno} 필수 체결의 매도 원장 항목이 없습니다 (누락)")
            else:
                expected_factor = item.get("expected_factor")
                if expected_factor is not None and abs(
                    _as_float(entry.get("factor")) - expected_factor
                ) > 1e-9:
                    problems.append(
                        f"{odno} 매도 배율이 필수 체결 기준과 다릅니다: "
                        f"기록 {entry.get('factor')} vs 독립 {expected_factor}"
                    )
        else:
            total = sum(
                _as_float(e.get("delta"))
                for e in new_entries
                if e.get("kind") == kind and str(e.get("odno")) == odno
            )
            if item.get("expected_delta") is None:
                # 쿼터매수 T 효과(reverse_t_rule=2)는 '직전 T' 기준: 이 주문 항목을 뺀 원장을 독립 재생해
                # 기대 효과를 구하고, 원장 항목이 아예 없거나(누락) 값이 다르면 실패시킵니다.
                # '직전'은 이 주문보다 먼저 정산된 항목만입니다(같은 묶음에서 뒤에 반영된 사건은 제외).
                earlier_seqs = set()
                for ev_order in orders:
                    if str(ev_order.get("odno")) == odno:
                        break
                    if ev_order.get("ledger_seq") is not None:
                        earlier_seqs.add(str(ev_order.get("ledger_seq")))
                prior_ledger = {
                    "start_T": _as_float((evidence.get("ledger_before") or {}).get("start_T", evidence.get("T_before"))),
                    "entries": list((evidence.get("ledger_before") or {}).get("entries") or []) + [
                        e for e in new_entries if str(e.get("seq")) in earlier_seqs
                    ],
                }
                prior_t = _replay_ledger(prior_ledger)
                expected_total = (
                    round((item.get("rule2_splits", 0) - prior_t) * 0.25 * item.get("rule2_fraction_delta", 0.0), 4)
                    if item.get("rule2_splits", 0) > 0 else None
                )
                if expected_total is None:
                    problems.append(f"{odno} 리버스 쿼터매수의 분할수 기록이 없어 T 효과를 검증할 수 없습니다")
                elif abs(total - expected_total) > 0.015:
                    problems.append(
                        f"{odno} 필수 T효과 원장 불일치: 직전 T({prior_t:.4f}) 기준 기대 {expected_total} "
                        f"vs 원장 {total} (누락/부분반영)"
                    )
            elif abs(total - item.get("expected_delta", 0.0)) > 0.015:
                problems.append(
                    f"{odno} 필수 T효과 원장 불일치: 기대 {item.get('expected_delta')} "
                    f"vs 원장 {total} (누락/부분반영)"
                )

    expected_entry_keys = {
        (item["kind"], item["odno"])
        for item in required
        if item.get("expects_entry")
    }
    for entry in new_entries:
        kind = entry.get("kind")
        if kind == "adjust":
            continue
        if kind not in ("sell", "buy", "reverse_sell", "reverse_buy"):
            continue
        key = (kind, str(entry.get("odno")))
        if key not in expected_entry_keys:
            problems.append(
                f"원장 항목({entry.get('seq')}, {kind}, {entry.get('odno')})가 "
                f"필수 체결 기대 집합에 없습니다"
            )
    return problems, required, round(max(0.0, money), 2)


def _full_reinference_sell_bases(evidence):
    """full_reinference 매도 기준선을 원시 체결에서 **독립 재구성**합니다 (odno → basis).

    정산 코드(`state._infer_T_from_full_history`)와 동일한 규칙을 따릅니다:
      - 날짜(ord_dt)별로 그룹화해 오래된 날부터 처리
      - 같은 날은 **매도를 먼저** (기준선 = 그 시점 보유량), 그 다음 매수
      - T 효과 없는 추가매수도 보유량에 포함 (단, 그 날 매도 기준선에는 미포함)
      - `sell_t_effects_before` 같은 낡은 마커는 무시하고 처음부터 다시 계산
      - 리버스 주문은 reconcile 이 별도 관리하므로 제외

    `_required_settlement_fills` 의 basis 는 시간순(ts)이고 낡은 마커를 우선하므로
    full_reinference 검증에 그대로 쓰면 같은 날 매수·매도 순서나 재실행 시 어긋납니다.
    """
    fills = list(evidence.get("fills") or [])
    by_date = {}
    for fill in fills:
        side = str(fill.get("side") or "")
        if side in ("BUY", "SELL"):
            side = "매수" if side == "BUY" else "매도"
        if side not in ("매수", "매도"):
            continue
        ord_dt = str(fill.get("ord_dt") or "")
        if not ord_dt and fill.get("ts"):
            ord_dt = str(fill.get("ts"))[:10].replace("-", "")
        by_date.setdefault(ord_dt, []).append((side, fill))

    net_qty = 0
    bases = {}
    for ord_dt in sorted(by_date.keys()):
        day = by_date[ord_dt]
        # 정산 코드(_infer_T_from_full_history) 순서와 동일:
        # 리버스 매도 → 리버스 매수 → 일반 매도(기준선 기록) → 일반 매수
        # 리버스 체결은 T 효과가 별도 reconcile 되지만 보유량(net_qty)에는 반영됩니다.
        rev_sells = [f for side, f in day if side == "매도" and f.get("reverse_action")]
        rev_buys = [f for side, f in day if side == "매수" and f.get("reverse_action")]
        sells = [f for side, f in day if side == "매도" and not f.get("reverse_action")]
        buys = [f for side, f in day if side == "매수" and not f.get("reverse_action")]
        for f in rev_sells:
            net_qty = max(0, net_qty - _as_int(f.get("qty")))
        for f in rev_buys:
            net_qty += _as_int(f.get("qty"))
        # 일반 매도 우선: 기준선은 그날 일반 매수가 반영되기 전 보유량
        for f in sorted(sells, key=lambda x: (str(x.get("ts") or ""), str(x.get("odno") or ""))):
            bases[str(f.get("odno"))] = net_qty
            net_qty = max(0, net_qty - _as_int(f.get("qty")))
        # 그 다음 일반 매수 (추가매수 포함, 모두 보유량 증가)
        for f in sorted(buys, key=lambda x: (str(x.get("ts") or ""), str(x.get("odno") or ""))):
            net_qty += _as_int(f.get("qty"))
    return bases


def _independent_expected_ordered(evidence):
    """정산 후 원장을 신뢰하지 않고 **정산 전 원장 + 원시 체결 + 이전 마커**로 재구성합니다.

    - 매수/리버스: 이번 실행의 **증가분**만 새 항목으로 계산합니다.
      기존 항목의 delta 변경은 오류입니다.
    - 정상 매도: 보유수량 기준선과 누적 체결 비율로 factor 를 독립 계산합니다.
      기존 sell 항목의 factor 갱신(재분류)만 허용합니다.
    - adjust 항목은 근거가 없으므로 오류입니다.
    - full_reinference 는 T=0·순투입=0 에서 시작합니다(기존 state 금액 무시).

    Returns:
        tuple: (problems, expected_ledger, expected_money)
    """
    problems: list[str] = []
    mode = evidence.get("settlement_mode") or evidence.get("mode")
    if mode not in ("incremental", "full_reinference"):
        problems.append("정산 모드가 없거나 알 수 없습니다 (검증 불가)")
        return problems, None, None
    t_before = evidence.get("T_before")
    if t_before is None:
        problems.append("정산 전 T 기준이 근거에 없습니다 (검증 불가)")
        return problems, None, None
    ledger_before = evidence.get("ledger_before") or {}
    ledger_after = evidence.get("ledger_after")
    if not isinstance(ledger_after, dict):
        problems.append("순서 원장(ledger_after)이 없습니다 (검증 불가)")
        return problems, None, None
    if "start_T" not in ledger_after:
        if ledger_after.get("entries"):
            problems.append("순서 원장(ledger_after)에 start_T 가 없습니다 (검증 불가)")
            return problems, None, None
        # T 효과가 전혀 없는 실행(추가매수만/레거시 동일분류)은 빈 원장이 정상입니다.
        ledger_after = dict(ledger_after)
        ledger_after["start_T"] = 0.0 if mode == "full_reinference" else _as_float(t_before)
        evidence = dict(evidence)
        evidence["ledger_after"] = ledger_after
    required_problems, _required, expected_money = _required_settlement_fills(evidence)
    problems.extend(required_problems)
    # full_reinference 매도 기준선은 원시 체결에서 정산 코드와 같은 규칙(날짜별
    # 매도 우선 + 추가매수 포함, 낡은 마커 무시)으로 독립 재구성합니다. 아래 원장
    # seq 순 재구성은 ledger_seq 가 없는 추가매수를 놓쳐 기준선이 과소 계산되므로
    # (KIS 실측 +3/+4/+11주) 이 맵을 우선 사용합니다. incremental 은 기존 동작 유지.
    required_sell_basis = (
        _full_reinference_sell_bases(evidence)
        if mode == "full_reinference"
        else {}
    )
    before_entries = (
        {}
        if mode == "full_reinference"
        else {str(e.get("seq")): e for e in (ledger_before.get("entries") or [])}
    )
    after_entries = {
        str(e.get("seq")): e for e in (ledger_after.get("entries") or [])
    }
    orders = evidence.get("orders") or []
    fill_index = _fill_index_by_odno(evidence.get("fills") or [])
    pre_meta = evidence.get("orders_meta_before") or {}
    unreg_shares = _unregistered_expected_shares(
        orders, evidence.get("fills") or []
    )
    order_by_seq = {}
    for order in orders:
        seq = order.get("ledger_seq")
        if seq is not None:
            order_by_seq[str(seq)] = order

    # 정산 전 보유수량 → 이번 묶음의 순변동을 되감아 "묶음 시작" 보유량을 구합니다.
    position = None
    balance = evidence.get("balance_qty")
    if mode == "full_reinference":
        position = 0
    elif isinstance(balance, int):
        net_batch = 0
        for order in orders:
            qty = _as_int(order.get("qty_delta"))
            net_batch += qty if order.get("side") == "매수" else -qty
        position = balance - net_batch

    start_t = 0.0 if mode == "full_reinference" else _as_float(
        ledger_before.get("start_T", t_before)
    )
    expected_entries: dict[str, dict] = {
        seq: dict(entry) for seq, entry in before_entries.items()
    }
    reverse_expected_seen = set()
    for seq in sorted(after_entries, key=lambda value: int(value)):
        actual = after_entries[seq]
        kind = actual.get("kind")
        old = before_entries.get(seq)
        order = order_by_seq.get(seq)
        if kind == "adjust":
            if _adjustment_is_explicit(actual):
                # T-only 복구 등 근거가 기록된 명시적 조정은 허용합니다.
                if actual.get("replay_T") is not None and actual.get("target_T") is not None:
                    expected_delta = (
                        _as_float(actual.get("target_T"))
                        - _as_float(actual.get("replay_T"))
                    )
                    if abs(_as_float(actual.get("delta")) - expected_delta) > 0.005:
                        problems.append(
                            f"원장({seq}) 명시적 adjust 의 delta 가 기록과 다릅니다"
                        )
                expected_entries[seq] = dict(actual)
                continue
            problems.append(f"원장({seq}) 근거 없는 adjust 항목")
            expected_entries[seq] = dict(actual)
            continue
        if old is not None and kind != "sell":
            # 기존 매수/리버스 항목은 변경 금지 — 실제 값은 비교 단계에서 검사합니다.
            expected_entries[seq] = dict(old)
            continue
        if order is None:
            # 새 항목인데 주문 근거가 없으면 구조 검사에서 누락으로 잡힙니다.
            expected_entries[seq] = dict(actual)
            continue
        odno = str(order.get("odno"))
        side = order.get("side")
        matched_fill = _match_fill_for_meta(
            odno, {**(pre_meta.get(odno) or {}), **order}, fill_index
        )
        raw = matched_fill or {}
        meta = (
            _meta_for_fill(odno, matched_fill, pre_meta, fill_index=fill_index)
            if matched_fill else {}
        )
        if side == "매도" and not order.get("reverse"):
            cumulative = _as_int(raw.get("qty"))
            marker = (
                {}
                if mode == "full_reinference"
                else (evidence.get("sell_t_effects_before") or {}).get(odno) or {}
            )
            if (
                marker
                and matched_fill is not None
                and _order_instance_matches(matched_fill, pre_meta.get(odno) or {}) is False
            ):
                marker = {}  # 다른 인스턴스의 매도 기준선 마커는 차용하지 않습니다.
            basis = _as_int(marker.get("basis"))
            if basis <= 0 and mode == "full_reinference":
                # 전체 재추정은 추가매수까지 반영한 필수 체결 궤적의 기준선을 씁니다.
                basis = required_sell_basis.get(odno, 0)
            if basis <= 0:
                basis = position if position is not None else _as_int(order.get("basis"))
            expected_factor = _classify_sell_ratio(
                (cumulative / basis) if basis else 0.0
            )
            entry = dict(expected_entries.get(seq) or actual)
            entry["kind"] = "sell"
            entry["odno"] = odno
            entry["factor"] = expected_factor
            entry["basis"] = basis
            entry["cumulative_qty"] = cumulative
            expected_entries[seq] = entry
            if position is not None:
                position = max(0, position - _as_int(order.get("qty_delta")))
            continue
        if side == "매수" and not order.get("reverse"):
            qty = _as_int(order.get("qty_delta"))
            if order.get("unregistered"):
                # 미등록 매수: 정산의 t_target 을 신뢰하지 않고 건수 폴백으로 배분합니다.
                delta = unreg_shares.get(odno, 0.0)
            else:
                total_qty = _as_int(meta.get("total_qty") or order.get("total_qty"))
                t_target = _as_float(
                    meta.get("t_target", order.get("t_target", 0.0))
                )
                delta = round((qty / total_qty) * t_target, 4) if total_qty > 0 else 0.0
            entry = dict(expected_entries.get(seq) or actual)
            entry.update({"kind": "buy", "odno": odno, "delta": delta})
            expected_entries[seq] = entry
            if position is not None:
                position += qty
            continue
        key = ("reverse", odno, _verifier_fill_session(raw))
        if key in reverse_expected_seen:
            # 한 주문의 증가분은 한 항목에만 계산합니다(추가 항목은 0).
            expected_entries[seq] = dict(expected_entries.get(seq) or actual)
            continue
        reverse_expected_seen.add(key)
        total_qty = _as_int(meta.get("total_qty") or order.get("total_qty"))
        raw_qty = _as_int(raw.get("qty"))
        applied = min(1.0, max(0.0, _as_float(meta.get("applied_fill_fraction"))))
        observed = (raw_qty / total_qty) if total_qty else applied
        effective = max(applied, min(1.0, observed))
        fraction_delta = max(0.0, effective - applied)
        if order.get("reverse") and side == "매도":
            base_t = _as_float(meta.get("reverse_base_t", order.get("reverse_base_t")))
            factor = _as_float(meta.get("reverse_t_factor", order.get("reverse_factor", 1.0)))
            delta = round(-base_t * (1.0 - factor) * fraction_delta, 4)
        else:
            target = _as_float(meta.get("reverse_t_target", order.get("reverse_t_target")))
            if (
                _as_int(meta.get("reverse_t_rule", order.get("reverse_t_rule"))) == 2
                and applied <= 1e-12
                and fraction_delta > 1e-12
            ):
                # 원문: 매수 T = 직전 T + (분할수 - 직전 T) × 0.25. 직전 T 는 이 항목 앞까지의 기대 원장을
                # 독립 재생해 구하고, 정산이 기록한 목표값을 신뢰하지 않습니다.
                splits_v = _as_int(meta.get("reverse_splits", order.get("reverse_splits")))
                prior_t = _replay_ledger({
                    "start_T": round(start_t, 4),
                    # 리버스 정산은 일반 정산(늦은 매도 재분류 등)보다 먼저 일어나므로, 이번 실행 전에 이미 있던
                    # 항목은 정산 전(before) 값으로 재생합니다 (같은 실행의 뒤 개정이 직전 T 에 섞이지 않게).
                    "entries": [
                        before_entries.get(k) or expected_entries[k]
                        for k in sorted(expected_entries, key=lambda value: int(value))
                        if int(k) < int(seq)
                    ],
                })
                target = round((splits_v - prior_t) * 0.25, 4) if splits_v > 0 else target
            delta = round(target * fraction_delta, 4)
        entry = dict(expected_entries.get(seq) or actual)
        expected_entries[seq] = {
            "seq": int(seq),
            "kind": "reverse_sell" if side == "매도" else "reverse_buy",
            "odno": odno,
            "delta": delta,
        }
        if position is not None:
            position = (
                max(0, position - _as_int(order.get("qty_delta")))
                if side == "매도"
                else position + _as_int(order.get("qty_delta"))
            )

    expected_ledger = {
        "start_T": round(start_t, 4),
        "entries": [
            expected_entries[seq]
            for seq in sorted(expected_entries, key=lambda value: int(value))
        ],
    }

    # 순투입금 — 필수 체결 전체(추가매수/T효과 0 포함)를 보유 궤적으로 독립 계산합니다.
    return problems, expected_ledger, expected_money


def _expected_ledger_problems(expected_ledger, actual_ledger):
    """재구성한 기대 원장과 실제 원장을 비교합니다 (기존/신규 항목 모두)."""
    problems = []
    expected = {
        str(e.get("seq")): e for e in (expected_ledger or {}).get("entries") or []
    }
    actual = {
        str(e.get("seq")): e for e in (actual_ledger or {}).get("entries") or []
    }
    for seq, exp in expected.items():
        act = actual.get(seq)
        if act is None:
            problems.append(f"원장({seq}) 누락")
            continue
        if exp.get("kind") == "sell":
            if abs(_as_float(exp.get("factor")) - _as_float(act.get("factor"))) > 1e-9:
                problems.append(
                    f"원장({seq}) 매도 배율 불일치: 기록 {act.get('factor')} "
                    f"vs 독립 계산 {exp.get('factor')}"
                )
            if exp.get("basis") is not None and abs(
                _as_int(exp.get("basis")) - _as_int(act.get("basis"))
            ) > 1:
                problems.append(
                    f"원장({seq}) 매도 기준선 불일치: 기록 {act.get('basis')} "
                    f"vs 독립 계산 {exp.get('basis')}"
                )
        else:
            for key in ("delta", "base_t", "factor", "target"):
                if key in exp and abs(
                    _as_float(exp.get(key)) - _as_float(act.get(key))
                ) > 0.01:
                    problems.append(
                        f"원장({seq}) {key} 불일치: 기록 {act.get(key)} "
                        f"vs 독립 계산 {exp.get(key)}"
                    )
    return problems


def _recompute_expected_ordered(evidence):
    """
    순서 원장(evidence_version 2)을 재생해 T/순투입금을 독립 검증합니다.

    evidence 의 t_delta/downstream_factor 를 신뢰하지 않고, 원장 항목과
    원시 누적 체결만으로 순서를 재구성합니다.
    """
    problems: list[str] = []
    if evidence.get("basis_unknown"):
        problems.append("보유수량 기준 미확보로 정산이 보류됐습니다 (검증 불가)")
    problems.extend(_verify_fill_markers(evidence))
    problems.extend(_verify_skipped_unverified(evidence))
    pre_meta = evidence.get("orders_meta_before") or {}
    t_before = evidence.get("T_before")
    money_before = evidence.get("net_invested_before")
    if t_before is None or money_before is None:
        return ["정산 전 T/순투입금 기준이 근거에 없습니다 (검증 불가)"], None, None
    t_before = float(t_before)
    money = float(money_before)

    ledger_before = evidence.get("ledger_before")
    ledger_after = evidence.get("ledger_after")
    if not isinstance(ledger_after, dict):
        return ["순서 원장(ledger_after)이 없습니다 (검증 불가)"], None, None
    if "start_T" not in ledger_after:
        if ledger_after.get("entries"):
            return ["순서 원장(ledger_after)에 start_T 가 없습니다 (검증 불가)"], None, None
        ledger_after = dict(ledger_after)
        ledger_after["start_T"] = (
            0.0
            if (evidence.get("settlement_mode") or evidence.get("mode")) == "full_reinference"
            else _as_float(t_before)
        )
        evidence = dict(evidence)
        evidence["ledger_after"] = ledger_after
    if ledger_before is None:
        ledger_before = {}
    if not isinstance(ledger_before, dict):
        return ["순서 원장(ledger_before) 형식 오류 (검증 불가)"], None, None

    # ── 원장 자체 형식/순서 검증 ────────────────────────────────
    for label, ledger in (("before", ledger_before), ("after", ledger_after)):
        entries = ledger.get("entries") or []
        seqs = []
        for entry in entries:
            try:
                seqs.append(int(entry.get("seq")))
            except (TypeError, ValueError):
                problems.append(f"원장({label}) seq 형식 오류")
        if len(seqs) != len(set(seqs)):
            problems.append(f"원장({label}) seq 중복")
        if seqs != sorted(seqs):
            problems.append(f"원장({label}) 적용 순서가 seq 순서와 다릅니다")
        after_seqs = [int(e.get("seq", 0) or 0) for e in entries]
        if after_seqs and after_seqs != list(
            range(after_seqs[0], after_seqs[0] + len(after_seqs))
        ):
            problems.append(f"원장({label}) seq 연속성 오류")

    mode = evidence.get("settlement_mode") or evidence.get("mode")
    if mode not in ("incremental", "full_reinference"):
        problems.append("정산 모드가 없거나 알 수 없습니다 (검증 불가)")
        return problems, None, None
    independent_problems, expected_ledger, expected_money = (
        _independent_expected_ordered(evidence)
    )
    problems.extend(independent_problems)
    if mode == "full_reinference":
        # 전체 재추정은 T=0에서 시작해야 합니다 (과거 원장을 승계하지 않음).
        if abs(float(ledger_after.get("start_T") or 0.0)) > 1e-9:
            problems.append("전체 재추정 원장의 start_T 가 0이 아닙니다")
    else:
        replay_before = _replay_ledger(ledger_before, default_start=t_before)
        if abs(replay_before - t_before) > 0.01:
            problems.append(
                f"정산 전 원장 재생값 {replay_before:.4f} ≠ 기록 T_before {t_before:.4f}"
            )
        if ledger_before.get("entries") and ledger_before.get("start_T") is None:
            # entries 가 있는데 기준 start_T 가 없는 원장은, 정산 후 start_T 값(0 포함)과 무관하게 비정상입니다.
            problems.append("원장 start_T 가 정산 전 항목이 있는 원장에서 비어 있습니다 (비정상 원장)")
        # 정산 전 원장이 완전히 비어 있고(start_T·entries 없음) 이번 정산이 처음 기준을 확정하는 경우만 비교에서 제외합니다.
        # start_T 가 없는데 entries 가 있는 원장은 비정상이므로 계속 비교(실패)합니다.
        if ledger_before and (
            ledger_before.get("start_T") is not None or ledger_before.get("entries")
        ) and abs(
            float(ledger_after.get("start_T") or 0.0)
            - float(ledger_before.get("start_T") or 0.0)
        ) > 1e-9:
            problems.append("원장 start_T 가 정산 중 변경됐습니다")

    before_by_seq = (
        {}
        if mode == "full_reinference"
        else {str(e.get("seq")): e for e in (ledger_before.get("entries") or [])}
    )
    after_by_seq = {
        str(e.get("seq")): e for e in (ledger_after.get("entries") or [])
    }
    # 기존 원장 항목은 사라지면 안 됩니다 (누락 검출).
    for seq, old in before_by_seq.items():
        if seq not in after_by_seq:
            problems.append(f"원장({seq}) 항목 누락")
    # 매도 재분류 외 기존 항목 변조 금지.
    for seq, old in before_by_seq.items():
        new = after_by_seq.get(seq)
        if not new:
            continue
        if old.get("kind") != new.get("kind"):
            problems.append(f"원장({seq}) kind 변조")
        if old.get("kind") != "sell":
            for key in ("delta", "base_t", "factor", "target", "fill_fraction"):
                if old.get(key) != new.get(key):
                    problems.append(f"매도/매수 원장({seq}) {key} 변조")
    for seq, entry in after_by_seq.items():
        kind = entry.get("kind")
        if kind in ("buy", "reverse_buy") and "factor" in entry:
            problems.append(f"매도/매수 원장({seq}) factor 필드 변조")
        if kind == "sell" and "delta" in entry:
            problems.append(f"매도/매수 원장({seq}) delta 필드 변조")

    orders = evidence.get("orders") or []
    fill_index = _fill_index_by_odno(evidence.get("fills") or [])
    seen_seq: dict[str, dict] = {}
    applied_seq = []
    previous_new_seq = -1
    new_seqs = set(after_by_seq) - set(before_by_seq)
    for order in orders:
        odno = str(order.get("odno"))
        seq = order.get("ledger_seq")
        if seq is None:
            continue
        key = str(seq)
        applied_seq.append(seq)
        if key in seen_seq:
            problems.append(f"주문 {odno} ledger_seq 중복 ({seq})")
            continue
        seen_seq[key] = order
        entry = after_by_seq.get(key)
        if entry is None:
            problems.append(f"주문 {odno} 의 원장 항목({seq}) 누락")
            continue
        expected_kind = "sell" if order.get("side") == "매도" else "buy"
        if order.get("reverse"):
            expected_kind = "reverse_sell" if order.get("side") == "매도" else "reverse_buy"
        if entry.get("kind") != expected_kind:
            problems.append(f"주문 {odno} 원장 kind 불일치")
        if key in new_seqs:
            try:
                seq_int = int(seq)
            except (TypeError, ValueError):
                seq_int = previous_new_seq
            if seq_int < previous_new_seq:
                problems.append(f"주문 {odno} 적용 순서가 원장 순서와 다릅니다")
            previous_new_seq = max(previous_new_seq, seq_int)

        raw = _match_fill_for_meta(
            odno, {**(pre_meta.get(odno) or {}), **order}, fill_index
        ) or {}
        raw_qty = int(raw.get("qty") or 0)
        raw_amount = float(raw.get("amount") or 0.0)
        qty_delta = int(order.get("qty_delta") or 0)
        amount_delta = float(order.get("amount_delta") or 0.0)
        if qty_delta > raw_qty:
            problems.append(
                f"{odno} 적용 수량 {qty_delta}주 가 누적 체결 {raw_qty}주 를 초과합니다"
            )
        if order.get("side") == "매수" and amount_delta > raw_amount + 0.01:
            problems.append(
                f"{odno} 적용 금액 ${amount_delta:.2f} 가 누적금액 "
                f"${raw_amount:.2f} 를 초과합니다"
            )

        if entry.get("kind") == "sell":
            factor = float(order.get("factor", entry.get("factor", 1.0)) or 0.0)
            if abs(factor - float(entry.get("factor", 1.0) or 0.0)) > 1e-9:
                problems.append(f"{odno} 매도 배율이 원장과 다릅니다")
            basis = int(order.get("basis") or 0)
            cumulative = int(order.get("cumulative_qty") or 0)
            if "basis" in entry and basis and abs(float(entry.get("basis") or 0) - basis) > 1:
                problems.append(f"{odno} 매도 기준선이 원장과 다릅니다")
            if basis > 0 and cumulative > 0:
                expected_factor = _classify_sell_ratio(cumulative / basis)
                if abs(expected_factor - factor) > 1e-6:
                    problems.append(
                        f"{odno} 매도 분류 불일치: 적용 배율 {factor} "
                        f"vs 기준 {basis}주·누적 {cumulative}주 기준 {expected_factor}"
                    )
            # 신규 매도 항목은 seq 직전까지 재생한 T에서 기여분을 독립 계산합니다.
            if str(seq) in new_seqs:
                before_entries = [
                    e for e in (ledger_after.get("entries") or [])
                    if int(e.get("seq", 0) or 0) < int(seq)
                ]
                t_at_entry = _replay_ledger(
                    {"start_T": ledger_after.get("start_T"), "entries": before_entries},
                    default_start=0.0,
                )
                expected_delta = t_at_entry * (factor - 1.0)
                recorded = float(order.get("t_delta") or 0.0)
                if abs(recorded - expected_delta) > 0.01:
                    problems.append(
                        f"{odno} T 델타 불일치: 기록 {recorded:.4f} "
                        f"vs 독립 재계산 {expected_delta:.4f}"
                    )
        elif entry.get("kind") in ("buy", "reverse_buy", "reverse_sell"):
            old_entry = before_by_seq.get(str(seq)) or {}
            expected_delta = float(entry.get("delta", 0.0) or 0.0) - float(
                old_entry.get("delta", 0.0) or 0.0
            )
            recorded = float(order.get("t_delta") or 0.0)
            if abs(recorded - expected_delta) > 0.01:
                problems.append(
                    f"{odno} T 델타 불일치: 기록 {recorded:.4f} "
                    f"vs 독립 재계산 {expected_delta:.4f}"
                )

    if evidence.get("applied_seq") is not None:
        recorded_applied = [
            seq for seq in evidence.get("applied_seq") if seq is not None
        ]
        if recorded_applied != applied_seq:
            problems.append("적용 순서(applied_seq)가 주문 순서와 다릅니다")

    # 새 원장 항목이 주문 근거와 연결되지 않으면 누락입니다.
    for seq in new_seqs:
        entry = after_by_seq[seq]
        if entry.get("kind") in ("sell", "buy", "reverse_sell", "reverse_buy"):
            if seq not in seen_seq:
                problems.append(f"원장 항목({seq}, {entry.get('kind')})에 대응하는 주문 근거 누락")

    if expected_ledger is not None:
        problems.extend(_expected_ledger_problems(expected_ledger, ledger_after))

    expected_t = (
        _replay_ledger(expected_ledger)
        if expected_ledger is not None
        else _replay_ledger(ledger_after)
    )
    recorded_t = evidence.get("T_after")
    if recorded_t is not None and abs(float(recorded_t) - expected_t) > 0.01:
        problems.append(
            f"T 불일치: 정산 결과 {float(recorded_t):.4f} vs 근거 재계산 {expected_t:.4f}"
        )

    # T 델타 합계 = 실제 T 변화량 (개별 t_delta 변조 검출)
    total_delta = sum(float(o.get("t_delta") or 0.0) for o in orders)
    start_for_delta = 0.0 if mode == "full_reinference" else t_before
    if abs(total_delta - (expected_t - start_for_delta)) > 0.01:
        problems.append(
            f"T 델타 불일치: 근거 합계 {total_delta:.4f} vs 실제 변화 "
            f"{expected_t - start_for_delta:.4f}"
        )

    # 순투입금 — 검증기가 정산 후 금액을 신뢰하지 않고 원시 체결/마커로 재계산합니다.
    if expected_money is not None:
        money = expected_money
    recorded_money = evidence.get("net_invested_after")
    if recorded_money is not None and abs(float(recorded_money) - money) > 0.05:
        problems.append(
            f"순투입금 불일치: 정산 결과 ${float(recorded_money):.2f} "
            f"vs 근거 재계산 ${money:.2f}"
        )
    return problems, round(expected_t, 4), money


def _recompute_expected(evidence):
    """
    정산 근거를 **독립적으로 대조**합니다.

    2026-10-22 T 가 13.375 → 3.3438 로 잘못 갱신됐는데 검증은 "이상 없음"을 보고했습니다.
    근거에 기록된 주문별 적용 내역을 원시 체결 데이터와 대조하고,
    (1) 매도 분류(배율)를 기준선에서 **독립 계산**해 적용 배율과 비교하고,
    (2) T 변화·순투입금 산술을 기록된 델타로 **재계산**해 실제 결과와 비교합니다.

    Returns:
        tuple: (문제 목록, 예상 T, 예상 순투입금)
    """
    problems: list[str] = []
    if not evidence:
        return ["정산 근거 파일 없음 — 검증 불가"], None, None
    if evidence.get("basis_unknown"):
        problems.append("보유수량 기준 미확보로 정산이 보류됐습니다 (검증 불가)")

    t_before = evidence.get("T_before")
    money_before = evidence.get("net_invested_before")
    if t_before is None or money_before is None:
        problems.append("정산 전 T/순투입금 기준이 근거에 없습니다 (검증 불가)")
        return problems, None, None

    t_value = float(t_before)
    money = float(money_before)
    orders = evidence.get("orders") or []
    fill_index = _fill_index_by_odno(evidence.get("fills") or [])
    unreg_shares = _unregistered_expected_shares(
        orders, evidence.get("fills") or []
    )
    problems.extend(_verify_fill_markers(evidence))
    problems.extend(_verify_skipped_unverified(evidence))

    # 묶음 직전 보유량 (독립 계산) — 매도 기준선 대조에 사용
    position = None
    balance = evidence.get("balance_qty")
    if isinstance(balance, int):
        net_batch = 0
        for o in orders:
            q = int(o.get("qty_delta") or 0)
            net_batch += q if o.get("side") == "매수" else -q
        position = balance - net_batch

    # 같은 evidence 안에서 같은 매도 주문이 반복되면(부분체결) 최초 기준을 추적합니다.
    sell_seen: dict[str, tuple[float, float]] = {}
    for o in orders:
        odno = str(o.get("odno"))
        side = o.get("side")
        qty_delta = int(o.get("qty_delta") or 0)
        amount_delta = float(o.get("amount_delta") or 0)
        raw = _match_fill_for_meta(odno, o, fill_index) or {}
        raw_qty = int(raw.get("qty") or 0)
        raw_amount = float(raw.get("amount") or 0)

        # ① 적용 델타는 원시 누적 체결을 넘을 수 없습니다
        if qty_delta > raw_qty:
            problems.append(
                f"{odno} 적용 수량 {qty_delta}주 가 누적 체결 {raw_qty}주 를 초과합니다"
            )
        if side == "매수" and amount_delta > raw_amount + 0.01:
            problems.append(
                f"{odno} 적용 금액 ${amount_delta:.2f} 가 누적금액 "
                f"${raw_amount:.2f} 를 초과합니다"
            )

        if side == "매수":
            money += amount_delta
            if position is not None:
                position += qty_delta
            # T 변화 독립 재계산
            if o.get("unregistered"):
                # 미등록 매수: 정산의 t_target/t_delta 를 신뢰하지 않고
                # 건수 폴백 분배를 재구현해 검증합니다.
                expected_share = unreg_shares.get(odno, 0.0)
                t_value += expected_share
                recorded_share = float(o.get("t_delta") or 0.0)
                if abs(recorded_share - expected_share) > 0.01:
                    problems.append(
                        f"{odno} 미등록매수 T 배분 불일치: 기록 {recorded_share:.4f} "
                        f"vs 독립 계산 {expected_share:.4f}"
                    )
            elif o.get("reverse"):
                target_used = float(o.get("reverse_t_target") or 0.0)
                fraction_delta_v = float(o.get("fill_fraction_delta") or 0.0)
                fraction_v = float(o.get("fill_fraction") or 0.0)
                if (
                    int(o.get("reverse_t_rule") or 0) == 2
                    and fraction_delta_v > 1e-12
                    and abs(fraction_v - fraction_delta_v) < 1e-9   # 첫 반영: 이후 부분체결은 확정된 목표값을 씁니다
                ):
                    # 쿼터매수 T 효과는 원문대로 '직전 T' 기준(직전 T + (분할수 - 직전 T) × 0.25).
                    # 기록된 목표값을 신뢰하지 않고, 이 지점까지 재생한 T 로 독립 재계산합니다.
                    splits_v = int(o.get("reverse_splits") or 0)
                    expected_target = round((splits_v - t_value) * 0.25, 4) if splits_v > 0 else None
                    if expected_target is None or abs(expected_target - target_used) > 0.01:
                        problems.append(
                            f"{odno} 리버스 쿼터매수 T 효과 불일치: 기록 {target_used:.4f} "
                            f"vs 직전 T({t_value:.4f}) 기준 독립 계산 "
                            f"{'계산 불가(분할수 없음)' if expected_target is None else f'{expected_target:.4f}'}"
                        )
                    if expected_target is not None:
                        target_used = expected_target
                t_value += target_used * fraction_delta_v
                if position is not None:
                    position += qty_delta
            else:
                t_target = float(o.get("t_target") or 0.0)
                total_qty = int(o.get("total_qty") or 0)
                if not o.get("is_additional") and total_qty > 0 and t_target > 0:
                    t_value += (qty_delta / total_qty) * t_target
        else:
            if o.get("reverse"):
                base_t = float(o.get("reverse_base_t") or 0.0)
                factor = float(o.get("reverse_factor", 1.0))
                # 첫 적용은 정산 전 T와 identity factor(1.0)에서 독립 재계산합니다.
                # (evidence의 t_before/factor_before를 신뢰하지 않습니다)
                tb = t_value
                fb = 1.0
                base = factor
                downstream = 1.0
                t_value = max(0.0, t_value + tb * (base - fb) * downstream)
                money -= amount_delta
                if position is not None:
                    position = max(0, position - qty_delta)
                continue
            # ② 매도 분류를 기준선에서 독립 계산해 적용 배율과 대조
            basis = int(o.get("basis") or 0)
            cumulative = int(o.get("cumulative_qty") or 0)
            applied = float(o.get("factor", 1.0))
            # 첫 체결이 이번 묶음에 있으면 기준선을 독립 계산해 대조합니다.
            # (이전 실행에서 일부 체결된 주문은 기준선이 이미 확정되어 있으므로 기록값을 씁니다)
            prev_cumulative = int(o.get("prev_cumulative_qty") or 0)
            check_basis = basis
            if prev_cumulative == 0 and position is not None:
                check_basis = int(position)
                if basis and abs(basis - check_basis) > 1:
                    problems.append(
                        f"{odno} 보유수량 기준 불일치: 기록 {basis}주 vs 독립 계산 {check_basis}주"
                    )
            expected_factor = None
            if check_basis > 0 and cumulative > 0:
                expected_factor = _classify_sell_ratio(cumulative / check_basis)
                if abs(expected_factor - applied) > 1e-6:
                    problems.append(
                        f"{odno} 매도 분류 불일치: 적용 배율 {applied} "
                        f"vs 기준 {check_basis}주·누적 {cumulative}주 기준 {expected_factor} "
                        f"— T 분류 오류 가능"
                    )
            # ③ T 변화 독립 재계산 — 근거의 t_before/factor_before로 매도 기여분만 조정
            # (기록된 t_delta를 그대로 합산하면 근거 오류를 그대로 통과시킵니다)
            raw_before = o.get("t_before")
            raw_factor_before = o.get("factor_before")
            try:
                fb = float(raw_factor_before) if raw_factor_before is not None else None
            except (TypeError, ValueError):
                fb = None
            try:
                tb = float(raw_before) if raw_before is not None else None
            except (TypeError, ValueError):
                tb = None
            if prev_cumulative == 0:
                # 첫 적용은 기록된 기준값을 신뢰하지 않고, 순서대로 재생한
                # 실행 전 T와 identity factor(1.0)에서 독립 재계산합니다.
                tb, fb = t_value, 1.0
            elif fb is None or tb is None:
                if odno in sell_seen:
                    tb, _ = sell_seen[odno]
                    fb = sell_seen[odno][1]
                elif prev_cumulative == 0:
                    tb, fb = t_value, applied
                else:
                    problems.append(
                        f"{odno} 매도 근거에 t_before/factor_before가 없어 "
                        f"T를 독립 재계산할 수 없습니다 (검증 불가 항목)"
                    )
                    tb, fb = t_value, applied
            assert tb is not None and fb is not None  # 위 분기에서 모두 확정됨
            t_old = t_value
            if expected_factor == 0.0:
                # 전량매도 — 정산은 T=0·순투입금=0으로 확정합니다
                t_value = 0.0
                money = 0.0
            else:
                base = expected_factor if expected_factor is not None else applied
                downstream = float(o.get("downstream_factor", 1.0) or 0.0)
                t_value = t_value + tb * (base - fb) * downstream
                # 첫 적용은 후속 배율을 1로 확정합니다.
                if prev_cumulative == 0:
                    downstream = 1.0
                money -= amount_delta
            sell_seen[odno] = (tb, applied)
            # 기록 델타와 독립 재계산 값이 다르면 근거 자체가 불일치합니다
            # (전량매도는 T=0 확정이므로 별도 비교하지 않습니다)
            if expected_factor != 0.0:
                recorded = float(o.get("t_delta") or 0.0)
                # 첫 적용은 identity factor에서 독립 재계산하므로 recorded와 비교하지 않습니다.
                if prev_cumulative != 0 or recorded != 0:
                    if abs(recorded - (t_value - t_old)) > 0.01:
                        problems.append(
                            f"{odno} T 델타 불일치: 기록 {recorded:.4f} "
                            f"vs 독립 재계산 {t_value - t_old:.4f}"
                        )
            if position is not None:
                position = max(0, position - qty_delta)
    return problems, round(t_value, 4), round(money, 2)


def _verify_evidence_ordered(evidence):
    """순서 원장 경로 — 재계산이 실제 값 대조까지 수행합니다."""
    problems, _expected_t, _expected_money = _recompute_expected_ordered(evidence)
    return problems


def _verify_evidence(evidence):
    """정산 근거로 예상 T/순투입금을 계산해 실제 값과 대조합니다."""
    orders = (evidence or {}).get("orders") or []
    ledger_after = (evidence or {}).get("ledger_after") or {}
    has_ledger_entries = bool(
        isinstance(ledger_after, dict) and ledger_after.get("entries")
    )
    if evidence and (
        evidence.get("evidence_version") == 2
        or has_ledger_entries
        or any(o.get("ledger_seq") is not None for o in orders)
    ):
        # 버전 없는/알 수 없는 근거를 레거시 경로로 조용히 통과시키지 않습니다.
        if evidence.get("evidence_version") != 2:
            return ["정산 근거 버전(evidence_version)이 2가 아닙니다 (검증 불가)"]
        return _verify_evidence_ordered(evidence)
    problems, expected_t, expected_money = _recompute_expected(evidence)
    if expected_t is None:
        return problems
    actual_t = evidence.get("T_after")
    actual_money = evidence.get("net_invested_after")
    if actual_t is not None and abs(float(actual_t) - expected_t) > 0.01:
        problems.append(
            f"T 불일치: 정산 결과 {float(actual_t):.4f} vs 근거 재계산 {expected_t:.4f}"
        )
    if actual_money is not None and abs(float(actual_money) - expected_money) > 0.05:
        problems.append(
            f"순투입금 불일치: 정산 결과 ${float(actual_money):.2f} "
            f"vs 근거 재계산 ${expected_money:.2f}"
        )
    return problems


def verify_evidence_masked(evidence):
    """메모리 근거를 검증하고 **원문 주문번호를 마스킹한** 문제 목록을 반환합니다.

    파일 경로(`verify_evidence_file`)와 파이프라인 저장 전 게이트가 같은 마스킹을
    쓰도록 합니다. Evidence 자체(암호화 artifact)는 원문을 유지합니다.
    """
    return _mask_problem_messages(_verify_evidence(evidence), evidence)


def _symbol_executed_count(text, symbol):
    """로그의 **종목별** 실행 결과 라인에서 성공 건수를 읽습니다.

    실제 출력 형식 (trading_bot.py `[실행 결과]`):
        ``  {symbol}: 성공 N건 / 예약 N건 / 실패 N건``
    전체 합계(`합계: ...`)나 다른 종목 라인을 부분 매칭하지 않도록
    줄 시작 + 정확한 심볼 + 콜론으로 고정합니다.

    Returns:
        tuple: (라인 발견 여부, 성공 건수)
    """
    line = re.compile(
        rf"^[ \t]*{re.escape(symbol)}:[ \t]*성공[ \t]+(\d+)건"
        rf"[ \t]*/[ \t]*예약[ \t]+\d+건"
        rf"[ \t]*/[ \t]*실패[ \t]+\d+건[ \t]*$",
        re.MULTILINE,
    )
    match = line.search(text or "")
    if not match:
        return False, 0
    return True, int(match.group(1))


def _verify_t_transitions(text, symbol, rows, balance_qty):
    """로그의 T 전이를 실제 정산 출력 형식 그대로 해석해 검증합니다.

    지원하는 실제 로그 형식 (state.py / trading_bot.py):
      - 일반매수: ``→ 매수 체결 (dt): odno=.. 부분체결(a/b) → ΔT=x → T=y``
      - 미등록매수: ``→ 매수 체결 (dt): 미등록매수 N건 → T += x → T=y``
      - 추가매수: ``→ 매수 체결 (dt): 추가매수(odno=..) 제외 → T 변경 없음``
      - 매도: ``→ 매도 체결 (dt): 쿼터매도 (비율=0.25, 기준 100주, 누적 25주, 보유 75주) → T=y``
        (기존 단순 형식 ``(비율=0.25)`` / ``(비율=0.25, 보유 75주)`` 도 지원)
      - 지연매수: ``→ 지연 체결 반영: .. → ΔT=x → T=y``
      - 지연매도: ``→ 지연 체결 반영: .. 매도 N주 추가 (누적 M주) → T=y``
      - 리버스: ``→ 리버스 매도/매수 체결 반영: odno=.., (a/b)`` — T 가 로그에 없으므로
        전이 재생에서는 제외하고 근거 파일(evidence) 검증에 맡깁니다.

    해석할 수 없는 체결 형식은 정상으로 넘기지 않고 "로그 검증 불가"로 표시합니다.
    매도 로그 자체가 기준·누적·보유를 담으므로, 워터마크/잔고로 비율을 다시 계산하는
    중복 검산은 하지 않습니다.
    """
    problems: list[str] = []

    # 종목별 섹션만 봅니다 (전이 로그에는 종목명이 없어 섹션으로 구분합니다).
    section = text
    marker = f"종목 처리 시작: {symbol} "
    section_start = text.find(marker)
    if section_start != -1:
        section = text[section_start:]
        nxt = section.find("종목 처리 시작: ", len(marker))
        if nxt != -1:
            section = section[:nxt]

    m_before = re.search(
        rf"\[상태\] {re.escape(symbol)} 상태 로드 완료 → T=([0-9.]+), 마지막 갱신: (\S+)",
        section,
    )
    m_after = re.search(
        rf"\[상태\] {re.escape(symbol)} T값 업데이트 완료 → T=([0-9.]+)",
        section,
    )
    if not m_before or not m_after:
        # 정산이 수행되지 않은 실행(휴장/조기 종료)은 비교할 전이가 없습니다.
        return problems
    t_before = float(m_before.group(1))
    t_after = float(m_after.group(1))

    number = r"-?[0-9]+(?:\.[0-9]+)?"
    buy_delta_re = re.compile(
        rf"→ 매수 체결 \([^)]*\):.*?→ ΔT=({number}) → T=({number})"
    )
    buy_count_re = re.compile(
        rf"→ 매수 체결 \([^)]*\):.*?→ T \+= ({number}) → T=({number})"
    )
    sell_re = re.compile(
        rf"→ 매도 체결 \([^)]*\):\s*(\S+)\s+\(([^)]*)\)\s*→\s*T=({number})"
    )
    late_buy_re = re.compile(
        rf"→ 지연 체결 반영:.*?→ ΔT=({number}) → T=({number})"
    )
    late_sell_re = re.compile(
        rf"→ 지연 체결 반영:.*?매도\s+[0-9]+주 추가.*?→\s*T=({number})"
    )
    reverse_re = re.compile(r"→ 리버스 (?:매도|매수) 체결 반영:")
    reverse_format_re = re.compile(
        rf"→ 리버스 (?:매도|매수) 체결 반영:\s*odno=\S+,\s*\({number}/{number}\)"
    )
    no_change_re = re.compile(r"T 변경 없음")

    saw_reverse = bool(reverse_re.search(section))
    saw_t_transition = False
    t_running = t_before

    for line in section.splitlines():
        if reverse_re.search(line):
            if not reverse_format_re.search(line):
                problems.append(
                    f"{symbol} 로그 검증 불가: 해석할 수 없는 리버스 체결 형식 — {line.strip()}"
                )
            # 리버스 T 변화는 로그에 T 값이 없습니다 — 근거 파일에서 검증합니다.
            continue

        if "→ 매도 체결" in line:
            m_sell = sell_re.search(line)
            if not m_sell:
                problems.append(
                    f"{symbol} 로그 검증 불가: 해석할 수 없는 매도 체결 형식 — {line.strip()}"
                )
                continue
            details = m_sell.group(2)
            has_ratio = "비율=" in details
            if not has_ratio and "보유수량 불명" not in details:
                problems.append(
                    f"{symbol} 로그 검증 불가: 매도 기준/비율 정보가 없습니다 — {line.strip()}"
                )
                continue
            t_running = float(m_sell.group(3))
            saw_t_transition = True

            ratio_m = re.search(r"비율=([0-9.]+)", details)
            basis_m = re.search(r"기준\s+([0-9]+)주", details)
            cumulative_m = re.search(r"누적\s+([0-9]+)주", details)
            if ratio_m and basis_m and cumulative_m:
                basis = int(basis_m.group(1))
                cumulative = int(cumulative_m.group(1))
                if basis > 0:
                    expected_ratio = cumulative / basis
                    if abs(float(ratio_m.group(1)) - expected_ratio) > 0.011:
                        problems.append(
                            f"{symbol} 매도 비율 불일치: 로그 비율={ratio_m.group(1)} "
                            f"vs 누적 {cumulative}주/기준 {basis}주 = {expected_ratio:.2f}"
                        )
            continue

        if "→ 매수 체결" in line:
            m_buy = buy_delta_re.search(line) or buy_count_re.search(line)
            if m_buy:
                delta_t = float(m_buy.group(1))
                logged_t = float(m_buy.group(2))
                # 리버스 체결이 앞서 T를 바꿨지만 로그에는 T 가 없으므로
                # 그 경우에만 ΔT 가산 일치 검사를 생략합니다.
                if not saw_reverse and abs(t_running + delta_t - logged_t) > 0.01:
                    problems.append(
                        f"{symbol} 로그 전이 T 불일치: 이전 T={t_running} + ΔT={delta_t} "
                        f"≠ 기록 T={logged_t}"
                    )
                t_running = logged_t
                saw_t_transition = True
                continue
            if no_change_re.search(line) and "추가매수" in line:
                continue
            problems.append(
                f"{symbol} 로그 검증 불가: 해석할 수 없는 매수 체결 형식 — {line.strip()}"
            )
            continue

        if "→ 지연 체결 반영" in line:
            m_late_buy = late_buy_re.search(line)
            if m_late_buy:
                delta_t = float(m_late_buy.group(1))
                logged_t = float(m_late_buy.group(2))
                if not saw_reverse and abs(t_running + delta_t - logged_t) > 0.01:
                    problems.append(
                        f"{symbol} 로그 전이 T 불일치(지연): 이전 T={t_running} "
                        f"+ ΔT={delta_t} ≠ 기록 T={logged_t}"
                    )
                t_running = logged_t
                saw_t_transition = True
                continue
            m_late_sell = late_sell_re.search(line)
            if m_late_sell:
                t_running = float(m_late_sell.group(1))
                saw_t_transition = True
                continue
            if no_change_re.search(line) and "추가매수" in line:
                continue
            problems.append(
                f"{symbol} 로그 검증 불가: 해석할 수 없는 지연 체결 형식 — {line.strip()}"
            )
            continue

    if saw_t_transition:
        if abs(t_running - t_after) > 0.0001:
            problems.append(
                f"{symbol} 로그 내 T 전이({t_running}) ≠ 최종 T({t_after})"
            )
    elif not saw_reverse and abs(t_before - t_after) > 0.0001:
        problems.append(
            f"{symbol} 로그에 T 변경 전이가 없습니다 (T={t_before} → {t_after}) — 검증 불가"
        )
    return problems


def _cycle_ymd(value):
    """사이클 경계 날짜를 YYYYMMDD 로 정규화합니다 (형식 불명이면 "")."""
    raw = str(value or "").replace("-", "").strip()
    if len(raw) >= 8 and raw[:8].isdigit():
        return raw[:8]
    return ""


def _cycle_event_sort_key(fill, index):
    """사이클 체결 정렬 키 `(시각, 주문번호)` 를 만듭니다.

    `trading_bot._liquidation_boundary_orders` 와 **같은 의미**의 키입니다.
    시각은 ISO/compact 를 모두 UTC epoch 로 정규화하고, 같은 초(같은 시각)는
    주문번호(odno)로 결정합니다. 시각/주문번호를 해석할 수 없으면 None 을
    반환해 호출 측이 "검증 불가"로 처리하게 합니다.

    Returns:
        tuple[float, str, int] | None
    """
    raw_ts = str(fill.get("ts") or "").strip()
    if not raw_ts:
        # evidence 에 ts 가 없으면 ord_dt+ord_tmd 로 보완합니다.
        ord_dt = _cycle_ymd(fill.get("ord_dt"))
        ord_tmd = str(fill.get("ord_tmd") or "").strip()
        if ord_dt and ord_tmd:
            raw_ts = f"{ord_dt}{ord_tmd.zfill(6)}"
    if not raw_ts:
        return None
    epoch = _event_epoch_seconds(raw_ts)
    if epoch is None:
        return None
    odno = str(fill.get("odno") or "").strip()
    if not odno:
        return None
    return (epoch, odno, index)


def _event_epoch_seconds(raw_ts):
    """시각 문자열(ISO8601 또는 YYYYMMDDHHMMSS)을 UTC epoch 초로 변환합니다."""
    text = str(raw_ts or "").strip()
    if not text:
        return None
    try:
        if len(text) >= 14 and text[:14].isdigit():
            parsed = datetime.strptime(text[:14], "%Y%m%d%H%M%S").replace(
                tzinfo=timezone.utc
            )
        else:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError):
        return None


def _select_cycle_fills(fills, cycle_start, cycle_end):
    """원시 체결 목록에서 **한 사이클 구간**의 체결을 독립적으로 골라냅니다.

    `trading_bot._liquidation_boundary_orders` 와 같은 규칙(시각/주문번호 순,
    첫 전량매도까지)을 검증기에서 **다시 구현**합니다. 리포트 생성 코드를
    재사용하지 않으므로, evidence 가 조작되면 경계 선택에서 드러납니다.

    정렬은 `(시각, 주문번호)` 로 **의미를 맞춥니다**. 같은 시각에 청산/재매수가
    섞여 있고 주문번호로도 순서를 확정할 수 없으면 "검증 불가" 문제를 남깁니다.
    매도가 매수 누적을 초과하면(매수 이력 누락) 0 으로 clamp 하지 않고 실패로
    처리합니다. 청산 이벤트가 없으면 `event=None` 으로 반환합니다.

    Returns:
        tuple[list[dict], list[str], dict | None]:
            (선택된 체결, 문제 목록, 청산 이벤트 fill 또는 None)
    """
    problems = []
    rows = []
    seen_keys = {}
    for index, fill in enumerate(fills or []):
        if not isinstance(fill, dict):
            continue
        side = str(fill.get("side") or "")
        if side not in ("매수", "매도"):
            continue
        ord_dt = _cycle_ymd(fill.get("ord_dt"))
        if not ord_dt:
            problems.append(
                f"사이클 체결 {fill.get('odno') or '(odno 없음)'} 에 ord_dt 가 없습니다 "
                "(검증 불가)"
            )
            continue
        if cycle_start and ord_dt < cycle_start:
            continue
        if cycle_end and ord_dt > cycle_end:
            continue
        try:
            qty = float(fill.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0.0
        if qty <= 0:
            continue
        sort_key = _cycle_event_sort_key(fill, index)
        if sort_key is None:
            problems.append(
                f"사이클 체결 {fill.get('odno') or '(odno 없음)'} 의 시각/주문번호를 "
                "해석할 수 없습니다 (정렬 순서 확정 불가 — 검증 불가)"
            )
            continue
        # 같은 (시각, 주문번호)가 서로 다른 행으로 중복되면 경계를 확정할 수 없습니다.
        identity = (sort_key[0], sort_key[1])
        if identity in seen_keys:
            problems.append(
                f"사이클 체결 {sort_key[1]} 가 같은 시각에 중복되어 순서를 확정할 수 "
                "없습니다 (검증 불가)"
            )
            continue
        seen_keys[identity] = index
        rows.append((sort_key, side, qty, fill))
    rows.sort(key=lambda item: item[0])
    selected = []
    net_qty = 0.0
    for _sort_key, side, qty, fill in rows:
        selected.append(fill)
        if side == "매수":
            net_qty += qty
            continue
        before = net_qty
        if before <= 0:
            problems.append(
                f"사이클 체결 {fill.get('odno') or '(odno 없음)'} 매도 {qty:g}주에 "
                "대응할 매수 이력이 없습니다 (검증 불가)"
            )
            return selected, problems, None
        if qty > before + 1e-9:
            problems.append(
                f"사이클 체결 {fill.get('odno') or '(odno 없음)'} 매도 {qty:g}주가 "
                f"매수 누적 {before:g}주를 초과합니다 (매수 이력 누락 — 검증 불가)"
            )
            return selected, problems, None
        net_qty = before - qty
        if net_qty <= 1e-9:
            # 첫 전량매도(청산) 까지만 — 같은 날 재매수는 제외.
            return selected, problems, fill
    return selected, problems, None


def _expected_cycle_seed(evidence, step):
    """evidence 의 **원시 체결**로 next_cycle_seed 를 독립 재계산합니다.

    입력은 사이클 경계(cycle_start/cycle_end), 체결 원시값(qty/price/ord_dt),
    수수료율, 직전 시드뿐입니다. evidence 가 기록한 next_cycle_seed 는
    **대조 대상**일 뿐 기대값으로 신뢰하지 않습니다.

    사이클 구간이 불완전하면(시작일 없음/매수 이력 부족/청산 이벤트 없음/
    정렬 순서 불확정) 숫자를 만들어 내지 않고 `None`(검증 불가)을 반환합니다.

    Returns:
        tuple[float | None, list[str]]: (기대 next_cycle_seed, 문제 목록)
        None 은 입력 부족/형식 오류로 검증 불가를 뜻합니다.
    """
    problems = []
    cycle_start = _cycle_ymd(step.get("cycle_start"))
    cycle_end = _cycle_ymd(step.get("cycle_end"))
    if not cycle_start:
        problems.append(
            "cycle_end.cycle_start 가 없습니다 (사이클 시작을 확인할 수 없어 검증 불가)"
        )
    if not cycle_end:
        problems.append("cycle_end.cycle_end 가 없습니다 (사이클 시드 검증 불가)")
    try:
        seed = float(step.get("seed"))
    except (TypeError, ValueError):
        problems.append("cycle_end.seed(직전 시드)가 없습니다 (사이클 시드 검증 불가)")
        seed = 0.0
    try:
        commission_rate = float(step.get("commission_rate"))
    except (TypeError, ValueError):
        problems.append(
            "cycle_end.commission_rate 가 없습니다 (사이클 시드 검증 불가)"
        )
        commission_rate = 0.0
    try:
        recorded = float(step.get("next_cycle_seed"))
    except (TypeError, ValueError):
        problems.append("cycle_end.next_cycle_seed 가 숫자가 아닙니다")
        recorded = None
    if problems:
        return None, problems

    selected, selection_problems, liquidation_event = _select_cycle_fills(
        evidence.get("fills") or [], cycle_start, cycle_end
    )
    problems.extend(selection_problems)
    if selection_problems:
        return None, problems
    if not selected:
        problems.append("사이클 구간에 체결이 없습니다 (사이클 시드 검증 불가)")
        return None, problems
    buys = [f for f in selected if str(f.get("side")) == "매수"]
    if not buys:
        problems.append(
            "사이클 구간에 매수 체결이 없습니다 (매수 이력 누락 — 검증 불가)"
        )
        return None, problems
    if liquidation_event is None:
        problems.append(
            "사이클 구간에 청산(전량매도) 이벤트가 없습니다 "
            "(사이클 종료가 아니므로 next_cycle_seed 를 검증할 수 없습니다)"
        )
        return None, problems

    total_buy = 0.0
    total_sell = 0.0
    for fill in selected:
        try:
            qty = float(fill.get("qty") or 0)
            price = float(fill.get("price") or 0)
        except (TypeError, ValueError):
            problems.append(
                f"사이클 체결 {fill.get('odno') or '(odno 없음)'} 수량/단가 형식 오류"
            )
            continue
        amount = qty * price
        if str(fill.get("side")) == "매수":
            total_buy += amount
        elif str(fill.get("side")) == "매도":
            total_sell += amount
    estimated_commission = (total_buy + total_sell) * commission_rate
    net_profit = total_sell - total_buy - estimated_commission
    expected_raw = (seed + net_profit) if seed > 0 else 0.0
    expected = round(expected_raw, 2)
    if recorded is not None and abs(round(recorded, 2) - expected) > 0.01:
        problems.append(
            "cycle_end.next_cycle_seed 불일치: evidence="
            f"{recorded:.2f}, 독립 재계산={expected:.2f} "
            f"(seed={seed:.2f}, buy={total_buy:.2f}, sell={total_sell:.2f}, "
            f"commission={estimated_commission:.2f})"
        )
    return expected, problems


def _is_kiwoom_demo(broker, broker_mode):
    return (
        str(broker or "").strip().lower() == "kiwoom"
        and str(broker_mode or "").strip().lower() == "demo"
    )


def _is_nhplug_demo(broker, broker_mode):
    return (
        str(broker or "").strip().lower() == "nhplug"
        and str(broker_mode or "").strip().lower() == "demo"
    )


def _resolve_trusted_kiwoom_guard(explicit=None):
    """신뢰 가능한 현재 기대 가드 — 인자 > EXPECTED_* env(verify job) > 전체 env 계산(거래 job).

    검증 대상 Evidence/스냅샷에서는 절대 도출하지 않습니다. 없으면 None.
    """
    if explicit:
        return explicit
    ns = os.environ.get("EXPECTED_KIWOOM_NAMESPACE", "").strip()
    fp = os.environ.get("EXPECTED_KIWOOM_ACCOUNT_FINGERPRINT", "").strip()
    if ns or fp:
        if not (ns and fp):
            return None
        return {"namespace": ns, "broker": "kiwoom", "broker_mode": "demo", "account_id": fp}
    try:
        import kiwoom_trusted_guard

        return kiwoom_trusted_guard.expected_guard(os.environ)
    except Exception:
        return None


def _kiwoom_guard_problems(evidence, trusted_guard=None):
    import kiwoom_trusted_guard

    expected = _resolve_trusted_kiwoom_guard(trusted_guard)
    if not expected:
        return [
            "Kiwoom Demo 신뢰 기대 가드(epoch+계좌 지문)가 제공되지 않아 "
            "account_guard 를 검증할 수 없습니다"
        ]
    return kiwoom_trusted_guard.record_problems(evidence.get(account_namespace.GUARD_FIELD), expected)


def _is_kis_demo(broker, broker_mode):
    return (
        str(broker or "").strip().lower() == "kis"
        and str(broker_mode or "").strip().lower() == "demo"
    )


def _resolve_trusted_kis_guard(explicit=None):
    """KIS Demo 신뢰 기대 가드 — 인자 > EXPECTED_KIS_* env(verify job) > 전체 env 계산(거래 job).

    Kiwoom 과 같은 패턴이며 Evidence/스냅샷에서는 절대 도출하지 않습니다. 없으면 None.
    """
    if explicit:
        return explicit
    ns = os.environ.get("EXPECTED_KIS_NAMESPACE", "").strip()
    fp = os.environ.get("EXPECTED_KIS_ACCOUNT_FINGERPRINT", "").strip()
    if ns or fp:
        if not (ns and fp):
            return None
        return {"namespace": ns, "broker": "kis", "broker_mode": "demo", "account_id": fp}
    try:
        import kis_trusted_guard

        return kis_trusted_guard.expected_guard(os.environ)
    except Exception:
        return None


def _kis_guard_problems(evidence, trusted_guard=None):
    import kis_trusted_guard

    expected = _resolve_trusted_kis_guard(trusted_guard)
    if not expected:
        return [
            "KIS Demo 신뢰 기대 가드(epoch+계좌 지문)가 제공되지 않아 "
            "account_guard 를 검증할 수 없습니다"
        ]
    return kis_trusted_guard.record_problems(evidence.get(account_namespace.GUARD_FIELD), expected)


def verify_evidence_file(
    evidence_path,
    broker,
    mode,
    run_id=None,
    *,
    retry_num=None,
    code_version=None,
    broker_mode=None,
    final_state=None,
    max_t=None,
    trusted_guard=None,
    trusted_nhplug_epoch=None,
    require_trusted_nhplug_epoch=False,
):
    """정산 근거 파일 1개를 **계좌 API 호출 없이** 검증합니다.

    브로커/모드/run_id/retry_num/code_version/broker_mode 메타가 기대값과
    다르면 검증 불가로 실패합니다.
    `settlement_mode` 별 분기:
      - full_reinference: 원장 start_T == 0 강제
      - incremental: ledger_before 재생값 == T_before 대조

    `final_state` 가 주어지면 **최종 저장 상태**(MAX_T 보정·사이클 후처리 이후)와
    evidence 의 T_after/net_invested_after 를 대조합니다.

    Returns:
        tuple: (ok: bool, problems: list[str])
    """
    path = Path(evidence_path)
    problems: list[str] = []
    if not path.exists():
        return False, [f"정산 근거 파일 없음: {path}"]
    try:
        evidence = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        return False, [f"정산 근거 파일 파싱 실패: {error}"]

    if not isinstance(evidence, dict):
        return False, ["정산 근거 형식 오류 (dict 아님)"]

    ev_broker = str(evidence.get("broker") or "")
    if not ev_broker:
        problems.append("정산 근거에 broker 필드가 없습니다")
    elif broker and ev_broker.lower() != str(broker).lower():
        problems.append(f"broker 불일치: 근거={ev_broker}, 기대={broker}")

    ev_mode = str(evidence.get("mode") or "")
    if not mode:
        # 실행 job 이 모드를 확정하지 못한 경우(조기 실패) 통과시키지 않습니다.
        problems.append("실행 모드가 전달되지 않았습니다 (검증 불가)")
    if not ev_mode:
        problems.append("정산 근거에 mode 필드가 없습니다")
    elif mode and ev_mode.upper() != str(mode).upper():
        problems.append(f"mode 불일치: 근거={ev_mode}, 기대={mode}")

    # NHPlug Demo 계좌/네임스페이스 가드 — 이전(가드 없는) Evidence 를 새 네임스페이스의
    # 정산 근거로 채택하지 않습니다. 계좌 지문 비밀값이 없는 검증 환경에서도 namespace/
    # broker/mode 와 지문 **존재**는 확인할 수 있습니다.
    guard_broker_mode = broker_mode
    if not guard_broker_mode:
        guard_broker_mode = evidence.get("broker_mode")
    if _is_kiwoom_demo(broker or ev_broker, guard_broker_mode):
        # Kiwoom Demo: Evidence 자체가 아니라 **독립적으로 공급된 현재 신뢰 가드**
        # (epoch+계좌 지문)와 정확히 비교합니다. 없으면 검증 불가(fail-closed).
        problems.extend(_kiwoom_guard_problems(evidence, trusted_guard))
    elif _is_kis_demo(broker or ev_broker, guard_broker_mode):
        # KIS Demo: Kiwoom 과 같은 패턴 — 독립 공급된 기대 가드와 정확히 비교 (지문 존재만 보지 않음).
        problems.extend(_kis_guard_problems(evidence, trusted_guard))
    elif (
        trusted_nhplug_epoch is not None or require_trusted_nhplug_epoch
    ) and _is_nhplug_demo(broker or ev_broker, guard_broker_mode):
        # NHPlug Demo 오프라인 검증: verify job 이 거래 job 에서 받은 epoch 로 기대
        # namespace 를 계산합니다 (config.py import 없음, Evidence 에서 도출 금지).
        # 독립 verify 경로(require=True)는 epoch 누락(None)도 helper 가 거부해
        # config 경로로 우회하지 않습니다. 파이프라인 최종 게이트(require=False,
        # epoch 없음)는 기존 config 기반 namespace_for 동작을 유지합니다.
        try:
            expected_namespace = account_namespace.explicit_nhplug_demo_namespace(
                trusted_nhplug_epoch
            )
        except ValueError as error:
            problems.append(str(error))
        else:
            problems.extend(
                account_namespace.guard_problems(
                    evidence.get(account_namespace.GUARD_FIELD),
                    broker=broker or ev_broker,
                    broker_mode=guard_broker_mode,
                    expected_namespace=expected_namespace,
                )
            )
    elif account_namespace.namespace_for(broker or ev_broker, guard_broker_mode):
        problems.extend(
            account_namespace.guard_problems(
                evidence.get(account_namespace.GUARD_FIELD),
                broker=broker or ev_broker,
                broker_mode=guard_broker_mode,
            )
        )

    if run_id is not None and str(evidence.get("run_id") or "") != str(run_id):
        problems.append(
            f"run_id 불일치: 근거={evidence.get('run_id') or '(없음)'}, 기대={run_id}"
        )
    if retry_num is not None and str(evidence.get("retry_num") or "") != str(retry_num):
        problems.append(
            f"retry_num 불일치: 근거={evidence.get('retry_num') or '(없음)'}, "
            f"기대={retry_num}"
        )
    if code_version is not None:
        ev_version = str(evidence.get("code_version") or "")
        if not ev_version:
            problems.append("정산 근거에 code_version 필드가 없습니다")
        elif ev_version != str(code_version):
            problems.append(
                f"code_version 불일치: 근거={ev_version}, 기대={code_version}"
            )
    if broker_mode is not None:
        ev_broker_mode = str(evidence.get("broker_mode") or "")
        if not ev_broker_mode:
            problems.append("정산 근거에 broker_mode 필드가 없습니다")
        elif ev_broker_mode.lower() != str(broker_mode).lower():
            problems.append(
                f"broker_mode 불일치: 근거={ev_broker_mode}, 기대={broker_mode}"
            )

    if final_state is not None:
        expected_T = _as_float(evidence.get("T_after"), 0.0)
        limit = max_t if max_t is not None else evidence.get("max_t")
        if limit is not None:
            try:
                expected_T = min(expected_T, float(limit))
            except (TypeError, ValueError):
                problems.append("evidence max_t 값이 숫자가 아닙니다")
        expected_net = _as_float(evidence.get("net_invested_after"), 0.0)
        expected_cycle_start = None
        expected_seed = None

        # 후처리(MAX_T/사이클 종료/FORCE_T)를 **기록된 순서대로 재생**해 기대
        # 최종값을 독립 계산합니다. evidence 의 T_after/net_invested_after 만
        # 믿으면 후처리로 달라진 저장값을 검증 없이 통과시키게 됩니다.
        post = evidence.get("post_processing") or {}
        steps = post.get("steps") if isinstance(post, dict) else None
        for step in steps or []:
            if not isinstance(step, dict):
                problems.append("post_processing.steps 항목이 dict 가 아닙니다")
                continue
            name = str(step.get("step") or "")
            if name == "max_t":
                expected_T = min(expected_T, _as_float(step.get("after"), expected_T))
            elif name == "force_t":
                expected_T = _as_float(step.get("force_t"), expected_T)
                if abs(expected_T) <= 1e-9:
                    expected_net = 0.0
                    expected_cycle_start = ""
            elif name == "cycle_end":
                if not bool(step.get("new_cycle_started")):
                    expected_T = 0.0
                    expected_net = 0.0
                    expected_cycle_start = ""
                # next_cycle_seed 는 evidence 값을 **기대값으로 신뢰하지 않습니다**.
                # 원시 체결 + 사이클 경계 + 수수료 + 직전 시드로 독립 재계산합니다.
                # (FORCE_T 는 운영자 입력이므로 별도 단계로만 반영)
                expected_cycle_seed, cycle_seed_problems = _expected_cycle_seed(
                    evidence, step
                )
                problems.extend(cycle_seed_problems)
                if bool(step.get("dry")):
                    expected_seed = 0.0
                elif bool(step.get("reinvest")):
                    if expected_cycle_seed is None:
                        expected_seed = None
                    else:
                        expected_seed = (
                            expected_cycle_seed if expected_cycle_seed > 0 else 0.0
                        )
                else:
                    expected_seed = 0.0
            else:
                problems.append(f"알 수 없는 후처리 단계: {name or '(없음)'}")

        final_T = _as_float(final_state.get("T"), 0.0)
        if abs(final_T - expected_T) > 1e-6:
            problems.append(
                f"최종 저장 T 불일치: evidence 기대={expected_T:.4f}, "
                f"state={final_T:.4f} (MAX_T/후처리 반영)"
            )
        final_net = _as_float(final_state.get("net_invested"), 0.0)
        if abs(final_net - expected_net) > 0.01:
            problems.append(
                f"최종 저장 순투입금 불일치: evidence={expected_net:.2f}, "
                f"state={final_net:.2f}"
            )
        if expected_cycle_start is not None:
            actual_start = str(final_state.get("cycle_start_date") or "")
            if actual_start != expected_cycle_start:
                problems.append(
                    "최종 저장 cycle_start_date 불일치: "
                    f"evidence 기대={expected_cycle_start!r}, state={actual_start!r}"
                )
        if expected_seed is not None:
            actual_seed = _as_float(final_state.get("effective_seed"), 0.0)
            if abs(actual_seed - expected_seed) > 0.01:
                problems.append(
                    "최종 저장 effective_seed 불일치: "
                    f"evidence 기대={expected_seed:.2f}, state={actual_seed:.2f}"
                )

        # evidence 가 기록한 최종 후보 스냅샷과 실제 저장 후보가 같은지도 확인합니다.
        candidate = post.get("final_candidate") if isinstance(post, dict) else None
        if isinstance(candidate, dict) and candidate:
            for key, tolerance in (("T", 1e-6), ("net_invested", 0.01),
                                   ("effective_seed", 0.01)):
                if key not in candidate:
                    continue
                if abs(_as_float(candidate.get(key), 0.0)
                       - _as_float(final_state.get(key), 0.0)) > tolerance:
                    problems.append(
                        f"최종 후보 스냅샷 {key} 불일치: "
                        f"evidence={candidate.get(key)}, state={final_state.get(key)}"
                    )
            if "cycle_start_date" in candidate:
                if str(candidate.get("cycle_start_date") or "") != str(
                    final_state.get("cycle_start_date") or ""
                ):
                    problems.append(
                        "최종 후보 스냅샷 cycle_start_date 불일치: "
                        f"evidence={candidate.get('cycle_start_date')!r}, "
                        f"state={final_state.get('cycle_start_date')!r}"
                    )

    settlement_mode = evidence.get("settlement_mode")
    if settlement_mode not in ("incremental", "full_reinference"):
        problems.append("settlement_mode 가 없거나 알 수 없습니다 (검증 불가)")
    else:
        ledger_after = evidence.get("ledger_after")
        if not isinstance(ledger_after, dict):
            problems.append("ledger_after 가 없습니다 (검증 불가)")
        elif settlement_mode == "full_reinference":
            if abs(_as_float(ledger_after.get("start_T"), 0.0)) > 1e-9:
                problems.append("전체 재추정 원장의 start_T 가 0이 아닙니다")
        else:
            ledger_before = evidence.get("ledger_before")
            if isinstance(ledger_before, dict):
                replay = _replay_ledger(
                    ledger_before, default_start=_as_float(evidence.get("T_before"), 0.0)
                )
                if abs(replay - _as_float(evidence.get("T_before"), 0.0)) > 0.01:
                    problems.append(
                        f"정산 전 원장 재생값 {replay:.4f} ≠ T_before "
                        f"{_as_float(evidence.get('T_before'), 0.0):.4f}"
                    )

    problems.extend(_verify_evidence(evidence))
    # 중복 메시지는 제거합니다.
    deduped = list(dict.fromkeys(_mask_problem_messages(problems, evidence)))
    return not deduped, deduped


def _is_valid_seed(value):
    """저장된 effective_seed 로 인정할 수 있는 값 (0 이상의 유한한 숫자)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def write_final_snapshot(
    path,
    state_file,
    *,
    broker,
    broker_mode,
    trade_mode,
    run_id,
    retry_num="0",
    code_version="",
    symbols=None,
):
    """최종 저장 상태 스냅샷을 기록합니다 (검증기가 evidence 와 대조).

    `.state.json` 은 사이클 후처리/MAX_T 보정이 끝난 **최종 저장 상태**입니다.
    DRY 처럼 저장하지 않는 모드에서는 파일이 이전 상태일 수 있으므로,
    스냅샷에 trade_mode 를 남겨 검증기가 최종값 대조 여부를 판단합니다.
    """
    # STATE_FILE 을 지정했는데 다른 파일의 스냅샷을 남기면 검증이 엉뚱한 state 를 봅니다.
    require_state_file(state_file)
    raw_states = {}
    state_path = Path(state_file)
    if state_path.exists():
        try:
            loaded = json.loads(state_path.read_text())
            if isinstance(loaded, dict):
                raw_states = loaded
        except (OSError, json.JSONDecodeError):
            raw_states = {}

    states = {}
    for symbol, data in raw_states.items():
        if not isinstance(data, dict):
            continue
        states[str(symbol).upper()] = {
            "T": _as_float(data.get("T"), 0.0),
            "net_invested": _as_float(data.get("net_invested"), 0.0),
            "last_updated": data.get("last_updated", ""),
            "cycle_start_date": data.get("cycle_start_date", ""),
            "position_qty": data.get("position_qty"),
            # 저장된 값을 **그대로** 옮깁니다. 없으면 null — 0 을 합성하면 저장 누락이
            # 정상값처럼 보이므로 검증기가 구분할 수 있어야 합니다.
            "effective_seed": data.get("effective_seed"),
        }
        # 계좌 가드도 저장된 그대로 옮깁니다 (VPS 백업의 독립 재검산이 대조). 없으면 키를 만들지 않습니다.
        if account_namespace.GUARD_FIELD in data:
            states[str(symbol).upper()][account_namespace.GUARD_FIELD] = data[account_namespace.GUARD_FIELD]

    if symbols is None:
        expected_symbols = sorted(states)
    else:
        expected_symbols = [
            str(s).split(":")[0].strip().upper()
            for s in symbols
            if str(s).strip()
        ]

    payload = {
        "snapshot_version": 1,
        "broker": str(broker or ""),
        "broker_mode": str(broker_mode or ""),
        "trade_mode": str(trade_mode or ""),
        "run_id": str(run_id or ""),
        "retry_num": str(retry_num or ""),
        "code_version": str(code_version or ""),
        "symbols": expected_symbols,
        "states": states,
    }
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    return payload


def verify_evidence_dir(
    evidence_dir,
    broker,
    mode,
    run_id=None,
    *,
    retry_num=None,
    code_version=None,
    broker_mode=None,
    snapshot_path=None,
    trusted_guard=None,
    trusted_nhplug_epoch=None,
):
    """evidence 디렉터리 전체를 검증합니다 (종목 누락·스냅샷 메타 포함).

    Returns:
        tuple: (ok: bool, problems: list[str])
    """
    problems: list[str] = []
    files = sorted(Path(evidence_dir).glob("settlement-*.json"))
    if not files:
        return False, ["정산 근거 파일이 없습니다 — 검증 불가"]

    snapshot = None
    if snapshot_path is None:
        candidates = sorted(Path(evidence_dir).glob("final-settlement-*.json"))
        snapshot_path = candidates[-1] if candidates else None
    if snapshot_path is None:
        problems.append("최종 저장 스냅샷이 없습니다 — 검증 불가")
    else:
        try:
            snapshot = json.loads(Path(snapshot_path).read_text())
        except (OSError, json.JSONDecodeError) as error:
            problems.append(f"최종 저장 스냅샷 파싱 실패: {error}")
            snapshot = None

    if snapshot is not None:
        for key, expected in (
            ("broker", broker),
            ("trade_mode", mode),
            ("run_id", run_id),
            ("retry_num", retry_num),
            ("code_version", code_version),
            ("broker_mode", broker_mode),
        ):
            if expected is None:
                continue
            got = str(snapshot.get(key) or "")
            if got.lower() != str(expected).lower():
                problems.append(
                    f"스냅샷 {key} 불일치: 스냅샷={got or '(없음)'}, 기대={expected}"
                )

    # 재시도·내부/외부 근거로 같은 종목 파일이 여러 개면 **가장 나중에 기록된 확정 근거**만
    # 최종값과 대조합니다 (이전 파일은 그 시점의 중간 상태라 최종 스냅샷과 다를 수 있음).
    entries_by_symbol = {}
    for path in files:
        entry = _evidence_entry(path)
        if entry["error"]:
            problems.append(f"{path.name}: {entry['error']}")
        symbol = entry["symbol"] or entry["name_symbol"]
        if symbol:
            entries_by_symbol.setdefault(symbol, []).append(entry)
    evidence_symbols = set(entries_by_symbol)

    if snapshot is not None:
        expected_symbols = {
            str(s).upper() for s in (snapshot.get("symbols") or [])
        }
        missing = sorted(expected_symbols - evidence_symbols)
        extra = sorted(evidence_symbols - expected_symbols)
        if missing:
            problems.append(f"종목별 evidence 누락: {', '.join(missing)}")
        if extra:
            problems.append(f"스냅샷에 없는 종목 evidence: {', '.join(extra)}")

    live_snapshot = snapshot is not None and str(
        snapshot.get("trade_mode") or ""
    ).upper() == "LIVE"
    for symbol, entries in sorted(entries_by_symbol.items()):
        latest, reason = _latest_evidence_entry(entries)
        if latest is None:
            problems.append(f"{symbol}: 최신 정산 근거를 식별할 수 없습니다 — {reason}")
            continue
        path = latest["path"]
        if latest["error"]:
            problems.append(
                f"{symbol}: 최신 정산 근거({path.name})를 사용할 수 없습니다 — "
                "이전 근거로 대체하지 않습니다"
            )
            continue
        problems.extend(
            f"{path.name}: {p}"
            for p in _evidence_authority_problems(latest["data"], mode)
        )
        final_state = None
        if live_snapshot and snapshot is not None:
            final_state = (snapshot.get("states") or {}).get(symbol)
            if final_state is None:
                problems.append(f"스냅샷에 {symbol} 최종 상태가 없습니다")
            elif not _is_valid_seed(final_state.get("effective_seed")):
                problems.append(
                    f"스냅샷의 {symbol} 최종 상태에 effective_seed 가 없거나 "
                    "유효한 숫자가 아닙니다 (검증 불가)"
                )
        ok_file, file_problems = verify_evidence_file(
            path,
            broker,
            mode,
            run_id=run_id,
            retry_num=retry_num,
            code_version=code_version,
            broker_mode=broker_mode,
            final_state=final_state,
            trusted_guard=trusted_guard,
            trusted_nhplug_epoch=trusted_nhplug_epoch,
            require_trusted_nhplug_epoch=True,
        )
        if not ok_file:
            problems.extend(f"{path.name}: {p}" for p in file_problems)

    deduped = list(dict.fromkeys(problems))
    return not deduped, deduped


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    expect_live = "--expect-live" in sys.argv
    target = args[0] if args else datetime.now(KST).strftime("%Y%m%d")
    logs = sorted(Path("logs").glob(f"run-{target}-*.log"))
    if not logs:
        print(f"logs/run-{target}-*.log 없음 — 실행되지 않았습니다.")
        sys.exit(2)
    # 검사 대상은 **해당 날짜의 가장 최근 LIVE 로그**입니다.
    # (나중에 DRY 가 추가로 돌더라도 LIVE 결과를 계속 검사할 수 있습니다)
    live_logs = [p for p in logs if "mode=LIVE" in p.read_text(errors="ignore")]
    log_path = live_logs[-1] if live_logs else logs[-1]

    print(f"=== 실행 로그 검증 ({target}) ===")
    text = log_path.read_text()
    ok(f"로그: logs/{log_path.name}")
    mode = "DRY" if "mode=DRY" in text else "LIVE"
    if expect_live and not live_logs:
        # 오늘 LIVE 실행 로그가 전혀 없으면 예약 실행이 실패한 것입니다.
        problem(
            f"예약 LIVE 실행 로그가 없습니다 (최근 로그: {log_path.name}, mode={mode})"
        )
    exit_code = None
    m_run = re.search(r"\[launcher\] start .*", text)
    run_id = ""
    if m_run:
        run_id = Path(log_path).stem
    m = re.search(r"\[launcher\] exit=(\d+)", text)
    if m:
        exit_code = int(m.group(1))
        (ok if exit_code == 0 else problem)(f"런처 exit={exit_code}")
    else:
        problem("런처 종료 코드 기록이 없습니다 (비정상 종료 가능)")

    total = re.search(r"합계: 성공 (\d+)건 / 예약 (\d+)건 / 실패 (\d+)건", text)
    executed = reserved = failed = 0
    if total:
        executed, reserved, failed = (int(g) for g in total.groups())
        (ok if failed == 0 else problem)(
            f"실행 결과: 성공 {executed}건 / 예약 {reserved}건 / 실패 {failed}건"
        )
    else:
        note("실행 결과 집계 없음 (휴장일 조기 종료 등)")

    if mode == "LIVE" and exit_code == 0 and executed == 0 and reserved == 0:
        if "신규 주문을 생성하지 않습니다" in text:
            note("주문 0건 — 리버스 정산 대기(정상)")
        else:
            problem("LIVE 인데 접수된 주문이 0건 — 원인 확인 필요")

    print(f"\n=== 브로커·state 검증 ===")
    if mode == "DRY":
        note("DRY 실행 — 주문 접수가 없으므로 브로커 주문 검증은 LIVE 실행 대상입니다")
    broker = MeritzBroker()
    for sym, exch in (("TQQQ", "NAS"), ("SOXL", "AMS")):
        print(f"\n[{sym}]")
        st = load_state(sym)
        # None 은 "보유 없음"(0주)입니다. 조회 실패는 예외로 전파되어 검증이 실패합니다.
        bal = broker.get_balance(sym, exch)
        held_qty = 0 if bal is None else int(bal.quantity)
        rows = broker.get_order_history(sym, exch, days=5)
        live = [
            r for r in rows
            if str(r.get("ord_dt", "")).startswith(target)
            and r.get("prcs_stat_name") == "미체결"
        ]
        live.sort(key=lambda r: r.get("_order_price") or 0)
        # 브로커 주문번호는 공개 로그(Actions 콘솔)에 원문으로 남기지 않습니다.
        # 같은 실행의 Evidence(암호화 artifact)에 log_salt 가 있으므로 가명 식별자로 대조할 수 있습니다.
        evidence = _load_settlement_evidence(sym, run_id, mode=mode)
        odno_mask = _evidence_salt_hex(evidence) or os.urandom(16).hex()
        for r in live:
            print(
                f"    {_independent_odno_hash(r.get('odno'), odno_mask)} "
                f"{r.get('sll_buy_dvsn_cd_name')} "
                f"{r.get('ft_ord_qty'):>3s}주 @{r.get('_order_price')}"
            )
        filled = [
            r for r in rows
            if str(r.get("ord_dt", "")).startswith(target)
            and int(float(r.get("ft_ccld_qty", "0") or 0)) > 0
        ]
        for r in filled:
            print(
                f"    체결: {_independent_odno_hash(r.get('odno'), odno_mask)} "
                f"{r.get('sll_buy_dvsn_cd_name')} "
                f"{r.get('ft_ccld_qty')}주 @{r.get('ft_ccld_unpr3')}"
            )

        buys = [r.get("_order_price") for r in live if r.get("sll_buy_dvsn_cd_name") == "매수"]
        sells = sum(int(float(r.get("ft_ord_qty", 0) or 0))
                    for r in live if r.get("sll_buy_dvsn_cd_name") == "매도")
        if len(buys) != len(set(buys)):
            problem(f"{sym} 매수 가격 중복: {sorted(buys)}")
        else:
            ok(f"{sym} 매수 가격 중복 없음 ({len(buys)}건)")
        if sells > held_qty:
            problem(f"{sym} 매도 합계 {sells}주 > 보유 {held_qty}주")
        else:
            ok(f"{sym} 매도 합계 {sells}주 ≤ 보유 {held_qty}주")
        for msg in _verify_t_transitions(text, sym, rows, held_qty):
            problem(msg)
        # "접수된 주문이 이력에 없습니다"는 **그 종목의** 성공 건수로 판정합니다.
        # 전체 합계를 쓰면 다른 종목이 성공했을 때 이 종목 누락을 놓칩니다.
        sym_line_found, sym_executed = _symbol_executed_count(text, sym)
        if mode == "LIVE" and not sym_line_found:
            note(
                f"{sym} 종목별 실행 결과 라인이 없습니다 — "
                f"접수 건수는 0 으로 보고 검사합니다"
            )
        # evidence 는 위(브로커 주문 출력)에서 run_id 로 이미 읽었습니다 — 같은 파일을 재사용합니다.
        if evidence is None:
            problem(
                f"{sym} 사용할 수 있는 정산 근거 파일 없음 "
                f"(run_id={run_id or '없음'}) — T 검산 불가"
            )
        else:
            for msg in _verify_evidence(evidence):
                problem(msg)
        if mode == "LIVE" and sym_executed and len(live) + len(filled) == 0:
            problem(f"{sym} 접수된 주문이 이력에 없습니다")
        print(
            f"    state: T={st.get('T')} net_invested=${st.get('net_invested')} "
            f"({st.get('net_invested_status')}) 보유={held_qty}주 "
            f"fence={'있음' if (st.get('pending_order_intent') or st.get('pending_order_batch')) else '없음'}"
        )
        if st.get("pending_order_intent") or st.get("pending_order_batch"):
            problem(f"{sym} 주문 fence가 남아 있습니다")
        if st.get("balance_mismatch"):
            problem(f"{sym} balance_mismatch: {st.get('balance_mismatch')}")
        if st.get("net_invested_status") != "valid":
            problem(f"{sym} net_invested_status={st.get('net_invested_status')}")

    print("\n" + "=" * 66)
    if problems:
        print(f"판정: 이상 {len(problems)}건 — 확인 필요")
        for p in problems:
            print(f"  - {p}")
        sys.exit(1)
    print("판정: 이상 없음")
    for n in notes:
        print(f"  - {n}")
    sys.exit(0)


if __name__ == "__main__":
    main()
