"""路径根目录与持久化编码：项目内相对、项目外绝对。

两件事：
1. 项目根与由它派生的固定位置（``data/``、``data/cili/``、``setting.json``、
   ``workspaces.json``、``data/.cili``）。本模块是这些位置的权威来源，默认按
   文件位置推导，可被显式覆盖（测试隔离、便携部署）。
2. 持久化编码：整个 cili 目录改名或搬到其他位置后，``workspaces.json`` 与
   ``setting.json`` 里的工作区路径仍然有效。运行时仍统一使用绝对路径，
   相对编码只发生在写盘/读盘的边界。

只处理「持久化到磁盘」的路径；临时路径、上传路径等运行时值不经过这里。
工作区索引查询（``get_workspace_data_dir`` 等）在 ``core.workspace.workspaces``。
"""

from __future__ import annotations

import os
from pathlib import Path

from core.fs_utils import is_path_within

# System 工作区（全局 cron 等系统数据）的保留 uuid；它决定数据目录归属，
# 与路径同属「位置」概念，放在这里让非配置模块不必 import config。
SYSTEM_WORKSPACE_UUID = "system"

# ─── 项目根 ──────────────────────────────────────────────────────────
#
# 本模块是「根目录」的权威来源：默认按文件位置推导（core/paths.py 的上两级），
# 运行期可被显式覆盖（测试隔离、便携部署）。``core.config`` 从这里取值，
# 依赖方向是 config → paths，不再是反向。

_DERIVED_ROOT = Path(os.path.abspath(__file__)).parent.parent
_override_root: Path | None = None


def set_project_root(root: str | Path | None) -> None:
    """覆盖项目根；传 None 恢复按文件位置推导。测试隔离用。"""
    global _override_root
    _override_root = Path(os.path.abspath(str(root))) if root is not None else None


def reset_project_root() -> None:
    """清除覆盖（等价 ``set_project_root(None)``，语义更直白）。"""
    set_project_root(None)


def project_root() -> Path:
    """项目根目录（cili 安装目录）。"""
    return _override_root if _override_root is not None else _DERIVED_ROOT


def data_root() -> Path:
    """运行时数据总目录：``<项目根>/data``。"""
    return project_root() / "data"


def data_dir() -> Path:
    """系统配置与索引目录：``<项目根>/data/cili``。"""
    return data_root() / "cili"


def global_config_path() -> Path:
    """全局配置文件：``data/cili/setting.json``。"""
    return data_dir() / "setting.json"


def workspaces_json_path() -> Path:
    """工作区索引：``data/cili/workspaces.json``。"""
    return data_dir() / "workspaces.json"


def system_data_dir() -> Path:
    """System 工作区数据目录：``data/.cili``。"""
    return data_root() / ".cili"


def sessions_dir_for_data_dir(data_dir_path: Path | str) -> Path:
    """工作区数据目录下的 sessions 目录：``{data_dir}/sessions``。"""
    return Path(data_dir_path) / "sessions"


def _root_path(root: str | Path | None) -> Path:
    value = root if root is not None else project_root()
    return Path(os.path.abspath(str(value)))


def to_storage_path(path: str | Path, *, root: str | Path | None = None) -> str:
    """把运行时路径编码为持久化值：项目内相对（POSIX 分隔符），项目外绝对。"""
    raw = str(path)
    value = Path(os.path.expanduser(raw))
    root_path = _root_path(root)

    if not value.is_absolute():
        # Windows 盘符相对路径（D:foo）与根相对路径（\foo）都不能安全持久化
        if value.drive or raw.startswith(("/", "\\")):
            raise ValueError(f"非法的相对路径: {raw!r}")
        return value.as_posix()

    abs_path = Path(os.path.abspath(raw))
    if is_path_within(str(abs_path), str(root_path)):
        rel = os.path.relpath(str(abs_path), str(root_path))
        return Path(rel).as_posix()
    return str(abs_path)


def resolve_storage_path(value: str | Path, *, root: str | Path | None = None) -> Path:
    """把持久化值解析为运行时绝对路径；相对值按当前项目根解析。

    相对值越出项目目录、或使用盘符相对形式时抛 ``ValueError``。
    """
    raw = str(value)
    path = Path(os.path.expanduser(raw))
    root_path = _root_path(root)

    if path.is_absolute():
        return path
    if path.drive or raw.startswith(("/", "\\")):
        raise ValueError(f"非法的相对路径: {raw!r}")

    resolved = Path(os.path.abspath(str(root_path / path)))
    if not is_path_within(str(resolved), str(root_path)):
        raise ValueError(f"相对路径越出项目目录: {raw!r}")
    return resolved