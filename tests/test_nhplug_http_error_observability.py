"""NHPLUG HTTP 오류 관측성 회귀 테스트 (외부 호출 없음).

배경: `_request_with_rate_retry()` 의 HTTPError 처리기가 `raise` 로 원예외를 그대로
올려서 호출부가 상태코드·브로커 오류코드 없이 URL/응답 문자열만 받았습니다. 이제
HTTP 상태 + 브로커 오류코드 + 정제된 메시지만 `NHPlugHTTPError`(BrokerError)로
보존하고, 원문 body·URL·헤더·계좌·토큰은 공개 로그에 남기지 않습니다.

또한 이력 조회 경로는 하루치 오류를 `NHPlugPagingError`(Fail-Closed)로 감싸며
symbol/dt/status/code 를 남기고, 파이프라인은 `history_unavailable` 보류로
신규 주문을 0건 실행해야 합니다.
"""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
import json
import sys
import traceback
from unittest.mock import MagicMock

import pytest
import requests

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import broker.nhplug.adapter as adapter_mod
from broker.base import (
    Balance,
    BrokerError,
    OrderError,
    OrderNotAcceptedError,
    PurchaseAmount,
    ReadOnlyBroker,
)
from broker.nhplug.adapter import NHPlugBroker, NHPlugHTTPError, NHPlugPagingError


class _HTTPResp:
    """HTTP 상태/JSON/텍스트를 흉내 내는 응답 (raise_for_status 는 실제 HTTPError)."""

    def __init__(self, data=None, status=400, text="", headers=None, json_error=None):
        self._data = data
        self.status_code = status
        self.text = text
        self.headers = headers or {}
        self._json_error = json_error

    def json(self, **kwargs):
        # 실제 requests.Response.json(**kwargs) 처럼 parse_float 등을 받습니다 (JSON 원문으로 되돌려 다시 디코드).
        if self._json_error is not None:
            raise self._json_error
        if kwargs:
            return json.loads(json.dumps(self._data), **kwargs)
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            # 예외 문자열에 URL/토큰이 섞여 있어도 BrokerError 로 새면 안 됩니다.
            raise requests.exceptions.HTTPError(
                f"{self.status_code} error for "
                "https://api.nhplug.com:8443/secret?token=LEAKED_QUERY",
                response=self,
            )


class _FakeSession:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def request(self, method, path, token, json_body=None, extra_headers=None, domain=None):
        self.calls.append((path, json_body, domain))
        if not self._responses:
            raise AssertionError("준비된 응답보다 많이 호출되었습니다")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _broker(responses):
    broker = NHPlugBroker.__new__(NHPlugBroker)   # __init__/세션/토큰 발급 없이 필요한 속성만 지정
    broker._rate_limit_wait = 0
    broker._mode = "demo"
    broker._acct_type = "03"
    broker._account_no = "12345678901"
    from broker.nhplug.shared_token import TokenSnapshot
    broker._get_token = lambda: "token"
    broker._get_token_snapshot = lambda: TokenSnapshot("token", "1" * 32, 1.0)
    broker._session = _FakeSession(responses)
    return broker


def _request_error(resp):
    with pytest.raises(BrokerError) as excinfo:
        _broker([resp])._request_with_rate_retry("/x", {}, "t")
    return excinfo.value


def _success(data=None):
    return _HTTPResp(
        data if data is not None else {"Output_0": [], "message": {"msg_code": "", "usr_msg": ""}},
        status=200,
    )


# ── HTTP 오류 봉투: 상태·코드·정제 메시지 보존 ─────────────────────────────

def test_http_400_message_envelope_preserves_status_code_and_message():
    error = _request_error(_HTTPResp({
        "message": {"msg_code": "IGW40011", "usr_msg": "잘못된 요청", "dvlp_msg": "필드 확인"},
    }, status=400))

    text = str(error)
    assert isinstance(error, NHPlugHTTPError)
    assert isinstance(error, BrokerError)
    assert not isinstance(error, requests.exceptions.RequestException)
    assert error.status == 400
    assert error.code == "IGW40011"
    assert error.source == "message"
    assert "status=400" in text
    assert "IGW40011" in text
    assert "잘못된 요청" in text
    assert "필드 확인" in text


