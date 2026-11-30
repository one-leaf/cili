"""工作流会话辅助：工作区路径、根会话、维护/结果会话。"""

from __future__ import annotations

import logging

from core.config import get_workspace_sessions_dir
from core.event_bus import get_event_bus
from core.session import SessionStore
from core.workflows import store

logger = logging.getLogger(__name__)


def _publish_session_changed(workspace_uuid: str, session_id: str) -> None:
    """新建会话后广播，前端会话列表据此重拉（面板/结果会话不走用户请求）。"""
    get_event_bus().publish({
        "type": "session_changed",
        "workspace_uuid": workspace_uuid,
        "session_id": session_id,
    })


def workflow_metadata(workflow_id: str, *, run_id: str = "", step_id: str = "",
                  executor: str = "") -> dict:
    return {
        "hidden": True,
        "workflow": {
            "workflow_id": workflow_id,
            "run_id": run_id,
            "step_id": step_id,
            "executor": executor,
        },
    }


def _bound_workflow_id(session: SessionStore) -> str:
    panel = session.metadata.get("workflow_panel")
    return str(panel.get("workflow_id") or "") if isinstance(panel, dict) else ""


def ensure_panel_session(workspace_uuid: str, workflow, state) -> SessionStore:
    """工作流的维护会话（编辑标签）：绑定 metadata.workflow_panel。"""
    sessions_dir = get_workspace_sessions_dir(workspace_uuid)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    if state.panel_session_id:
        loaded = SessionStore.load_session(state.panel_session_id, sessions_dir)
        if loaded is not None:
            bound = _bound_workflow_id(loaded)
            if not bound or bound == workflow.id:
                return loaded
    # 复用一个无主面板会话（旧版未绑定，或绑定的工作流已被删除），保留用户对话。
    # 加锁避免两个工作流同时认领同一个会话。
    with store.store_lock():
        for item in SessionStore.list_sessions(sessions_dir):
            panel = item.get("workflow_panel")
            if not isinstance(panel, dict):
                continue
            bound = str(panel.get("workflow_id") or "")
            if bound and store.load_workflow(workspace_uuid, bound) is not None:
                continue  # 仍属于另一个存在的工作流
            loaded = SessionStore.load_session(item["session_id"], sessions_dir)
            if loaded is None:
                continue
            current = _bound_workflow_id(loaded)
            if current and current != bound:
                continue  # 列出后已被并发认领
            loaded.metadata["workflow_panel"] = {"workflow_id": workflow.id}
            if hasattr(loaded, "rename"):
                loaded.rename(f"[工作流面板] {workflow.name}")
            try:
                loaded.save(force=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[workflow] 认领旧面板会话失败: %s", exc)
            state.panel_session_id = loaded.session_id
            store.save_state(workspace_uuid, workflow.id, state)
            _publish_session_changed(workspace_uuid, loaded.session_id)
            return loaded
        session = SessionStore.create_new_session(
            sessions_dir, f"[工作流面板] {workflow.name}",
            metadata={"hidden": True, "workflow_panel": {"workflow_id": workflow.id}},
        )
        state.panel_session_id = session.session_id
        store.save_state(workspace_uuid, workflow.id, state)
        _publish_session_changed(workspace_uuid, session.session_id)
        return session


def ensure_results_session(workspace_uuid: str, workflow, state,
                           *, fresh: bool = False) -> SessionStore:
    """运行结果会话（结果标签）：运行事件 + 临时对话。

    ``fresh=True`` 时每次运行新建一个结果会话，标签只展示最近一次运行；
    旧结果会话留在磁盘上（hidden），不做清理。
    """
    sessions_dir = get_workspace_sessions_dir(workspace_uuid)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    if state.results_session_id:
        loaded = SessionStore.load_session(state.results_session_id, sessions_dir)
        if loaded is not None:
            if not fresh:
                return loaded
            # fresh 模式复用「还没跑过」的空结果会话，避免留下孤儿会话
            if not loaded.messages:
                return loaded
    name = f"[运行结果] {workflow.name}"
    if fresh and state.run_id:
        name = f"{name} · {state.run_id}"
    session = SessionStore.create_new_session(
        sessions_dir, name,
        metadata={"hidden": True, "run_results": {"workflow_id": workflow.id}},
    )
    state.results_session_id = session.session_id
    store.save_state(workspace_uuid, workflow.id, state)
    _publish_session_changed(workspace_uuid, session.session_id)
    return session


def find_workflow_by_panel_session(workspace_uuid: str, session: SessionStore) -> str:
    """会话绑定的 workflow_id（维护或结果会话）。"""
    for key in ("workflow_panel", "run_results"):
        panel = session.metadata.get(key)
        if isinstance(panel, dict) and panel.get("workflow_id"):
            return str(panel["workflow_id"])
    return ""
