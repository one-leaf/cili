"""上下文压缩：全量摘要重建与 cache-aware 摘要请求。

原实现是 ``TurnExecutor._perform_full_compact`` / ``_summarize_messages`` 与
类属性 ``_SUMMARY_INSTRUCTION_TEMPLATE``（P2 第 3 步，主体约 370 行）。

**拆分边界**：搬走压缩的「重建」与「摘要请求」两段；留下触发与度量
（``_check_and_compress`` / ``_enforce_context_pressure`` / ``_measure_context``）。
后者每次都要 ``build_projected_messages`` 再量一次，是控制流；前者是一次性
「算出一份新消息列表」，属可替换的过程。

函数签名统一为 ``(runner, executor, ...)``：``executor`` 提供投影与消息序列化
（``build_projected_messages`` / ``_messages_to_api`` / ``_prepare_messages_for_llm``），
避免把消息管线再复制一份。
"""

from __future__ import annotations

import copy
import logging
import time

from core.compression import count_tokens_approx
from core.kernel.turn_context import as_turn_context
from core.llm import Message, TextBlock, ToolResultBlock
from core.time_utils import now_str
from core.turn.handoff import build_handoff_document
from core.usage import format_usage_summary

logger = logging.getLogger(__name__)

SUMMARY_INSTRUCTION_TEMPLATE = """请总结以上旧区间的内容（摘要只覆盖这段旧区间，更新的消息会在摘要之后出现）。
按以下结构用中文总结，每节用简短条目（无内容写"无"）。不要调用任何工具，只输出总结文本。
总结正文建议 1200–2500 字；材料不足时宁可写"无"，不要省略关键决策与证据。

## 用户原始请求（按时间顺序，尽量保留原话）
（用户最初和后续提出的请求；首条用户请求也在旧区间内，必须保留原话，不要只写概括）

## 当前目标
（用户的主要需求和期望结果）

## 成功标准
（怎样算完成）

## 用户约束 / 偏好
（用户明确提出的要求、风格偏好、禁止事项等）

## 已确认上下文
（已确定的事实、关键信息）

## 已完成工作
（已完成的关键操作和结论）

## 当前状态
（当前在做什么，卡在哪里）

## 不要重复的尝试
（尝试过但失败的方法，避免再次踩坑）

## 被推翻的结论
（曾经认定为 X、后经证据表明为 Y 的判断；写清推翻依据。无内容写"无"）

## 验证状态
- 已验证：（已运行的命令/测试及结果）
- 未验证：（计划但尚未执行的检查）

## 关键上下文
（相关文件、工具、链接、已做决策等；凡已落盘的产物必须写明路径）

## 未决问题
（待解决的疑问或分歧）

## 下一步
（接下来应做的具体动作，按顺序列出）"""

def _resolve_compact_split(
    runner, executor, valid_messages: list[dict], split_idx: int | None,
    keep_user_messages: int, keep_tokens: int | None,
) -> int:
    """确定并规范切分点（保持连续 user 合并边界对齐）。"""
    if split_idx is None:
        if keep_user_messages <= 0:
            split_idx = len(valid_messages)
        else:
            # 显式 keep_tokens=0 表示「不按 token 预算」，退回 keep_user_messages
            # 切分；只有未传（None）时才用模型上下文比例推导预算。
            budget = executor._compact_keep_tokens() if keep_tokens is None else keep_tokens
            split_idx = 0
            if budget > 0:
                split_idx = runner.find_split_by_token_budget(valid_messages, budget)
            if split_idx <= 0:
                split_idx = runner.find_split_by_user_messages(
                    valid_messages, keep_user_messages
                )
            if split_idx <= 0:
                # 找不到真实 user：按全量摘要处理，不再抛 Not enough messages
                split_idx = len(valid_messages)
    split_idx = max(0, min(int(split_idx), len(valid_messages)))
    # 连续 user 消息在 wire 上会合并；切在合并边界前会让摘要前缀与主请求不一致
    while (
        0 < split_idx < len(valid_messages)
        and valid_messages[split_idx - 1].get("role") == "user"
        and valid_messages[split_idx].get("role") == "user"
    ):
        split_idx += 1
    return split_idx