def test_http_400_rsp_envelope_preserves_status_code_and_message():
    error = _request_error(_HTTPResp({
        "rsp_cd": "14580", "rsp_msg": "모의투자 장종료 입니다.",
    }, status=400))

    text = str(error)
    assert isinstance(error, NHPlugHTTPError)
    assert error.status == 400
    assert error.code == "14580"
    assert error.source == "rsp_cd"
    assert "status=400" in text and "14580" in text and "모의투자 장종료" in text


def test_http_400_error_envelope_preserves_status_code_and_message():
    error = _request_error(_HTTPResp({
        "error": {"code": "E-AUTH", "message": "토큰이 만료되었습니다"},
    }, status=400))

    text = str(error)
    assert error.status == 400
    assert error.code == "E-AUTH"
    assert error.source == "error"
    assert "status=400" in text and "E-AUTH" in text and "토큰이 만료되었습니다" in text


def test_malformed_json_does_not_leak_raw_body_or_url():
    error = _request_error(_HTTPResp(
        status=400,
        text="acct=12345678-01 token=RAW_BODY_SECRET",
        json_error=ValueError("JSONCAUSE_SECRET not json"),
    ))

    text = str(error)
    assert "status=400" in text
    assert "JSONCAUSE_SECRET" not in _formatted_traceback(error)
    assert "RAW_BODY_SECRET" not in text
    assert "12345678-01" not in text
    assert "LEAKED_QUERY" not in text


def test_non_dict_envelope_and_non_string_fields_are_ignored_safely():
    error = _request_error(_HTTPResp({
        "message": {
            "msg_code": 12345,
            "usr_msg": {"nested": "RAW_BODY_SECRET"},
            "dvlp_msg": ["RAW_BODY_SECRET"],
        },
    }, status=400))

    text = str(error)
    assert "status=400" in text
    assert "12345" in text                      # 숫자 코드는 허용
    assert "RAW_BODY_SECRET" not in text        # dict/list 필드는 무시
    assert "nested" not in text


def test_non_dict_json_payload_is_handled_without_leak():
    error = _request_error(_HTTPResp(["RAW_BODY_SECRET"], status=400))

    text = str(error)
    assert "status=400" in text
    assert "RAW_BODY_SECRET" not in text


def test_overlong_message_is_truncated():
    error = _request_error(_HTTPResp({
        "message": {"msg_code": "E", "usr_msg": "가" * 2000},
    }, status=400))

    text = str(error)
    assert len(text) <= adapter_mod._HTTP_ERROR_TEXT_LIMIT == 500
    assert "가" * 1000 not in text


def test_http_200_message_error_full_text_is_capped():
    broker = _broker([_success({
        "message": {"msg_code": "E200", "usr_msg": "가" * 600, "dvlp_msg": "나" * 600},
    })])

    with pytest.raises(BrokerError) as excinfo:
        broker._request_with_rate_retry("/x", {}, "t")

    text = str(excinfo.value)
    assert len(text) <= adapter_mod._HTTP_ERROR_TEXT_LIMIT == 500
    assert "E200" in text


def test_http_200_rsp_error_full_text_is_capped():
    broker = _broker([_success({"rsp_cd": "14580", "rsp_msg": "다" * 2000})])

    with pytest.raises(BrokerError) as excinfo:
        broker._request_with_rate_retry("/x", {}, "t")

    text = str(excinfo.value)
    assert len(text) <= adapter_mod._HTTP_ERROR_TEXT_LIMIT == 500
    assert "14580" in text


def test_account_and_token_inside_user_message_are_masked():
    # 각 필드는 ` | ` 로 구분합니다 (Cookie 헤더 값이 다음 필드까지 먹지 않도록).
    usr_msg = (
        "acct 12345678-01 / 12345678901 | "
        "appkey=APPKEY123 appsecret: SECRET456 | "
        "Authorization: Bearer BEARER789 | "
        "access_token=TOKEN000 | "
        "Cookie: session=COOKIE111; b=TWO | "
        "https://api.example/secret/path?token=QUERY222&foo=bar"
    )
    error = _request_error(_HTTPResp({
        "message": {"msg_code": "AUTH", "usr_msg": usr_msg},
    }, status=400))

    text = str(error)
    for secret in (
        "12345678-01", "12345678901", "APPKEY123", "SECRET456",
        "BEARER789", "TOKEN000",
        "COOKIE111", "TWO",                 # Cookie 두 번째 key=value 도 제거
        "QUERY222", "foo=bar",              # URL 은 쿼리 값뿐 아니라 전체 제거
        "api.example", "secret/path",
    ):
        assert secret not in text, secret
    assert "[url]" in text                  # URL 전체가 치환됨
    assert "***" in text


