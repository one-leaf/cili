"""通道出站投递注册表：后台唤醒回合把回复推回来源远程通道。

Web 会话的后台恢复走 ``default_sink``（全局事件总线）；QQ / 微信 / 邮件会话
的回复平时由各自回合的 sink 在回合末发出，而后台恢复没有新的入站消息可回复。
``core`` 不能 import ``core.interfaces``，故接入端在导入时登记
``(account_id, chat_id, text) -> bool`` 投递函数；后台唤醒按会话的通道三元组
查找并注入 sink。
"""

from __future__ import annotations

import logging
import threading
from typing import Callable

from core.output_sink import OutputSink

logger = logging.getLogger(__name__)

Deliverer = Callable[[str, str, str], bool]
_DELIVERERS: dict[str, Deliverer] = {}


def register_channel_deliverer(channel: str, fn: Deliverer) -> None:
    """登记某通道的后台文本推送函数（幂等，重复登记以最后一次为准）。"""
    _DELIVERERS[channel] = fn


def has_channel_deliverer(channel: str) -> bool:
    return channel in _DELIVERERS


def deliver_channel_text(channel: str, account_id: str, chat_id: str, text: str) -> bool:
    """向远程通道推送一条文本；通道未登记投递函数或发送失败返回 False。"""
    fn = _DELIVERERS.get(channel or "")
    if fn is None or not (account_id and chat_id and text):
        return False
    try:
        return bool(fn(account_id, chat_id, text))
    except Exception:  # noqa: BLE001 —— 推送失败不能影响后台恢复流程
        logger.warning("[channel_delivery] 推送到 %s 失败", channel, exc_info=True)
        return False


def build_channel_sink(channel: str, account_id: str, chat_id: str,
                       base: OutputSink | None = None) -> OutputSink:
    """后台恢复回合的 sink：文本照常进 Web 事件流，回合末把累积回复推回通道。"""
    buffer: list[str] = []
    lock = threading.Lock()
    base_sink = base or OutputSink()

    def on_text(text: str) -> None:
        from core.session_runner_runtime.executor import RETRY_CLEAR_SENTINEL
        if text == RETRY_CLEAR_SENTINEL:
            with lock:
                buffer.clear()
            base_sink.on_text(text)
            return
        base_sink.on_text(text)
        with lock:
            buffer.append(text)

    def on_turn_complete() -> None:
        with lock:
            text = "".join(buffer).strip()
            buffer.clear()
        base_sink.on_turn_complete()
        if text and not deliver_channel_text(channel, account_id, chat_id, text):
            logger.warning(
                "[channel_delivery] 后台回复未能推送到 %s（account=%s chat=%s）",
                channel, account_id, chat_id)

    return OutputSink(on_text=on_text, on_turn_complete=on_turn_complete)