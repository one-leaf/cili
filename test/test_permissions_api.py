# -*- coding: utf-8 -*-
"""权限 API 测试：工作区 permission.json 配置 + 工作区规则 CRUD。"""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core.config import upsert_workspace_entry
from core.security.workspace_permission import load_workspace_doc
from web import routes_permissions as rp


def _ws(tmp_path, name="ws"):
    uuid = f"api-{name}-{tmp_path.name}"
    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    assert upsert_workspace_entry({
        "uuid": uuid, "workspace_name": name, "directory": str(directory),
    })
    return uuid, directory, directory / ".cili"


def _runtime(monkeypatch, **permissions):
    monkeypatch.setattr(rp, "load_global_config", lambda: {"permissions": permissions})
    reloads: list[int] = []
    monkeypatch.setattr(rp, "reload_all_runners", lambda: reloads.append(1))
    return reloads


def _request():
    return SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))


class TestWorkspacePermissionApi:
    def test_get_defaults_standard_preset(self, tmp_path, monkeypatch):
        uuid, _dir, _wsd = _ws(tmp_path, "defaults")
        _runtime(monkeypatch)
        data = asyncio.run(rp.get_workspace_permission(uuid, ws_dir=_wsd))
        assert data["preset"] == "standard"
        assert data["effective"]["default_mode"] == "ai"
        assert data["effective"]["outside"]["navigate"] == "allow"
        assert [p["name"] for p in data["presets"]] == ["off", "standard", "strict"]
        assert data["readonly_groups"]

    def test_global_default_preset_used_for_new_workspace(self, tmp_path, monkeypatch):
        uuid, _dir, _wsd = _ws(tmp_path, "global-default")
        _runtime(monkeypatch, default_preset="strict")
        data = asyncio.run(rp.get_workspace_permission(uuid, ws_dir=_wsd))
        assert data["preset"] == "strict"
        assert data["effective"]["default_mode"] == "ask"
        assert data["effective"]["judge_enabled"] is False

    def test_put_preset_round_trip_and_reload(self, tmp_path, monkeypatch):
        uuid, _dir, wsd = _ws(tmp_path, "put")
        reloads = _runtime(monkeypatch)
        body = rp.PermissionSaveRequest(preset="strict", additional_directories=[" D:\\shared "])
        result = asyncio.run(rp.update_workspace_permission(uuid, _request(), body, ws_dir=wsd))
        assert result["success"] is True
        assert result["preset"] == "strict"
        assert result["additional_directories"] == ["D:\\shared"]
        assert load_workspace_doc(uuid)["preset"] == "strict"
        assert reloads == [1]

        data = asyncio.run(rp.get_workspace_permission(uuid, ws_dir=wsd))
        assert data["effective"]["default_mode"] == "ask"

    def test_put_without_dirs_keeps_existing(self, tmp_path, monkeypatch):
        uuid, _dir, wsd = _ws(tmp_path, "keep-dirs")
        _runtime(monkeypatch)
        asyncio.run(rp.update_workspace_permission(
            uuid, _request(),
            rp.PermissionSaveRequest(preset="standard", additional_directories=["D:\\keep"]),
            ws_dir=wsd,
        ))
        asyncio.run(rp.update_workspace_permission(
            uuid, _request(), rp.PermissionSaveRequest(preset="strict"), ws_dir=wsd,
        ))
        assert load_workspace_doc(uuid)["additional_directories"] == ["D:\\keep"]

    def test_put_custom_policy(self, tmp_path, monkeypatch):
        uuid, _dir, wsd = _ws(tmp_path, "custom")
        _runtime(monkeypatch)
        body = rp.PermissionSaveRequest(
            preset="custom",
            policy={"enabled": True, "default_mode": "allow",
                    "outside": {"read": "deny", "write": "ask", "delete": "ask", "navigate": "allow"}},
        )
        result = asyncio.run(rp.update_workspace_permission(uuid, _request(), body, ws_dir=wsd))
        assert result["preset"] == "custom"
        assert result["effective"]["default_mode"] == "allow"
        assert result["effective"]["outside"]["read"] == "deny"

    def test_put_custom_without_policy_or_bad_preset_rejected(self, tmp_path, monkeypatch):
        uuid, _dir, wsd = _ws(tmp_path, "bad")
        _runtime(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(rp.update_workspace_permission(
                uuid, _request(), rp.PermissionSaveRequest(preset="custom"), ws_dir=wsd))
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            asyncio.run(rp.update_workspace_permission(
                uuid, _request(), rp.PermissionSaveRequest(preset="nope"), ws_dir=wsd))
        assert exc.value.status_code == 400

    def test_put_system_workspace_rejected(self, tmp_path, monkeypatch):
        _runtime(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(rp.update_workspace_permission(
                "system", _request(), rp.PermissionSaveRequest(preset="standard"),
                ws_dir=tmp_path,
            ))
        assert exc.value.status_code == 400


class TestWorkspaceRuleApi:
    def test_simple_command_rule_crud(self, tmp_path, monkeypatch):
        uuid, _dir, wsd = _ws(tmp_path, "rules")
        reloads = _runtime(monkeypatch)
        body = rp.RuleCreateRequest(decision="allow", target="command",
                                    value="npm test", prefix=True, note="测试")
        created = asyncio.run(rp.create_permission_rule(
            uuid, _request(), body, ws_dir=wsd))
        assert created["success"] is True
        rule = created["rule"]
        assert rule["kind"] == "command" and rule["tool"] == "*"
        assert rule["match"] == {"type": "prefix", "value": "npm test"}
        rule_id = rule["id"]
        assert reloads == [1]

        listed = asyncio.run(rp.list_permission_rules(uuid, "all", ws_dir=wsd))
        assert any(r["id"] == rule_id for r in listed["rules"])
        assert any(r["builtin"] for r in listed["builtin_rules"])

        updated = asyncio.run(rp.update_permission_rule(
            uuid, rule_id, _request(), rp.RuleUpdateRequest(enabled=False), ws_dir=wsd))
        assert updated["rule"]["enabled"] is False

        deleted = asyncio.run(rp.delete_permission_rule(uuid, rule_id, _request(), ws_dir=wsd))
        assert deleted["success"] is True
        remaining = asyncio.run(rp.list_permission_rules(uuid, "all", ws_dir=wsd))
        assert all(r["id"] != rule_id for r in remaining["rules"])

    def test_simple_path_rule_resolves_relative_and_wildcards(self, tmp_path, monkeypatch):
        uuid, directory, wsd = _ws(tmp_path, "paths")
        _runtime(monkeypatch)
        body = rp.RuleCreateRequest(decision="allow", target="path:write", value="out/tmp.txt")
        created = asyncio.run(rp.create_permission_rule(uuid, _request(), body, ws_dir=wsd))
        rule = created["rule"]
        assert rule["kind"] == "path:write"
        assert rule["match"]["type"] == "exact"
        assert rule["match"]["value"] == str(directory / "out" / "tmp.txt")

        glob_body = rp.RuleCreateRequest(
            decision="allow", target="path:delete", value=str(directory / "build" / "*"))
        created = asyncio.run(rp.create_permission_rule(uuid, _request(), glob_body, ws_dir=wsd))
        assert created["rule"]["match"]["type"] == "glob"

    def test_simple_url_rule(self, tmp_path, monkeypatch):
        uuid, _dir, wsd = _ws(tmp_path, "url")
        _runtime(monkeypatch)
        body = rp.RuleCreateRequest(decision="allow", target="url", value="http://localhost:3000/")
        created = asyncio.run(rp.create_permission_rule(uuid, _request(), body, ws_dir=wsd))
        rule = created["rule"]
        assert rule["kind"] == "browser:navigate" and rule["tool"] == "browser"
        assert rule["match"]["type"] == "prefix"

    def test_explicit_match_rule_accepted(self, tmp_path, monkeypatch):
        uuid, _dir, wsd = _ws(tmp_path, "explicit")
        _runtime(monkeypatch)
        body = rp.RuleCreateRequest(
            decision="deny", tool="bash", kind="command",
            match={"type": "prefix", "value": "rm -rf /"}, note="测试黑名单",
        )
        created = asyncio.run(rp.create_permission_rule(uuid, _request(), body, ws_dir=wsd))
        assert created["rule"]["decision"] == "deny"

    def test_invalid_rule_rejected(self, tmp_path, monkeypatch):
        uuid, _dir, wsd = _ws(tmp_path, "invalid")
        _runtime(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(rp.create_permission_rule(
                uuid, _request(),
                rp.RuleCreateRequest(decision="maybe", target="command", value="x"),
                ws_dir=wsd,
            ))
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            asyncio.run(rp.create_permission_rule(
                uuid, _request(), rp.RuleCreateRequest(decision="allow", target="whatever"),
                ws_dir=wsd,
            ))
        assert exc.value.status_code == 400

    def test_decision_filter_and_clear_all(self, tmp_path, monkeypatch):
        uuid, _dir, wsd = _ws(tmp_path, "filter")
        _runtime(monkeypatch)
        store = rp._rules_store(uuid)
        assert store.add_rule({
            "id": "r-ai", "decision": "allow", "source": "judge", "tool": "*",
            "kind": "command", "match": {"type": "exact", "value": "git status"},
        })
        allow = rp.RuleCreateRequest(decision="allow", target="command", value="pytest")
        deny = rp.RuleCreateRequest(decision="deny", target="command", value="format C:")
        asyncio.run(rp.create_permission_rule(uuid, _request(), allow, ws_dir=wsd))
        asyncio.run(rp.create_permission_rule(uuid, _request(), deny, ws_dir=wsd))
        only_deny = asyncio.run(rp.list_permission_rules(uuid, "deny", ws_dir=wsd))
        assert only_deny["rules"] and all(r["decision"] == "deny" for r in only_deny["rules"])
        assert only_deny["builtin_rules"]
        cleared = asyncio.run(rp.clear_permission_rules(uuid, _request(), ws_dir=wsd))
        assert cleared["removed"] == 3
        remaining = asyncio.run(rp.list_permission_rules(uuid, "all", ws_dir=wsd))
        assert remaining["rules"] == []

    def test_system_workspace_rules_rejected(self, tmp_path, monkeypatch):
        _runtime(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(rp.list_permission_rules("system", "all", ws_dir=tmp_path))
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            asyncio.run(rp.create_permission_rule(
                "system", _request(),
                rp.RuleCreateRequest(decision="allow", target="command", value="ls"),
                ws_dir=tmp_path,
            ))
        assert exc.value.status_code == 400
