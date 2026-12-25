"""附件消息构造（接口无关）。

所有附件单独成一条 user 消息，位于真实用户发言之后、虚拟注入的 user_blocks 之前：

    user_blocks(虚拟注入) → user(真实发言) → user(attachment messages…) → assistant

消息级 ``_meta.attachment`` + ``_meta.separate`` 标记合成消息；``real_user_text`` /
``is_real_user_input`` / 压缩切分都会跳过它。Web 与 QQ/微信/邮件的入站媒体共用
本构造器，保证同一会话跨接口时消息形状一致。设计见
``workspaces/default/context-injection-design-2026-12-04.md`` 3.1.3.1。
"""

from __future__ import annotations

import secrets

from core.editor_context import format_attachment


def _xml_escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _skill_block(item: dict, default_source: str) -> tuple[dict, dict] | None:
    """技能附件 → 告知模型读取并遵循该技能的文本块。"""
    skill_id = str(item.get("skill") or "").strip()
    if not skill_id:
        return None
    name = str(item.get("name") or skill_id).strip()
    text = (
        f'<attached_skill id="{_xml_escape(skill_id)}" name="{_xml_escape(name)}">\n'
        f"The user attached the skill \"{name}\" (`{skill_id}`) to this message. "
        f"Call the skill tool with action='read' and skill_id='{skill_id}', "
        "then follow the skill's instructions.\n"
        "</attached_skill>"
    )
    block = {
        "type": "text",
        "id": f"att_{secrets.token_hex(4)}",
        "text": text,
        "_meta": {"attachment": {"skill": skill_id, "name": name}},
    }
    att_meta = {"skill": skill_id, "name": name, "source": item.get("source") or default_source}
    return block, att_meta


def attachment_messages(items: list[dict] | None, *, source: str = "upload") -> list[dict]:
    """把附件条目转成独立 user 消息（按 path / skill 去重，保持输入顺序）。

    items: 文件附件 ``{"path", "selection", "media_type", "source"}``；
    技能附件 ``{"skill", "name", "source"}``。
    返回 ``{"role": "user", "content": [...], "_meta": {...}}`` 消息列表。
    """
    messages: list[dict] = []
    seen: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("skill"):
            skill_id = str(item.get("skill") or "").strip()
            key = f"skill:{skill_id}"
            if not skill_id or key in seen:
                continue
            built = _skill_block(item, source)
            if built is None:
                continue
            seen.add(key)
            block, att_meta = built
            messages.append({
                "role": "user",
                "content": [block],
                "_meta": {"attachment": att_meta, "separate": True},
            })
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
