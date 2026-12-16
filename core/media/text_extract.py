"""从消息 content（字符串或 block 列表）提取纯文本的唯一实现。"""

from __future__ import annotations

from typing import Any


def message_text(
    content: Any,
    *,
    first: bool = False,
    image_placeholder: str | None = None,
    strip: bool = True,
) -> str:
    """拼接文本块（可含裸字符串块）。

    - ``first``：只取第一个非空文本块（会话预览等场景）
    - ``image_placeholder``：图片块替换为该占位文本（时间线等展示场景）
    - ``strip``：是否去除首尾空白（调用方需要保留原格式时传 False）
    """
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
                continue
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text":
                value = str(block.get("text") or "")
                if value:
                    parts.append(value)
                    if first:
                        break
            elif btype == "image" and image_placeholder:
                parts.append(image_placeholder)
        text = "\n".join(parts)
    else:
        text = str(content or "")
    return text.strip() if strip else text


def real_user_text(msg: dict, *, join_all: bool = False) -> str:
    """取一条消息里真正的用户输入文本。

    ``messages[0]``（首条 user 消息）可能包含记忆/接口 baseline、项目指令等注入
    block：优先读消息级 ``_meta.real_input_block``（block 下标）；没有时按
    “下标不在 ``injected_blocks`` / ``user_layer_blocks`` / ``summary_block`` 里的
    第一个非空 text block”计算（正文在附件/提及之前）。其它 user 消息沿用旧语义
    （第一个非空 text block）。

    ``join_all=True`` 时改为拼接全部非注入 text block（合并队列等多段正文的
    场景用，与旧 ``message_text`` 的整段语义一致）。
    摘要消息（``_meta.summary``）返回空串。原样返回文本，由调用方决定 strip/截断。
    """
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return ""
    meta = msg.get("_meta") or {}
    if meta.get("summary"):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    hidden: set[int] = set()
    for key in ("injected_blocks", "user_layer_blocks"):
        values = meta.get(key)
        if isinstance(values, (list, tuple)):
            hidden.update(v for v in values if isinstance(v, int) and not isinstance(v, bool))
    summary_index = meta.get("summary_block")
    if isinstance(summary_index, int) and not isinstance(summary_index, bool):
        hidden.add(summary_index)

    if join_all:
        parts = []
        for i, block in enumerate(content):
            if i in hidden:
                continue
            if isinstance(block, dict) and block.get("type") == "text":
                text = str(block.get("text") or "")
                if text.strip():
                    parts.append(text)
        return "\n".join(parts)

    index = meta.get("real_input_block")
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(content):
        block = content[index]
        if isinstance(block, dict) and block.get("type") == "text":
            return str(block.get("text") or "")

    if hidden:
        for i, block in enumerate(content):
            if i in hidden:
                continue
            if isinstance(block, dict) and block.get("type") == "text":
                text = str(block.get("text") or "")
                if text.strip():
                    return text
        return ""

    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text") or "")
            if text.strip():
                return text
    return ""

