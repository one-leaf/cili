"""工作流文件存储：每个工作流一个目录。

布局：
    {workspace}/.cili/workflows/
      {workflow_id}/workflow.json           定义
    {workspace}/.cili/runtime/workflows/
      {workflow_id}/state.json              运行状态
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
from pathlib import Path
from typing import Any

from core.config import get_workspace_data_dir
from core.fs_utils import atomic_write_json, load_json_or_backup
from core.workflows.model import (
    Workflow,
    WorkflowState,
    WorkflowValidationError,
    is_short_id,
    new_short_id,
)
from core.workspace_layout import workspace_runtime_dir

logger = logging.getLogger(__name__)

_ID_RE = re.compile(r"^[0-9a-f]{8}$")

_global_lock = threading.RLock()
_workflow_locks: dict[tuple[str, str], threading.RLock] = {}
_locks_guard = threading.Lock()


def store_lock() -> threading.RLock:
    """工作流配置/状态的进程级可重入锁。"""
    return _global_lock


def workflow_lock(workspace_uuid: str, workflow_id: str) -> threading.RLock:
    with _locks_guard:
        key = (workspace_uuid or "", workflow_id)
        lock = _workflow_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _workflow_locks[key] = lock
        return lock


def root(workspace_uuid: str = "") -> Path:
    from core.workflows.migration import migrate_legacy

    migrate_legacy(workspace_uuid)
    return get_workspace_data_dir(workspace_uuid) / "workflows"


def workflow_dir(workspace_uuid: str, workflow_id: str) -> Path:
    return root(workspace_uuid) / workflow_id


def workflow_path(workspace_uuid: str, workflow_id: str) -> Path:
    return workflow_dir(workspace_uuid, workflow_id) / "workflow.json"


def runtime_dir(workspace_uuid: str, workflow_id: str) -> Path:
    return workspace_runtime_dir(workspace_uuid) / "workflows" / workflow_id


def state_path(workspace_uuid: str, workflow_id: str) -> Path:
    return runtime_dir(workspace_uuid, workflow_id) / "state.json"


# ─── 工作流与状态 ────────────────────────────────────────────


def new_workflow_id(workspace_uuid: str = "") -> str:
    for _ in range(100):
        workflow_id = new_short_id()
        if not workflow_dir(workspace_uuid, workflow_id).exists():
            return workflow_id
    raise RuntimeError("无法生成唯一的工作流 id")


def load_workflow(workspace_uuid: str, workflow_id: str) -> Workflow | None:
    if not is_short_id(workflow_id):
        return None
    path = workflow_path(workspace_uuid, workflow_id)
    if not path.exists():
        legacy = workflow_dir(workspace_uuid, workflow_id) / "task.json"
        if legacy.is_file():
            path = legacy
    data = load_json_or_backup(path, {})
    if isinstance(data, dict) and "subtasks" in data and "steps" not in data:
        data["steps"] = data.pop("subtasks")
    if not isinstance(data, dict) or not data:
        return None
    try:
        return Workflow.from_dict(data, workflow_id=workflow_id)
    except WorkflowValidationError as exc:
        logger.warning("[workflows] 工作流 %s 定义损坏: %s", workflow_id, exc)
        return None


def save_workflow(workspace_uuid: str, workflow: Workflow) -> None:
    atomic_write_json(workflow_path(workspace_uuid, workflow.id), workflow.to_dict())


def create_workflow(workspace_uuid: str, payload: dict[str, Any]) -> Workflow:
    """从 payload 创建工作流（id 冲突时重新生成）；创建者归属当前节点/用户。"""
    workflow = Workflow.from_dict(payload)
    workflow.id = new_workflow_id(workspace_uuid) if workflow_dir(workspace_uuid, workflow.id).exists() else workflow.id
    from core.session_owner import owner_metadata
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
    if not path.exists():
        path = workflow_dir(workspace_uuid, workflow_id) / "state.json"
    data = load_json_or_backup(path, {})
    return WorkflowState.from_dict(data)


def save_state(workspace_uuid: str, workflow_id: str, state: WorkflowState) -> None:
    atomic_write_json(state_path(workspace_uuid, workflow_id), state.to_dict())


def delete_workflow(workspace_uuid: str, workflow_id: str) -> bool:
    directory = workflow_dir(workspace_uuid, workflow_id)
    if not directory.is_dir():
        return False
    shutil.rmtree(directory)
    runtime = runtime_dir(workspace_uuid, workflow_id)
    if runtime.is_dir():
        shutil.rmtree(runtime, ignore_errors=True)
    return True


def list_workflows(workspace_uuid: str = "") -> list[dict[str, Any]]:
    base = root(workspace_uuid)
    if not base.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for directory in base.iterdir():
        if not directory.is_dir() or not _ID_RE.match(directory.name):
            continue
        workflow = load_workflow(workspace_uuid, directory.name)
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
