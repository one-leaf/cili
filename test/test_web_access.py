"""web 访问控制测试：localhost 判定与令牌 cookie 鉴权。"""

import asyncio
from types import SimpleNamespace


class TestLocalhostIPs:
    """Access control localhost IP set."""

    def test_contains_standard_ips(self):
        from web.access_control import LOCALHOST_IPS as _LOCALHOST_IPS
        assert "127.0.0.1" in _LOCALHOST_IPS
        assert "::1" in _LOCALHOST_IPS


class TestTokenCookieAuth:
    """P1-32：?token= 首次鉴权成功后下发 HttpOnly cookie；cookie 可单独通过鉴权。"""

    @staticmethod
    def _request(headers=None, query=""):
        from starlette.requests import Request as StarletteRequest
        raw = []
        for k, v in (headers or {}).items():
            raw.append((k.lower().encode("latin-1"), v.encode("latin-1")))
        scope = {
            "type": "http", "method": "GET", "path": "/",
            "headers": raw, "query_string": query.encode(),
            "client": ("127.0.0.1", 1), "scheme": "http",
            "server": ("127.0.0.1", 80),
        }
        return StarletteRequest(scope)

    def _run_middleware(self, monkeypatch, request):

        import web.web_api as wa

        cfg = SimpleNamespace(system=SimpleNamespace(access_token="secret", allowed_ips=[]))
        monkeypatch.setattr(wa, "load_config", lambda: cfg)

        async def call_next(req):
            from fastapi.responses import JSONResponse
            return JSONResponse({"ok": True})

        return asyncio.run(wa.check_access_control(request, call_next))

    def test_query_token_sets_httponly_cookie(self, monkeypatch):
        resp = self._run_middleware(monkeypatch, self._request(query="token=secret"))
        assert resp.status_code == 200
        set_cookie = resp.headers.get("set-cookie", "")
        assert "cili_access_token=secret" in set_cookie
        assert "httponly" in set_cookie.lower()

    def test_cookie_alone_authenticates(self, monkeypatch):
        resp = self._run_middleware(
            monkeypatch, self._request(headers={"Cookie": "cili_access_token=secret"}))
        assert resp.status_code == 200

    def test_invalid_token_rejected(self, monkeypatch):
        resp = self._run_middleware(monkeypatch, self._request(query="token=wrong"))
        assert resp.status_code == 403

    def test_non_ascii_token_returns_403_not_500(self, monkeypatch):
        """非 ASCII token 不能让 compare_digest 抛 TypeError → 500。"""
        resp = self._run_middleware(monkeypatch, self._request(query="token=中文"))
        assert resp.status_code == 403

    def test_header_token_does_not_set_cookie(self, monkeypatch):
        resp = self._run_middleware(
            monkeypatch, self._request(headers={"X-Access-Token": "secret"}))
        assert resp.status_code == 200
        assert "set-cookie" not in {k.lower() for k in resp.headers.keys()}

    def test_valid_query_token_wins_over_stale_cookie(self, monkeypatch):
        """令牌轮换后浏览器残留旧 cookie：URL 带新 token 仍应放行并刷新 cookie。"""
        resp = self._run_middleware(
            monkeypatch,
            self._request(headers={"Cookie": "cili_access_token=old"},
                          query="token=secret"),
        )
        assert resp.status_code == 200
        assert "cili_access_token=secret" in resp.headers.get("set-cookie", "")

    def test_valid_cookie_wins_over_stale_query_token(self, monkeypatch):
        """反向：SSE 重连 URL 带旧 token，cookie 已是新值时应放行。"""
        resp = self._run_middleware(
            monkeypatch,
            self._request(headers={"Cookie": "cili_access_token=secret"},
                          query="token=old"),
        )
        assert resp.status_code == 200


class TestCsrfMiddleware:
    """P1-5：非只读请求统一做 CSRF 来源校验，不再依赖每个路由记得加 Depends。"""

    @staticmethod
    def _request(method="POST", headers=None):
        from starlette.requests import Request as StarletteRequest

        raw = []
        for k, v in (headers or {}).items():
            raw.append((k.lower().encode("latin-1"), v.encode("latin-1")))
        scope = {
            "type": "http", "method": method, "path": "/api/update/download",
            "headers": raw, "query_string": b"",
            "client": ("127.0.0.1", 1), "scheme": "http",
            "server": ("127.0.0.1", 80),
        }
        return StarletteRequest(scope)

    @staticmethod
    def _run(request):
        from fastapi.responses import JSONResponse

        import web.web_api as wa

        async def call_next(req):
            return JSONResponse({"ok": True})

        return asyncio.run(wa.csrf_middleware(request, call_next))

    def test_cross_site_origin_blocked(self):
        resp = self._run(self._request(headers={
            "Origin": "http://evil.example",
            "Host": "127.0.0.1:1618",
        }))
        assert resp.status_code == 403

    def test_local_origin_allowed(self):
        resp = self._run(self._request(headers={
            "Origin": "http://127.0.0.1:1618",
            "Host": "127.0.0.1:1618",
        }))
        assert resp.status_code == 200

    def test_no_origin_allowed_for_cli(self):
        resp = self._run(self._request())
        assert resp.status_code == 200

    def test_get_skips_check(self):
        resp = self._run(self._request(
            method="GET",
            headers={"Origin": "http://evil.example", "Host": "127.0.0.1:1618"},
        ))
        assert resp.status_code == 200
