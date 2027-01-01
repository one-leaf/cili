"""通用待答接口：会话级待答快照查询与决议提交（Web 卡片 / IM 共用 core hub）。"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.pending import (
    AlreadyHandled,
    HandlerFailed,
    PendingNotFound,
)
from core.pending.lookup import live_pending
from core.session.session_owner import is_mine, owner_label
from core.teen.teen_mode import get_teen_mode
from core.turn.pending_dispatch import (
    PendingRequestError,
    resolve_request_via_hub,
)
from core.workflows.sessions import (
    PANEL_WORKFLOW_MISSING_MESSAGE,
    panel_workflow_missing,
)
from web.deps import _get_or_create_runner

router = APIRouter()
logger = logging.getLogger(__name__)


class ResolvePendingRequest(BaseModel):
    decision: str | None = None
    answers: list[dict] | None = None
    text: str | None = None
    answer: str | None = None  # 兼容旧客户端的自由文本字段


def _check_owner(runner) -> None:
    meta = getattr(getattr(runner, "session", None), "metadata", {}) or {}
    if is_mine(meta) is False:
        raise HTTPException(
            status_code=403,
            detail=f"这是 {owner_label(meta) or '其他节点'} 的会话；请先创建副本再操作",
        )
    if panel_workflow_missing(
        getattr(runner, "workspace_uuid", "") or "", meta,
    ):
        raise HTTPException(status_code=409, detail=PANEL_WORKFLOW_MISSING_MESSAGE)


@router.get("/api/workspaces/{workspace_uuid}/sessions/{session_id}/pending")
async def get_pending(workspace_uuid: str, session_id: str):
    """返回会话当前待答队列快照（严格 FIFO，只展示队首 1/N）。"""
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    runner = await _get_or_create_runner(workspace_uuid, session_id)
    hub = live_pending(runner)
    if hub is None:
        return {"pending": [], "head_request_id": None, "total": 0}
    return hub.snapshot()


@router.post(
    "/api/workspaces/{workspace_uuid}/sessions/{session_id}/pending/{request_id}/resolve"
)
async def resolve_pending(
    workspace_uuid: str,
    session_id: str,
    request_id: str,
    request: ResolvePendingRequest,
):
    """提交一条待答请求的决议：不 claim、不 start_turn，原工具调用原地恢复。"""
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    runner = await _get_or_create_runner(workspace_uuid, session_id)
    _check_owner(runner)
    hub = live_pending(runner)
    if hub is None or not hub.has_request(request_id):
        raise HTTPException(
            status_code=409,
            detail={"code": "already_handled", "message": "该卡片已被其他页面处理"},
        )

    try:
        resolved = await asyncio.to_thread(
            resolve_request_via_hub,
            hub,
            request_id,
            decision=request.decision,
            answers=request.answers,
            text=request.text,
            answer=request.answer,
            source="user",
        )
    except PendingRequestError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (PendingNotFound, AlreadyHandled) as exc:
        raise HTTPException(
            status_code=409,
            detail={"code": "already_handled", "message": "该卡片已被其他页面处理"},
        ) from exc
    except HandlerFailed as exc:
        raise HTTPException(
            status_code=500,
            detail={"code": "settle_failed", "message": "保存决议失败，请重试"},
        ) from exc

    if getattr(resolved, "outcome", "") == "aborted":
        stop = getattr(runner, "stop", None)
        if callable(stop):
            try:
                stop()
            except Exception:  # noqa: BLE001 —— 停止失败不影响已提交的决议
                logger.debug("[pending] abort 后停止 runner 失败", exc_info=True)

    return {"accepted": True, "outcome": resolved.outcome, "request_id": request_id}
