"""工作流文件存储：每个工作流一个目录。

布局：
    {workspace}/.cili/workflows/
      {workflow_id}/workflow.json           定义
    {workspace}/.cili/runtime/workflows/
      {workflow_id}/state.json              运行状态
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
from pathlib import Path
from typing import Any

from core.fs_utils import atomic_write_json, is_path_within, load_json_or_backup
from core.workflows.model import (
    Workflow,
    WorkflowState,
    WorkflowValidationError,
    is_short_id,
    new_short_id,
)
from core.ws.workspace_layout import workspace_runtime_dir
from core.ws.workspaces import get_workspace_cwd, get_workspace_data_dir

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[0-9a-f]{8}$")

_global_lock = threading.RLock()


def store_lock() -> threading.RLock:
    """工作流配置/状态的进程级可重入锁。"""
    return _global_lock


def root(workspace_uuid: str = "") -> Path:
    return get_workspace_data_dir(workspace_uuid) / "workflows"


def workflow_dir(workspace_uuid: str, workflow_id: str) -> Path:
    return root(workspace_uuid) / workflow_id


def workflow_path(workspace_uuid: str, workflow_id: str) -> Path:
    return workflow_dir(workspace_uuid, workflow_id) / "workflow.json"


def runtime_dir(workspace_uuid: str, workflow_id: str) -> Path:
    return workspace_runtime_dir(workspace_uuid) / "workflows" / workflow_id


def steps_dir(workspace_uuid: str, workflow_id: str) -> Path:
    return workflow_dir(workspace_uuid, workflow_id) / "steps"


def script_path(workspace_uuid: str, workflow_id: str, step_id: str) -> Path:
    return steps_dir(workspace_uuid, workflow_id) / step_id / "script.py"


def runtime_steps_dir(workspace_uuid: str, workflow_id: str) -> Path:
    return runtime_dir(workspace_uuid, workflow_id) / "steps"


def step_runtime_dir(workspace_uuid: str, workflow_id: str, step_id: str) -> Path:
    return runtime_steps_dir(workspace_uuid, workflow_id) / step_id


def step_runs_dir(workspace_uuid: str, workflow_id: str, step_id: str) -> Path:
    return step_runtime_dir(workspace_uuid, workflow_id, step_id) / "runs"


def step_stats_path(workspace_uuid: str, workflow_id: str, step_id: str) -> Path:
    return step_runtime_dir(workspace_uuid, workflow_id, step_id) / "stats.json"


def state_path(workspace_uuid: str, workflow_id: str) -> Path:
    return runtime_dir(workspace_uuid, workflow_id) / "state.json"


def secrets_path(workspace_uuid: str, workflow_id: str) -> Path:
    return runtime_dir(workspace_uuid, workflow_id) / "secrets.json"


def save_secrets(workspace_uuid: str, workflow_id: str, secrets_map: dict[str, Any]) -> None:
    """保存本次运行的敏感输入（password 字段真实值）；无敏感项时清掉旧文件。"""
    path = secrets_path(workspace_uuid, workflow_id)
    if not secrets_map:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("[workflows] 清理 secrets.json 失败: %s", workflow_id)
        return
    atomic_write_json(path, dict(secrets_map))


def load_secrets(workspace_uuid: str, workflow_id: str) -> dict[str, Any]:
    """读取当前运行的敏感输入；不存在或损坏时返回空 dict。"""
    path = secrets_path(workspace_uuid, workflow_id)
    if not path.exists():
        return {}
    data = load_json_or_backup(path, {})
    return {str(k): v for k, v in data.items()} if isinstance(data, dict) else {}


def update_secrets(workspace_uuid: str, workflow_id: str,
                   updates: dict[str, Any] | None = None,
                   clears: list[str] | None = None) -> dict[str, Any]:
    """原子合并敏感值：updates 覆盖/新增，clears 删除；返回合并后的映射。"""
    current = load_secrets(workspace_uuid, workflow_id)
    for key in clears or []:
        current.pop(str(key), None)
    for key, value in (updates or {}).items():
        current[str(key)] = value
    save_secrets(workspace_uuid, workflow_id, current)
    return current


def prune_secrets(workspace_uuid: str, workflow_id: str,
                  valid_keys: set[str] | list[str]) -> dict[str, Any]:
    """只保留当前 schema 仍声明为敏感的键；无剩余时删除文件。"""
    valid = {str(key) for key in (valid_keys or [])}
    current = load_secrets(workspace_uuid, workflow_id)
    kept = {key: value for key, value in current.items() if key in valid}
    if kept != current:
        save_secrets(workspace_uuid, workflow_id, kept)
    return kept


# ─── 工作流与状态 ────────────────────────────────────────────


def new_workflow_id(workspace_uuid: str = "") -> str:
    for _ in range(100):
        workflow_id = new_short_id()
        if not workflow_dir(workspace_uuid, workflow_id).exists():
            return workflow_id
    raise RuntimeError("无法生成唯一的工作流 id")


def _read_workflow_json(path: Path, *, backup: bool) -> dict:
    """读取 workflow.json；扫描路径不允许产生 .corrupt 备份。"""
    if backup:
        data = load_json_or_backup(path, {})
        return data if isinstance(data, dict) else {}
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 扫描只跳过无效定义
        return {}
    return data if isinstance(data, dict) else {}


def load_workflow(workspace_uuid: str, workflow_id: str,
                  *, warn: bool = True) -> Workflow | None:
    if not is_short_id(workflow_id):
        return None
    path = workflow_path(workspace_uuid, workflow_id)
    data = _read_workflow_json(path, backup=warn)
    if not data:
        return None
    try:
        return Workflow.from_dict(data, workflow_id=workflow_id)
    except WorkflowValidationError as exc:
        if warn:
            logger.warning("[workflows] 工作流 %s 定义损坏: %s", workflow_id, exc)
        return None


def workflow_exists(workspace_uuid: str, workflow_id: str) -> bool:
    """只判断定义是否有效（静默扫描：不告警、不生成损坏备份）。"""
    return load_workflow(workspace_uuid, workflow_id, warn=False) is not None


def read_raw_workflow(workspace_uuid: str, workflow_id: str) -> dict:
    """静默读取原始 workflow.json（不校验版本、不生成备份），供清理时查归属。"""
    if not is_short_id(workflow_id):
        return {}
    return _read_workflow_json(workflow_path(workspace_uuid, workflow_id), backup=False)


def save_workflow(workspace_uuid: str, workflow: Workflow) -> None:
    atomic_write_json(workflow_path(workspace_uuid, workflow.id), workflow.to_dict())


def create_workflow(workspace_uuid: str, payload: dict[str, Any]) -> Workflow:
    """从 payload 创建工作流（id 冲突时重新生成）；创建者归属当前节点/用户。"""
    workflow = Workflow.from_dict(payload)
    workflow.id = new_workflow_id(workspace_uuid) if workflow_dir(workspace_uuid, workflow.id).exists() else workflow.id
    from core.session.session_owner import owner_metadata
    # 创建者一律取当前身份，忽略请求体里自带的 owner（防止伪造归属）。
    workflow.owner = owner_metadata()
    workflow_dir(workspace_uuid, workflow.id).mkdir(parents=True, exist_ok=True)
    save_workflow(workspace_uuid, workflow)
    save_state(workspace_uuid, workflow.id, WorkflowState())
    return workflow


def update_workflow(workspace_uuid: str, workflow_id: str, payload: dict[str, Any]) -> Workflow:
    existing = load_workflow(workspace_uuid, workflow_id)
    if existing is None:
        raise WorkflowValidationError("工作流不存在")
    workflow = Workflow.from_dict(payload, workflow_id=workflow_id)
    # 面板编辑只提交定义字段；未携带 hidden 时保留侧栏隐藏状态
    if "hidden" not in payload:
        workflow.hidden = existing.hidden
    workflow.owner = existing.owner  # 归属不随编辑变化
    workflow.created_at = existing.created_at
    workflow.updated_at = existing.updated_at  # from_dict 已设为 now? 这里保持原值再刷新
    from core.time_utils import now_str
    workflow.updated_at = now_str()
    save_workflow(workspace_uuid, workflow)
    return workflow


def set_hidden(workspace_uuid: str, workflow_id: str, hidden: bool) -> Workflow:
    """设置侧栏隐藏状态；不刷新 updated_at，避免隐藏/取消隐藏打乱列表顺序。"""
    workflow = load_workflow(workspace_uuid, workflow_id)
    if workflow is None:
        raise WorkflowValidationError("工作流不存在")
    workflow.hidden = bool(hidden)
    save_workflow(workspace_uuid, workflow)
    return workflow


def load_state(workspace_uuid: str, workflow_id: str) -> WorkflowState:
    path = state_path(workspace_uuid, workflow_id)
    data = load_json_or_backup(path, {})
    return WorkflowState.from_dict(data)


def save_state(workspace_uuid: str, workflow_id: str, state: WorkflowState) -> None:
    atomic_write_json(state_path(workspace_uuid, workflow_id), state.to_dict())


def _workflow_result_dirs(workspace_uuid: str, workflow_id: str) -> list[Path]:
    """工作区 workflows/ 下属于该工作流的主目录（按 -{id} 后缀匹配，覆盖改名旧产物）。"""
    try:
        cwd = Path(get_workspace_cwd(workspace_uuid)).resolve()
    except Exception:  # noqa: BLE001
        return []
    base = (cwd / "workflows").resolve()
    if not is_path_within(str(base), str(cwd)) or not base.is_dir():
        return []
    dirs: list[Path] = []
    try:
        state = load_state(workspace_uuid, workflow_id)
    except Exception:  # noqa: BLE001
        state = None
    if state is not None and state.results_dir:
        candidate = (cwd / state.results_dir).resolve()
        if (is_path_within(str(candidate), str(base)) and candidate.is_dir()
                and candidate not in dirs):
            dirs.append(candidate)
    suffix = f"-{workflow_id}"
    for entry in base.iterdir():
        if not entry.is_dir() or not entry.name.endswith(suffix):
            continue
        resolved = entry.resolve()
        if is_path_within(str(resolved), str(base)) and resolved not in dirs:
            dirs.append(resolved)
    return dirs


def delete_workflow(workspace_uuid: str, workflow_id: str) -> bool:
    """彻底删除工作流的所有文件：定义、runtime（含 secrets/日志）、工作区产物目录。"""
    if not is_short_id(workflow_id):
        return False
    directory = workflow_dir(workspace_uuid, workflow_id)
    runtime = runtime_dir(workspace_uuid, workflow_id)
    result_dirs = _workflow_result_dirs(workspace_uuid, workflow_id)
    if not directory.is_dir() and not runtime.is_dir() and not result_dirs:
        return False
    for path in [*result_dirs, runtime, directory]:
        if path.is_dir():
            shutil.rmtree(path)
    return True


def list_workflows(workspace_uuid: str = "") -> list[dict[str, Any]]:
    base = root(workspace_uuid)
    if not base.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for directory in base.iterdir():
        if not directory.is_dir() or not _ID_RE.match(directory.name):
            continue
        # 扫描只取有效定义：旧版/损坏项静默跳过，不告警也不生成备份
        workflow = load_workflow(workspace_uuid, directory.name, warn=False)
        if workflow is None:
            continue
        state = load_state(workspace_uuid, directory.name)
        out.append({
            "workflow": workflow.to_dict(),
            "state": {
                "status": state.status,
                "current_index": state.current_index,
                "panel_session_id": state.panel_session_id,
                "results_dir": state.results_dir,
                "run_inputs": dict(state.run_inputs),
                "items": {k: v.to_dict() for k, v in state.items.items()},
            },
        })
    out.sort(key=lambda item: item["workflow"].get("updated_at", ""), reverse=True)
    return out