def _extract_compact_prefix(runner, valid_messages: list[dict]):
    """提取首条 user 的 baseline / 项目指令前缀，返回 (prefix_blocks, user_layer, injected)。"""
    prefix_blocks: list[dict] = []
    overlay_blocks = runner.overlay_blocks
    first = valid_messages[0] if valid_messages else {}
    first_meta = first.get("_meta") or {}
    first_content = first.get("content")
    injected = first_meta.get("injected_blocks") or []
    user_layer = first_meta.get("user_layer_blocks") or []
    if overlay_blocks is not None:
        prefix_blocks = [copy.deepcopy(block) for block in overlay_blocks]
        user_layer = list(runner.overlay_user_layer)
        injected = []
    elif first.get("role") == "user" and isinstance(first_content, list):
        prefix_blocks = [
            copy.deepcopy(first_content[i])
            for i in injected
            if isinstance(i, int) and not isinstance(i, bool)
            and 0 <= i < len(first_content)
        ]
    user_layer = [
        i for i in user_layer
        if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(prefix_blocks)
    ]
    return prefix_blocks, user_layer, injected


def _prepare_old_messages(
    valid_messages: list[dict], split_idx: int, injected: list
) -> list[dict]:
    """深拷贝待摘要旧区间，并去掉首条消息里的注入前缀块。"""
    old_messages = copy.deepcopy(valid_messages[:split_idx])
    if old_messages and isinstance(old_messages[0].get("content"), list) and injected:
        content = old_messages[0]["content"]
        for i in sorted(
            (i for i in injected if isinstance(i, int) and 0 <= i < len(content)),
            reverse=True,
        ):
            del content[i]
        if not content:
            old_messages.pop(0)
    return old_messages


def _invalidate_compact_range(
    runner, all_messages: list[dict], valid_messages: list[dict], split_idx: int
) -> int:
    """把切分点之前的消息标为 valid=False（pinned 消息永久保留），返回失效条数。"""
    # Mark messages before split as invalid (using _meta.valid).
    # 用游标在 all_messages 中按有效视图索引对齐后标记（跳过谓词共用）；
    # pinned 消息永不标记失效（任务/检查提示等核心锚点）。
    pinned_positions = {
        pos for pos, msg in enumerate(valid_messages[:split_idx])
        if msg.get("_meta", {}).get("pinned")
    }
    invalidated_count = max(0, split_idx - len(pinned_positions))
    cursor = 0
    for msg in all_messages:
        if cursor >= split_idx:
            break
        if not runner.is_message_in_context(msg):
            continue
        if cursor not in pinned_positions:
            if "_meta" not in msg:
                msg["_meta"] = {}
            msg["_meta"]["valid"] = False
        cursor += 1
    return invalidated_count


def _insert_summary_message(
    runner, prefix_blocks: list[dict], user_layer: list, summary: str
) -> dict:
    """把摘要作为 user 角色上下文置顶插入，返回摘要消息。"""
    # 摘要作为 user 角色上下文置顶（不伪造 assistant，避免 thinking 块回传 400）：
    # baseline / 项目指令前缀保留在最前，摘要文本是最后一个 block。
    summary_index = len(prefix_blocks)
    summary_blocks = prefix_blocks + [
        {"type": "text", "text": "[Previous conversation summary]\n\n" + summary},
    ]
    runner.insert_message(
        0, "user", summary_blocks,
        meta={
            "summary": True,
            "persist_history": True,
            "injected_blocks": list(range(len(prefix_blocks))),
            "user_layer_blocks": user_layer,
            "real_input_block": summary_index,
            "summary_block": summary_index,
        },
    )
    return runner.messages[0]


def _attach_compaction_meta(
    summary_msg: dict, session, valid_messages: list[dict], split_idx: int,
    total_tokens: int, new_tokens: int, invalidated_count: int,
    reason: str, keep_user_messages: int,
) -> None:
    """写入摘要消息的 compaction 元数据与会话时间戳。"""
    compaction_meta = {
        "layer": 2,
        "before_tokens": total_tokens,
        "after_tokens": new_tokens,
        "invalidated": invalidated_count,
        "reason": reason or "threshold",
        "keep_user_messages": keep_user_messages,
        "first_invalid_seq": (valid_messages[0].get("_meta") or {}).get("seq"),
        "kept_from_seq": (
            (valid_messages[split_idx].get("_meta") or {}).get("seq")
            if split_idx < len(valid_messages) else None
        ),
    }
    try:
        if isinstance(summary_msg, dict) and (summary_msg.get("_meta") or {}).get("summary"):
            summary_msg.setdefault("_meta", {})["compaction"] = compaction_meta
    except Exception as exc:  # noqa: BLE001
        logger.warning("[上下文] 记录完整压缩元数据失败: %s", exc)

    # 报告据此判断 last_server_usage 是否早于压缩（stale）
    if session is not None:
        session.metadata["last_compact_at"] = now_str()


