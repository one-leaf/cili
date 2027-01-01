"""cron / 无待答通道接口代码层隐藏 ask_user：可见性、硬调拒绝。"""

from __future__ import annotations

import importlib

import pytest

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


def _register_profiles():
    for mod in (
        "web.profile",
        "core.interfaces.qq.profile",
        "core.interfaces.wechat.profile",
        "core.interfaces.email.profile",
    ):
        importlib.import_module(mod)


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

    _register_profiles()
    assert ask_user_allowed(SimpleNamespace(metadata=marker_metadata("cron"))) is False
    assert ask_user_allowed(SimpleNamespace(metadata={})) is True
    assert ask_user_allowed(SimpleNamespace(metadata=marker_metadata("web"))) is True
    assert ask_user_allowed(None) is True
    assert ask_user_allowed(None, "web") is True
    assert ask_user_allowed(None, "qq") is True
    assert ask_user_allowed(None, "wechat") is True
    assert ask_user_allowed(None, "email") is False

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
    assert result.get("meta", {}).get("conclusion") is None


def test_web_session_keeps_ask_user(config, tmp_path):
    _register_profiles()
    runner, _ = _make_runner(config, tmp_path)
    runner.set_turn_interface("web")

    assert "ask_user" in _names(runner)
    ts = get_tool_by_name(runner.tools, "tool_search")
    assert "ask_user" in {t.name for t in ts.searchable_tools}

    result = runner._execute_tool("ask_user", {"questions": QUESTIONS}, "tu_2")
    # 直接执行没有工具协调器上下文：新流程下明确报缺少待答上下文（不再返回旧占位）
    assert result["is_error"] is True
    assert "待答上下文" in result["content"]


def test_email_interface_hides_ask_user(config, tmp_path):
    """邮件没有回合内待答通道：ask_user 隐藏且硬调拒绝（不能永久挂起）。"""
    _register_profiles()
    runner, _ = _make_runner(config, tmp_path)
    runner.set_turn_interface("email")

    assert "ask_user" not in _names(runner)
    ts = get_tool_by_name(runner.tools, "tool_search")
    assert "ask_user" not in {t.name for t in ts.searchable_tools}

    result = runner._execute_tool("ask_user", {"questions": QUESTIONS}, "tu_email")
    assert result["is_error"] is True
    assert "not available" in result["content"]

    # 切回 Web 后恢复可见
    runner.set_turn_interface("web")
    assert "ask_user" in _names(runner)


@pytest.mark.parametrize("channel", ["web", "qq", "wechat"])
def test_non_cron_channels_keep_ask_user(config, tmp_path, channel):
    _register_profiles()
    runner, _ = _make_runner(config, tmp_path)
    runner.set_turn_interface(channel)
    assert "ask_user" in _names(runner)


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
