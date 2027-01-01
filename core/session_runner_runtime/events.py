"""system 事件写入（循环警告、预算预警、80% 上下文提示）。

规则（设计 5.6 / 5.10.5）：system 只能出现在 user/tool_result/summary 之后、
assistant 之前；最后一条是 assistant 时暂存 ``pending_system_events``，等下一个
user/tool_result 边界再插入。已落盘的尾部 system 不改写，同样转 pending。
"""

from __future__ import annotations

import logging

from core.kernel.turn_context import as_turn_context

logger = logging.getLogger(__name__)

PENDING_EVENTS_KEY = "pending_system_events"
EVENT_META_KEYS = ("loop_warning", "budget", "context_warning")


def _mark_invalid(runner, msg: dict) -> bool:
    """把消息标为阶段内失效；新格式同时写入 state.json.context.invalidated_ids。"""
    meta = msg.setdefault("_meta", {})
    was_valid = meta.get("valid") is not False
    meta["valid"] = False
    if was_valid:
        session = getattr(runner, "session", None)
        if session is not None and getattr(session, "_new_format", False) is True:
            mid = meta.get("id")
            addr = getattr(session, "add_invalidated_ids", None)
            if callable(addr) and isinstance(mid, str) and mid:
                addr([mid])
    return was_valid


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
        anchor_id = (last.get("_meta") or {}).get("id")
        if isinstance(anchor_id, str) and anchor_id:
            meta.setdefault("after_id", anchor_id)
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


def _tail_user_index(messages: list[dict]) -> int | None:
    """最后一条有效、非摘要的 user 消息下标。"""
    from core.session.session import is_message_in_context

    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        meta = msg.get("_meta") or {}
        if msg.get("role") == "user" and not meta.get("summary") and is_message_in_context(msg):
            return i
    return None


def insert_pending_system(session, messages: list[dict]) -> None:
    """把待发 system 事件插到最新 user/附件之后（合并进同一条 system）。"""
    pending = session.metadata.get(PENDING_EVENTS_KEY)
    if not pending:
        return
    events = list(pending)
    session.metadata.pop(PENDING_EVENTS_KEY, None)
    texts = "\n\n".join(str(e.get("text") or "") for e in events if e.get("text"))
    if not texts:
        return
    meta: dict = {}
    for event in events:
        meta.update(event.get("meta") or {})
    anchor = _tail_user_index(messages)
    if anchor is None:
        logger.warning("[events] 没有可锚定的 user 消息，丢弃待发 system")
        return
    anchor_id = (messages[anchor].get("_meta") or {}).get("id")
    if isinstance(anchor_id, str) and anchor_id:
        meta.setdefault("after_id", anchor_id)
    idx = anchor + 1
    existing = messages[idx] if idx < len(messages) else None
    if (isinstance(existing, dict) and existing.get("role") == "system"
            and "seq" not in (existing.get("_meta") or {})
            and existing.get("content") is not None):
        # 同一边界刚插入、尚未落盘的 system：并入，避免连续 system
        content = existing.get("content")
        if isinstance(content, list):
            content.append({"type": "text", "text": texts})
        else:
            existing["content"] = f"{content}\n\n{texts}"
        existing_meta = existing.setdefault("_meta", {})
        existing_meta.update(meta)
        if isinstance(anchor_id, str) and anchor_id:
            existing_meta.setdefault("after_id", anchor_id)
    else:
        session.insert_message(idx, "system", texts, meta=meta)


def prepare_turn_boundary(runner) -> None:
    """回合开始 / 追加 user 消息前：把仅当前请求合法的尾部 system 转 pending。

    只处理 turn-scoped 与运行时事件（循环警告/预算/上下文提示）的尾部 system；
    基线内容已独立存放，不再有环境 diff。
    """
    runner = as_turn_context(runner)
    session = getattr(runner, "session", None)
    messages = getattr(session, "messages", None) if session is not None else None
    if not messages:
        messages = getattr(runner, "messages", None)
    if not messages:
        return

    last = None
    for msg in reversed(messages):
        if not runner.is_message_in_context(msg):
            continue
        last = msg
        break
    if last is None or last.get("role") != "system":
        return
    meta = last.get("_meta") or {}
    if not (meta.get("scope") == "turn"
            or any(meta.get(key) for key in EVENT_META_KEYS)):
        return
    from core.media.text_extract import message_text

    text = message_text(last.get("content")).strip()
    _mark_invalid(runner, last)
    store = _store_meta(runner)
    store.setdefault(PENDING_EVENTS_KEY, []).append({
        "text": text,
        "meta": {k: meta[k] for k in EVENT_META_KEYS + ("scope",) if meta.get(k)},
    })


def flush_pending_system_events(runner) -> None:
    """在安全边界把暂存的 system 事件插入历史（最后仍不是 user 时继续等待）。"""
    runner = as_turn_context(runner)
    session = getattr(runner, "session", None)
    store = session.metadata if session is not None else None
    pending = (store or {}).get(PENDING_EVENTS_KEY) if store is not None else \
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
        insert_pending_system(session, messages)
    else:
        texts = "\n\n".join(str(e.get("text") or "") for e in pending if e.get("text"))
        merged: dict = {}
        for event in pending:
            merged.update(event.get("meta") or {})
        runner.pending_system_events = []
        if texts:
            runner.add_message("system", texts, meta=merged)


def has_context_warning(runner) -> bool:
    """当前压缩周期是否已有上下文警告（有效上下文消息或待发事件）。"""
    runner = as_turn_context(runner)
    session = getattr(runner, "session", None)
    metadata = getattr(session, "metadata", None) if session is not None else None
    if isinstance(metadata, dict):
        pending = metadata.get(PENDING_EVENTS_KEY) or []
    else:
        pending = getattr(runner, "pending_system_events", None) or []
    for event in pending:
        if isinstance(event, dict) and (event.get("meta") or {}).get("context_warning"):
            return True
    messages = getattr(session, "messages", None) if session is not None else None
    if messages is None:
        messages = getattr(runner, "messages", None) or []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        meta = msg.get("_meta") or {}
        if meta.get("context_warning") and runner.is_message_in_context(msg):
            return True
    return False


def clear_context_warnings(runner) -> int:
    """L2 压缩成功：失效所有 context_warning 消息并移除待发事件。"""
    runner = as_turn_context(runner)
    removed = 0
    session = getattr(runner, "session", None)
    messages = getattr(session, "messages", None) if session is not None else None
    if messages is None:
        messages = getattr(runner, "messages", None) or []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        meta = msg.get("_meta")
        if isinstance(meta, dict) and meta.get("context_warning") and meta.get("valid") is not False:
            if _mark_invalid(runner, msg):
                removed += 1
    metadata = getattr(session, "metadata", None) if session is not None else None
    if isinstance(metadata, dict):
        pending = metadata.get(PENDING_EVENTS_KEY)
        if pending:
            kept = [
                e for e in pending
                if not (isinstance(e, dict) and (e.get("meta") or {}).get("context_warning"))
            ]
            if len(kept) != len(pending):
                removed += len(pending) - len(kept)
                metadata[PENDING_EVENTS_KEY] = kept
    else:
        pending = getattr(runner, "pending_system_events", None)
        if pending:
            kept = [
                e for e in pending
                if not (isinstance(e, dict) and (e.get("meta") or {}).get("context_warning"))
            ]
            if len(kept) != len(pending):
                removed += len(pending) - len(kept)
                runner.pending_system_events = kept
    return removed
