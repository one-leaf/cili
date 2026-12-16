"""工作区权限配置：``{workspace}/.cili/config/permission.json`` 读写与预设展开。

全局 ``setting.json → permissions`` 只保留运行时参数（judge 其余字段、
approval、rules_hot_reload）与 ``default_preset``；策略字段
（enabled / default_mode / outside / readonly_bypass / judge_enabled /
additional_directories）来自工作区文件。文件缺失或损坏时按
``default_preset``（缺省 standard）展开。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from core.approval.permission_settings import (
    PRESETS,
    PermissionConfig,
    get_permission_config,
)
from core.fs_utils import atomic_write_json
from core.ws.workspace_layout import workspace_permission_file

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
CUSTOM_PRESET = "custom"


def policy_from_config(cfg: PermissionConfig) -> dict:
    """权限配置 → 工作区策略字段（预设结构）。"""
    return {
        "enabled": cfg.enabled,
        "default_mode": cfg.default_mode,
        "outside": cfg.outside.to_dict(),
        "readonly_bypass": cfg.readonly_bypass,
        "judge_enabled": cfg.judge.enabled,
    }


def expand_policy(policy: dict | None) -> dict:
    """策略字段 → ``PermissionConfig.from_dict`` 能吃的字段子集。"""
    p = policy if isinstance(policy, dict) else {}
    return {
        "enabled": p.get("enabled", True),
        "default_mode": p.get("default_mode", "ai"),
        "readonly_bypass": p.get("readonly_bypass", True),
        "outside": p.get("outside") if isinstance(p.get("outside"), dict) else {},
        "judge": {"enabled": p.get("judge_enabled", True)},
    }


def normalize_policy(policy: dict | None) -> dict:
    """宽松解析并规范化策略字段（非法值回退默认，与 PermissionConfig 口径一致）。"""
    data = expand_policy(policy)
    data["additional_directories"] = []
    return policy_from_config(PermissionConfig.from_dict(data))


def _normalize_dirs(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        text = str(item).strip()
        if text:
            out.append(os.path.expanduser(text))
    return out


def normalize_workspace_doc(data: dict | None) -> dict | None:
    """校验并规范化 permission.json 内容；无法识别返回 None。"""
    if not isinstance(data, dict):
        return None
    preset = str(data.get("preset") or "").strip()
    dirs = _normalize_dirs(data.get("additional_directories"))
    if preset in PRESETS:
        return {"version": SCHEMA_VERSION, "preset": preset, "additional_directories": dirs}
    if preset == CUSTOM_PRESET:
        raw_policy = data.get("policy")
        if not isinstance(raw_policy, dict):
            return None
        return {
            "version": SCHEMA_VERSION,
            "preset": CUSTOM_PRESET,
            "policy": normalize_policy(raw_policy),
            "additional_directories": dirs,
        }
    return None


def load_workspace_doc(workspace_uuid: str) -> dict | None:
    """读取工作区 permission.json；缺失或损坏返回 None（由默认预设兜底）。"""
    path = workspace_permission_file(workspace_uuid)
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.warning(f"[permission] 读取工作区权限配置失败（{path}）：{e}")
        return None
    doc = normalize_workspace_doc(raw)
    if doc is None:
        logger.warning(f"[permission] 工作区权限配置格式无法识别，按默认预设处理：{path}")
    return doc


def save_workspace_doc(workspace_uuid: str, data: dict) -> dict:
    """写工作区 permission.json（规范化后原子写入）；不合法抛 ValueError。"""
    doc = normalize_workspace_doc(data)
    if doc is None:
        raise ValueError("permission 配置不合法（检查 preset / policy）")
    path = workspace_permission_file(workspace_uuid)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, doc)
    return doc


def detect_preset(policy: dict | None) -> str | None:
    """与 PRESETS 比对：匹配返回预设名，不匹配返回 None（应存 custom）。"""
    normalized = normalize_policy(policy)
    if not normalized.get("enabled", True):
        return "off"
    for name in ("standard", "strict"):
        if normalized == normalize_policy(PRESETS[name]):
            return name
    return None


def doc_from_config(cfg: PermissionConfig) -> dict:
    """旧全局权限配置 → 工作区 permission.json 文档（迁移用）。"""
    policy = policy_from_config(cfg)
    name = detect_preset(policy)
    dirs = list(cfg.additional_directories or [])
    if name:
        return {"version": SCHEMA_VERSION, "preset": name, "additional_directories": dirs}
    return {
        "version": SCHEMA_VERSION,
        "preset": CUSTOM_PRESET,
        "policy": normalize_policy(policy),
        "additional_directories": dirs,
    }


def resolve_doc_policy(doc: dict | None, default_preset: str) -> tuple[str, dict]:
    """文档 + 默认预设 → (预设名, 策略字段)。"""
    if doc is None:
        preset = default_preset if default_preset in PRESETS else "standard"
        return preset, normalize_policy(PRESETS[preset])
    preset = doc["preset"]
    if preset == CUSTOM_PRESET:
        return preset, normalize_policy(doc.get("policy"))
    return preset, normalize_policy(PRESETS[preset])


def _resolve_workspace(config, workspace_uuid: str):
    """读取工作区权限文档并解析出 (runtime, doc, preset, policy)。"""
    runtime = get_permission_config(config)
    doc = load_workspace_doc(workspace_uuid)
    preset, policy = resolve_doc_policy(doc, runtime.default_preset)
    return runtime, doc, preset, policy


def _build_permission_config(runtime, policy: dict, dirs) -> PermissionConfig:
    merged = {
        **expand_policy(policy),
        "additional_directories": list(dirs or []),
        "default_preset": runtime.default_preset,
        "rules_hot_reload": runtime.rules_hot_reload,
        "judge": {**runtime.judge.to_dict(), "enabled": policy.get("judge_enabled", True)},
        "approval": runtime.approval.to_dict(),
    }
    return PermissionConfig.from_dict(merged)


def load_workspace_permission_config(config, workspace_uuid: str) -> PermissionConfig:
    """工作区策略 + 全局运行时参数 → 完整 PermissionConfig（引擎消费）。"""
    runtime, doc, _preset, policy = _resolve_workspace(config, workspace_uuid)
    dirs = doc.get("additional_directories") if doc else []
    return _build_permission_config(runtime, policy, dirs)


def describe_workspace_permission(config, workspace_uuid: str) -> dict:
    """API 读取口径：当前预设/策略/额外目录 + 展开后的实际策略。"""
    runtime, doc, preset, policy = _resolve_workspace(config, workspace_uuid)
    dirs = doc.get("additional_directories") if doc else []
    cfg = _build_permission_config(runtime, policy, dirs)
    return {
        "preset": preset,
        "policy": policy,
        "additional_directories": list(cfg.additional_directories),
        "effective": policy_from_config(cfg),
    }
