# -*- coding: utf-8 -*-
"""权限下放迁移：全局 setting.json 策略 + 全局规则 → 各工作区。"""

from __future__ import annotations

import json
from core.migrations.steps import migrate_permissions_to_workspaces
from core.approval.permission_settings import PermissionConfig
from core.security.permission_rules import PermissionRules


def _setup(tmp_path, permissions: dict | None = None):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True)
    config_path = data_dir / "setting.json"
    raw = {
        "providers": {"keep": {"x": 1}},
        "permissions": permissions if permissions is not None else {
            "enabled": False,
            "default_mode": "allow",
            "outside": {"read": "allow", "write": "ask", "delete": "ask", "navigate": "allow"},
            "readonly_bypass": True,
            "additional_directories": ["D:\\shared"],
            "judge": {"enabled": True, "timeout_seconds": 45, "on_error": "deny"},
            "approval": {"timeout_seconds": 120, "auto_resume": "none"},
        },
    }
    config_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    dirs = {
        "ws-a": tmp_path / "a" / ".cili",
        "ws-b": tmp_path / "b" / ".cili",
        "system": tmp_path / "system" / ".cili",
        "": tmp_path / "default" / ".cili",
    }
    workspaces_json = data_dir / "workspaces.json"
    workspaces_json.write_text(json.dumps([
        {"uuid": "ws-a", "workspace_name": "A", "directory": str(tmp_path / "a")},
        {"uuid": "ws-b", "workspace_name": "B", "directory": str(tmp_path / "b")},
    ]), encoding="utf-8")

    def get_data_dir(uuid: str):
        return dirs.get(uuid, tmp_path / "unknown" / ".cili")

    return config_path, workspaces_json, get_data_dir, dirs


def _read_config(path):
    return json.loads(path.read_text(encoding="utf-8"))


def test_disabled_global_config_migrates_to_off_preset_for_every_workspace(tmp_path):
    config_path, ws_json, get_data_dir, dirs = _setup(tmp_path)
    assert migrate_permissions_to_workspaces(config_path, ws_json, get_data_dir) is True

    for uuid, data_dir in dirs.items():
        doc = json.loads((data_dir / "config" / "permission.json").read_text(encoding="utf-8"))
        assert doc["preset"] == "off", uuid
        assert doc["additional_directories"] == ["D:\\shared"]
        assert "policy" not in doc

    raw = _read_config(config_path)
    assert raw["providers"] == {"keep": {"x": 1}}
    perms = raw["permissions"]
    assert perms["default_preset"] == "standard"
    assert perms["_migrated_workspace_scope"] is True
    assert "enabled" not in perms and "default_mode" not in perms and "outside" not in perms
    assert perms["rules_hot_reload"] is True
    assert perms["judge"]["timeout_seconds"] == 45
    assert perms["judge"]["on_error"] == "deny"
    assert "enabled" not in perms["judge"]
    assert perms["approval"] == {"timeout_seconds": 120, "auto_resume": "none"}


def test_custom_global_config_preserved_field_for_field(tmp_path):
    legacy = {
        "enabled": True,
        "default_mode": "ask",
        "outside": {"read": "deny", "write": "ask", "delete": "ask", "navigate": "allow"},
        "readonly_bypass": False,
        "judge": {"enabled": False},
        "additional_directories": ["D:\\custom"],
    }
    config_path, ws_json, get_data_dir, dirs = _setup(tmp_path, legacy)
    assert migrate_permissions_to_workspaces(config_path, ws_json, get_data_dir) is True

    doc = json.loads((dirs["ws-a"] / "config" / "permission.json").read_text(encoding="utf-8"))
    assert doc["preset"] == "custom"
    assert doc["policy"]["default_mode"] == "ask"
    assert doc["policy"]["outside"]["read"] == "deny"
    assert doc["policy"]["readonly_bypass"] is False
    assert doc["policy"]["judge_enabled"] is False

    # 直接按文档解析，确认与旧配置策略一致
    from core.security.workspace_permission import resolve_doc_policy

    _preset, policy = resolve_doc_policy(doc, "standard")
    legacy_cfg = PermissionConfig.from_dict(legacy)
    assert policy["enabled"] == legacy_cfg.enabled
    assert policy["default_mode"] == legacy_cfg.default_mode
    assert policy["outside"] == legacy_cfg.outside.to_dict()
    assert policy["judge_enabled"] == legacy_cfg.judge.enabled


