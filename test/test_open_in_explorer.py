"""Tests for /api/open-in-explorer — 本机系统资源管理器打开。"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import core.config as config_mod
import core.paths as paths_mod

WS = "wsexplorer"


def _prepare(tmp_path, monkeypatch):
    monkeypatch.setattr(paths_mod, "workspaces_json_path", lambda: tmp_path / "workspaces.json")
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    config_mod.upsert_workspace_entry({
        "uuid": WS,
        "workspace_name": "Explorer",
        "directory": str(ws_dir),
    })
    return ws_dir


def _request(client=("127.0.0.1", 1), origin=""):
    from starlette.requests import Request as StarletteRequest
    headers = []
    if origin:
        headers.append((b"origin", origin.encode("latin-1")))
    scope = {
        "type": "http", "method": "POST", "path": "/api/open-in-explorer",
        "headers": headers, "query_string": b"", "client": client,
    }
    return StarletteRequest(scope)


def _call(path, client=("127.0.0.1", 1), origin=""):
    from web.routes_files import OpenInExplorerRequest, open_in_explorer
    return open_in_explorer(
        OpenInExplorerRequest(workspace_uuid=WS, path=path),
        _request(client, origin),
    )


@pytest.fixture
def popen_calls(monkeypatch):
    calls = []

    def fake_popen(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(pid=1234)

    monkeypatch.setattr("web.window_activate.subprocess.Popen", fake_popen)
    # 测试不真正枚举/置前系统窗口：没有已打开窗口，也不等新窗口出现
    monkeypatch.setattr(
        "web.window_activate._explorer_windows", lambda *a, **k: [],
    )
    monkeypatch.setattr("web.window_activate._EXPLORER_WAIT_SECONDS", 0)
    return calls


class TestOpenInExplorer:
    def test_directory_opens_explorer(self, tmp_path, monkeypatch, popen_calls):
        ws_dir = _prepare(tmp_path, monkeypatch)
        (ws_dir / "sub").mkdir()

        result = _call("sub")

        assert result["ok"] is True
        assert result["path"] == "sub"
        assert len(popen_calls) == 1
        args = popen_calls[0][0]
        assert args[0] == "explorer.exe"
        assert args[1] == str((ws_dir / "sub").resolve())

    def test_file_uses_select(self, tmp_path, monkeypatch, popen_calls):
        ws_dir = _prepare(tmp_path, monkeypatch)
        (ws_dir / "a.md").write_text("x", encoding="utf-8")

        result = _call("a.md")

        assert result["ok"] is True
        # /select 必须用原始命令行字符串：引号只包路径，不能包住「/select,」前缀
        cmd = popen_calls[0][0]
        assert isinstance(cmd, str)
        assert cmd == f'explorer.exe /select,"{(ws_dir / "a.md").resolve()}"'

    def test_file_with_spaces_quotes_only_path(self, tmp_path, monkeypatch, popen_calls):
        """文件名含空格时，引号必须只包住路径本体（回归：曾把 /select, 一起包起来导致打不开）。"""
        ws_dir = _prepare(tmp_path, monkeypatch)
        name = "报告 终稿.md"
        (ws_dir / name).write_text("x", encoding="utf-8")

        result = _call(name)

        assert result["ok"] is True
        cmd = popen_calls[0][0]
        assert isinstance(cmd, str)
        assert not cmd.startswith('explorer.exe "/select')
        assert cmd == f'explorer.exe /select,"{(ws_dir / name).resolve()}"'

    def test_empty_path_opens_workspace_root(self, tmp_path, monkeypatch, popen_calls):
        ws_dir = _prepare(tmp_path, monkeypatch)

        result = _call("")

        assert result["ok"] is True
        assert popen_calls[0][0][1] == str(ws_dir.resolve())

    def test_non_localhost_rejected(self, tmp_path, monkeypatch, popen_calls):
        _prepare(tmp_path, monkeypatch)

        with pytest.raises(HTTPException) as exc:
            _call("", client=("10.0.0.5", 1))
        assert exc.value.status_code == 403
        assert popen_calls == []

    def test_cross_site_origin_rejected_by_middleware(self, tmp_path, monkeypatch):
        """跨站来源由 web_api 全局 CSRF 中间件统一拒绝（路由不再各写一遍）。"""
        _prepare(tmp_path, monkeypatch)

        from fastapi.responses import JSONResponse
        import web.web_api as wa

        async def call_next(req):
            return JSONResponse({"ok": True})

        req = _request(origin="http://evil.example")
        assert asyncio.run(wa.csrf_middleware(req, call_next)).status_code == 403

    def test_path_traversal_rejected(self, tmp_path, monkeypatch, popen_calls):
        _prepare(tmp_path, monkeypatch)
        (tmp_path / "evil.txt").write_text("x", encoding="utf-8")

        with pytest.raises(HTTPException) as exc:
            _call("../evil.txt")
        assert exc.value.status_code == 403
        assert popen_calls == []

    def test_missing_path(self, tmp_path, monkeypatch, popen_calls):
        _prepare(tmp_path, monkeypatch)

        with pytest.raises(HTTPException) as exc:
            _call("nope")
        assert exc.value.status_code == 404
        assert popen_calls == []

    def test_unknown_workspace(self, tmp_path, monkeypatch, popen_calls):
        _prepare(tmp_path, monkeypatch)

        from web.routes_files import OpenInExplorerRequest, open_in_explorer
        with pytest.raises(HTTPException) as exc:
            open_in_explorer(OpenInExplorerRequest(workspace_uuid="nosuchws", path=""), _request())
        assert exc.value.status_code == 404

    def test_locked_workspace_denied(self, tmp_path, monkeypatch, popen_calls, teen):
        _prepare(tmp_path, monkeypatch)
        teen.enable("123456", policy={"allowed_workspaces": []})

        from core.teen.teen_mode import TeenModeDenied
        with pytest.raises(TeenModeDenied):
            _call("")
        assert popen_calls == []

    def test_teen_mode_blocks_explorer(self, tmp_path, monkeypatch, popen_calls, teen):
        _prepare(tmp_path, monkeypatch)
        teen.enable("123456", policy={"allowed_workspaces": [WS]})

        with pytest.raises(HTTPException) as exc:
            _call("")
        assert exc.value.status_code == 403
        assert "青少年模式" in exc.value.detail
        assert popen_calls == []

    def test_non_windows_unsupported(self, tmp_path, monkeypatch, popen_calls):
        import sys
        _prepare(tmp_path, monkeypatch)
        monkeypatch.setattr(sys, "platform", "linux")

        with pytest.raises(HTTPException) as exc:
            _call("")
        assert exc.value.status_code == 501
        assert popen_calls == []