def test_json_style_secret_keys_with_quotes_and_spaces_are_masked():
    usr_msg = (
        '{"appkey": "JSONSECRET", '
        '"access_token" : "JSONTOKEN", '
        '"x-client-secret":"JSONCSECRET"}'
    )
    error = _request_error(_HTTPResp({
        "message": {"msg_code": "E", "usr_msg": usr_msg},
    }, status=400))

    text = str(error)
    for secret in ("JSONSECRET", "JSONTOKEN", "JSONCSECRET"):
        assert secret not in text, secret
    assert "appkey=***" in text
    assert "access_token=***" in text


def _masking_error(payload):
    return _request_error(_HTTPResp({
        "message": {"msg_code": "E", "usr_msg": payload},
    }, status=400))


def _formatted_traceback(error):
    return "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
    )


def test_cookie_header_value_with_mixed_quote_is_fully_redacted():
    # 회귀: 작은따옴표를 닫는 따옴표로 오인해 `LEAK"` 가 남던 우회.
    error = _masking_error("Cookie: \"a=ONE; b=O'LEAK\"")

    text = str(error)
    assert "Cookie=[redacted]" in text
    assert "ONE" not in text
    assert "LEAK" not in text
    assert "LEAK" not in _formatted_traceback(error)


def test_set_cookie_header_value_with_mixed_quote_is_fully_redacted():
    error = _masking_error("Set-Cookie: \"sid=ONE; x=O'LEAK\"")

    assert "Set-Cookie=[redacted]" in str(error)
    assert "ONE" not in str(error)
    assert "LEAK" not in str(error)


def test_json_secret_with_escaped_quote_does_not_leave_remainder():
    # 회귀: 이스케이프된 따옴표(`\"`)에서 조기 종료해 `LEAK"}` 가 남던 우회.
    error = _masking_error('{"access_token":"FIRST\\"LEAK"}')

    text = str(error)
    assert "access_token=***" in text
    assert "FIRST" not in text
    assert "LEAK" not in text
    assert "LEAK" not in _formatted_traceback(error)


def test_authorization_header_value_is_fully_redacted():
    error = _masking_error("Authorization: Basic dXNlcjpwYXNz")

    assert "Authorization=[redacted]" in str(error)
    assert "dXNlcjpwYXNz" not in str(error)


def test_escaped_quote_secret_in_error_code_is_sanitized():
    # 코드 속성도 같은 정제 헬퍼를 공유해 잔존물이 없어야 합니다.
    error = _request_error(_HTTPResp({
        "error": {"code": '{"access_token":"FIRST\\"LEAK"}', "message": "권한 없음"},
    }, status=400))

    assert "LEAK" not in error.code
    assert "FIRST" not in error.code
    assert "LEAK" not in str(error)


def test_http_error_code_attribute_is_sanitized_and_bounded():
    error = _request_error(_HTTPResp({
        "error": {"code": "appkey=CODESECRET" + "x" * 200, "message": "권한 없음"},
    }, status=400))

    assert "CODESECRET" not in error.code
    assert len(error.code) <= 64
    assert "appkey=***" == error.code


def test_nested_exception_and_traceback_do_not_leak():
    error = _request_error(_HTTPResp(
        {"message": {"msg_code": "E500", "usr_msg": "서버 오류"}},
        status=500,
        text="RAW_BODY_SECRET",
    ))

    text = str(error)
    assert error.__cause__ is None
    assert error.__suppress_context__ is True
    assert "RAW_BODY_SECRET" not in text
    assert "LEAKED_QUERY" not in text
    assert "Traceback" not in text


def _format_traceback(error: BaseException) -> str:
    return "".join(
        traceback.format_exception(type(error), error, error.__traceback__)
    )