def test_global_rules_merged_deduped_and_archived(tmp_path):
    config_path, ws_json, get_data_dir, dirs = _setup(tmp_path)
    # 工作区 A 已有一条同名规则（去重）和一条同 id 不同内容的规则（换 id）
    rules_a = dirs["ws-a"] / "config" / "approval_rules"
    rules_a.mkdir(parents=True)
    (rules_a / "r-dup.json").write_text(json.dumps({"version": 1, "rule": {
        "id": "r-dup", "enabled": True, "decision": "allow", "tool": "*",
        "kind": "command", "match": {"type": "exact", "value": "git status"},
    }}), encoding="utf-8")
    (rules_a / "r-clash.json").write_text(json.dumps({"version": 1, "rule": {
        "id": "r-clash", "enabled": True, "decision": "allow", "tool": "*",
        "kind": "command", "match": {"type": "exact", "value": "python -V"},
    }}), encoding="utf-8")

    global_rules_dir = config_path.parent / "config" / "approval_rules"
    global_rules_dir.mkdir(parents=True)
    (global_rules_dir / "r-dup.json").write_text(json.dumps({"version": 1, "rule": {
        "id": "r-dup", "enabled": True, "decision": "allow", "tool": "*",
        "kind": "command", "match": {"type": "exact", "value": "git status"},
    }}), encoding="utf-8")
    (global_rules_dir / "r-clash.json").write_text(json.dumps({"version": 1, "rule": {
        "id": "r-clash", "enabled": True, "decision": "deny", "tool": "*",
        "kind": "command", "match": {"type": "exact", "value": "format C:"},
    }}), encoding="utf-8")

    assert migrate_permissions_to_workspaces(config_path, ws_json, get_data_dir) is True

    rules_store_a = PermissionRules(dirs["ws-a"] / "approval_rules.json", hot_reload=False)
    all_a = rules_store_a.all_rules()
    values = sorted(r["match"]["value"] for r in all_a)
    assert values == ["format C:", "git status", "python -V"]
    assert len({r["id"] for r in all_a}) == 3

    rules_store_b = PermissionRules(dirs["ws-b"] / "approval_rules.json", hot_reload=False)
    assert len(rules_store_b.all_rules()) == 2

    assert not global_rules_dir.exists()
    assert (global_rules_dir.with_name("approval_rules.migrated")).is_dir()


def test_migration_is_idempotent_and_keeps_existing_workspace_files(tmp_path):
    config_path, ws_json, get_data_dir, dirs = _setup(tmp_path)
    existing = dirs["ws-a"] / "config" / "permission.json"
    existing.parent.mkdir(parents=True)
    existing.write_text(json.dumps({"version": 1, "preset": "strict"}), encoding="utf-8")

    assert migrate_permissions_to_workspaces(config_path, ws_json, get_data_dir) is True
    assert json.loads(existing.read_text(encoding="utf-8"))["preset"] == "strict"

    before = config_path.read_text(encoding="utf-8")
    assert migrate_permissions_to_workspaces(config_path, ws_json, get_data_dir) is False
    assert config_path.read_text(encoding="utf-8") == before


def test_no_permissions_section_is_noop(tmp_path):
    config_path, ws_json, get_data_dir, dirs = _setup(tmp_path)
    raw = _read_config(config_path)
    raw.pop("permissions")
    config_path.write_text(json.dumps(raw), encoding="utf-8")
    assert migrate_permissions_to_workspaces(config_path, ws_json, get_data_dir) is False
    assert not (dirs["ws-a"] / "config" / "permission.json").exists()
