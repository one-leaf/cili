"""工作区索引（workspaces.json）读写与工作区路径查询。

本模块是「工作区在哪」的唯一权威：索引读写、默认父目录、各工作区的数据目录。
它只依赖 ``core.paths`` / ``core.fs_utils``，不依赖 ``core.config``——
只想要路径的模块（工具、会话、cron、workflows）import 这里，不必拉整个配置模块。

存储层负责路径编码：``directory`` 项目内写相对路径，项目外写绝对路径；
读出的条目统一解析为绝对路径，调用方只看到绝对路径（见 core.paths）。
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from pathlib import Path

from core import paths
from core.fs_utils import atomic_write_json
from core.paths import resolve_storage_path, to_storage_path

logger = logging.getLogger(__name__)

_WORKSPACES_CACHE: list[dict] = []
_WORKSPACES_SIG: tuple | None = None
_WORKSPACES_LOCK = threading.RLock()


def validate_workspace_name(name: str) -> str | None:
    """校验工作区显示名；返回错误信息，合法返回 None。"""
    if not name:
        return "Workspace name is required"
    if len(name) > 50:
        return "Workspace name must be at most 50 characters"
    if any(c in name for c in ('/', '\\', '\x00', '\n', '\r')):
        return "Workspace name contains invalid characters"
    return None


def _root_key(root: Path | str | None) -> str:
    if root is None:
        return ""
    return os.path.normcase(os.path.abspath(str(root)))


def _hydrate_entries(entries: list[dict], root: Path | str | None) -> list[dict]:
    """把条目中的 directory 解析为运行时绝对路径（原地修改并返回）。"""
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        directory = entry.get("directory")
        if not isinstance(directory, str) or not directory:
            continue
        try:
            entry["directory"] = str(resolve_storage_path(directory, root=root))
        except ValueError as e:
            logger.warning(f"[workspaces] 无法解析工作区目录 {directory!r}: {e}")
    return entries


def _encode_entries(entries: list[dict], root: Path | str | None) -> list[dict]:
    """把条目中的绝对 directory 编码为持久化值（原地修改并返回）。"""
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        directory = entry.get("directory")
        if not isinstance(directory, str) or not directory:
            continue
        entry["directory"] = to_storage_path(directory, root=root)
    return entries


def _load_index_cached(path: Path, *, root: Path | str | None = None) -> list[dict]:
    """读取索引缓存（**不复制**）：仅限只读调用方，修改前必须自行复制。"""
    global _WORKSPACES_CACHE, _WORKSPACES_SIG
    path_key = str(path)
    root_key = _root_key(root)
    try:
        st = path.stat()
        sig = (path_key, root_key, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    with _WORKSPACES_LOCK:
        if sig is not None and sig == _WORKSPACES_SIG:
            return _WORKSPACES_CACHE
        data: list[dict] = []
        if sig is not None:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    # 手改过的索引可能出现 null / 字符串等非对象条目，逐个剔除，
                    # 否则下游 entry.get 会抛 AttributeError 打断所有工作区查询
                    data = [item for item in loaded if isinstance(item, dict)]
                    dropped = len(loaded) - len(data)
                    if dropped:
                        logger.warning(f"Dropped {dropped} non-object entries from {path}")
                else:
                    logger.warning(f"Invalid workspaces.json format (expected list): {path}")
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Failed to read {path}: {e}")
        _hydrate_entries(data, root)
        _WORKSPACES_CACHE = data
        _WORKSPACES_SIG = sig
        return data


def load_index(path: Path, *, root: Path | str | None = None) -> list[dict]:
    """读取索引（mtime+size 缓存；返回深拷贝，调用方可就地把修改）。

    ``root`` 是相对路径的解析根（通常是 PROJECT_ROOT）；None 时由
    core.paths 延迟取当前项目根。返回值中的 directory 一律是绝对路径。
    """
    return copy.deepcopy(_load_index_cached(path, root=root))


def save_index(path: Path, workspaces: list[dict], *,
               root: Path | str | None = None) -> bool:
    """原子写入索引并刷新缓存（项目内目录编码为相对路径）。"""
    global _WORKSPACES_CACHE, _WORKSPACES_SIG
    with _WORKSPACES_LOCK:
        try:
            stored = _encode_entries(copy.deepcopy(workspaces), root)
            atomic_write_json(path, stored)
            _WORKSPACES_CACHE = _hydrate_entries(copy.deepcopy(workspaces), root)
            try:
                st = path.stat()
                _WORKSPACES_SIG = (str(path), _root_key(root), st.st_mtime_ns, st.st_size)
            except OSError:
                _WORKSPACES_SIG = None
            return True
        except OSError as e:
            logger.warning(f"Failed to save {path}: {e}")
            return False


def find_entry(path: Path, workspace_uuid: str, *,
               root: Path | str | None = None) -> dict | None:
    for entry in _load_index_cached(path, root=root):
        if entry.get("uuid") == workspace_uuid:
            return copy.deepcopy(entry)
    return None


def upsert_entry(path: Path, entry: dict, *,
                 root: Path | str | None = None) -> bool:
    with _WORKSPACES_LOCK:
        workspaces = load_index(path, root=root)
        uuid = entry.get("uuid")
        for i, e in enumerate(workspaces):
            if e.get("uuid") == uuid:
                workspaces[i] = entry
                break
        else:
            workspaces.append(entry)
        return save_index(path, workspaces, root=root)


def remove_entry(path: Path, workspace_uuid: str, *,
                 root: Path | str | None = None) -> bool:
    with _WORKSPACES_LOCK:
        workspaces = load_index(path, root=root)
        filtered = [e for e in workspaces if e.get("uuid") != workspace_uuid]
        if len(filtered) == len(workspaces):
            return True  # not found
        return save_index(path, filtered, root=root)


# ─── 工作区路径查询（权威实现） ────────────────────────────────────────
#
# 这些函数读索引，不能放进 core.paths（paths → workspaces → paths 会成环）。
# 只想要「某个工作区的数据目录在哪」的模块应直接 import 这里。

# 工作区默认父目录缓存（签名 = setting.json 文件 + 项目根 + env 覆盖）
_WORKSPACES_ROOT_CACHE: tuple[tuple, Path] | None = None


def reset_workspaces_root_cache() -> None:
    """清空默认父目录缓存（保存配置、布局迁移、测试隔离时调用）。"""
    global _WORKSPACES_ROOT_CACHE
    _WORKSPACES_ROOT_CACHE = None


def _read_workspaces_root_setting() -> str:
    """``setting.json -> workspaces.root`` 原值；读不出返回空串。

    只读不修：损坏的 setting.json 由配置加载侧处理，这里不重命名备份文件。
    """
    path = paths.global_config_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return ""
    if not isinstance(cfg, dict):
        return ""
    section = cfg.get("workspaces")
    if not isinstance(section, dict):
        return ""
    return str(section.get("root") or "").strip()


def _workspaces_root_sig() -> tuple:
    env = os.environ.get("CILI_WORKSPACES_ROOT", "").strip()
    config_path = paths.global_config_path()
    try:
        st = config_path.stat()
        file_sig = (str(config_path), st.st_mtime_ns, st.st_size)
    except OSError:
        file_sig = (str(config_path), None, None)
    return (file_sig, str(paths.project_root()), env)


def _default_workspaces_root() -> Path:
    """无配置时的默认父目录：旧安装先用旧布局，全新安装用 workspaces/。"""
    root = paths.project_root()
    legacy = root / "workspace"
    return legacy if legacy.exists() else root / "workspaces"


def workspaces_root() -> Path:
    """工作区默认父目录：env 覆盖 > setting.json > 旧布局 > 新默认。"""
    global _WORKSPACES_ROOT_CACHE
    sig = _workspaces_root_sig()
    cached = _WORKSPACES_ROOT_CACHE
    if cached is not None and cached[0] == sig:
        return cached[1]

    env = sig[2]
    if env:
        root = Path(env).expanduser()
    else:
        value = _read_workspaces_root_setting()
        if not value:
            root = _default_workspaces_root()
        else:
            try:
                root = resolve_storage_path(value, root=paths.project_root())
            except ValueError as e:
                logger.warning(f"[workspaces] workspaces.root 非法，回退默认: {e}")
                root = _default_workspaces_root()
    _WORKSPACES_ROOT_CACHE = (sig, root)
    return root


def _index_path() -> Path:
    return paths.workspaces_json_path()


def _index_root() -> Path:
    return paths.project_root()


def load_workspaces_index() -> list[dict]:
    """读取工作区索引（目录一律解析为绝对路径）。"""
    return load_index(_index_path(), root=_index_root())


def save_workspaces_index(workspaces: list[dict]) -> bool:
    """写入工作区索引（项目内目录编码为相对路径）。"""
    return save_index(_index_path(), workspaces, root=_index_root())


def find_workspace_entry(workspace_uuid: str) -> dict | None:
    """按 uuid 查找工作区条目。"""
    return find_entry(_index_path(), workspace_uuid, root=_index_root())


def upsert_workspace_entry(entry: dict) -> bool:
    """新增或更新工作区条目（按 uuid）。"""
    return upsert_entry(_index_path(), entry, root=_index_root())


def remove_workspace_entry(workspace_uuid: str) -> bool:
    """删除工作区条目（幂等）。"""
    return remove_entry(_index_path(), workspace_uuid, root=_index_root())


def get_default_workspace_uuid() -> str:
    """默认工作区的 uuid（仅查询，不存在时返回空串；不触发创建）。"""
    for entry in load_workspaces_index():
        if entry.get("workspace_name") in ("Default", "default") and entry.get("uuid"):
            return str(entry["uuid"])
    return ""


def get_workspace_meta(workspace_uuid: str) -> dict:
    """工作区元数据（workspaces.json 条目）；找不到返回空 dict。"""
    return find_workspace_entry(workspace_uuid) or {}


def memory_enabled(workspace_uuid: str) -> bool:
    """记忆功能开关：workspaces.json 中该工作区条目的 memory_enabled 字段。

    缺省为 False——纯工作区隔离，除非用户在记忆管理页显式开启。放在这里是因为
    ``memory_service`` 与 ``memory_maintenance`` 都要读，任一方定义都会互相导入。
    """
    return bool(get_workspace_meta(workspace_uuid).get("memory_enabled", False))


def save_workspace_meta(workspace_uuid: str, config: dict) -> bool:
    """写入工作区元数据（按 uuid）。"""
    config["uuid"] = workspace_uuid
    return upsert_workspace_entry(config)


def get_workspace_data_dir(workspace_uuid: str) -> Path:
    """工作区的 .cili 数据目录。

    - 空 uuid：<默认父目录>/default/.cili/
    - system：data/.cili/
    - 其他：从索引读 directory，返回 {directory}/.cili/
    """
    if not workspace_uuid:
        return workspaces_root() / "default" / ".cili"
    entry = find_workspace_entry(workspace_uuid)
    if entry and entry.get("directory"):
        return Path(entry["directory"]) / ".cili"
    if workspace_uuid == paths.SYSTEM_WORKSPACE_UUID:
        return paths.system_data_dir()
    # 未知 uuid 兜底到 Default 工作区（取索引里的目录，避免写进真实默认工作区）
    for entry in load_workspaces_index():
        if entry.get("workspace_name") in ("Default", "default") and entry.get("directory"):
            return Path(entry["directory"]) / ".cili"
    logger.warning(
        f"[workspaces] 未知 workspace_uuid={workspace_uuid!r}，回退到默认工作区数据目录"
    )
    return workspaces_root() / "default" / ".cili"


def get_system_workspace_data_dir() -> Path:
    """System 工作区的数据目录：data/.cili/。"""
    return paths.system_data_dir()


def get_workspace_tools_dir(workspace_uuid: str) -> Path:
    """工作区的工具数据目录：{workspace}/.cili/tools/。"""
    return get_workspace_data_dir(workspace_uuid) / "tools"


def get_workspace_sessions_dir(workspace_uuid: str = "") -> Path:
    """工作区的 sessions 目录：{workspace}/.cili/sessions/。"""
    return paths.sessions_dir_for_data_dir(get_workspace_data_dir(workspace_uuid))


def get_all_workspace_uuids() -> list[str]:
    """全部工作区 uuid（含 'system'）。"""
    uuids = [paths.SYSTEM_WORKSPACE_UUID]
    for entry in load_workspaces_index():
        uuid = entry.get("uuid")
        if uuid and uuid != paths.SYSTEM_WORKSPACE_UUID:
            uuids.append(uuid)
    return uuids


def workspace_uuid_for_sessions_dir(sessions_dir: Path | str) -> str | None:
    """反查一个 sessions 目录所属的工作区 uuid；找不到返回 None。"""
    try:
        target = Path(sessions_dir).resolve()
    except OSError:
        return None
    for uuid in get_all_workspace_uuids():
        try:
            if get_workspace_sessions_dir(uuid).resolve() == target:
                return uuid
        except OSError:
            continue
    return None


def get_workspace_cwd(workspace_uuid: str = "") -> str:
    """工作区的用户可见目录（索引条目；缺失时回退到数据目录父级）。"""
    meta = get_workspace_meta(workspace_uuid)
    if meta and meta.get("directory"):
        return str(meta["directory"])
    return str(get_workspace_data_dir(workspace_uuid).parent)