def test_order_wrapped_traceback_does_not_leak_secret():
    broker = _broker([_HTTPResp({
        "message": {
            "msg_code": "appkey=CODESECRET",
            "usr_msg": "https://api.example/secret?token=TRACESECRET",
        },
    }, status=500)])

    with pytest.raises(OrderError) as excinfo:
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

    formatted = _format_traceback(excinfo.value)
    for secret in ("CODESECRET", "TRACESECRET", "api.example", "secret?token"):
        assert secret not in formatted, secret


def test_history_wrapped_traceback_does_not_leak_secret(monkeypatch):
    fixed = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: fixed)
    broker = _broker([_HTTPResp({
        "message": {
            "msg_code": "appkey=CODESECRET",
            "usr_msg": "acct 12345678901 https://api.example/x?token=TRACESECRET",
        },
    }, status=400)])

    with pytest.raises(NHPlugPagingError) as excinfo:
        broker.get_order_history("SOXL", "AMS", days=0)

    formatted = _format_traceback(excinfo.value)
    for secret in ("CODESECRET", "TRACESECRET", "api.example", "12345678901"):
        assert secret not in formatted, secret


# ── 기존 rate-limit 계약 유지 ───────────────────────────────────────────

def test_http_429_contract_is_unchanged_retries_then_succeeds():
    broker = _broker([_HTTPResp(status=429), _success({"Output_0": ["ok"]})])

    data = broker._request_with_rate_retry("/x", {}, "t")

    assert data["Output_0"] == ["ok"]
    assert len(broker._session.calls) == 2


def test_http_error_rate_limit_code_still_retries_instead_of_raising():
    broker = _broker([
        _HTTPResp({"message": {"msg_code": "RATE_LIMIT", "usr_msg": "초당 호출 제한"}}, status=400),
        _success(),
    ])

    data = broker._request_with_rate_retry("/x", {}, "t")

    assert data["Output_0"] == []
    assert len(broker._session.calls) == 2


def test_http_429_exhausts_four_calls_then_raises_broker_error():
    # 정책 변경 금지 회귀 가드: 429 는 4회(MAX_RETRIES+1) 호출 후 재시도 초과로 실패합니다.
    broker = _broker([_HTTPResp(status=429) for _ in range(4)])

    with pytest.raises(BrokerError) as excinfo:
        broker._request_with_rate_retry("/x", {}, "t")

    assert len(broker._session.calls) == 4
    assert "재시도 초과" in str(excinfo.value)


# ── 주문 경로: HTTP 오류는 기존처럼 '접수 불확실'(OrderError) ─────────────

def test_place_order_http_error_stays_order_error_not_order_not_accepted():
    broker = _broker([_HTTPResp({
        "message": {"msg_code": "IGW50000", "usr_msg": "서버 오류"},
    }, status=500)])

    with pytest.raises(OrderError) as excinfo:
        broker.place_order("TQQQ", "200", "BUY", 1, 50.0, "LIMIT")

    assert not isinstance(excinfo.value, OrderNotAcceptedError)
    assert "status=500" in str(excinfo.value)
    assert "IGW50000" in str(excinfo.value)


# ── HTTP 200 rate-limit 재시도 로그도 원문 코드를 노출하지 않음 ─────────────

def test_http_200_message_rate_limit_stdout_masks_secret_code(capsys):
    broker = _broker([
        _success({
            "message": {"msg_code": "RATE_appkey=SECRET", "usr_msg": "초당 호출 제한"},
        }),
        _success({"Output_0": ["ok"]}),
    ])

    data = broker._request_with_rate_retry("/x", {}, "t")

    out = capsys.readouterr().out
    assert data["Output_0"] == ["ok"]
    assert "rate-limit 감지" in out
    assert "SECRET" not in out


def test_http_200_rsp_rate_limit_stdout_masks_secret_code(capsys):
    broker = _broker([
        _success({
            "rsp_cd": "RATE_appkey=SECRET", "rsp_msg": "초당 호출 제한",
        }),
        _success({"Output_0": ["ok"]}),
    ])

    data = broker._request_with_rate_retry("/x", {}, "t")

    out = capsys.readouterr().out
    assert data["Output_0"] == ["ok"]
    assert "rate-limit 감지" in out
    assert "SECRET" not in out


