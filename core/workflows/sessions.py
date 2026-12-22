"""工作流会话辅助：工作区路径、工作流对话会话。"""

from __future__ import annotations

import logging

from core.event_bus import get_event_bus
from core.session.session import SessionStore
from core.workflows import store
from core.ws.workspaces import get_workspace_sessions_dir

logger = logging.getLogger(__name__)

PANEL_WORKFLOW_MISSING_MESSAGE = "请点击新建工作流，创建一个工作流后继续"


def _publish_session_changed(workspace_uuid: str, session_id: str,
                             action: str = "") -> None:
    """新建/变更/删除会话后广播，前端会话列表据此重拉。"""
    event = {
        "type": "session_changed",
        "workspace_uuid": workspace_uuid,
        "session_id": session_id,
    }
    if action:
        event["action"] = action
    get_event_bus().publish(event)


def workflow_metadata(workflow_id: str, *, step_id: str = "",
                  executor: str = "") -> dict:
    return {
        "hidden": True,
        "workflow": {
            "workflow_id": workflow_id,
            "step_id": step_id,
            "executor": executor,
        },
    }


def _bound_workflow_id(session: SessionStore) -> str:
    panel = session.metadata.get("workflow_panel")
    return str(panel.get("workflow_id") or "") if isinstance(panel, dict) else ""


def ensure_panel_session(workspace_uuid: str, workflow, state) -> SessionStore:
    """工作流的唯一对话会话：编辑与运行共用，绑定 metadata.workflow_panel。"""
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
            if bound and store.workflow_exists(workspace_uuid, bound):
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


def panel_workflow_missing(workspace_uuid: str, metadata) -> bool:
    """工作流面板会话是否已无可用的工作流（未绑定、已删除或旧版定义被拒）。"""
    if not isinstance(metadata, dict):
        return False
    panel = metadata.get("workflow_panel")
    if not isinstance(panel, dict):
        return False
    workflow_id = str(panel.get("workflow_id") or "")
    if not workflow_id:
        return True
    return not store.workflow_exists(workspace_uuid, workflow_id)


def _sync_hosted_panel_unbind(workspace_uuid: str, session_id: str) -> None:
    """面板会话解绑时同步内存 runner，避免旧 workflow_id 残留。"""
    try:
        from core.session.session_registry import registry, session_key
        runner = registry.get(session_key(workspace_uuid, session_id))
        session = getattr(runner, "session", None)
        if session is None:
            return
        metadata = getattr(session, "metadata", None)
        if isinstance(metadata, dict):
            metadata["workflow_panel"] = {"workflow_id": ""}
        if hasattr(session, "rename"):
            session.rename("[工作流面板] 新建工作流")
    except Exception:  # noqa: BLE001 —— 内存同步失败不影响磁盘清理
        logger.debug("[workflow] 同步面板会话解绑失败: %s", session_id, exc_info=True)


def purge_workflow_sessions(workspace_uuid: str, workflow_id: str,
                            *, keep_session_id: str = "") -> list[str]:
    """删除工作流后清理关联会话：面板会话与步骤会话物理删除；当前执行中的面板会话保留解绑。"""
    sessions_dir = get_workspace_sessions_dir(workspace_uuid)
    if not sessions_dir.exists():
        return []
    unbound: list[str] = []
    for item in SessionStore.list_sessions(sessions_dir):
        sid = str(item.get("session_id") or "")
        if not sid:
            continue
        panel = item.get("workflow_panel")
        step_meta = item.get("workflow")
        is_panel = isinstance(panel, dict) and str(panel.get("workflow_id") or "") == workflow_id
        is_step = isinstance(step_meta, dict) and str(step_meta.get("workflow_id") or "") == workflow_id
        if is_panel and keep_session_id and sid == keep_session_id:
            loaded = SessionStore.load_session(sid, sessions_dir)
            if loaded is None:
                continue
            loaded.metadata["workflow_panel"] = {"workflow_id": ""}
            if hasattr(loaded, "rename"):
                loaded.rename("[工作流面板] 新建工作流")
            try:
                loaded.save(force=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("[workflow] 解绑面板会话失败: %s", exc)
            _sync_hosted_panel_unbind(workspace_uuid, sid)
            unbound.append(sid)
            _publish_session_changed(workspace_uuid, sid, action="renamed")
        elif is_panel or is_step:
            try:
                from core.session.session_purge import purge_session
                purge_session(workspace_uuid, sid, sessions_dir)
                _publish_session_changed(workspace_uuid, sid, action="deleted")
            except Exception as exc:  # noqa: BLE001
                logger.warning("[workflow] 清理关联会话失败: %s", exc)
    return unbound


def find_workflow_by_panel_session(workspace_uuid: str, session: SessionStore) -> str:
    """会话绑定的 workflow_id（工作流对话）。"""
    panel = session.metadata.get("workflow_panel")
    if isinstance(panel, dict) and panel.get("workflow_id"):
        return str(panel["workflow_id"])
    return ""
