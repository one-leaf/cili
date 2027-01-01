"""接口无关的回合驱动：认领后的「跑什么 / 怎么收尾」编排。

这段逻辑原先内联在 ``web/routes_chat.py``（约 110 行）与 ``web/routes_ask_user.py``
里，被困在 web 路由中——第二个接入端（QQ）要用只能复制一份。抽出后 Web 与 QQ
共用同一套语义。

职责边界
--------
**本模块负责**（接口无关）：
- 待答 ask_user 的判定与占位 tool_result 注入
- 「新消息 run」与「ask_user 答案 resume」的分流
- 回合后的收尾钩子：v3 记忆提取、git 自动提交（都走后台线程，不阻塞）
- 异常时的错误消息落盘（``error_notice``，UI 可见但不发给 LLM）

**调用方负责**（接口相关）：
- workspace/session 解析、``registry.get_or_create``、运行权认领与释放
- 构造 sink、把 ``execute_turn`` 放进 executor、把结果编码成自己的传输格式
- 忙碌时的提示文案、ask_user 卡片关闭通知、错误展示

``execute_turn`` 是**同步**的（内部调阻塞的 ``runner.run``），调用方需自行放进
executor——Web 走 ``web.turn_runner.start_turn``，QQ 走 ``loop.run_in_executor``。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Literal

from core.approval.approval_cards import (
    apply_answer,
    build_other_answer,
    classify_pending,
    decision_from_text,
    find_pending_approval,
    is_decision_text,
    is_expired,
)
from core.output_sink import OutputSink

from .turn_hooks import schedule_after_turn_hooks

if TYPE_CHECKING:  # 仅类型标注：SessionRunner 运行期由调用方注入
    from core.session.session_runner import SessionRunner

logger = logging.getLogger(__name__)


@dataclass
class PreparedTurn:
    """一次回合的准备结果。"""

    runner: SessionRunner
    mode: Literal["run", "resume", "aborted", "failed"]
    user_input: Any = None                      # mode == "run" 时的入参
    pending_ask_user_id: str | None = None      # mode == "resume"/"aborted" 时的占位 tool_use_id
    answer: str | None = None                   # mode == "resume" 时注入的答案
    # mode == "run" 时随 user 消息写入的 meta（队列合并批次审计：queued_ids 等）
    meta: dict | None = None
    # mode == "run" 时紧随真实用户消息落盘的附件消息（各自独立 user 消息）
    extra_messages: list[dict] | None = None


def prepare_turn(
    runner: SessionRunner,
    *,
    content: str,
    user_input: Any = None,
) -> PreparedTurn:
    """判定这一轮是「普通消息」「ask_user 的答案」「审批决策」还是「工作流表单答复」。

    与既有行为一致：会话里若有待答占位符，就把用户这次输入视为答复注入，
    **不追加新 user message**（避免 LLM 双重处理），然后恢复循环。

    审批卡分支：
    - 过期 → 先结算为「超时未响应」，本次输入按普通消息处理；
    - 「终止任务」→ 结算为 aborted，**不恢复循环**，回合结束；
    - 其余文本按 label 映射为决策（未知文本 = 拒绝），恢复循环。

    注入有竞态：占位符可能已消失，此时回退为普通消息。
    """
    resolved_input = user_input if user_input is not None else content
    # 新流程（工具线程原地挂起）的待答不写占位消息，旧占位分流不应介入
    try:
        from core.pending.lookup import has_live_pending

        if has_live_pending(runner):
            return PreparedTurn(runner=runner, mode="run", user_input=resolved_input)
    except Exception:  # noqa: BLE001 —— 检查失败退回旧分流
        pass
    permission_store = getattr(runner, "permission_store", None)
    permission_rules = getattr(runner, "permission_rules", None)
    pending_id = None
    kind = None
    if content:
        classified = classify_pending(
            runner.session, permission_store)
        if classified is not None:
            kind, pending_id = classified

    if pending_id and kind == "approval":
        pending = find_pending_approval(runner.session)
        if pending is not None and is_expired(pending):
            apply_answer(
                runner.session, pending_id, text=content,
                permission_store=permission_store,
                permission_rules=permission_rules,
            )
            logger.info("[turn_dispatch] 审批已过期并结算，本次输入按普通消息处理")
            return PreparedTurn(runner=runner, mode="run",
                                user_input=resolved_input)

        if not is_decision_text(content):
            # 有待答审批卡时，普通指令不能被「未知文本=拒绝」吞掉；保留卡片，
            # 让用户先处理它，或把这条输入当作新回合正常执行。
            logger.info("[turn_dispatch] 审批卡待答，本次输入不是决定，按普通消息处理")
            return PreparedTurn(runner=runner, mode="run",
                                user_input=resolved_input)
        decision = decision_from_text(content)
        outcome = apply_answer(
            runner.session, pending_id, decision=decision,
            permission_store=permission_store,
            permission_rules=permission_rules,
        )
        if outcome == "aborted":
            return PreparedTurn(
                runner=runner,
                mode="aborted",
                pending_ask_user_id=pending_id,
                answer=content,
            )
        if outcome == "expired":
            # 超时结算完成：本次输入是用户的新消息，不能被旧审批吞掉
            return PreparedTurn(runner=runner, mode="run",
                                user_input=resolved_input)
        if outcome == "answered":
            return PreparedTurn(
                runner=runner,
                mode="resume",
                pending_ask_user_id=pending_id,
                answer=content,
            )
        if outcome == "failed":
            logger.warning("[turn_dispatch] 审批结算失败，保持待答")
            return PreparedTurn(
                runner=runner,
                mode="failed",
                pending_ask_user_id=pending_id,
                answer=content,
            )
        # 竞态：占位符已消失，回退普通消息
        logger.info("[turn_dispatch] 审批占位符已消失，回退为普通消息")
        return PreparedTurn(runner=runner, mode="run",
                            user_input=resolved_input)

    if pending_id and kind == "workflow_inputs":
        outcome = apply_answer(
            runner.session, pending_id, text=content,
            permission_store=permission_store,
            permission_rules=permission_rules,
        )
        if outcome == "answered":
            return PreparedTurn(
                runner=runner,
                mode="resume",
                pending_ask_user_id=pending_id,
                answer=content,
            )
        if outcome == "failed":
            logger.warning("[turn_dispatch] 工作流运行表单结算失败，保持待答")
            return PreparedTurn(
                runner=runner,
                mode="failed",
                pending_ask_user_id=pending_id,
                answer=content,
            )
        logger.info("[turn_dispatch] 工作流运行表单占位符已消失，回退为普通消息")

    if pending_id and kind == "question":
        answer = build_other_answer(runner.session, pending_id, content)
        outcome = apply_answer(
            runner.session, pending_id, text=answer,
            permission_store=permission_store,
            permission_rules=permission_rules,
        )
        if outcome == "answered":
            return PreparedTurn(
                runner=runner,
                mode="resume",
                pending_ask_user_id=pending_id,
                answer=answer,
            )
        if outcome == "failed":
            logger.warning("[turn_dispatch] ask_user 结算失败，保持待答")
            return PreparedTurn(
                runner=runner,
                mode="failed",
                pending_ask_user_id=pending_id,
                answer=answer,
            )
        # 竞态：占位符已消失，回退普通消息
        logger.info("[turn_dispatch] ask_user 占位符已消失，回退为普通消息")

    return PreparedTurn(runner=runner, mode="run", user_input=resolved_input)


def execute_turn(
    prepared: PreparedTurn,
    sink: OutputSink,
    *,
    on_ask_user_answered: Callable[[str, str], None] | None = None,
    on_error: Callable[[str], None] | None = None,
    after_turn_hooks: bool = True,
) -> None:
    """同步执行一个回合（调用方负责放进 executor）。

    ``on_ask_user_answered(tool_use_id, answer)`` 在 resume **之前**调用，让接入端
    有机会先把「已应答」告知用户（Web 推 tool_result 帧以关闭问题卡片）。

    ``on_error(msg)`` 在异常且已落盘错误消息后调用，供接入端展示。

    ``after_turn_hooks=False`` 跳过记忆提取/git 自动提交。Web 的
    ``ask-user/answers`` 端点历史上不做这两件事，抽取时按原样保留（避免重构
    顺手改变行为）；QQ 侧走 ``dispatch_turn`` 默认开启。
    """
    runner = prepared.runner
    import time as _time

    from core.teen.teen_mode import get_teen_mode

    _turn_started = _time.monotonic()
    try:
        if prepared.mode == "aborted":
            # 用户终止：结算已完成，不恢复循环、不跑模型；接入端据回调关闭卡片。
            if on_ask_user_answered is not None and prepared.pending_ask_user_id:
                on_ask_user_answered(prepared.pending_ask_user_id, prepared.answer or "")
            try:
                sink.on_text("\n\n[任务已终止]")
            except Exception:  # noqa: BLE001 —— 通知失败不影响终止语义
                logger.debug("[turn_dispatch] 终止通知发送失败", exc_info=True)
            return
        if prepared.mode == "failed":
            # 保存回复失败：卡片保持待答，不恢复循环、不把用户输入当普通消息
            try:
                sink.on_text("\n\n[提交失败：保存回复失败，请稍后重试]")
            except Exception:  # noqa: BLE001 —— 通知失败不影响返回语义
                logger.debug("[turn_dispatch] 失败通知发送失败", exc_info=True)
            return
        if prepared.mode == "resume":
            if on_ask_user_answered is not None and prepared.pending_ask_user_id:
                on_ask_user_answered(prepared.pending_ask_user_id, prepared.answer or "")
            runner.resume_after_ask_user(sink=sink)
        else:
            runner.run(user_input=prepared.user_input, sink=sink, meta=prepared.meta,
                       extra_messages=prepared.extra_messages)

        # 青少年模式：按回合运行时间累计每日时长（跨会话合并，§2.5）
        try:
            get_teen_mode().record_turn_seconds(_time.monotonic() - _turn_started)
        except Exception:  # noqa: BLE001 —— 记账失败不影响回合本身
            logger.debug("[teen] 回合时长记账失败", exc_info=True)

        # 审批/ask_user 只是同一回合的暂停，不是回合结束：暂停点不跑收尾钩子，
        # 等 resume 后真正完成（且当前无待答卡片）时再跑。
        pending = classify_pending(
            runner.session, getattr(runner, "permission_store", None)
        )
        from core.pending.lookup import has_live_pending
        live_pending = has_live_pending(runner)
        if after_turn_hooks and pending is None and not live_pending:
            schedule_after_turn_hooks(runner)
    except Exception as e:  # noqa: BLE001 —— 任何异常都要落盘并告知接入端
        logger.error(f"master runner error: {e}")
        persist_turn_error(runner, e)
        if on_error is not None:
            on_error(str(e))


def persist_turn_error(runner: SessionRunner, exc: BaseException | str) -> None:
    """把回合异常落盘为 error_notice 消息（UI 可见但不发给 LLM）。

    幂等：循环异常已由 ``turn/end`` 钩子先落盘时（同一原因），这里不再重复写。
    """
    try:
        sm = getattr(runner, "session", None)
        if sm is not None:
            reason = str(exc).strip() or (
                type(exc).__name__ if isinstance(exc, BaseException) else "回合异常终止"
            )
            content = f"错误: {reason}"
            # 只有紧邻末尾（允许中间夹着 turn_complete 补写的交付卡片）才是
            # 本异常刚由钩子落盘的那条；更早的 error_notice 属于上一个回合，
            # 不能据此跳过（跨回合相同报错仍应各自留痕）。
            for msg in reversed(getattr(sm, "messages", None) or []):
                if not isinstance(msg, dict):
                    break
                meta = msg.get("meta") or {}
                if meta.get("file_card") or meta.get("delivery_notice"):
                    continue
                if meta.get("error_notice") and msg.get("content") == content:
                    return
                break
            sm.add_message("assistant", content, meta={"error_notice": True})
            sm.save()
    except Exception:
        logger.exception("Failed to persist error message")