def test_http_error_code_secret_not_leaked_in_str_attr_or_traceback():
    # (a)와 같은 `appkey=SECRET` 반례가 rate-limit이 아닌 HTTP 오류로 올 때도
    # str / NHPlugHTTPError.code / formatted traceback 3곳 모두 원문이 남지 않아야 합니다.
    error = _request_error(_HTTPResp({
        "error": {"code": "appkey=SECRET", "message": "권한 없음"},
    }, status=400))

    assert isinstance(error, NHPlugHTTPError)
    assert "SECRET" not in str(error)
    assert "SECRET" not in error.code
    assert "SECRET" not in _formatted_traceback(error)


def test_http_200_non_json_parse_failure_traceback_does_not_leak_body_or_url():
    resp = _HTTPResp(
        status=200,
        text="acct=12345678-01 token=RAW_BODY_SECRET",
        json_error=ValueError("JSONCAUSE_SECRET not json"),
    )
    broker = _broker([resp])

    with pytest.raises(BrokerError) as excinfo:
        broker._request_with_rate_retry("/x", {}, "t")

    formatted = _formatted_traceback(excinfo.value)
    assert "status=200" in str(excinfo.value)
    assert "JSONCAUSE_SECRET" not in formatted
    assert "RAW_BODY_SECRET" not in formatted
    assert "12345678-01" not in formatted
    assert "LEAKED_QUERY" not in formatted


# ── 이력 경로: Fail-Closed + symbol/dt/status/code 보존 ───────────────────

def test_history_error_wrap_includes_day_symbol_status_and_code(monkeypatch):
    fixed = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: fixed)
    broker = _broker([_HTTPResp({
        "message": {
            "msg_code": "AUTH400",
            "usr_msg": "인증 실패 acct=12345678-01 odno=123456789012",
        },
    }, status=400)])

    with pytest.raises(NHPlugPagingError) as excinfo:
        broker.get_order_history("SOXL", "AMS", days=0)

    text = str(excinfo.value)
    assert "SOXL" in text
    assert "20261118" in text
    assert "status=400" in text
    assert "AUTH400" in text
    assert "12345678-01" not in text
    assert "123456789012" not in text
    assert "일부 이력만으로 진행하지 않습니다" in text


# ── 파이프라인: history_unavailable → 신규 주문 0건 ────────────────────────

def _base_state():
    return {
        "T": 2.0,
        "last_updated": "2026-10-20T11:14:03+00:00",
        "cycle_start_date": "",
        "effective_seed": 0.0,
        "net_invested": 500.0,
        "net_invested_status": "valid",
        "last_processed_ordno": "",
        "additional_loc_odno": [],
        "orders_meta": {},
        "balance_mismatch": {},
        "state_version": "v2",
        "close_prices": [],
        "reverse_mode": {},
        "pending_order_intent": None,
        "pending_order_batch": None,
        "position_qty": 10,
        "sell_t_effects": {},
        "last_settlement_id": "run-test",
        "last_settlement_evidence": "",
        "settled_session": "2026-10-23",
        "execution_session": "2026-10-26",
    }


def _symbol_config():
    return {
        "symbol": "TQQQ",
        "exchange": "NAS",
        "splits": 20,
        "symbol_type": "TQQQ",
        "seed": 8000.0,
        "additional_loc_levels": 3,
    }