def perform_full_compact(
    runner,
    executor,
    keep_user_messages: int,
    *,
    next_steps: str | None = None,
    reason: str = "",
    split_idx: int | None = None,
    keep_tokens: int | None = None,
    instruction: str | None = None,
) -> tuple[int, int]:
    """Full auto compact：按新会话重建，摘要排最前，保留尾部。

    不保留原首条 user：摘要消息追加进 jsonl（新 seq），在 index commits 中
    排到最前；原消息只标记 ``valid=False``，jsonl 行保留给 UI 历史。
    摘要内容 = 首条 user 的 baseline / 项目指令前缀 + 模型摘要文本。

    ``split_idx`` 可显式指定切分点（相对有效视图）；摘要复用主对话的
    system+tools+messages prefix，末尾追加摘要指令（cache prefix 共享）。
    """
    runner = as_turn_context(runner)
    all_messages = runner.messages
    total_tokens = (
        runner.count_messages_tokens(executor.build_projected_messages())
        + executor._prompt_overhead_tokens()
    )

    # 切分必须基于与下面「按 is_message_in_context 游标标记」一致的原消息列表：
    # 用请求视图（overlay 多一条虚拟环境 / turn 投影少几条）会让下标错位，
    # 误标最后一条真实 user 或漏标 tool_result 的配对 tool_use。
    valid_messages = runner.get_valid_messages(strip_meta=False)
    split_idx = _resolve_compact_split(
        runner, executor, valid_messages, split_idx,
        keep_user_messages, keep_tokens,
    )
    if split_idx <= 0:
        return total_tokens, total_tokens

    # 首条 user 的 baseline / 项目指令前缀：重建时保留，不参与摘要。
    # 旧会话 baseline 不在消息里（只读 overlay），直接取 overlay 块。
    prefix_blocks, user_layer, injected = _extract_compact_prefix(
        runner, valid_messages
    )

    # Summarize old messages FIRST — only invalidate them after the summary
    # succeeds. Invalidating before summarizing would permanently hide the
    # old history if the summary LLM call fails.
    old_messages = _prepare_old_messages(valid_messages, split_idx, injected)
    if not old_messages:
        # Nothing to summarize
        return total_tokens, total_tokens

    # Cache-aware 摘要：复用主对话 prefix 共享缓存
    if instruction is None:
        instruction = (
            build_handoff_document(next_steps, reason)
            if next_steps
            else None
        )
    summary = runner.summarize_messages(
        split_idx=split_idx,
        instruction=instruction,
        messages_snapshot=old_messages,
        image_state=executor._summary_image_state(),
    )
    if summary.startswith("(摘要生成失败") or summary.startswith("（摘要生成失败"):
        logger.error("摘要生成失败，跳过压缩: %s", getattr(executor, "_last_summary_error", ""))
        return total_tokens, total_tokens
    if not summary.strip():
        logger.warning("[上下文] 摘要为空，跳过压缩")
        return total_tokens, total_tokens

    old_tokens = runner.count_messages_tokens(old_messages)
    # 与 count_messages_tokens 同口径（CJK 2.5 字符/token）；用字节/4 会把
    # 中文摘要系统性高估约 1.75 倍，导致「摘要未缩小」误判而跳过压缩。
    summary_tokens = count_tokens_approx(summary)
    if summary_tokens >= old_tokens:
        logger.warning(
            "[上下文] 摘要未缩小旧区间（%s >= %s），跳过压缩",
            summary_tokens, old_tokens,
        )
        return total_tokens, total_tokens

    session = runner.session
    if session is not None:
        # 压缩前备份完整历史；旧会话在这里回填 initial_preview
        session.backup_history()
        if not session.metadata.get("initial_preview"):
            from core.session.session import first_real_user_text
            preview = first_real_user_text(all_messages)
            if preview:
                session.metadata["initial_preview"] = preview

    invalidated_count = _invalidate_compact_range(
        runner, all_messages, valid_messages, split_idx
    )
    summary_msg = _insert_summary_message(
        runner, prefix_blocks, user_layer, summary
    )

    from core.prompt import dynamic_context
    dynamic_context.refresh_after_compact(runner.host)
    runner.invalidate_message_cache()
    runner.last_usage_anchor = None
    runner.pending_usage_anchor = None

    new_tokens = (
        runner.count_messages_tokens(executor.build_projected_messages())
        + executor._prompt_overhead_tokens()
    )
    _attach_compaction_meta(
        summary_msg, session, valid_messages, split_idx,
        total_tokens, new_tokens, invalidated_count, reason, keep_user_messages,
    )

    logger.info(f"[Full Compact] 完成: {total_tokens:,} → {new_tokens:,} tokens")
    return total_tokens, new_tokens



