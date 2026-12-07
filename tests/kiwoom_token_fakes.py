"""Kiwoom Demo 감사/프로브 테스트용 requests 전송 어댑터 (네트워크 미사용).

운영 auth.get_access_token → requests.Session 경로를 그대로 태우되, 마지막 전송 단계(HTTPAdapter)만 대체한다.
요청 직렬화(URL·메서드·헤더·JSON 본문)와 리다이렉트 처리는 진짜 requests 가 수행한다.
"""
import io

import requests
from requests.adapters import BaseAdapter


class CountingBody(io.BytesIO):
    """응답 본문을 얼마나 읽었는지 확인하기 위한 BytesIO."""

    def __init__(self, data):
        super().__init__(data)
        self.max_pos = 0

    def read(self, *a):
        out = super().read(*a)
        self.max_pos = max(self.max_pos, self.tell())
        return out


class TokenAdapter(BaseAdapter):
    """inner(url, headers, body, timeout) → (status, headers, raw bytes) 를 requests 응답으로 변환한다.
    sent 에는 실제 직렬화된 요청(method/url/headers/body)과 send() 인자가 기록된다."""

    def __init__(self, inner):
        super().__init__()
        self.inner = inner
        self.sent = []
        self.bodies = []

    def send(self, request, **kwargs):
        self.sent.append({"method": request.method, "url": request.url, "headers": dict(request.headers),
                          "body": request.body, "kwargs": kwargs})
        status, headers, raw = self.inner(request.url, dict(request.headers), request.body, kwargs.get("timeout"))
        resp = requests.Response()
        resp.status_code = status
        resp.headers.update(headers or {})
        resp.url = request.url
        resp.request = request
        resp.raw = CountingBody(raw)
        self.bodies.append(resp.raw)
        return resp

    def close(self):
        pass
