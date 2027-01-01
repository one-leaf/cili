"""接口能力档案待答字段测试。"""

from __future__ import annotations

import importlib

from core.interface_profile import AGENT_PROFILE, InterfaceProfile


def test_default_pending_fields():
    p = InterfaceProfile(name="x", label="X")
    assert p.pending_style == "none"
    assert p.pending_push is False
    assert AGENT_PROFILE.pending_style == "none"


def test_registered_profiles_pending_capabilities():
    web_profile = importlib.import_module("web.profile").PROFILE
    assert web_profile.pending_style == "cards"
    assert web_profile.pending_push is True

    qq_profile = importlib.import_module("core.interfaces.qq.profile").PROFILE
    assert qq_profile.pending_style == "serial_text"
    assert qq_profile.pending_push is False

    wx_profile = importlib.import_module("core.interfaces.wechat.profile").PROFILE
    assert wx_profile.pending_style == "serial_text"
    assert wx_profile.pending_push is False

    email_profile = importlib.import_module("core.interfaces.email.profile").PROFILE
    assert email_profile.pending_style == "none"
    assert email_profile.pending_push is False
