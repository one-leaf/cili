# -*- coding: utf-8 -*-
"""权限 API 测试：顶层 permissions 配置 + 全局规则 CRUD。"""

import asyncio
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core.permission_settings import PermissionConfig
from web import routes_permissions as rp


def _fake_global_config(tmp_path, monkeypatch):
    """把 setting.json 读写重定向到内存，规则文件落到 tmp。"""
    cfg = PermissionConfig.from_dict({
        "global_rules_path": str(tmp_path / "permission_rules.json"),
    })
    state = {"providers": {"keep": {"x": 1}}, "permissions": cfg.to_dict()}

    monkeypatch.setattr(rp, "load_global_config", lambda: dict(state))

    def _save(data):
        state.clear()
        state.update(data)
        return True

    monkeypatch.setattr(rp, "save_global_config", _save)
    monkeypatch.setattr(rp, "_DEFAULT_GLOBAL_RULES", tmp_path / "permission_rules.json")
    return state


def _request():
    return SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))


class TestConfigApi:
    def test_get_permissions_defaults(self, tmp_path, monkeypatch):
        _fake_global_config(tmp_path, monkeypatch)
        data = asyncio.run(rp.get_permissions())
        assert data["permissions"]["outside"]["read"] == "allow"
        assert data["permissions"]["default_mode"] == "ai"
        assert any(r["builtin"] for r in data["builtin_rules"])

    def test_put_permissions_keeps_other_keys(self, tmp_path, monkeypatch):
        state = _fake_global_config(tmp_path, monkeypatch)
        body = rp.PermissionUpdateRequest(permissions={
            "default_mode": "ask",
            "outside": {"read": "ai", "write": "deny", "delete": "ask", "navigate": "allow"},
            "readonly_bypass": False,
        })
        result = asyncio.run(rp.update_permissions(_request(), body))
        assert result["success"] is True
        assert state["permissions"]["default_mode"] == "ask"
        assert state["permissions"]["outside"]["read"] == "ai"
        assert state["permissions"]["outside"]["write"] == "deny"
        assert state["providers"] == {"keep": {"x": 1}}  # 其余键保留


class TestRuleApi:
    def test_global_rule_crud(self, tmp_path, monkeypatch):
        _fake_global_config(tmp_path, monkeypatch)
        body = rp.RuleCreateRequest(
            decision="deny", tool="bash", kind="command",
            match={"type": "prefix", "value": "rm -rf /"}, note="测试黑名单",
        )
        created = asyncio.run(rp.create_permission_rule(_request(), "global", body))
        assert created["success"] is True
        rule_id = created["rule"]["id"]

        listed = asyncio.run(rp.list_permission_rules("global", "all"))
        assert any(r["id"] == rule_id for r in listed["rules"])
        assert (tmp_path / "permission_rules.json").exists()

        updated = asyncio.run(rp.update_permission_rule(
            rule_id, _request(), "global", rp.RuleUpdateRequest(enabled=False)))
        assert updated["rule"]["enabled"] is False

        deleted = asyncio.run(rp.delete_permission_rule(rule_id, _request(), "global"))
        assert deleted["success"] is True
        remaining = asyncio.run(rp.list_permission_rules("global", "all"))
        assert all(r["id"] != rule_id for r in remaining["rules"])

    def test_invalid_rule_rejected(self, tmp_path, monkeypatch):
        _fake_global_config(tmp_path, monkeypatch)
        body = rp.RuleCreateRequest(
            decision="maybe", tool="bash", kind="command",
            match={"type": "prefix", "value": "x"},
        )
        with pytest.raises(HTTPException) as exc:
            asyncio.run(rp.create_permission_rule(_request(), "global", body))
        assert exc.value.status_code == 400

    def test_decision_filter(self, tmp_path, monkeypatch):
        _fake_global_config(tmp_path, monkeypatch)
        allow = rp.RuleCreateRequest(decision="allow", kind="command",
                                     match={"type": "prefix", "value": "git status"})
        deny = rp.RuleCreateRequest(decision="deny", kind="command",
                                    match={"type": "prefix", "value": "rm -rf /"})
        asyncio.run(rp.create_permission_rule(_request(), "global", allow))
        asyncio.run(rp.create_permission_rule(_request(), "global", deny))
        only_deny = asyncio.run(rp.list_permission_rules("global", "deny"))
        assert only_deny["rules"] and all(r["decision"] == "deny" for r in only_deny["rules"])


