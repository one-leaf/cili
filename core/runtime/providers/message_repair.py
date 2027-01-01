"""消息修复：tool_use / tool_result 配对修复（不是压缩）。

正常修复环节在每轮 LLM 调用前执行：悬挂 tool_use 由
``ConversationStore.pad_dangling_tool_results`` 补占位；本模块把孤立 tool_result、
缺失结果的 tool_use 及其同批兄弟结果整批标记 ``valid=False``，保证消息序列满足
API 的配对要求。修复不缩减上下文，不写入「关于会话」压缩时间线。
"""

from __future__ import annotations

from typing import Callable


def repair_tool_pairs(
    messages: list[dict],
    *,
    on_invalidate: Callable[[dict], None] | None = None,
) -> int:
    """修复 tool_use / tool_result 配对（不是压缩：不缩减内容，只保证 API 合法）。

    扫描所有有效消息：孤立 tool_result（无对应 tool_use）、缺失结果的 tool_use
    及其同批兄弟结果整批标记 _meta.valid=False，避免请求 400。修复依赖前序
    压缩/失效已标记的消息（跨轮生效）。

    旧错误结果对不再例行清理：错误文本本身只有几百 token，清理会改写旧消息、
    打断 prompt cache，收益远小于缓存损失。

    Args:
        messages: 消息列表（会被原地修改）
        on_invalidate: 可选回调，每标记一条消息失效后以该消息调用（新格式
            用于把消息 id 记入 state.json.context.invalidated_ids）

    Returns:
        标记失效的消息数
    """
    return _enforce_tool_pairing(messages, on_invalidate=on_invalidate)


def _invalidate(msg: dict, on_invalidate: Callable[[dict], None] | None = None) -> bool:
    if msg.get("_meta", {}).get("valid") is False:
        return False
    msg.setdefault("_meta", {})["valid"] = False
    if on_invalidate is not None:
        try:
            on_invalidate(msg)
        except Exception:  # noqa: BLE001 —— 记录失效 id 失败不影响修复本身
            pass
    return True


def _enforce_tool_pairing(
    messages: list[dict],
    *,
    on_invalidate: Callable[[dict], None] | None = None,
) -> int:
    """保证 tool_use / tool_result 成对：孤立结果、缺失结果的 tool_use 整批失效。

    Anthropic 要求每个 tool_result 都能在前一条 assistant 消息找到 tool_use；
    多工具批量调用被部分失效时，必须整批剔除，否则请求会 400。
    """
    fixed = 0
    for _ in range(3):
        changed = 0
        valid_assistant: dict[int, set[str]] = {}
        valid_ids: set[str] = set()
        for i, msg in enumerate(messages):
            if msg.get("_meta", {}).get("valid") is False:
                continue
            if msg.get("role") != "assistant":
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            ids = {
                block.get("id")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("id")
            }
            if ids:
                valid_assistant[i] = ids
                valid_ids |= ids

        valid_results: dict[int, set[str]] = {}
        for i, msg in enumerate(messages):
            if msg.get("_meta", {}).get("valid") is False:
                continue
            if msg.get("role") != "user":
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            ids = {
                block.get("tool_use_id")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "tool_result"
                and block.get("tool_use_id")
            }
            if not ids:
                continue
            if ids - valid_ids:
                if _invalidate(msg, on_invalidate):
                    changed += 1
                continue
            valid_results[i] = ids

        if changed:
            fixed += changed
            continue

        covered: set[str] = set()
        for ids in valid_results.values():
            covered |= ids
        for idx, ids in valid_assistant.items():
            if ids <= covered:
                continue
            if _invalidate(messages[idx], on_invalidate):
                changed += 1
            for result_idx, result_ids in valid_results.items():
                if result_ids & ids:
                    if _invalidate(messages[result_idx], on_invalidate):
                        changed += 1
        fixed += changed
        if not changed:
            break
    return fixed


