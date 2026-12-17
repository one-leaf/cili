# -*- coding: utf-8 -*-
"""工作区权限配置：permission.json 读写、预设展开与运行时叠加。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from core.approval.permission_settings import PRESETS, PermissionConfig
from core.config import upsert_workspace_entry
from core.security.workspace_permission import (
    describe_workspace_permission,
    detect_preset,
    doc_from_config,
    load_workspace_doc,
    load_workspace_permission_config,
    normalize_workspace_doc,
    save_workspace_doc,
)
from core.ws.workspace_layout import workspace_permission_file


def _ws(tmp_path, name):
    uuid = f"perm-{name}-{tmp_path.name}"
    directory = tmp_path / name
    directory.mkdir(parents=True, exist_ok=True)
    assert upsert_workspace_entry({"uuid": uuid, "workspace_name": name, "directory": str(directory)})
    return uuid, directory


def _runtime(**overrides) -> SimpleNamespace:
    return SimpleNamespace(permissions=PermissionConfig.from_dict(overrides))


def test_missing_file_uses_default_preset(tmp_path):
    uuid, _ = _ws(tmp_path, "missing")
    cfg = load_workspace_permission_config(_runtime(), uuid)
    assert cfg.enabled is True
    assert cfg.default_mode == "ai"
    assert cfg.outside.to_dict() == PRESETS["standard"]["outside"]
    assert cfg.judge.enabled is True
    assert cfg.additional_directories == []


def test_missing_file_honors_global_default_preset(tmp_path):
    uuid, _ = _ws(tmp_path, "default-preset")
    cfg = load_workspace_permission_config(_runtime(default_preset="strict"), uuid)
    assert cfg.default_mode == "ask"
    assert cfg.outside.read == "ask"
    assert cfg.judge.enabled is False


def test_save_and_load_preset_round_trip(tmp_path):
    uuid, directory = _ws(tmp_path, "roundtrip")
    saved = save_workspace_doc(uuid, {
        "preset": "strict",
        "additional_directories": [" D:\\shared ", ""],
    })
    assert saved == {
        "version": 1,
        "preset": "strict",
        "additional_directories": ["D:\\shared"],
    }
    path = workspace_permission_file(uuid)
    assert path == directory / ".cili" / "config" / "permission.json"
    assert json.loads(path.read_text(encoding="utf-8"))["preset"] == "strict"
    assert load_workspace_doc(uuid)["preset"] == "strict"


def test_custom_policy_normalized_and_expanded(tmp_path):
    uuid, _ = _ws(tmp_path, "custom")
    save_workspace_doc(uuid, {
        "preset": "custom",
        "policy": {
            "enabled": True,
            "default_mode": "allow",
            "outside": {"read": "deny", "write": "ai", "delete": "bogus", "navigate": "ask"},
            "readonly_bypass": False,
            "judge_enabled": False,
        },
    })
    doc = load_workspace_doc(uuid)
    assert doc["preset"] == "custom"
    assert doc["policy"]["outside"]["delete"] == "ask"  # 非法值回退默认
    cfg = load_workspace_permission_config(_runtime(), uuid)
    assert cfg.enabled is True
    assert cfg.default_mode == "allow"
    assert cfg.outside.read == "deny"
    assert cfg.outside.write == "ai"
    assert cfg.readonly_bypass is False
    assert cfg.judge.enabled is False


def test_invalid_doc_rejected_and_corrupt_file_falls_back(tmp_path):
    uuid, _ = _ws(tmp_path, "invalid")
    with pytest.raises(ValueError):
        save_workspace_doc(uuid, {"preset": "nope"})
    with pytest.raises(ValueError):
        save_workspace_doc(uuid, {"preset": "custom", "policy": "x"})
    assert normalize_workspace_doc(None) is None
    path = workspace_permission_file(uuid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{broken", encoding="utf-8")
    assert load_workspace_doc(uuid) is None
    cfg = load_workspace_permission_config(_runtime(), uuid)
    assert cfg.default_mode == "ai"


def test_runtime_fields_overlay_workspace_policy(tmp_path):
    uuid, _ = _ws(tmp_path, "overlay")
    save_workspace_doc(uuid, {"preset": "strict"})
    runtime = _runtime(
        judge={"model": "dark/judge", "timeout_seconds": 20, "on_error": "deny",
               "max_consecutive_failures": 5, "two_stage": False,
               "stage1_threshold": 10, "block_threshold": 20,
               "max_transcript_chars": 30000, "project_instructions": False,
               "git_status": False},
        approval={"timeout_seconds": 120, "auto_resume": "none"},
        rules_hot_reload=False,
        default_preset="strict",
    )
    cfg = load_workspace_permission_config(runtime, uuid)
    assert cfg.judge.enabled is False  # strict 预设关闭 AI 判定
    assert cfg.judge.model == "dark/judge"
    assert cfg.judge.timeout_seconds == 20
    assert cfg.judge.on_error == "deny"
    assert cfg.judge.max_consecutive_failures == 5
    assert cfg.judge.two_stage is False
    assert cfg.judge.stage1_threshold == 10
    assert cfg.judge.block_threshold == 20
    assert cfg.judge.max_transcript_chars == 30000
    assert cfg.judge.project_instructions is False
    assert cfg.judge.git_status is False
    assert cfg.approval.timeout_seconds == 120
    assert cfg.approval.auto_resume == "none"
    assert cfg.rules_hot_reload is False


def test_judge_config_defaults_validation_and_retired_keys():
    cfg = PermissionConfig.from_dict({})
    assert cfg.judge.on_error == "deny"
    assert cfg.judge.two_stage is True
    assert cfg.judge.stage1_threshold == 25
    assert cfg.judge.block_threshold == 35
    assert cfg.judge.max_transcript_chars == 40000
    assert cfg.judge.project_instructions is True
    assert cfg.judge.git_status is True

    legacy = PermissionConfig.from_dict({"judge": {
        "persist_allow": False, "cache": "none", "intent_context": False,
    }})
    data = legacy.judge.to_dict()
    assert "persist_allow" not in data
    assert "cache" not in data
    assert "intent_context" not in data
    assert not hasattr(legacy.judge, "persist_allow")

    for bad in (
        {"stage1_threshold": 80, "block_threshold": 20},
        {"stage1_threshold": -1, "block_threshold": 50},
        {"stage1_threshold": 10, "block_threshold": 101},
    ):
        parsed = PermissionConfig.from_dict({"judge": bad}).judge
        assert parsed.stage1_threshold == 25
        assert parsed.block_threshold == 35

    ok = PermissionConfig.from_dict({"judge": {
        "stage1_threshold": 0, "block_threshold": 100,
    }}).judge
    assert ok.stage1_threshold == 0
    assert ok.block_threshold == 100


def test_standard_preset_values():
    standard = PRESETS["standard"]
    assert standard["default_mode"] == "ai"
    assert standard["outside"] == {"read": "allow", "write": "ai", "delete": "ai", "navigate": "allow"}
    assert standard["judge_enabled"] is True
    strict = PRESETS["strict"]
    assert strict["default_mode"] == "ask"
    assert strict["readonly_bypass"] is True
    assert strict["judge_enabled"] is False


def test_detect_preset_and_doc_from_config():
    assert detect_preset(PRESETS["standard"]) == "standard"
    assert detect_preset(PRESETS["strict"]) == "strict"
    assert detect_preset({**PRESETS["strict"], "enabled": False}) == "off"
    assert detect_preset({**PRESETS["standard"], "default_mode": "ask"}) is None

    legacy = PermissionConfig.from_dict({
        "enabled": True,
        "default_mode": "ai",
        "outside": {"read": "allow", "write": "ai", "delete": "ai", "navigate": "allow"},
        "readonly_bypass": True,
        "additional_directories": ["D:\\a"],
    })
    doc = doc_from_config(legacy)
    assert doc["preset"] == "standard"
    assert doc["additional_directories"] == ["D:\\a"]

    disabled = PermissionConfig.from_dict({"enabled": False, "default_mode": "allow"})
    assert doc_from_config(disabled)["preset"] == "off"

    custom = PermissionConfig.from_dict({"default_mode": "ask", "outside": {"write": "allow"}})
    custom_doc = doc_from_config(custom)
    assert custom_doc["preset"] == "custom"
    assert custom_doc["policy"]["default_mode"] == "ask"
    assert custom_doc["policy"]["outside"]["write"] == "allow"


def test_describe_workspace_permission(tmp_path):
    uuid, _ = _ws(tmp_path, "describe")
    save_workspace_doc(uuid, {"preset": "standard", "additional_directories": ["D:\\x"]})
    data = describe_workspace_permission(_runtime(default_preset="strict"), uuid)
    assert data["preset"] == "standard"
    assert data["additional_directories"] == ["D:\\x"]
    assert data["effective"]["default_mode"] == "ai"
    assert data["effective"]["outside"]["navigate"] == "allow"


def test_build_stack_isolates_workspaces(tmp_path):
    """两个工作区不同预设同时构造运行时，互不串用。"""
    from core.security.runtime import build_permission_stack

    ws_a, dir_a = _ws(tmp_path, "stack-a")
    ws_b, dir_b = _ws(tmp_path, "stack-b")
    save_workspace_doc(ws_a, {"preset": "strict"})
    save_workspace_doc(ws_b, {"preset": "off", "additional_directories": [str(tmp_path / "extra")]})

    runtime = _runtime()
    stack_a = build_permission_stack(
        runtime, workspace_uuid=ws_a, cwd=str(dir_a), role="master", has_user_channel=True,
    )
    stack_b = build_permission_stack(
        runtime, workspace_uuid=ws_b, cwd=str(dir_b), role="master", has_user_channel=True,
    )
    assert stack_a.config.default_mode == "ask"
    assert stack_a.config.judge.enabled is False
    assert stack_b.config.enabled is False
    assert stack_b.config.additional_directories == [str(tmp_path / "extra")]
    assert stack_a.judge._cfg() is stack_a.config
    # 规则引擎各自绑定所在工作区的数据目录
    assert stack_a.rules._workspace_path == dir_a / ".cili" / "approval_rules.json"
    assert stack_b.rules._workspace_path == dir_b / ".cili" / "approval_rules.json"


def test_build_stack_reresolves_after_file_change(tmp_path):
    from core.security.runtime import build_permission_stack

    ws, directory = _ws(tmp_path, "reresolve")
    runtime = _runtime()
    stack = build_permission_stack(
        runtime, workspace_uuid=ws, cwd=str(directory), role="master", has_user_channel=True,
    )
    assert stack.config.default_mode == "ai"  # 缺文件 → default_preset standard
    save_workspace_doc(ws, {"preset": "strict"})
    stack = build_permission_stack(
        runtime, workspace_uuid=ws, cwd=str(directory), role="master", has_user_channel=True,
    )
    assert stack.config.default_mode == "ask"