@pytest.fixture
def pipeline_io(monkeypatch, tmp_path):
    loaded = {}
    saved = []
    notifications = []

    # config 는 import 시점에 SEED 를 검증하므로, 파이프라인 모듈은 환경을 갖춘 뒤
    # 테스트 안에서 import 합니다 (저장소 .env 를 수정하지 않습니다).
    monkeypatch.setenv("TQQQ_SEED", "8000")
    monkeypatch.setenv("SOXL_SEED", "8000")
    import pipeline
    import trading_bot

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RUN_ID", "run-nhplug-observability")
    monkeypatch.setenv("RUN_PHASE", "EXECUTE")
    monkeypatch.setenv("RUN_LOCK_PATH", str(tmp_path / ".run.lock"))
    monkeypatch.delenv("RUN_LOCK_HELD", raising=False)
    monkeypatch.delenv("RUN_LOCK_FD", raising=False)
    monkeypatch.setenv("APPROVALS_DIR", str(tmp_path / "approvals"))
    monkeypatch.setenv("PLAN_DIR", str(tmp_path / "plans"))
    monkeypatch.setattr(trading_bot, "load_state", lambda symbol: loaded[symbol])
    monkeypatch.setattr(
        trading_bot, "save_state", lambda symbol, state: saved.append(deepcopy(state))
    )
    monkeypatch.setattr(
        trading_bot, "notify", lambda message, urgent=False: notifications.append(message)
    )
    monkeypatch.setattr(trading_bot, "TRADE_MODE", "LIVE")
    monkeypatch.setattr(trading_bot, "BROKER_MODE", "demo")
    monkeypatch.setattr(trading_bot, "BROKER", "nhplug")
    return {
        "pipeline": pipeline,
        "trading_bot": trading_bot,
        "saved": saved,
        "notifications": notifications,
        "load": lambda symbol, state: loaded.__setitem__(symbol, state),
    }


def test_history_unavailable_from_nhplug_http_error_yields_zero_orders(
    monkeypatch, pipeline_io, capsys
):
    fixed = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: fixed)

    # 실제 NHPlug 어댑터가 HTTP 401 오류를 만나 NHPlugPagingError(Fail-Closed)를 냅니다.
    nhplug = _broker([_HTTPResp({
        "message": {"msg_code": "AUTH400", "usr_msg": "인증 실패"},
    }, status=400)])

    broker = MagicMock()
    broker.name = "nhplug"
    broker.is_trading_day.return_value = True
    broker.get_order_history.side_effect = lambda *a, **k: nhplug.get_order_history(*a, **k)
    broker.get_balance.return_value = Balance(quantity=10, avg_price=50.0)
    broker.get_purchase_amount.return_value = PurchaseAmount(orderable_cash=10000.0)
    broker.exchange_code.return_value = "200"
    broker.supports_open_orders_query = False

    pipeline_io["load"]("TQQQ", _base_state())

    settled = pipeline_io["pipeline"].settle_positions(
        ReadOnlyBroker(broker),
        _symbol_config(),
        now=datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc),
    )

    out = capsys.readouterr().out
    assert settled.halt_reason == "history_unavailable"
    assert pipeline_io["saved"] == []
    assert pipeline_io["notifications"], "보류는 운영자 알림으로 남아야 합니다"
    assert broker.place_order.call_count == 0
    assert "[보류]" in out
    assert "status=400" in out and "AUTH400" in out


def test_history_unavailable_hold_propagates_to_execution_entrypoint(
    monkeypatch, pipeline_io, capsys
):
    """EXECUTE 진입(통합 실행 경로)에서도 history_unavailable 보류가 주문 0건으로 전파됩니다."""
    fixed = datetime(2026, 10, 24, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(adapter_mod, "get_kst_now", lambda: fixed)
    # run_one_symbol 은 now 를 넘기지 않으므로, 정산 세션을 고정한 파이프라인 경로로 위임합니다.
    monkeypatch.setattr(
        pipeline_io["trading_bot"],
        "settle_positions",
        lambda b, c: pipeline_io["pipeline"].settle_positions(b, c, now=fixed),
    )

    nhplug = _broker([_HTTPResp({
        "message": {"msg_code": "AUTH400", "usr_msg": "인증 실패"},
    }, status=400)])

    broker = MagicMock()
    broker.name = "nhplug"
    broker.is_trading_day.return_value = True
    broker.get_order_history.side_effect = lambda *a, **k: nhplug.get_order_history(*a, **k)
    broker.get_balance.return_value = Balance(quantity=10, avg_price=50.0)
    broker.get_purchase_amount.return_value = PurchaseAmount(orderable_cash=10000.0)
    broker.exchange_code.return_value = "200"
    broker.supports_open_orders_query = False

    pipeline_io["load"]("TQQQ", _base_state())

    result = pipeline_io["trading_bot"].run_one_symbol(broker, _symbol_config())

    out = capsys.readouterr().out
    assert result is None
    assert pipeline_io["saved"] == []
    assert broker.place_order.call_count == 0
    assert "정산 보류" in out and "history_unavailable" in out
    assert "주문 성공" not in out
