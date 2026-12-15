"""Tests for /api/open-file — 用系统默认程序打开 Office 文件（仅本机）。"""

import os
import sys

import pytest
from fastapi import HTTPException

import core.config as config_mod
import core.paths as paths_mod

WS = "wsopenfile"


def _prepare(tmp_path, monkeypatch):
    monkeypatch.setattr(paths_mod, "workspaces_json_path", lambda: tmp_path / "workspaces.json")
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    config_mod.upsert_workspace_entry({
        "uuid": WS,
        "workspace_name": "OpenFile",
        "directory": str(ws_dir),
    })
    return ws_dir


def _request(client=("127.0.0.1", 1)):
    from starlette.requests import Request as StarletteRequest
    scope = {
        "type": "http", "method": "POST", "path": "/api/open-file",
        "headers": [], "query_string": b"", "client": client,
    }
    return StarletteRequest(scope)


def _call(path, client=("127.0.0.1", 1)):
    from web.routes_files import OpenFileRequest, open_file
    return open_file(OpenFileRequest(workspace_uuid=WS, path=path), _request(client))


@pytest.fixture
def startfile_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(os, "startfile", calls.append, raising=False)
    return calls


class TestOpenFile:
    def test_opens_office_file_with_default_app(self, tmp_path, monkeypatch, startfile_calls):
        ws_dir = _prepare(tmp_path, monkeypatch)
        (ws_dir / "报告.docx").write_bytes(b"fake")

        result = _call("报告.docx")

        assert result == {"ok": True, "path": "报告.docx"}
        assert startfile_calls == [str((ws_dir / "报告.docx").resolve())]

    def test_unsupported_extension_rejected(self, tmp_path, monkeypatch, startfile_calls):
        ws_dir = _prepare(tmp_path, monkeypatch)
        (ws_dir / "run.exe").write_bytes(b"x")

        with pytest.raises(HTTPException) as exc:
            _call("run.exe")
        assert exc.value.status_code == 400
        assert startfile_calls == []

    def test_path_traversal_rejected(self, tmp_path, monkeypatch, startfile_calls):
        _prepare(tmp_path, monkeypatch)
        (tmp_path / "evil.docx").write_bytes(b"x")

        with pytest.raises(HTTPException) as exc:
            _call("../evil.docx")
        assert exc.value.status_code == 403
        assert startfile_calls == []

    def test_missing_file(self, tmp_path, monkeypatch, startfile_calls):
        _prepare(tmp_path, monkeypatch)

        with pytest.raises(HTTPException) as exc:
            _call("missing.docx")
        assert exc.value.status_code == 404
        assert startfile_calls == []

    def test_empty_path(self, tmp_path, monkeypatch, startfile_calls):
        _prepare(tmp_path, monkeypatch)

        with pytest.raises(HTTPException) as exc:
            _call("")
        assert exc.value.status_code == 400

    def test_non_localhost_rejected(self, tmp_path, monkeypatch, startfile_calls):
        ws_dir = _prepare(tmp_path, monkeypatch)
        (ws_dir / "a.docx").write_bytes(b"x")

        with pytest.raises(HTTPException) as exc:
            _call("a.docx", client=("10.0.0.5", 1))
        assert exc.value.status_code == 403
        assert startfile_calls == []

    def test_teen_mode_blocks_open(self, tmp_path, monkeypatch, startfile_calls, teen):
        ws_dir = _prepare(tmp_path, monkeypatch)
        (ws_dir / "a.docx").write_bytes(b"x")
        teen.enable("123456", policy={"allowed_workspaces": [WS]})

        with pytest.raises(HTTPException) as exc:
            _call("a.docx")
        assert exc.value.status_code == 403
        assert "青少年模式" in exc.value.detail
        assert startfile_calls == []

    def test_non_windows_unsupported(self, tmp_path, monkeypatch, startfile_calls):
        ws_dir = _prepare(tmp_path, monkeypatch)
        (ws_dir / "a.docx").write_bytes(b"x")
        monkeypatch.setattr(sys, "platform", "linux")

        with pytest.raises(HTTPException) as exc:
            _call("a.docx")
        assert exc.value.status_code == 501
        assert startfile_calls == []
