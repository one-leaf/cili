"""工作区工作流管理路由（侧栏工作流分区 / 工作流面板使用）。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from core.session.session import SessionStore
from core.workflows import script_runtime as rt
from core.workflows import service, store
from core.workflows.model import WorkflowValidationError, input_fields
from core.workflows.sessions import (
    ensure_panel_session,
    find_workflow_by_panel_session,
)
from core.ws.workspaces import get_workspace_sessions_dir
from web.deps import require_workspace_data_dir, validate_session_id
from web.session_history import redact_workflow_secrets

router = APIRouter()
logger = logging.getLogger(__name__)


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, service.WorkflowNotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, service.WorkflowBusyError):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, service.WorkflowForbiddenError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, WorkflowValidationError):
        return HTTPException(status_code=400, detail=str(exc))
    logger.exception("[workflows-api] request failed")
    return HTTPException(status_code=500, detail=str(exc))


def _redact_for(workspace_uuid: str, workflow_id: str, payload: dict) -> dict:
    return redact_workflow_secrets(
        payload, workspace_uuid, {"workflow": {"workflow_id": workflow_id}})


def _static_errors(workspace_uuid: str, workflow) -> list[str]:
    try:
        return rt.static_precheck(workspace_uuid, workflow)
    except Exception as exc:  # noqa: BLE001
        return [str(exc)]


def _teen_guard() -> None:
    """青少年模式守卫：拒绝时写审计与计数（与 routes_cron 口径一致）。"""
    from core.teen.teen_mode import deny_message, get_teen_mode

    tm = get_teen_mode()
    if not tm.is_enabled():
        return
    if (tm.policy().get("workflows") or "deny") != "deny":
        return
    if tm.is_unlocked():
        return
    tm.audit("deny", action="workflows_modify", source="web")
    tm.record_denied("workflows_modify")
    raise HTTPException(status_code=403, detail=deny_message("workflows_modify"))


def _redact_workflow_item(workspace_uuid: str, item: dict) -> dict:
    wf_id = str((item.get("workflow") or {}).get("id") or "")
    return _redact_for(workspace_uuid, wf_id, item) if wf_id else item


@router.get("/api/workspaces/{workspace_uuid}/workflows")
async def list_workflows(workspace_uuid: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    return {"workflows": [
        _redact_workflow_item(workspace_uuid, item)
        for item in service.list_workflows(workspace_uuid)
    ]}


@router.post("/api/workspaces/{workspace_uuid}/workflows")
async def create_workflow(workspace_uuid: str,
                      payload: dict[str, Any] = Body(...),
                      ws_dir: Path = Depends(require_workspace_data_dir)):
    _teen_guard()
    try:
        workflow = service.create_workflow(workspace_uuid, payload)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return {"workflow": service.public_workflow(workspace_uuid, workflow)}


@router.get("/api/workspaces/{workspace_uuid}/workflows/{workflow_id}")
async def get_workflow(workspace_uuid: str, workflow_id: str,
                   ws_dir: Path = Depends(require_workspace_data_dir)):
    try:
        workflow = service.get_workflow(workspace_uuid, workflow_id)
        state = service.get_state(workspace_uuid, workflow_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    payload = {
        "workflow": service.public_workflow(workspace_uuid, workflow),
        "state": service.public_state_dict(workspace_uuid, workflow, state),
        "input_fields": input_fields(workflow.inputs),
        "saved_secret_keys": service.saved_secret_keys(workspace_uuid, workflow),
        "static_errors": _static_errors(workspace_uuid, workflow),
        "is_running": service.is_workflow_running(workspace_uuid, workflow_id),
    }
    return _redact_for(workspace_uuid, workflow_id, payload)


@router.put("/api/workspaces/{workspace_uuid}/workflows/{workflow_id}")
async def update_workflow(workspace_uuid: str, workflow_id: str,
                      payload: dict[str, Any] = Body(...),
                      ws_dir: Path = Depends(require_workspace_data_dir)):
    _teen_guard()
    try:
        workflow = service.update_workflow(workspace_uuid, workflow_id, payload)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return {"workflow": service.public_workflow(workspace_uuid, workflow)}


@router.post("/api/workspaces/{workspace_uuid}/workflows/{workflow_id}/fork")
async def fork_workflow(workspace_uuid: str, workflow_id: str,
                        ws_dir: Path = Depends(require_workspace_data_dir)):
    _teen_guard()
    try:
        workflow = service.fork_workflow(workspace_uuid, workflow_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return {"workflow": service.public_workflow(workspace_uuid, workflow)}


@router.post("/api/workspaces/{workspace_uuid}/workflows/{workflow_id}/hidden")
async def set_workflow_hidden(workspace_uuid: str, workflow_id: str,
                              payload: dict[str, Any] = Body(default={}),
                              ws_dir: Path = Depends(require_workspace_data_dir)):
    _teen_guard()
    try:
        workflow = service.set_hidden(
            workspace_uuid, workflow_id, bool((payload or {}).get("hidden")))
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return {"ok": True, "hidden": workflow.hidden}


@router.delete("/api/workspaces/{workspace_uuid}/workflows/{workflow_id}")
async def delete_workflow(workspace_uuid: str, workflow_id: str,
                      ws_dir: Path = Depends(require_workspace_data_dir)):
    _teen_guard()
    try:
        service.delete_workflow(workspace_uuid, workflow_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return {"ok": True}


@router.post("/api/workspaces/{workspace_uuid}/workflows/{workflow_id}/run")
async def run_workflow(workspace_uuid: str, workflow_id: str,
                   payload: dict | None = None,
                   ws_dir: Path = Depends(require_workspace_data_dir)):
    _teen_guard()
    body = payload if isinstance(payload, dict) else {}
    clear_secrets = body.get("clear_secrets")
    try:
        state = service.run_workflow(
            workspace_uuid, workflow_id,
            inputs=body.get("inputs") if isinstance(body.get("inputs"), dict) else None,
            origin_session_id=str(body.get("origin_session_id") or ""),
            clear_secrets=clear_secrets if clear_secrets is not None else None,
        )
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return {
        "ok": True,
        "status": state.status,
        "outcome": state.outcome,
        "workflow_run_id": state.workflow_run_id,
    }


@router.post("/api/workspaces/{workspace_uuid}/workflows/{workflow_id}/stop")
async def stop_workflow(workspace_uuid: str, workflow_id: str,
                    ws_dir: Path = Depends(require_workspace_data_dir)):
    _teen_guard()
    try:
        stopped = service.stop_workflow(workspace_uuid, workflow_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return {"ok": True, "stopped": stopped}


@router.get("/api/workspaces/{workspace_uuid}/workflows/{workflow_id}/state")
async def get_state(workspace_uuid: str, workflow_id: str,
                    ws_dir: Path = Depends(require_workspace_data_dir)):
    try:
        workflow = service.get_workflow(workspace_uuid, workflow_id)
        state = service.get_state(workspace_uuid, workflow_id)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    payload = {"state": service.public_state_dict(workspace_uuid, workflow, state)}
    return _redact_for(workspace_uuid, workflow_id, payload)


@router.post("/api/workspaces/{workspace_uuid}/workflows/panel-sessions")
async def panel_session(workspace_uuid: str,
                        payload: dict[str, Any] = Body(default={}),
                        ws_dir: Path = Depends(require_workspace_data_dir)):
    _teen_guard()
    workflow_id = str((payload or {}).get("workflow_id") or "")
    try:
        if workflow_id:
            workflow = service.get_workflow(workspace_uuid, workflow_id)
        else:
            # 新建工作流：先落一个空草稿，会话从第一轮对话起就绑定它。
            workflow = service.get_or_create_draft(workspace_uuid)
            workflow_id = workflow.id
        state = store.load_state(workspace_uuid, workflow_id)
        session = ensure_panel_session(workspace_uuid, workflow, state)
    except Exception as exc:  # noqa: BLE001
        raise _handle_error(exc) from exc
    return {"session_id": session.session_id, "workflow_id": workflow_id}


@router.get("/api/workspaces/{workspace_uuid}/workflows/panel-sessions/by-session/{session_id}")
async def panel_session_binding(workspace_uuid: str, session_id: str,
                                ws_dir: Path = Depends(require_workspace_data_dir)):
    validate_session_id(session_id)
    session = SessionStore.load_session(session_id, get_workspace_sessions_dir(workspace_uuid))
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    workflow_id = find_workflow_by_panel_session(workspace_uuid, session)
    if workflow_id and not store.workflow_exists(workspace_uuid, workflow_id):
        workflow_id = ""
    return {"workflow_id": workflow_id}
