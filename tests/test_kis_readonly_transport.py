"""KIS Demo HTTP transport tests use a synthetic Session.send stub; no socket/API is used."""
import io
import json
import sys
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT / "src", ROOT / "ops"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import kis_balance_probe as probe  # noqa: E402
import kis_demo_readonly_probe as cli  # noqa: E402
from kis_readonly_transport import (  # noqa: E402
    DEMO_BASE_URL,
    KISDemoReadOnlyClient,
    TOKEN_ACK,
    TOKEN_PATH,
)

APP_KEY = "synthetic-app-key"
APP_SECRET = "synthetic-app-secret"
ACCOUNT = "12345678"
PRODUCT = "01"
FP_SECRET = "synthetic-fingerprint-secret"
EXPECTED_FP = probe.account_fingerprint(FP_SECRET, ACCOUNT)


class _Raw:
    def __init__(self, data):
        self._data = io.BytesIO(data)

    def read(self, size, decode_content=False):
        return self._data.read(size)

    def close(self):
        self._data.close()


def _response(status, body, *, tr_cont="D"):
    result = requests.Response()
    result.status_code = status
    result.headers = {"tr_cont": tr_cont} if tr_cont is not None else {}
    result.raw = _Raw(json.dumps(body).encode("utf-8") if isinstance(body, dict) else body)
    return result


def _client(**kwargs):
    options = {
        "mode": "demo",
        "approval": TOKEN_ACK,
        "account_no": ACCOUNT,
        "acnt_prdt_cd": PRODUCT,
        "app_key": APP_KEY,
        "app_secret": APP_SECRET,
        "fingerprint_secret": FP_SECRET,
        "expected_account_fingerprint": EXPECTED_FP,
        "pacer": lambda _seconds: None,
    }
    options.update(kwargs)
    return KISDemoReadOnlyClient(**options)


def test_token_and_two_exchange_reads_use_exact_demo_allowlist_and_scrub_output(monkeypatch):
    calls = []

    def fake_send(session, request, **kwargs):
        calls.append((request, kwargs))
        if request.path_url == TOKEN_PATH:
            return _response(200, {"access_token": "synthetic-token-value", "token_type": "Bearer"})
        assert request.method == "GET"
        return _response(
            200,
            {"rt_cd": "0", "msg_cd": "00000", "msg1": "ok", "output1": [], "output2": {"secret_cash": "99112233"}},
        )

    monkeypatch.setattr(requests.Session, "send", fake_send)
    client = _client(budget=probe.RequestBudget(3))
    try:
        assert client.session.get_adapter("https://").max_retries.total == 0
        result = client.probe()
    finally:
        client.close()

    assert [call[0].method for call in calls] == ["POST", "GET", "GET"]
    assert [call[0].url.split("?", 1)[0] for call in calls] == [
        DEMO_BASE_URL + TOKEN_PATH,
        DEMO_BASE_URL + probe.BALANCE_PATH,
        DEMO_BASE_URL + probe.BALANCE_PATH,
    ]
    for request, kwargs in calls:
        assert kwargs["allow_redirects"] is False
        assert kwargs["stream"] is True
        assert kwargs["verify"]
    assert json.loads(calls[0][0].body) == {
        "grant_type": "client_credentials",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
    }
    assert all(request.headers["tr_id"] == "VTTS3012R" for request, _ in calls[1:])
    assert all(request.headers["custtype"] == "P" for request, _ in calls[1:])
    assert all(request.headers["authorization"] == "Bearer synthetic-token-value" for request, _ in calls[1:])
    assert result["read_only"] is True
    assert result["sends_used"] == 3
    assert [item["exchange"] for item in result["exchanges"]] == ["NASD", "AMEX"]
    assert all(item["status"] == "complete" for item in result["exchanges"])
    encoded = json.dumps(result)
    for secret in (APP_KEY, APP_SECRET, ACCOUNT, FP_SECRET, "synthetic-token-value", "99112233"):
        assert secret not in encoded


@pytest.mark.parametrize(
    "kwargs,match",
    [
        ({"mode": "real"}, "모의 모드"),
        ({"approval": ""}, "승인 문구"),
        ({"expected_account_fingerprint": "hmac-sha256:" + "0" * 64}, "지문"),
        ({"max_pages": 4}, "페이지 예산"),
        ({"max_bytes": 65537}, "응답 크기"),
        ({"budget": probe.RequestBudget(8)}, "총 요청 예산"),
    ],
)
def test_preflight_rejects_before_any_send(kwargs, match, monkeypatch):
    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda *a, **k: sent.append((a, k)))
    options = {"pacer": lambda _seconds: None}
    options.update(kwargs)
    with pytest.raises(probe.ProbeError, match=match):
        _client(**options)
    assert sent == []


