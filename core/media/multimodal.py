"""把入站媒体组装成 ``runner.run(user_input=...)`` 的入参（接口无关）。

关闭顶层用户图片块：图片/文件只经 ``build_attachment_messages`` 各成独立
user 附件消息（落 ``uploads/`` 的工作区相对路径），模型 ``read`` 后得到
``tool_result`` 图片块。本模块只处理正文文本与语音转写：

- 位图 / SVG / 文件 → 不产生顶层图片块，由附件消息承载（模型可 ``read``）
- 语音转写 → 拼进正文
- 返回值始终是 ``str``（纯附件回合返回空串，不写空 user 消息）
"""

from __future__ import annotations

import logging
from typing import Any

from core.attachment_context import attachment_messages

from .media_fetch import InboundMedia

logger = logging.getLogger(__name__)


def build_user_input(
    content: str,
    media_items: list[InboundMedia],
    runner,
) -> Any:
    """构造 ``runner.run(user_input=...)`` 的入参：正文 + 语音转写（字符串）。"""
    if not media_items:
        return content

    text_parts = [content] if content else []
    for item in media_items:
        if item.kind == "voice":
            if item.transcript:
                text_parts.append(f"[语音转写] {item.transcript}")
            else:
                # 未转写的语音：语音不进附件消息，正文里保留文件引用，避免整轮为空
                text_parts.append(f"[附件] {item.rel_path or item.path}")
    return "\n".join(p for p in text_parts if p).strip()


def build_attachment_messages(media_items: list[InboundMedia]) -> list[dict]:
    """入站文件 / 图片 → 独立 user attachment 消息（语音转写留在正文）。"""
    items = [
        {
            "path": item.rel_path or item.path,
            "media_type": item.content_type,
            "source": "upload",
        }
        for item in media_items
        if item.kind != "voice" and (item.rel_path or item.path)
    ]
    return attachment_messages(items)
