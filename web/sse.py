"""SSE 适配层：把 runner 的同步回调桥接为 SSE 流响应。

与 core 解耦：core 只提供接口无关的 ``OutputSink`` 与领域事件；本模块负责
「runner 回调 → SSE 帧」的编码与「同步执行 → 异步流」的桥接。
其他接入端（如 QQ）应各自实现自己的适配层，不复用本模块。
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
from typing import Callable

from fastapi.responses import StreamingResponse

from core.base_session_runner import RETRY_CLEAR_SENTINEL
from core.output_sink import OutputSink
from core.stream_executor import get_stream_executor
from core.todo_store import get_todos_from_session

logger = logging.getLogger(__name__)


def put_event(event_queue: queue.Queue[str | None], frame: str | None) -> None:
    """向请求级 SSE 队列非阻塞写入；满时丢帧，避免断连后阻塞 runner 线程。"""
    try:
        event_queue.put_nowait(frame)
    except queue.Full:
        logger.warning("[sse] 请求级队列已满，丢弃一帧（全局流仍保留）")


def drain_outbox_events(runner, event_queue: queue.Queue[str | None]) -> None:
    """回合末取走出站文件（``core.outbox``）：推 ``file`` 帧 + 落 ``file_card`` 消息。

    由两条 web 路径的 ``run_runner`` 在 ``execute_turn`` 之后、结束哨兵之前调用。
    QQ/微信走各自的 ``_send_outbox_files``（富媒体上传），不经这里——outbox 是
    接口无关的交接点，谁驱动回合谁取走。

    - **file 帧**：请求级流的即时反馈（流式期间就能看到）。
    - **file_card 消息**：``_meta={"file_card": {...}}`` 落盘，刷新后经
      renderMessages 仍可见（与 ``error_notice`` 同一「UI 可见、不进 LLM」机制，
      过滤点在 ``core/session.py`` 与 ``context.is_message_in_context``）。

    内容用工作区相对路径的 markdown 链接，前端 ``renderMarkdown`` 会自动改写成
    ``/api/workspaces/{uuid}/files/...`` 下载地址。
    """
    try:
        from web.delivery import build_web_file_card, drain_web_files
        files = drain_web_files(runner, publish_global=False)
    except Exception:  # noqa: BLE001 —— 取件失败绝不能影响回合收尾（哨兵在调用方）
        logger.exception("[sse] drain outbox 失败")
        return

    for f in files:
        _content, event, _meta = build_web_file_card(runner, f)
        put_event(event_queue, "data: " + json.dumps(event, ensure_ascii=False) + "\n\n")


def make_sse_callbacks(event_queue: queue.Queue[str | None], runner) -> OutputSink:
    """构造 SSE 输出接收端（OutputSink），同步 runner 回调 → 队列。

    正文/思考/工具卡片**同时扇出**到 ``runner.default_sink``（全局事件流）：
    请求级流是临时的，页面一刷新即断，届时界面只能靠全局流继续渲染本回合输出。
    前端以 isSending 去重——有前台请求流时不重复渲染全局流的同类事件。
    """
    # 持久 sink（Web 层绑到 /api/events）；runner 未绑定时退化为 no-op
    base = getattr(runner, "default_sink", None) or OutputSink()
    # 帧里带上 session_id：请求级流不会因前端切会话而中断，前端据此丢弃
    # 不属于当前会话的帧，否则切走后本回合输出会渲染到另一个会话界面上
    sid = getattr(runner, "current_session_id", "") or ""

    def _put(frame: str) -> None:
        put_event(event_queue, frame)

    def on_text(text: str) -> None:
        # Sentinel: 413 retry needs frontend to clear already-streamed text
        if text == RETRY_CLEAR_SENTINEL:
            # 控制信号只走请求级流：刷新后已渲染的正文会在回合结束时由
            # 重拉会话覆盖，不值得为这个罕见路径再引入一套全局清理协议
            event = json.dumps({"type": "retry_clear", "session_id": sid}, ensure_ascii=False)
            _put(f"data: {event}\n\n")
            return
        base.on_text(text)
        event = json.dumps({"type": "text", "content": text, "session_id": sid}, ensure_ascii=False)
        _put(f"data: {event}\n\n")

    def on_thinking(text: str) -> None:
        base.on_thinking(text)
        event = json.dumps({"type": "thinking", "content": text, "session_id": sid}, ensure_ascii=False)
        _put(f"data: {event}\n\n")

    def on_tool_call(tool_name: str, tool_input: dict, tool_use_id: str) -> None:
        base.on_tool_call(tool_name, tool_input, tool_use_id)
        event = json.dumps({"type": "tool_use", "tool": tool_name, "input": tool_input, "tool_use_id": tool_use_id, "session_id": sid}, ensure_ascii=False)
        _put(f"data: {event}\n\n")

    def _agent_action(tool_use_id: str) -> str:
        """查本次 agent 调用的 action；找不到时按 spawn 处理（由子代理卡展示）。"""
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

    def on_tool_result(tool_name: str, output: str, is_error: bool, tool_use_id: str) -> None:
        # ask_user 由提问/审批卡代表；agent 只有 spawn 由子代理卡代表。
        # status/stop/list 是普通回执，必须推给前端，否则 UI 上只会看到调用、
        # 永远等不到结果（模型侧有结果，用户侧空白）。
        if tool_name == "ask_user":
            return
        if tool_name == "agent" and _agent_action(tool_use_id) == "spawn":
            return
        base.on_tool_result(tool_name, output, is_error, tool_use_id)
        payload = {
            "type": "tool_result", "tool": tool_name, "content": output,
            "is_error": is_error, "tool_use_id": tool_use_id, "session_id": sid,
        }
        if tool_name == "todo_write" and not is_error:
            todos = get_todos_from_session(runner.session, runner.workspace_uuid or "")
            if todos is not None:
                payload["todos"] = todos
        _put(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n")

    def on_session_start(exec_id: str, task_summary: str) -> None:
        event = json.dumps({"type": "session_start", "exec_id": exec_id, "task_summary": task_summary, "session_id": sid}, ensure_ascii=False)
        _put(f"data: {event}\n\n")

    def on_session_complete(exec_id: str, status: str = "completed") -> None:
        event = json.dumps({"type": "session_complete", "exec_id": exec_id,
                            "status": status, "session_id": sid}, ensure_ascii=False)
        _put(f"data: {event}\n\n")

    def on_user_message(payload: dict) -> None:
        # 排队消息投递：请求级流即时校正乐观气泡；全局流（后台泵）由
        # default_sink 负责，两路都带 item_ids，前端据此幂等去重。
        base.on_user_message(payload)
        event = json.dumps({"type": "user_message", "session_id": sid, **payload}, ensure_ascii=False)
        _put(f"data: {event}\n\n")

    return OutputSink(
        on_text=on_text,
        on_thinking=on_thinking,
        on_tool_call=on_tool_call,
        on_tool_result=on_tool_result,
        on_session_start=on_session_start,
        on_session_complete=on_session_complete,
        on_user_message=on_user_message,
    )


async def sse_stream(*events: dict):
    """Yield SSE events followed by a done event."""
    for event in events:
        yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
    yield f"data: {json.dumps({'type': 'done'}, ensure_ascii=False)}\n\n"


def sse_run_response(
    run_fn: Callable[[], None],
    event_queue: queue.Queue[str | None],
    *,
    cancel_on_disconnect: bool = False,
    on_disconnect: Callable[[], None] | None = None,
    poll_timeout: float = 0.5,
) -> StreamingResponse:
    """把一次同步 runner 执行（run_fn，经 event_queue 推帧）桥接为 SSE 流响应。

    Args:
        run_fn: 在后台线程执行 runner 的同步入口（内部负责把事件写入 event_queue，
            并以 None 作结束哨兵）。
        event_queue: run_fn 写入 SSE 帧字符串的队列。
        cancel_on_disconnect: 客户端断开时是否请求停止后台执行。默认 False（长任务继续跑，
            需用户显式 /stop）；ask-user/answers 等无后续输入来源的场景传 True。
            注意：run_in_executor 的工作线程不可取消，``task.cancel()`` 只能取消
            future 本身，真正停止执行要靠 ``on_disconnect``。
        on_disconnect: 客户端断开时调用的停止回调（如 ``runner.stop``）。
        poll_timeout: 队列轮询间隔（秒）。
    """
    async def generate():
        loop = asyncio.get_running_loop()
        task = asyncio.ensure_future(loop.run_in_executor(get_stream_executor(), run_fn))
        try:
            while True:
                # runner 线程已经结束且队列已空：不能再等下去，否则客户端会收到
                # 永不完结的空流，runner 异常也被静默吞掉。
                if task.done() and event_queue.empty():
                    if not task.cancelled():
                        exc = task.exception()
                        if exc is not None:
                            err = json.dumps(
                                {"type": "error", "content": str(exc)},
                                ensure_ascii=False,
                            )
                            yield f"data: {err}\n\n"
                    break
                try:
                    # 走专用池：避免阻塞的 queue.get 卡住事件循环，也不占用默认
                    # executor（长驻流会把请求期短任务饿死，见 core/stream_executor）
                    event = await loop.run_in_executor(
                        get_stream_executor(), event_queue.get, True, poll_timeout
                    )
                    if event is None:
                        break
                    yield event
                except queue.Empty:
                    continue
        except asyncio.CancelledError:
            if cancel_on_disconnect:
                task.cancel()
                if on_disconnect is not None:
                    try:
                        on_disconnect()
                    except Exception as e:
                        logger.warning(f"[sse] on_disconnect 回调失败: {e}")
            else:
                # 客户端断开 → runner 继续在后台跑，仅 /stop 能中断
                logger.info("Client disconnected, runner continues running in background")
            return

        yield f"data: {json.dumps({'type': 'done'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(generate(), media_type="text/event-stream")
