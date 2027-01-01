"""runner 的持久输出接收端（default_sink）绑定。

原先这段逻辑住在 ``web/deps.py``，第二个接入端（QQ）要用只能反向依赖 web。
但它的内容其实是**接口无关**的：把状态发布到 ``core/event_bus`` 的全局事件流。
Web 的 ``/api/events`` 只是该总线的订阅者之一；QQ 绑同一个 sink 后，QQ 驱动的
回合在 Web 全局流里同样可见——这正是「共享会话」的可见性保证。

生命周期：``default_sink`` 随 runner 存活，用于工具实时输出与**后台子代理完成
后的自动恢复循环**（那时没有接口在发起回合，只能走持久 sink）。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from core.event_bus import get_event_bus
from core.kernel.turn_context import as_turn_context
from core.outbox import get_outbox_handler
from core.output_sink import OutputSink
from core.session.base_session_runner import RETRY_CLEAR_SENTINEL
from core.todo_store import get_todos_from_session

logger = logging.getLogger(__name__)

# 可能产生工作区文件变更的工具：回合结束后广播 files_changed，前端据此刷新文件树。
# 会话不一定在当前页面前台，所以不能只靠 turn_complete 推断。
_FILE_MUTATING_TOOLS: frozenset[str] | None = None


def _file_mutating_tools() -> frozenset[str]:
    """可能改动工作区文件的工具名（由 ``Tool.mutates_workspace`` 汇总）。"""
    global _FILE_MUTATING_TOOLS
    if _FILE_MUTATING_TOOLS is None:
        from core.tools.registry import capability_tool_names

        _FILE_MUTATING_TOOLS = capability_tool_names("mutates_workspace")
    return _FILE_MUTATING_TOOLS

if TYPE_CHECKING:  # 避免运行时循环导入
    from core.session.session_runner import SessionRunner


def _agent_action(runner, tool_use_id: str) -> str:
    """查 agent 调用的 action；找不到时按 spawn 处理（由子代理卡展示）。"""
    for msg in reversed(getattr(runner, "messages", None) or []):
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if (isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and block.get("id") == tool_use_id):
                return (block.get("input") or {}).get("action") or "spawn"
    return "spawn"


def bind_default_sink(runner: "SessionRunner", workspace_uuid: str, session_id: str) -> None:
    """把 runner 的持久输出接收端绑到全局事件总线。

    幂等：重复调用只是重绑同一个 session 的事件发布。
    """
    bus = get_event_bus()

    def _on_tool_output(tool_name: str, content: str, offset: int, tool_use_id: str) -> None:
        bus.publish({
            "type": "tool_output",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
            "tool": tool_name,
            "content": content,
            "offset": offset,
            "tool_use_id": tool_use_id,
        })

    def _default_on_text(text: str) -> None:
        # 413 重试清屏是控制帧，不是正文：请求级 sink 退役后由持久 sink 负责。
        if text == RETRY_CLEAR_SENTINEL:
            bus.publish({
                "type": "retry_clear",
                "workspace_uuid": workspace_uuid,
                "session_id": session_id,
            })
            return
        bus.publish({
            "type": "text",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
            "content": text,
        })

    def _default_on_thinking(text: str) -> None:
        bus.publish({
            "type": "thinking",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
            "content": text,
        })

    def _default_on_tool_call(tool_name: str, tool_input: dict, tool_use_id: str) -> None:
        bus.publish({
            "type": "tool_use",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
            "tool": tool_name,
            "input": tool_input,
            "tool_use_id": tool_use_id,
        })

    def _default_on_tool_result(tool_name: str, output: str, is_error: bool, tool_use_id: str) -> None:
        # ask_user 由提问/审批卡代表；agent 只有 spawn 由子代理卡代表，
        # status/stop/list 是普通回执，后台恢复回合同样需要进全局流。
        if tool_name == "ask_user":
            return
        if tool_name == "agent" and _agent_action(runner, tool_use_id) == "spawn":
            return
        event = {
            "type": "tool_result",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
            "tool": tool_name,
            "content": output,
            "is_error": is_error,
            "tool_use_id": tool_use_id,
        }
        # 实时任务清单：前端据 todos 渲染待办卡（历史从 meta 渲染）。
        # 原先由请求级 sink 补充，退役后迁移到这里。
        if tool_name == "todo_write" and not is_error:
            todos = get_todos_from_session(
                getattr(runner, "session", None),
                getattr(runner, "workspace_uuid", "") or "",
            )
            if todos is not None:
                event["todos"] = todos
        bus.publish(event)
        if tool_name in _file_mutating_tools():
            bus.publish({
                "type": "files_changed",
                "workspace_uuid": workspace_uuid,
                "session_id": session_id,
                "tool": tool_name,
            })

    def _default_on_turn_complete() -> None:
        # 在 turn_complete 前由持久 sink 补齐 Web 文件交付；前台/IM 回合有
        # 专属 sink，由对应接入端取走，不能在这里抢。
        try:
            # 未声明接口（后台通知/cron 恢复）也按 Web 卡片兜底：没有入站上下文时
            # 无法走 IM 富媒体上传，落 file_card 至少不会丢失。
            interface = getattr(runner, "_turn_interface", None)
            if (interface in ("web", None)
                    and not getattr(runner, "_turn_has_custom_sink", False)):
                handler = get_outbox_handler(interface or "web")
                if handler is None:
                    logger.warning(
                        "[default-sink] 未注册出站文件交付处理器: %s", interface or "web")
                else:
                    handler(runner, publish_global=True)
        except Exception:  # noqa: BLE001 —— 交付失败不影响回合收尾
            logger.exception("[default-sink] 出站文件交付失败")

        # 回合已落盘：前端据此重拉会话。HTTP 请求已结束，
        # 这条全局事件是界面唯一能知道「本回合结束了」的途径。
        # 计数器供 turn_runner 判断 run 的 finally 是否已经发过收尾事件
        # （aborted / run 前异常不会经过这里，需要后台任务兜底）。
        ctx = as_turn_context(runner)
        ctx.turn_complete_seq = ctx.turn_complete_seq + 1
        bus.publish({
            "type": "turn_complete",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
            "turn_id": getattr(runner, "current_turn_id", "") or "",
        })

    def _default_on_user_message(payload: dict) -> None:
        # 排队消息投递：聊天区补一条合并用户气泡；刷新后的界面也能看到
        # 这条全局事件（后台泵回合没有前台请求流）。
        bus.publish({
            "type": "user_message",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
            **payload,
        })

    def _default_on_pending_update(snapshot: dict) -> None:
        payload = {
            "type": "pending_update",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
        }
        if isinstance(snapshot, dict):
            payload.update(snapshot)
        bus.publish(payload)

    runner.default_sink = OutputSink(
        on_text=_default_on_text,
        on_thinking=_default_on_thinking,
        on_tool_call=_default_on_tool_call,
        on_tool_result=_default_on_tool_result,
        on_tool_output=_on_tool_output,
        on_turn_complete=_default_on_turn_complete,
        on_user_message=_default_on_user_message,
        on_pending_update=_default_on_pending_update,
    )
    runner.sink = runner.default_sink