def summarize_messages(
    runner,
    executor,
    split_idx: int = 0,
    *,
    instruction: str | None = None,
    pending_tool_use_id: str = "",
    system_prompt: str | list[str] | None = None,
    messages_snapshot: list[dict] | None = None,
    image_state: dict | None = None,
) -> str:
    """Cache-aware 摘要：复用主对话的 system+tools+messages prefix 共享缓存。

    ``instruction`` 为空时用压缩模板；handoff 传入已填充的指令（不再次 format）。
    ``pending_tool_use_id`` 非空时闭合快照里的当前 tool_use，不污染原消息。
    ``messages_snapshot`` 非空时只序列化该区间（全压缩 fork 旧区间用），
    ``image_state`` 复用上一请求的 (turn_id, demoted_paths, retired_ids) 快照。
    """
    runner = as_turn_context(runner)
    executor._last_summary_error = ""
    if messages_snapshot is not None:
        snapshot = copy.deepcopy(messages_snapshot)
        state = image_state or {}
        api_messages = executor._messages_to_api(
            snapshot,
            resolve_results=True,
            force_reference=False,
            image_turn_id=state.get("turn_id"),
            demoted_paths=state.get("demoted_paths"),
            retired_ids=state.get("retired_ids"),
            latch_budget=False,
        )
        text = instruction or SUMMARY_INSTRUCTION_TEMPLATE.format(
            split_idx=split_idx
        )
        api_messages.append(Message(role="user", content=text))
    elif pending_tool_use_id:
        api_messages = executor._prepare_messages_for_llm(
            pad_dangling=False, force_reference=True
        )
        executor.pad_dangling_in_messages(
            api_messages, exclude_ids={pending_tool_use_id}
        )
        text = instruction or SUMMARY_INSTRUCTION_TEMPLATE.format(
            split_idx=split_idx
        )
        api_messages.append(Message(role="user", content=[
            ToolResultBlock(
                tool_use_id=pending_tool_use_id,
                content="[handoff: 正在生成交接文档]",
                is_error=False,
            ),
            TextBlock(text=text),
        ]))
    else:
        api_messages = executor._prepare_messages_for_llm(
            pad_dangling=True, force_reference=True
        )
        text = instruction or SUMMARY_INSTRUCTION_TEMPLATE.format(
            split_idx=split_idx
        )
        api_messages.append(Message(role="user", content=text))

    last_prefix = executor._current_last_prefix()
    if system_prompt is None:
        system_prompt = last_prefix.get("system") or runner.build_system_prompt()
    tools = last_prefix.get("tools") or runner.tool_schemas

    try:
        call_start = time.monotonic()
        response = runner.client.chat(
            messages=api_messages,
            system=system_prompt,
            tools=tools,
            session_id=runner.master_session_id,
        )

        # Track usage
        if response.usage:
            runner.update_usage(
                input_tokens=response.usage.input_tokens,
                output_tokens=response.usage.output_tokens,
                api_calls=1,
                cache_read_tokens=response.usage.cache_read_tokens,
                cache_creation_tokens=response.usage.cache_write_tokens,
                duration=time.monotonic() - call_start,
                model=response.model,
                kind="compact",
            )
            logger.info(
                "[上下文] cache-aware 摘要: %s",
                format_usage_summary(
                    response.usage.to_dict(),
                    getattr(runner.model, "protocol", "") or "",
                ),
            )

        text = response.get_text() or ""
        stop_reason = str(getattr(response, "stop_reason", "") or "")
        if stop_reason in ("length", "max_tokens"):
            executor._last_summary_error = f"stop_reason={stop_reason}"
            logger.error("[上下文] 摘要被截断: %s", stop_reason)
            return "（摘要生成失败，请查看完整历史）"
        if not text.strip():
            executor._last_summary_error = "empty_summary"
            logger.error("[上下文] 摘要为空（可能只有 tool_use）")
            return "（摘要生成失败，请查看完整历史）"
        return text
    except Exception:
        executor._last_summary_error = "exception"
        logger.error("[上下文] 摘要生成失败")
        return "（摘要生成失败，请查看完整历史）"


