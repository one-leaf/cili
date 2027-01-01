"""ask_user 答案处理 路由域：占位 tool_result 注入 + 审批分支 + 后台 resume。"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.approval.approval_cards import apply_answer, classify_pending
from core.pending import AlreadyHandled, HandlerFailed, PendingNotFound
from core.pending.lookup import live_pending
from core.session.session import session_key
from core.session.session_owner import is_mine, owner_label
from core.teen.teen_mode import get_teen_mode
from core.turn.turn_dispatch import PreparedTurn
from core.workflows.sessions import (
    PANEL_WORKFLOW_MISSING_MESSAGE,
    panel_workflow_missing,
)
from web.deps import (
    _claim_session_run,
    _get_or_create_runner,
    _release_session_run,
)
from web.turn_runner import start_turn

router = APIRouter()
logger = logging.getLogger(__name__)


class AnswerAskUserRequest(BaseModel):
    tool_use_id: str | None = None  # ask_user / 审批卡 / 工作流运行表单工具调用的 ID
    request_id: str | None = None  # 新流程待答请求 ID（带此字段且 live hub 存在时转交 hub）
    answer: str | None = None  # 旧客户端：自由文本答案
    decision: str | None = None  # 审批决策：approve | remember | deny | abort
    answers: list[dict] | None = None  # 提问卡结构化答案
    inputs: dict[str, Any] | None = None  # 工作流运行表单参数
    clear_secrets: list[str] | None = None  # 工作流运行表单：显式清除已保存敏感值


@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/ask-user/answers")
async def answer_ask_user(workspace_uuid: str, session_id: str, request: AnswerAskUserRequest):
    """提交 ask_user 答案：结算占位符后立即返回 ack，resume 在后台执行。"""
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    key = session_key(workspace_uuid, session_id)
    # 与 send_message 一致：懒加载 runner。重启后 runner 池为空，待答卡片仍在
    # 磁盘会话里，直接 registry.get 会 404（输入框能答是因为发送走了懒加载）。
    runner = await _get_or_create_runner(workspace_uuid, session_id)
    # 与 send_message / enqueue_message 同一套归属校验：作答会推进该会话的
    # 回合并改写消息，等于向他人会话写入
    meta = getattr(runner.session, "metadata", {}) or {}
    if is_mine(meta) is False:
        raise HTTPException(
            status_code=403,
            detail=f"这是 {owner_label(meta) or '其他节点'} 的会话；请先创建副本再操作",
        )
    if panel_workflow_missing(workspace_uuid, meta):
        raise HTTPException(
            status_code=409, detail=PANEL_WORKFLOW_MISSING_MESSAGE,
        )

    # 新流程 live hub：带 request_id 且对应项存在时直接结算（不 claim / 不 resume），
    # 兼容旧客户端 / 多端同时提交。
    request_id = getattr(request, "request_id", None)
    if request_id:
        hub = live_pending(runner)
        if hub is not None and hub.has_request(request_id):
            if request.inputs is not None or request.clear_secrets is not None:
                raise HTTPException(400, "待答项不接受工作流运行参数")
            from core.turn.pending_dispatch import (
                PendingRequestError,
                resolve_request_via_hub,
            )

            try:
                resolved = await asyncio.to_thread(
                    resolve_request_via_hub,
                    hub,
                    request_id,
                    decision=request.decision,
                    answers=request.answers,
                    text=request.answer,
                    source="user",
                )
            except PendingRequestError as exc:
                raise HTTPException(400, str(exc)) from exc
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
                try:
                    runner.stop()
                except Exception:  # noqa: BLE001
                    pass
            return {"accepted": True, "outcome": resolved.outcome, "request_id": request_id}
        if not request.tool_use_id:
            raise HTTPException(
                status_code=409,
                detail={"code": "already_handled", "message": "该卡片已被其他页面处理"},
            )

    if not request.tool_use_id:
        raise HTTPException(400, "缺少 tool_use_id / request_id")

    # 与 send_message 相同的原子认领，防止两个请求并发 resume 同一 runner
    # 双循环改写 messages；多页面同时作答时先答先得。
    if not _claim_session_run(key):
        raise HTTPException(
            status_code=409,
            detail={"code": "busy", "message": "当前会话正在执行中，请等待完成后再提交答案"},
        )

    try:
        ask_user_tool_use_id = request.tool_use_id
        logger.info(
            f"[ask-user] 提交答案: tool_use_id={ask_user_tool_use_id} "
            f"decision={request.decision!r} answers={bool(request.answers)} "
            f"inputs={request.inputs is not None}"
        )

        if (request.decision is None and request.answer is None
                and request.answers is None and request.inputs is None
                and request.clear_secrets is None):
            raise HTTPException(400, "缺少答案：需要 decision / answers / inputs / answer 之一")

        classified = classify_pending(runner.session, runner.permission_store)
        if classified is None:
            # 占位符已被本页或其他页面结算，或已超时结算。
            raise HTTPException(
                status_code=409,
                detail={"code": "already_handled", "message": "该卡片已被其他页面处理"},
            )
        if request.decision is not None and classified[0] != "approval":
            raise HTTPException(400, "当前待决卡片不是审批卡，不接受 decision")
        if request.answers is not None and classified[0] != "question":
            raise HTTPException(400, "当前待决卡片不是提问卡，不接受 answers")
        if request.inputs is not None and classified[0] != "workflow_inputs":
            raise HTTPException(400, "当前待决卡片不是工作流运行表单，不接受 inputs")
        if (request.clear_secrets is not None
                and classified[0] != "workflow_inputs"):
            raise HTTPException(
                400, "当前待决卡片不是工作流运行表单，不接受 clear_secrets")
        if request.clear_secrets is not None and request.inputs is None:
            raise HTTPException(400, "clear_secrets 需要同时提交 inputs")

        try:
            outcome = apply_answer(
                runner.session, ask_user_tool_use_id,
                text=request.answer,
                decision=request.decision,
                answers=request.answers,
                inputs=request.inputs,
                clear_secrets=request.clear_secrets,
                permission_store=runner.permission_store,
                permission_rules=getattr(runner, "permission_rules", None),
                workspace_uuid=workspace_uuid,
            )
        except Exception as exc:
            from core.workflows import service as workflow_service
            from core.workflows.model import WorkflowValidationError
            if isinstance(exc, WorkflowValidationError):
                raise HTTPException(400, str(exc)) from exc
            if isinstance(exc, workflow_service.WorkflowBusyError):
                raise HTTPException(409, str(exc)) from exc
            if isinstance(exc, workflow_service.WorkflowNotFoundError):
                raise HTTPException(404, str(exc)) from exc
            if isinstance(exc, workflow_service.WorkflowForbiddenError):
                raise HTTPException(403, str(exc)) from exc
            if isinstance(exc, ValueError):
                raise HTTPException(400, str(exc)) from exc
            raise

        if outcome == "not_found":
            raise HTTPException(
                status_code=409,
                detail={"code": "already_handled", "message": "该卡片已被其他页面处理"},
            )
        if outcome == "expired":
            raise HTTPException(
                status_code=409,
                detail={"code": "expired", "message": "该审批已超时，已按拒绝处理"},
            )
        if outcome == "failed":
            raise HTTPException(
                status_code=500,
                detail={"code": "settle_failed", "message": "保存回复失败，请重试"},
            )

        # 复用 core 的回合执行（resume / aborted 分流 + 异常落盘）；resume 若真正
        # 完成（没有新的待答卡片）由 execute_turn 负责跑收尾钩子。
        prepared = PreparedTurn(
            runner=runner,
            mode="aborted" if outcome == "aborted" else "resume",
            pending_ask_user_id=ask_user_tool_use_id,
            answer=request.answer or request.decision or (
                "已提交运行参数" if request.inputs is not None else ""),
        )
        start_turn(runner, prepared, key)
    except Exception:
        # start_turn 成功后认领权随任务走，由 _run_turn_sync 的 finally 释放；
        # 这里只处理落库/校验/任务创建失败的路径。
        _release_session_run(key)
        raise

    return {"accepted": True, "outcome": outcome}