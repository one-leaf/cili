"""Web 建会话的通道选择测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import core.config as config_mod
import core.ws.workspace_migration as workspace_migration
from core.channels import session_marker
from core.session.session import read_meta


@pytest.fixture()
def ws(tmp_path, monkeypatch):
    """把工作区数据目录与工作区解析都指向临时目录，返回工作区 uuid。"""
    import core.interfaces.common.commands as common_commands

    uuid = "ws-test"

    def _entry(u):
        return {"uuid": u, "workspace_name": u, "directory": str(tmp_path)}             if u == uuid else None

    monkeypatch.setattr(config_mod, "get_workspace_data_dir", lambda u: Path(tmp_path) / u)
    monkeypatch.setattr(config_mod, "find_workspace_entry", _entry)
    monkeypatch.setattr(workspace_migration, "ensure_default_workspace", lambda: uuid)
    monkeypatch.setattr(common_commands, "get_workspace_sessions_dir", lambda u: Path(tmp_path) / u / "sessions")
    monkeypatch.setattr(common_commands, "find_workspace_entry", _entry)
    return uuid


class TestWebCreate:
    def test_create_marks_channel(self, tmp_path):
        from web.routes_session_admin import CreateSessionRequest, create_session

        resp = asyncio.run(create_session(
            "ws", CreateSessionRequest(name="网页会话", channel="web"),
            ws_dir=tmp_path,
        ))
        meta = read_meta(tmp_path / "sessions" / resp["session_id"])
        assert session_marker(meta["metadata"]) == ("web", "", "")

    def test_rejects_remote_channel(self, tmp_path):
        from fastapi import HTTPException

        from web.routes_session_admin import CreateSessionRequest, create_session

        with pytest.raises(HTTPException):
            asyncio.run(create_session(
                "ws", CreateSessionRequest(name="x", channel="qq"),
                ws_dir=tmp_path,
            ))

    def test_rejects_removed_cli_channel(self, tmp_path):
        from fastapi import HTTPException

        from web.routes_session_admin import CreateSessionRequest, create_session

        with pytest.raises(HTTPException):
            asyncio.run(create_session(
                "ws", CreateSessionRequest(name="x", channel="cli"),
                ws_dir=tmp_path,
            ))
