"""后台通知注入：把 message_bus 的待读消息排空成一条 user 消息。

原实现是 ``Loop._drain_session_notifications``。两个入口都走钩子：

- ``turn/start``：回合开始前排空（用户发新消息时后台子代理已完成的通知）
- ``agent/pre-step``：循环每轮顶部排空（运行中到达的消息）

注入为 user 消息并标记 ``_meta.background_notification=True``：LLM 可见，
前端跳过渲染（``renderMessages`` 检查该标记）。
"""

from __future__ import annotations

import logging

from core.kernel import PRE_STEP_NOTIFICATIONS, HookBus
from core.kernel.turn_context import as_turn_context
from core.security.untrusted import (
    TRUSTED_COMMAND_HEADER,
    UNTRUSTED_DATA_BEGIN,
    UNTRUSTED_DATA_END,
    split_inbox_messages,
)

logger = logging.getLogger(__name__)


def drain(runner) -> None:
    """排空 message_bus 待读消息，注入为一条 user 消息。"""
    runner = as_turn_context(runner)
    session_id = runner.session_id
    if not session_id:
        return

    try:
        from core.agent_mailbox import get_agent_mailbox

        mbus = get_agent_mailbox()
        if not mbus.has_unread(session_id):
            return

        # 先读不标记，注入成功后再确认消费：add_message 失败时通知保持
        # 未读、下轮重投，不再「消费后失败即丢失」（审查 P2）
        unread = mbus.receive(session_id, mark_read=False)
        if not unread:
            return

        # 按来源分流：父代理下发的 command 属可信指令，其余（含兄弟代理、
        # 通知、转述网页内容）一律仍按不可信数据处理，包不可信边界。
        # 发送者 id 由邮箱在服务端按调用方身份赋值，无法冒充父会话。
        master_id = runner.master_session_id
        trusted_cmds, untrusted = split_inbox_messages(
            unread, {master_id} if master_id else set())

        parts: list[str] = []
        if trusted_cmds:
            parts.append(TRUSTED_COMMAND_HEADER + "\n"
                         + "\n".join(m.get("content", "") for m in trusted_cmds))
        if untrusted:
            # 跨会话/跨代理消息可能转述网页等外部内容：与 receive 工具一致，
            # 整段包一次不可信边界（合并后包一次，不逐条包）。
            parts.append(UNTRUSTED_DATA_BEGIN
                         + "\n".join(m.get("content", "") for m in untrusted)
                         + UNTRUSTED_DATA_END)
        if not parts:
            return

        # 单条消息注入：避免相邻两条 user 消息触发角色交替限制，
        # 也避免第二条失败时第一条已被消费、下轮重复注入可信指令。
        runner.add_message(
            "user",
            "\n\n".join(parts),
            meta={"background_notification": True},
        )
        # 只确认本次注入的这批；注入期间新到的消息保持未读。
        mbus.mark_read(
            session_id,
            [m.get("message_id", "") for m in unread if m.get("message_id")],
        )
    except Exception as e:
        # message_bus 不可用时跳过；但不可静默——失败要留痕
        # （曾因参数名写错而整条路径失效）
        logger.warning(f"[Loop] 后台通知注入失败: {e}")


def register(bus: HookBus) -> None:
    """只挂 ``agent/pre-step``。

    T4.3 把 ``turn/start`` 前移成准入门（位于写 user 消息之前），通知若还挂在
    ``turn/start`` 会注入到用户输入**之前**。``agent/pre-step`` 在真实输入之后、
    首轮 LLM 之前，语义等价且顺序正确（priority=30，晚于 loop_guard）。
    """

    def on_pre_step(state, **kw):
        drain(state)

    bus.on("agent/pre-step", on_pre_step, priority=PRE_STEP_NOTIFICATIONS)
