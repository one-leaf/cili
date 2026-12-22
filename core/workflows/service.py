"""工作流服务：CRUD、运行/停止、状态读取。"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from core.event_bus import get_event_bus
from core.fs_utils import is_path_within
from core.session.session_owner import is_mine, owner_fields, owner_label
from core.workflows import runner as runner_mod
from core.workflows import store
from core.workflows.model import (
    MAX_WORKFLOW_NAME,
    Workflow,
    WorkflowState,
    WorkflowValidationError,
    resolve_step_index,
    split_secret_inputs,
    validate_run_inputs,
)
from core.ws.workspaces import get_workspace_cwd

logger = logging.getLogger(__name__)

DRAFT_WORKFLOW_NAME = "未命名工作流"


class WorkflowBusyError(RuntimeError):
    """工作流正在运行或调度未就绪。"""


class WorkflowNotFoundError(LookupError):
    """工作流不存在。"""


class WorkflowForbiddenError(PermissionError):
    """不是创建者，不允许修改/删除。"""


def public_dict(workflow: Workflow) -> dict[str, Any]:
    """对外序列化：定义 + 归属字段（owner_mine / owner_label）。"""
    return {**workflow.to_dict(), "owner": owner_fields(workflow.owner)}


def _assert_owner(workflow: Workflow) -> None:
    if is_mine(workflow.owner) is False:
        owner = owner_label(workflow.owner) or "其他节点"
        raise WorkflowForbiddenError(
            f"这是 {owner} 创建的工作流，不能修改；可以先复制一份再改")


def _publish_changed(workspace_uuid: str, workflow_id: str, action: str) -> None:
    """广播工作流变更。只在写盘成功后调用，前端据此刷新而不是推断 LLM 是否成功。"""
    get_event_bus().publish({
        "type": "workflow_changed",
        "workspace_uuid": workspace_uuid,
        "workflow_id": workflow_id,
        "action": action,
    })


def list_workflows(workspace_uuid: str = "") -> list[dict[str, Any]]:
    items = store.list_workflows(workspace_uuid)
    for item in items:
        owner = item["workflow"].get("owner")
        item["workflow"]["owner"] = owner_fields(owner if isinstance(owner, dict) else {})
        workflow_id = item["workflow"]["id"]
        if item["state"].get("status") == "running" and not runner_mod.is_workflow_running(
                workspace_uuid, workflow_id):
            _mark_interrupted(workspace_uuid, workflow_id,
                              store.load_state(workspace_uuid, workflow_id))
            state = store.load_state(workspace_uuid, workflow_id)
            item["state"].update({
                "status": state.status,
                "current_index": state.current_index,
                "items": {k: v.to_dict() for k, v in state.items.items()},
            })
    return items


def get_workflow(workspace_uuid: str, workflow_id: str) -> Workflow:
    workflow = store.load_workflow(workspace_uuid, workflow_id)
    if workflow is None:
        raise WorkflowNotFoundError("工作流不存在")
    return workflow


def get_or_create_draft(workspace_uuid: str) -> Workflow:
    """新建工作流的空草稿：复用现有 0 步草稿，避免重复堆积。"""
    with store.store_lock():
        for item in store.list_workflows(workspace_uuid):
            data = item.get("workflow") or {}
            if data.get("hidden") or data.get("steps"):
                continue
            workflow = store.load_workflow(workspace_uuid, str(data.get("id") or ""))
            if workflow is None or workflow.steps:
                continue
            # 别人的草稿不复用（否则新建后无法修改）
            if is_mine(workflow.owner) is False:
                continue
            # 只复用「原样未动」的草稿；用户改过名称/描述/输入项就另建，避免覆盖。
            if (workflow.name != DRAFT_WORKFLOW_NAME
                    or workflow.description or workflow.inputs):
                continue
            return workflow
        return create_workflow(workspace_uuid, {
            "name": DRAFT_WORKFLOW_NAME,
            "description": "",
            "steps": [],
        })


def get_state(workspace_uuid: str, workflow_id: str) -> WorkflowState:
    get_workflow(workspace_uuid, workflow_id)
    state = store.load_state(workspace_uuid, workflow_id)
    if state.status == "running" and not runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        _mark_interrupted(workspace_uuid, workflow_id, state)
    return state


def collect_result_files(workspace_uuid: str, workflow_id: str) -> list[dict[str, str]]:
    """用户可见结果只有一个：工作流主目录下的 summary.md。"""
    state = store.load_state(workspace_uuid, workflow_id)
    if not state.results_dir:
        return []
    cwd = Path(get_workspace_cwd(workspace_uuid))
    path = cwd / state.results_dir / "summary.md"
    try:
        resolved = path.resolve()
        inside = is_path_within(str(resolved), str(cwd.resolve()))
    except (OSError, ValueError):
        return []
    if not inside or not resolved.is_file():
        return []
    return [{"path": str(resolved), "note": "运行总结"}]


def _mark_interrupted(workspace_uuid: str, workflow_id: str, state: WorkflowState) -> None:
    """运行中但进程内没有 runner → 标记中断并写收件箱。"""
    from core.time_utils import now_str
    state.status = "interrupted"
    state.finished_at = now_str()
    for step in state.items.values():
        if step.status == "running":
            step.status = "interrupted"
            step.phase = ""
            step.current_tool = ""
    store.save_state(workspace_uuid, workflow_id, state)
    _publish_changed(workspace_uuid, workflow_id, "interrupted")

    # 进程重启导致的中断也要进收件箱（与 runner 正常终态通知同一模型）。
    try:
        from core.inbox import MAX_SYSTEM_BODY_CHARS, get_inbox_store
        from core.ws.workspaces import get_workspace_meta

        workflow = store.load_workflow(workspace_uuid, workflow_id)
        name = workflow.name if workflow else workflow_id
        workspace_name = str(
            get_workspace_meta(workspace_uuid).get("workspace_name") or ""
        )
        run_key = state.finished_at or "unknown"
        get_inbox_store().add(
            f"工作流「{name}」已中断",
            "进程重启，运行被中断。",
            level="warning",
            source_type="workflow",
            workspace_uuid=workspace_uuid,
            workspace_name=workspace_name,
            session_id=str(state.origin_session_id or state.panel_session_id or ""),
            dedupe_key=f"workflow:{workspace_uuid}:{workflow_id}:{run_key}",
            payload={
                "workflow_id": workflow_id,
                "status": "interrupted",
                "results_dir": state.results_dir,
            },
            max_body_chars=MAX_SYSTEM_BODY_CHARS,
        )
    except Exception:  # noqa: BLE001 —— 通知失败不影响中断标记
        logger.warning("[workflow] 写中断收件箱失败: %s", workflow_id, exc_info=True)


def create_workflow(workspace_uuid: str, payload: dict[str, Any]) -> Workflow:
    with store.store_lock():
        workflow = store.create_workflow(workspace_uuid, payload)
    _publish_changed(workspace_uuid, workflow.id, "created")
    return workflow


def update_workflow(workspace_uuid: str, workflow_id: str, payload: dict[str, Any]) -> Workflow:
    """只改定义，不动上次运行状态。

    保留 items 才能「改完某一步 → 只重跑该步」；真正开始新运行
    时再由 WorkflowRunner._loop 的 state.reset_run() 清空。
    """
    _assert_owner(get_workflow(workspace_uuid, workflow_id))
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行，无法修改")
    with store.store_lock():
        workflow = store.update_workflow(workspace_uuid, workflow_id, payload)
    _publish_changed(workspace_uuid, workflow_id, "updated")
    return workflow


def set_hidden(workspace_uuid: str, workflow_id: str, hidden: bool) -> Workflow:
    """设置侧栏隐藏状态（允许运行中操作，不影响执行）；hidden 是共享定义字段。"""
    _assert_owner(get_workflow(workspace_uuid, workflow_id))
    with store.store_lock():
        workflow = store.set_hidden(workspace_uuid, workflow_id, hidden)
    _publish_changed(workspace_uuid, workflow_id, "updated")
    return workflow


def delete_workflow(workspace_uuid: str, workflow_id: str) -> None:
    _assert_owner(get_workflow(workspace_uuid, workflow_id))
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行，无法删除")
    with store.store_lock():
        if not store.delete_workflow(workspace_uuid, workflow_id):
            raise WorkflowNotFoundError("工作流不存在")
    _publish_changed(workspace_uuid, workflow_id, "deleted")


def run_workflow(workspace_uuid: str, workflow_id: str,
                 inputs: dict | None = None, origin_session_id: str = "") -> WorkflowState:
    workflow = get_workflow(workspace_uuid, workflow_id)
    if not workflow.steps:
        raise WorkflowValidationError("工作流还没有步骤，请先在对话里描述需求并生成步骤")
    state = store.load_state(workspace_uuid, workflow_id)
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行")
    values = validate_run_inputs(workflow, inputs)
    # password 字段：真实值只存 runtime secrets.json；state/summary/公告用掩码
    visible_inputs, secrets_map = split_secret_inputs(workflow, values)
    state.origin_session_id = origin_session_id or state.panel_session_id
    store.save_state(workspace_uuid, workflow_id, state)
    store.save_secrets(workspace_uuid, workflow_id, secrets_map)
    started = runner_mod.start_workflow_runner(
        workspace_uuid, workflow, state, inputs=visible_inputs,
        origin_session_id=state.origin_session_id)
    if started is None:
        raise WorkflowBusyError("工作流正在运行或启动失败")
    _publish_changed(workspace_uuid, workflow_id, "run_started")
    return store.load_state(workspace_uuid, workflow_id)




def is_workflow_running(workspace_uuid: str, workflow_id: str) -> bool:
    """工作流当前是否有运行中的任务（供运行表单等调用方预检）。"""
    return runner_mod.is_workflow_running(workspace_uuid, workflow_id)


def run_workflow_step(workspace_uuid: str, workflow_id: str,
                      step: Any, origin_session_id: str = "") -> WorkflowState:
    """只重跑某一步：复用工作流主目录与上游产物，下游步骤不重跑。"""
    workflow = get_workflow(workspace_uuid, workflow_id)
    if not workflow.steps:
        raise WorkflowValidationError("工作流还没有步骤")
    state = store.load_state(workspace_uuid, workflow_id)
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行")
    if not state.items or not state.results_dir:
        raise WorkflowValidationError("还没有运行过：请先完整运行一次工作流，再按步重跑")
    index = resolve_step_index(workflow, step)
    # 单步重跑的终态唤醒发给本次调用方（未指定时沿用上次来源/面板会话）
    state.origin_session_id = (
        origin_session_id or state.origin_session_id or state.panel_session_id)
    store.save_state(workspace_uuid, workflow_id, state)
    started = runner_mod.start_workflow_step_runner(
        workspace_uuid, workflow, state, index)
    if started is None:
        raise WorkflowBusyError("工作流正在运行或启动失败")
    _publish_changed(workspace_uuid, workflow_id, "step_started")
    return store.load_state(workspace_uuid, workflow_id)


_COPY_SUFFIX_RE = re.compile(r"（副本(?: \d+)?）$")


def _copy_name(base: str, existing: set[str]) -> str:
    """副本名：去掉已有副本后缀，再追加「（副本）」「（副本 2）」直到不重名。"""
    stem = _COPY_SUFFIX_RE.sub("", base).strip() or base
    index = 1
    while True:
        suffix = "（副本）" if index == 1 else f"（副本 {index}）"
        candidate = stem[: max(1, MAX_WORKFLOW_NAME - len(suffix))] + suffix
        if candidate not in existing:
            return candidate
        index += 1


def fork_workflow(workspace_uuid: str, workflow_id: str) -> Workflow:
    """复制一份到自己名下：定义与步骤原样保留，归属当前节点/用户。"""
    source = get_workflow(workspace_uuid, workflow_id)
    existing = {
        str(item.get("workflow", {}).get("name") or "")
        for item in store.list_workflows(workspace_uuid)
    }
    name = _copy_name(source.name, existing)
    return create_workflow(workspace_uuid, {
        "name": name,
        "description": source.description,
        "inputs": source.inputs,
        "steps": [step.to_dict() for step in source.steps],
    })


def stop_workflow(workspace_uuid: str, workflow_id: str) -> bool:
    get_workflow(workspace_uuid, workflow_id)
    stopped = runner_mod.stop_workflow_runner(workspace_uuid, workflow_id)
    if stopped:
        _publish_changed(workspace_uuid, workflow_id, "stopped")
    return stopped
