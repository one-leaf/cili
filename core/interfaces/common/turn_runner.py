"""接入端回合执行骨架（QQ / 微信 / 邮件共享）。

三端的回合步骤逐字相同：

1. ``resolve_answer`` 消化待答占位 + ``build_user_input`` 组多模态输入；
2. ``prepare_turn`` 建回合上下文，附上附件消息；
3. 按回合门控接口专属工具（``set_turn_interface``）；
4. 在线程池里跑同步的 ``execute_turn``，输出走接入端自己的 sink；
5. ``finally`` 无论成败都复位接口门控并释放会话认领。

各端的差异都在回调里：说话方式（文本/信件）、sink 构造、执行前后的额外动作。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from core.interfaces.common.ask_user import resolve_answer
from core.media.multimodal import build_attachment_messages, build_user_input
from core.session.session_registry import registry
from core.turn.turn_dispatch import execute_turn, prepare_turn


@dataclass
class TurnCallbacks:
    """接入端对骨架的可定制点。"""

    # 接口名：写入回合门控，决定 send_user_file 等专属工具是否可见
    interface: str
    # 造 sink：返回 OutputSink，或返回它的 awaitable（接入端各自实现）
    build_sink: Callable[[Any], Any]
    # 不支持的消息类型提示（各端原文案不同）
    unsupported_text: str
    # 统一发文本的能力（进度、占位、错误提示）
    notify: Callable[[str], Awaitable[None]]
    # 执行前钩子：同步或 async 均可（如微信先亮 typing、邮件初始化错误收集器）
    before: Callable[[Any], Any] | None = None
    # 执行后钩子（如邮件取 sink.final_text 装信）
    after: Callable[[Any, list[str]], Awaitable[None]] | None = None


async def run_inbound_turn(
    *,
    runner: Any,
    key: str,
    text: str,
    media_items: list,
    callbacks: TurnCallbacks,
) -> None:
    """执行一个接入端回合；异常路径同样释放认领、复位门控。"""
    errors: list[str] = []
    if callbacks.before is not None:
        hook = callbacks.before(errors)
        if inspect.isawaitable(hook):
            await hook
    try:
        content = resolve_answer(runner, text) if text else ""
        user_input = build_user_input(content, media_items, runner)
        if user_input is None:
            await callbacks.notify(callbacks.unsupported_text)
            return

        prepared_turn = prepare_turn(runner, content=content, user_input=user_input)
        prepared_turn.extra_messages = build_attachment_messages(media_items)
        runner.set_turn_interface(callbacks.interface)

        cb = callbacks.build_sink(runner)
        # 接入端可声明 async builder（QQ/微信要 await 取资源）；同步实现保持原样。
        if inspect.isawaitable(cb):
            cb = await cb
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None, lambda: execute_turn(prepared_turn, cb, on_error=errors.append),
        )
    finally:
        runner.set_turn_interface(None)
        registry.release(key)

    if callbacks.after is not None:
        await callbacks.after(runner, errors)
