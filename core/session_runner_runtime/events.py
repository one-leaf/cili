"""system 事件写入（循环警告、预算预警、80% 上下文提示）。

规则（设计 5.6 / 5.10.5）：system 只能出现在 user/tool_result/summary 之后、
assistant 之前；最后一条是 assistant 时暂存 ``pending_system_events``，等下一个
user/tool_result 边界再插入。已落盘的尾部 system 不改写，同样转 pending。
"""

from __future__ import annotations

import logging

from core.kernel.turn_context import as_turn_context

logger = logging.getLogger(__name__)


def _store_meta(runner):
    session = getattr(runner, "session", None)
    if session is not None:
        return session.metadata
    pending = getattr(runner, "pending_system_events", None)
    if pending is None:
        pending = []
        runner.pending_system_events = pending
    return {"pending_system_events": pending}


def add_system_event(runner, text: str, meta: dict | None = None) -> None:
    """把一条 system 事件插到安全边界；不满足条件时暂存到 pending。"""
    runner = as_turn_context(runner)
    text = str(text or "").strip()
    if not text:
        return
    meta = dict(meta or {})
    messages = getattr(runner, "messages", None)
    if messages is None:
        # 极简运行器（测试替身）没有消息列表：直接追加
        runner.add_message("system", text, meta=meta)
        return
    last = None
    for msg in reversed(messages):
        if not runner.is_message_in_context(msg):
            continue
        last = msg
        break
    if last is None:
        logger.warning("[events] 没有可锚定的消息，跳过 system 事件")
        return

    if last.get("role") == "user":
        runner.add_message("system", text, meta=meta)
        return
    if last.get("role") == "system":
        lmeta = last.get("_meta") or {}
        if "seq" not in lmeta:
            # 当前请求刚创建、尚未落盘：并入同一条 system
            content = last.get("content")
            if isinstance(content, list):
                content.append({"type": "text", "text": text})
            else:
                last["content"] = f"{content}\n\n{text}" if content else text
            last.setdefault("_meta", {}).update(meta)
            return

    store = _store_meta(runner)
    store.setdefault("pending_system_events", []).append({"text": text, "meta": meta})


def flush_pending_system_events(runner) -> None:
    """在安全边界把暂存的 system 事件插入历史（最后仍不是 user 时继续等待）。"""
    runner = as_turn_context(runner)
    session = getattr(runner, "session", None)
    store = session.metadata if session is not None else None
    pending = (store or {}).get("pending_system_events") if store is not None else \
        getattr(runner, "pending_system_events", None)
    if not pending:
        return
    messages = runner.messages
    last = None
    for msg in reversed(messages):
        if not runner.is_message_in_context(msg):
            continue
        last = msg
        break
    if last is None or last.get("role") != "user":
        return
    if session is not None:
        from core.prompt.dynamic_context import insert_pending_system
        insert_pending_system(session, messages)
    else:
        texts = "\n\n".join(str(e.get("text") or "") for e in pending if e.get("text"))
        merged: dict = {}
        for event in pending:
            merged.update(event.get("meta") or {})
        runner.pending_system_events = []
        if texts:
            runner.add_message("system", texts, meta=merged)
