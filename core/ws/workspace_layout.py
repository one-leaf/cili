"""工作区目录布局：共享内容之外的 runtime / cache / config / tmp 统一入口。

所有路径都相对于 ``{workspace}/.cili/``；调用方不要再手写目录名。
"""

from __future__ import annotations

import re
from pathlib import Path

from .workspaces import get_workspace_data_dir

_SEGMENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _segment(value: str) -> str:
    return _SEGMENT_RE.sub("_", str(value or "")).strip("._") or "unknown"


def ensure_workspace_skeleton(directory: Path) -> Path:
    """创建工作区 ``.cili`` 骨架目录并写入 layout marker；返回 ``.cili`` 数据目录。"""
    data_dir = Path(directory) / ".cili"
    (data_dir / "sessions").mkdir(parents=True, exist_ok=True)
    from .layout_migration import write_layout_marker

    write_layout_marker(data_dir)
    (data_dir / "config" / "approval_rules").mkdir(parents=True, exist_ok=True)
    (data_dir / "config" / "sensitive_words" / "rules").mkdir(parents=True, exist_ok=True)
    return data_dir


def workspace_runtime_dir(workspace_uuid: str) -> Path:
    return get_workspace_data_dir(workspace_uuid) / "runtime"


def workspace_cache_dir(workspace_uuid: str) -> Path:
    return get_workspace_data_dir(workspace_uuid) / "cache"


def workspace_config_dir(workspace_uuid: str) -> Path:
    return get_workspace_data_dir(workspace_uuid) / "config"


def workspace_permission_file(workspace_uuid: str) -> Path:
    """工作区权限策略文件：{workspace}/.cili/config/permission.json。"""
    return workspace_config_dir(workspace_uuid) / "permission.json"


def workspace_tmp_dir(workspace_uuid: str) -> Path:
    return get_workspace_data_dir(workspace_uuid) / "tmp"


def memory_session_state_dir(workspace_uuid: str, session_id: str) -> Path:
    return workspace_runtime_dir(workspace_uuid) / "memory" / "sessions" / _segment(session_id)


def todo_dir(workspace_uuid: str) -> Path:
    return workspace_runtime_dir(workspace_uuid) / "todo"


def legacy_tool_output_dir(workspace_uuid: str, key: str) -> Path:
    """旧版 cache/tool_output/{key} 目录（仅旧数据只读兜底，不再写入）。"""
    return workspace_cache_dir(workspace_uuid) / "tool_output" / _segment(key)