def test_non_allowlisted_order_path_never_reaches_session_send(monkeypatch):
    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda *a, **k: sent.append((a, k)))
    client = _client()
    try:
        with pytest.raises(probe.ProbeError, match="주문"):
            client._send(
                "POST",
                DEMO_BASE_URL + "/uapi/overseas-stock/v1/trading/order",
                headers={},
                json_body={"ord_qty": "1"},
            )
    finally:
        client.close()
    assert sent == []


def test_balance_request_without_official_custtype_header_is_refused(monkeypatch):
    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda *a, **k: sent.append((a, k)))
    client = _client()
    client._active_authorization = "Bearer synthetic-token"
    try:
        with pytest.raises(probe.ProbeError, match="바인딩"):
            client._send(
                "GET",
                DEMO_BASE_URL + probe.BALANCE_PATH,
                headers={
                    "authorization": "Bearer synthetic-token",
                    "appkey": APP_KEY,
                    "appsecret": APP_SECRET,
                    "tr_id": "VTTS3012R",
                },
                params={
                    "CANO": ACCOUNT,
                    "ACNT_PRDT_CD": PRODUCT,
                    "OVRS_EXCG_CD": "NASD",
                    "TR_CRCY_CD": "USD",
                    "CTX_AREA_FK200": "",
                    "CTX_AREA_NK200": "",
                },
            )
    finally:
        client.close()
    assert sent == []


def test_token_redirect_is_refused_without_retry(monkeypatch):
    calls = []

    def fake_send(session, request, **kwargs):
        calls.append((request, kwargs))
        return _response(302, {})

    monkeypatch.setattr(requests.Session, "send", fake_send)
    client = _client()
    try:
        with pytest.raises(probe.ProbeError, match="토큰 발급 실패"):
            client._issue_access_token()
    finally:
        client.close()
    assert len(calls) == 1
    assert calls[0][1]["allow_redirects"] is False
    assert client.budget.used == 1


def test_total_send_budget_counts_token_and_stops_before_third_send(monkeypatch):
    calls = []

    def fake_send(session, request, **kwargs):
        calls.append(request)
        if request.path_url == TOKEN_PATH:
            return _response(200, {"access_token": "synthetic-token-value", "token_type": "Bearer"})
        return _response(200, {"rt_cd": "0", "msg_cd": "00000", "output1": [], "output2": {}})

    monkeypatch.setattr(requests.Session, "send", fake_send)
    client = _client(budget=probe.RequestBudget(2))
    try:
        result = client.probe()
    finally:
        client.close()
    assert len(calls) == 2
    assert result["sends_used"] == 2
    assert result["exchanges"][0]["status"] == "complete"
    assert result["exchanges"][1]["status"] == "unavailable"
    assert "요청 예산" in result["exchanges"][1]["reasons"][0]


def test_oversized_token_response_is_closed_and_never_logged(monkeypatch):
    calls = []

    def fake_send(session, request, **kwargs):
        calls.append(request)
        return _response(200, b"x" * 65537)

    monkeypatch.setattr(requests.Session, "send", fake_send)
    client = _client()
    try:
        with pytest.raises(probe.ProbeError, match="토큰 발급 실패"):
            client._issue_access_token()
    finally:
        client.close()
    assert len(calls) == 1
    assert client.budget.used == 1


def test_cli_is_inert_without_both_explicit_flags(monkeypatch, capsys):
    sent = []
    monkeypatch.setattr(requests.Session, "send", lambda *a, **k: sent.append((a, k)))
    assert cli.main([], env={}) == 2
    assert cli.main(["--execute"], env={}) == 2
    out = capsys.readouterr().out
    assert "KIS Demo 읽기 전용" in out
    assert sent == []


def test_cli_account_guard_requires_independently_configured_fingerprint():
    env = {
        "BROKER": "kis",
        "BROKER_MODE": "demo",
        "KIS_STATE_EPOCH": "3",
        "KIS_ACCOUNT_NO": ACCOUNT,
        "ACNT_PRDT_CD": PRODUCT,
        "ACCOUNT_FINGERPRINT_SECRET": FP_SECRET,
        "KIS_APP_KEY": APP_KEY,
        "KIS_APP_SECRET": APP_SECRET,
        "KIS_READONLY_EXPECTED_ACCOUNT_FINGERPRINT": "hmac-sha256:" + "0" * 64,
    }
    with pytest.raises(probe.ProbeError, match="독립 설정된 Demo 계좌 지문"):
        cli.build_client(env, approval=TOKEN_ACK)
