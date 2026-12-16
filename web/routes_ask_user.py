"""ask_user 答案处理 路由域：占位 tool_result 注入 + 审批分支 + 后台 resume。"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.approval.approval_cards import apply_answer, classify_pending
from core.session.session import session_key
from core.session.session_owner import is_mine, owner_label
from core.teen.teen_mode import get_teen_mode
from core.turn.turn_dispatch import PreparedTurn
from web.deps import (
    _claim_session_run,
    _release_session_run,
    registry,
)
from web.turn_runner import start_turn

router = APIRouter()
logger = logging.getLogger(__name__)


class AnswerAskUserRequest(BaseModel):
    tool_use_id: str  # ask_user / 审批卡工具调用的 ID
    answer: str | None = None  # 旧客户端：自由文本答案
    decision: str | None = None  # 审批决策：approve | remember | deny | abort
    answers: list[dict] | None = None  # 提问卡结构化答案


@router.post("/api/workspaces/{workspace_uuid}/sessions/{session_id}/ask-user/answers")
async def answer_ask_user(workspace_uuid: str, session_id: str, request: AnswerAskUserRequest):
    """提交 ask_user 答案：结算占位符后立即返回 ack，resume 在后台执行。"""
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    key = session_key(workspace_uuid, session_id)
    runner = registry.get(key)
    if not runner:
        raise HTTPException(404, "Session runner not found")
    # 与 send_message / enqueue_message 同一套归属校验：作答会推进该会话的
    # 回合并改写消息，等于向他人会话写入
    meta = getattr(runner.session, "metadata", {}) or {}
    if is_mine(meta) is False:
        raise HTTPException(
            status_code=403,
            detail=f"这是 {owner_label(meta) or '其他节点'} 的会话；请先创建副本再操作",
        )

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
            f"decision={request.decision!r} answers={bool(request.answers)}"
        )

        if request.decision is None and request.answer is None and request.answers is None:
            raise HTTPException(400, "缺少答案：需要 decision / answers / answer 之一")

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

        outcome = apply_answer(
            runner.session, ask_user_tool_use_id,
            text=request.answer,
            decision=request.decision,
            answers=request.answers,
            permission_store=runner.permission_store,
            permission_rules=getattr(runner, "permission_rules", None),
        )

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

        # 复用 core 的回合执行（resume / aborted 分流 + 异常落盘）；resume 若真正
        # 完成（没有新的待答卡片）由 execute_turn 负责跑收尾钩子。
        prepared = PreparedTurn(
            runner=runner,
            mode="aborted" if outcome == "aborted" else "resume",
            pending_ask_user_id=ask_user_tool_use_id,
            answer=request.answer or request.decision or "",
        )
        start_turn(runner, prepared, key)
    except Exception:
        # start_turn 成功后认领权随任务走，由 _run_turn_sync 的 finally 释放；
        # 这里只处理落库/校验/任务创建失败的路径。
        _release_session_run(key)
        raise

    return {"accepted": True, "outcome": outcome}