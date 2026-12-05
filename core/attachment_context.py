"""附件消息构造（接口无关）。

所有附件单独成一条 user 消息，位于真实用户发言之后、环境 system 之前：

    user(messages[0]) → user(attachment messages…) → system(环境) → assistant

消息级 ``_meta.attachment`` + ``_meta.separate`` 标记合成消息；``real_user_text`` /
``is_real_user_input`` / 压缩切分都会跳过它。Web 与 QQ/微信/邮件的入站媒体共用
本构造器，保证同一会话跨接口时消息形状一致。设计见
``workspaces/default/context-injection-design-2026-12-04.md`` 3.1.3.1。
"""

from __future__ import annotations

from core.editor_context import format_attachment


def attachment_messages(items: list[dict] | None, *, source: str = "upload") -> list[dict]:
    """把附件条目转成独立 user 消息（按 path 去重，保持输入顺序）。

    items: ``{"path", "selection", "media_type", "source"}`` 字典列表。
    返回 ``{"role": "user", "content": [...], "_meta": {...}}`` 消息列表。
    """
    messages: list[dict] = []
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        if not path or path in seen:
            continue
        block = format_attachment(item)
        if block is None:
            continue
        block_meta = block.get("_meta") or {}
        att_meta = dict(block_meta.get("attachment") or {})
        att_meta["source"] = item.get("source") or source
        seen.add(path)
        messages.append({
            "role": "user",
            "content": [block],
            "_meta": {"attachment": att_meta, "separate": True},
        })
    return messages
