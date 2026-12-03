"""内置技能静态资源挂载：/api/assets/skills/{skill_id}/{path}。

普通路由测试直接调端点函数；这里被测对象是 ASGI 静态挂载，只能用 TestClient。
"""

from __future__ import annotations

from starlette.testclient import TestClient

import web.web_api as wa

# 访问控制按真实连接 IP 判定，默认的 "testclient" 会被判为非本机。
_CLIENT = ("127.0.0.1", 12345)


def _client() -> TestClient:
    return TestClient(wa.app, client=_CLIENT)


def test_serves_mjs_with_javascript_type():
    response = _client().get("/api/assets/skills/anatomy/kit/iso-kit.mjs")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert b"export" in response.content


def test_unknown_skill_404():
    assert _client().get("/api/assets/skills/nope/x.js").status_code == 404


def test_directory_is_not_listed():
    assert _client().get("/api/assets/skills/anatomy/kit/").status_code == 404


def test_traversal_cannot_escape_skills_root():
    response = _client().get("/api/assets/skills/%2e%2e/%2e%2e/LICENSE")
    assert response.status_code == 404