class TestApprovalConfigApi:
    """权限配置的 ``approval`` 子块：默认值、往返与 clamp。"""

    def test_defaults_present(self, tmp_path, monkeypatch):
        _fake_global_config(tmp_path, monkeypatch)
        data = asyncio.run(rp.get_permissions())
        approval = data["permissions"]["approval"]
        assert approval["timeout_seconds"] == 300
        assert approval["auto_resume"] == "web"

    def test_round_trip_and_clamp(self, tmp_path, monkeypatch):
        state = _fake_global_config(tmp_path, monkeypatch)
        body = rp.PermissionUpdateRequest(permissions={
            "approval": {"timeout_seconds": 5, "auto_resume": "all"},
        })
        result = asyncio.run(rp.update_permissions(_request(), body))
        assert result["success"] is True
        # 下界 clamp 到 30：避免误配成秒级、卡片还没来得及看就过期
        assert state["permissions"]["approval"]["timeout_seconds"] == 30
        assert state["permissions"]["approval"]["auto_resume"] == "all"
        # 回读一致（设置页刷新后不应回到默认值）
        data = asyncio.run(rp.get_permissions())
        assert data["permissions"]["approval"] == {"timeout_seconds": 30, "auto_resume": "all"}

    def test_invalid_auto_resume_falls_back(self, tmp_path, monkeypatch):
        _fake_global_config(tmp_path, monkeypatch)
        body = rp.PermissionUpdateRequest(permissions={
            "approval": {"timeout_seconds": 600, "auto_resume": "bogus"},
        })
        result = asyncio.run(rp.update_permissions(_request(), body))
        assert result["permissions"]["approval"] == {
            "timeout_seconds": 600, "auto_resume": "web"}


def test_permission_config_robust_values():
    """宽松解析：字符串布尔、非法整数、null 路径都回退到安全默认。"""
    from core.permission_settings import PermissionConfig

    cfg = PermissionConfig.from_dict({
        "enabled": "false",
        "readonly_bypass": "false",
        "rules_hot_reload": "0",
        "judge": {"timeout_seconds": "abc", "persist_allow": "false"},
        "global_rules_path": None,
    })
    assert cfg.enabled is False
    assert cfg.readonly_bypass is False
    assert cfg.rules_hot_reload is False
    assert cfg.judge.timeout_seconds == 60
    assert cfg.judge.persist_allow is False
    assert cfg.global_rules_path == ""


class TestJudgeConfigApi:
    def test_on_error_allow_is_coerced(self, tmp_path, monkeypatch):
        state = _fake_global_config(tmp_path, monkeypatch)
        body = rp.PermissionUpdateRequest(permissions={
            "judge": {"on_error": "allow"},
        })
        result = asyncio.run(rp.update_permissions(_request(), body))
        assert result["permissions"]["judge"]["on_error"] == "ask"
        assert state["permissions"]["judge"]["on_error"] == "ask"

    def test_judge_stats_aggregates_active_runners(self, monkeypatch):
        class _Registry:
            lock = threading.RLock()

            @staticmethod
            def items():
                return [
                    ("a", SimpleNamespace(permission_judge=SimpleNamespace(
                        stats={"allowed": 2, "denied": 1, "judge_calls": 3}))),
                    ("b", SimpleNamespace(permission_judge=SimpleNamespace(
                        stats={"allowed": 1, "asked_user": 2, "judge_calls": 3}))),
                    ("c", SimpleNamespace()),
                ]

        monkeypatch.setattr("web.deps.registry", _Registry())
        data = asyncio.run(rp.judge_stats())
        assert data["sessions"] == 2
        assert data["totals"]["allowed"] == 3
        assert data["totals"]["denied"] == 1
        assert data["totals"]["asked_user"] == 2


class TestMigrationMarkerPreserved:
    def test_put_keeps_migrated_marker(self, tmp_path, monkeypatch):
        """保存设置不能丢掉一次性迁移标记（否则下次启动又把 allow 改回 ai）。"""
        state = _fake_global_config(tmp_path, monkeypatch)
        state["permissions"]["_migrated_default_mode"] = True
        body = rp.PermissionUpdateRequest(permissions={
            "default_mode": "allow",
            "outside": {"read": "allow", "write": "ask", "delete": "ask", "navigate": "ai"},
        })
        asyncio.run(rp.update_permissions(_request(), body))
        assert state["permissions"]["default_mode"] == "allow"
        assert state["permissions"]["_migrated_default_mode"] is True
