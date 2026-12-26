"""cron 会话代码层隐藏 ask_user：可见性、硬调拒绝、审批卡合成不受影响。"""

from __future__ import annotations

import pytest

from core.approval.approval_cards import find_pending_approval
from core.channels import marker_metadata
from core.cron.runtime import cron_run_active
from core.session.session import SessionStore
from core.session.session_runner import SessionRunner
from core.tools import get_tool_by_name
from core.tools.registry import ask_user_allowed

QUESTIONS = [{
    "question": "选哪个？",
    "header": "选择",
    "options": [
        {"label": "A", "description": "a"},
        {"label": "B", "description": "b"},
    ],
}]


def _make_runner(config, tmp_path, *, session=None):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir(exist_ok=True)
    store = session or SessionStore("web-test", sessions_dir)
    return SessionRunner(
        config, role="master", cwd=str(tmp_path),
        workspace_uuid="test", initial_session=store,
    ), sessions_dir


def _names(runner):
    return {s["name"] for s in runner.tool_schemas}


def test_ask_user_allowed_unit():
    from types import SimpleNamespace

    assert ask_user_allowed(SimpleNamespace(metadata=marker_metadata("cron"))) is False
    assert ask_user_allowed(SimpleNamespace(metadata={})) is True
    assert ask_user_allowed(SimpleNamespace(metadata=marker_metadata("web"))) is True
    assert ask_user_allowed(None) is True

    token = cron_run_active.set(True)
    try:
        assert ask_user_allowed(SimpleNamespace(metadata={})) is False
    finally:
        cron_run_active.reset(token)


def test_cron_session_hides_ask_user(config, tmp_path):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    cron = SessionStore("cron-test", sessions_dir)
    cron.metadata.update(marker_metadata("cron"))
    runner, _ = _make_runner(config, tmp_path, session=cron)

    assert "ask_user" not in _names(runner)
    assert get_tool_by_name(runner.tools, "ask_user") is not None
    ts = get_tool_by_name(runner.tools, "tool_search")
    assert "ask_user" not in {t.name for t in ts.searchable_tools}

    result = runner._execute_tool("ask_user", {"questions": QUESTIONS}, "tu_1")
    assert result["is_error"] is True
    assert result.get("_meta", {}).get("conclusion") is None


def test_web_session_keeps_ask_user(config, tmp_path):
    runner, _ = _make_runner(config, tmp_path)

    assert "ask_user" in _names(runner)
    ts = get_tool_by_name(runner.tools, "tool_search")
    assert "ask_user" in {t.name for t in ts.searchable_tools}

    result = runner._execute_tool("ask_user", {"questions": QUESTIONS}, "tu_2")
    assert not result.get("is_error")
    assert result["_meta"]["conclusion"].kind == "ask_user"


def test_attach_session_refreshes_ask_user_visibility(config, tmp_path):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    web = SessionStore("web-test", sessions_dir)
    runner, _ = _make_runner(config, tmp_path, session=web)
    assert "ask_user" in _names(runner)

    cron = SessionStore("cron-test", sessions_dir)
    cron.metadata.update(marker_metadata("cron"))
    runner.attach_session(cron)
    assert "ask_user" not in _names(runner)

    runner.attach_session(web)
    assert "ask_user" in _names(runner)


def test_cron_approval_card_synthesis_still_works(config, tmp_path):
    """系统合成审批卡走 executor.execute_tool，不受 cron 隐藏层影响。"""
    from core.approval.permission_settings import PermissionConfig
    from core.tools.permission import permission_decision_id

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    cron = SessionStore("cron-approval", sessions_dir)
    cron.metadata.update(marker_metadata("cron"))
    runner, _ = _make_runner(config, tmp_path, session=cron)

    runner.permission_cfg = PermissionConfig.from_dict({
        "approval": {"timeout_seconds": 120, "auto_resume": "web"}
    })
    runner._handle_permission_required({
        "decision_id": permission_decision_id("rm -rf /tmp/x"),
        "command": "rm -rf /tmp/x",
        "tool": "bash",
        "kind": "command",
        "reason": "destructive",
    })

    tool_use = runner.session.messages[-2]["content"][0]
    assert tool_use["type"] == "tool_use" and tool_use["name"] == "ask_user"
    result = runner.session.messages[-1]["content"][0]
    assert result["_meta"]["kind"] == "approval"
    assert find_pending_approval(runner.session, max_messages=None) is not None


@pytest.mark.parametrize("channel", ["web", "qq", "wechat", "email"])
def test_non_cron_channels_keep_ask_user(config, tmp_path, channel):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    store = SessionStore(f"{channel}-test", sessions_dir)
    store.metadata.update(marker_metadata(channel))
    runner, _ = _make_runner(config, tmp_path, session=store)
    assert "ask_user" in _names(runner)
