"""브로커별 fence 근거 — 완전성이나 미체결을 확인하지 못하면 False (네트워크 없음)."""
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_repo_root = Path(__file__).resolve().parents[1]
for _p in (_repo_root, _repo_root / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from broker.base import Broker, BrokerError
from broker.kis.adapter import KISBroker
from broker.kiwoom.adapter import KiwoomBroker
from broker.ls.adapter import LSBroker
from broker.market_utils import get_kst_now
from broker.meritz.adapter import MeritzBroker
from broker.nhplug.adapter import NHPlugBroker, NHPlugPagingError
from broker.toss.adapter import TossBroker


def _bare(cls, **attrs):
    broker = cls.__new__(cls)
    broker.__dict__.update(attrs)
    return broker


@pytest.mark.parametrize("cls", [KISBroker, LSBroker])
def test_검증하지_않은_어댑터는_기본값_HOLD(cls):
    assert cls.get_fence_evidence is Broker.get_fence_evidence


# ── 키움 ──

TODAY = get_kst_now().strftime("%Y-%m-%d")


def _kiwoom(responses, mode="demo"):
    broker = _bare(KiwoomBroker, _mode=mode, _rate_limit_wait=0)
    broker.get_order_history = MagicMock(return_value=[])
    broker._get_token = MagicMock(return_value="token")
    broker._request_with_rate_retry = MagicMock(side_effect=responses)
    return broker


def _page(rows, cont="N", key=""):
    return {"return_code": 0, "result_list": rows}, {"cont-yn": cont, "next-key": key}


def test_키움_미체결_없음_확인():
    broker = _kiwoom([_page([{"ord_no": "1", "ord_remnq": "0"}])])
    evidence = broker.get_fence_evidence("SOXL", "NYS", since=TODAY)
    assert (evidence.history_complete, evidence.open_verified, evidence.open_rows) == (True, True, [])
    assert broker._request_with_rate_retry.call_args.args[0] == "ust21050"


def test_키움_다음_페이지의_미체결도_찾는다():
    broker = _kiwoom([
        _page([{"ord_no": "1", "ord_remnq": "0"}], "Y", "k1"),
        _page([{"ord_no": "2", "ord_remnq": "000000000003"}]),
    ])
    evidence = broker.get_fence_evidence("SOXL", "NYS", since=TODAY)
    assert [row["odno"] for row in evidence.open_rows] == ["2"]


@pytest.mark.parametrize(
    "responses",
    [
        [BrokerError("키움 API 오류 (return_code=20)")],
        [_page([{"ord_no": "1"}])],                                   # 잔량 필드 없음
        [_page([], "", "")],                                          # cont-yn 누락
        [_page([], "Y", "")],                                         # next-key 누락
        [_page([], "Y", "k"), _page([], "Y", "k")],                   # 키 반복
        [({"return_code": 0}, {"cont-yn": "N"})],                     # 목록 없음
    ],
)
def test_키움_미체결_조회가_불완전하면_확인_불가(responses):
    evidence = _kiwoom(responses).get_fence_evidence("SOXL", "NYS", since=TODAY)
    assert evidence.open_verified is False


@pytest.mark.parametrize("mode, since", [("real", TODAY), ("demo", "")])
def test_키움_실전_또는_시작세션_없음은_HOLD(mode, since):
    broker = _kiwoom([], mode=mode)
    evidence = broker.get_fence_evidence("SOXL", "NYS", since=since)
    assert (evidence.history_complete, evidence.open_verified) == (False, False)
    broker._request_with_rate_retry.assert_not_called()


# ── NHPlug ──


def test_NHPlug_이력의_미체결수량을_쓴다():
    broker = _bare(NHPlugBroker)
    broker.get_order_history = MagicMock(return_value=[{"nccs_qty": "0"}, {"nccs_qty": "2"}])
    evidence = broker.get_fence_evidence("TQQQ", "NAS")
    assert (evidence.history_complete, evidence.open_verified) == (True, True)
    assert evidence.open_rows == [{"nccs_qty": "2"}]


def test_NHPlug_불완전_이력은_예외():
    broker = _bare(NHPlugBroker)
    broker.get_order_history = MagicMock(side_effect=NHPlugPagingError("불완전"))
    with pytest.raises(NHPlugPagingError):
        broker.get_fence_evidence("TQQQ", "NAS")


# ── 토스 ──


def _toss(pages_by_status):
    broker = _bare(TossBroker, _rate_limit_wait=0)
    broker._get_token = MagicMock(return_value="token")
    broker._normalize_order_item = lambda item, last_price=None: dict(item)

    def request(method, path, token, params=None, return_headers=False):
        page = pages_by_status[params["status"]]
        if isinstance(page, Exception):
            raise page
        return page, {}

    broker._request_with_rate_retry = request
    return broker


def _toss_page(orders, cursor=None):
    return {"result": {"orders": orders, "nextCursor": cursor}}


def test_토스_CLOSED_OPEN_모두_끝까지_읽으면_확인(monkeypatch):
    monkeypatch.setattr("broker.toss.adapter._raw_order_needs_last_price", lambda item: False)
    broker = _toss({"CLOSED": _toss_page([{"odno": "1"}]), "OPEN": _toss_page([{"odno": "2"}])})
    evidence = broker.get_fence_evidence("TQQQ", "NAS")
    assert (evidence.history_complete, evidence.open_verified) == (True, True)
    assert [row["odno"] for row in evidence.rows] == ["1", "2"]
    assert [row["odno"] for row in evidence.open_rows] == ["2"]


@pytest.mark.parametrize(
    "closed, opened, complete, verified",
    [
        (_toss_page([], "next"), _toss_page([]), False, True),    # 페이지 상한
        ({"result": {}}, _toss_page([]), False, True),            # 알 수 없는 형태
        (_toss_page([]), BrokerError("OPEN 실패"), True, False),
        (_toss_page([]), _toss_page([], "next"), True, False),
    ],
)
def test_토스_확인_실패(closed, opened, complete, verified):
    evidence = _toss({"CLOSED": closed, "OPEN": opened}).get_fence_evidence("TQQQ", "NAS")
    assert (evidence.history_complete, evidence.open_verified) == (complete, verified)


# ── 메리츠 ──


def _meritz(period, today=None):
    broker = _bare(MeritzBroker)
    ok = {"rsp_cd": "OK", "data": {"list": []}}
    period_pages = iter(period)

    def request(method, path, params=None):
        if "today" in path:
            if isinstance(today, Exception):
                raise today
            return today or ok
        return next(period_pages)

    broker._request = request
    broker._check_rsp_cd = lambda *args: None
    broker._merge_order_rows = lambda period_rows, today_rows: period_rows + today_rows
    return broker


def test_메리츠_정상_응답은_확인():
    evidence = _meritz([{"data": {"list": []}}]).get_fence_evidence("TQQQ", "NAS")
    assert (evidence.history_complete, evidence.open_verified) == (True, True)


@pytest.mark.parametrize(
    "period, today",
    [
        ([{"data": "?"}], None),                                                        # 알 수 없는 형태
        ([{"data": {"list": []}, "tr_cont_key": "k"}] * 2, None),                       # 키 반복
        ([{"data": {"list": []}, "tr_cont_key": f"k{i}"} for i in range(60)], None),    # 페이지 상한
        ([{"data": {"list": []}}], BrokerError("당일 실패")),
        ([{"data": {"list": []}}], {"data": {}}),
        ([{"data": {"list": []}}], {"data": {"list": []}, "tr_cont_key": "k"}),
    ],
)
def test_메리츠_불완전하면_HOLD(period, today):
    evidence = _meritz(period, today).get_fence_evidence("TQQQ", "NAS")
    assert (evidence.history_complete, evidence.open_verified) == (False, False)
