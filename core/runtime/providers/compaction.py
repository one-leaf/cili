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
import re
import time
from dataclasses import replace

from core.compression import count_tokens_approx
from core.kernel.turn_context import as_turn_context
from core.llm import (
    LLMClient,
    Message,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    create_llm_client,
)
from core.llm.thinking import resolve_level, supported_levels
from core.session import baseline
from core.time_utils import now_str
from core.turn.handoff import build_handoff_document
from core.usage import format_usage_summary
from core.ws.workspaces import get_workspace_data_dir

logger = logging.getLogger(__name__)

# 摘要请求输出预算的保留余量 / 下限（见 _summary_output_budget）
_SUMMARY_OUTPUT_RESERVE = 1024
_SUMMARY_OUTPUT_FLOOR = 1024
# 预算低于此值时收窄模板默认的 1200–2500 字符要求（见 _with_budget_hint）
_SUMMARY_SHORT_BUDGET = 2048

SUMMARY_INSTRUCTION_TEMPLATE = """CRITICAL: This is a text-only summarization task. Do NOT call any tools (no bash, read, grep, glob, or any other tool); your entire reply must be the summary document body itself. Tool calls will be rejected and will waste your only turn.

Summarize the old region above (the summary covers only this old region; newer messages will appear after the summary).
Follow the exact structure below; use short bullet items for each section (write "None" when there is no content).
Keep every `## ` section heading exactly as written below — do not translate, renumber, or rename them. The body text may be in whatever language fits the material.
The summary body should be 1200–2500 characters (when a NOTE below gives a tighter character limit, follow the NOTE); when material is insufficient, prefer "None", but do not omit key decisions and evidence.

## Original User Requests
(The user's initial and subsequent requests in chronological order; preserve the user's own words where possible — do not write only a paraphrase. The first user request is inside the old region and must be preserved verbatim.)

## Current Goal
(The main requirements and expected outcome of the task.)

## Success Criteria
(What counts as done.)

## User Constraints / Preferences
(Requirements the user explicitly stated, style preferences, prohibitions, etc.)

## Confirmed Context
(Established facts and key information.)

## Completed Work
(Key actions completed and their conclusions.)

## Current Status
(What is being done now and where work is blocked.)

## Failed Attempts to Avoid Repeating
(Approaches that were tried and failed; avoid repeating them.)

## Overturned Conclusions
(Conclusions once held as X that evidence later showed to be Y; state the evidence. Write "None" if none.)

## Verification Status
- Verified: (commands/tests actually run and their results)
- Unverified: (checks planned but not yet executed)

## Key Context
(Relevant files, tools, links, decisions made, etc.; every artifact already written to disk must include its path.)

## Open Questions
(Unresolved questions or disagreements.)

## Next Steps
(Concrete next actions, listed in order.)

Reminder: do NOT call any tools — start directly with the first `## ` heading and output the complete summary document."""

SUMMARY_SECTION_TITLES = (
    "Original User Requests",
    "Current Goal",
    "Success Criteria",
    "User Constraints",
    "Explicit User Requirements",
    "Confirmed Context",
    "Completed Work",
    "Current Status",
    "Verification Status",
    "Key Context",
    "Relevant Files",
    "Decisions Made",
    "Failed Attempts to Avoid Repeating",
    "Overturned Conclusions",
    "Open Questions",
    "Next Steps",
    "Next-Phase Tasks",
    "Reason for Handoff",
)
_SUMMARY_MIN_SECTIONS = 4
_SUMMARY_FAILURE_MARKER = "（摘要生成失败，请查看完整历史）"
# 旧中文模板标题的容错别名：模型把章节名译成中文时仍算同一节
_SUMMARY_TITLE_ALIASES = {
    "用户原始请求": "Original User Requests",
    "当前目标": "Current Goal",
    "成功标准": "Success Criteria",
    "用户约束": "User Constraints",
    "已确认上下文": "Confirmed Context",
    "已完成工作": "Completed Work",
    "当前状态": "Current Status",
    "不要重复的尝试": "Failed Attempts to Avoid Repeating",
    "被推翻的结论": "Overturned Conclusions",
    "验证状态": "Verification Status",
    "关键上下文": "Key Context",
    "未决问题": "Open Questions",
    "下一步": "Next Steps",
    "下一阶段任务": "Next-Phase Tasks",
    "交接原因": "Reason for Handoff",
}


_HEADING_RE = re.compile(r"^#{2,3}\s+(.*)$")


def _normalize_heading(text: str) -> str:
    """去掉标题里的编号/强调/尾标点（`1. **Current Goal**:` → `current goal`）。"""
    heading = text.replace("**", "").strip()
    heading = re.sub(r"^\d+\s*[.)、]\s*", "", heading)
    return heading.rstrip(":：").strip().lower()


def _validate_summary(text: str) -> bool:
    """摘要文本是否具备模板结构：命中不同章节标题（不区分大小写前缀）≥4 个。

    容忍编号、加粗、`###`、尾标点等 markdown 噪声；标题仍须是模板英文标题。
    """
    matched: set[str] = set()
    for raw in str(text or "").splitlines():
        m = _HEADING_RE.match(raw.strip())
        if not m:
            continue
        heading = _normalize_heading(m.group(1))
        for title in SUMMARY_SECTION_TITLES:
            if heading.startswith(title.lower()):
                matched.add(title)
                break
        else:
            for alias, canonical in _SUMMARY_TITLE_ALIASES.items():
                if heading.startswith(alias):
                    matched.add(canonical)
                    break
    return len(matched) >= _SUMMARY_MIN_SECTIONS


def _has_tool_use(resp) -> bool:
    """响应中是否包含工具调用块。"""
    for block in getattr(resp, "content", None) or []:
        if isinstance(block, ToolCallBlock):
            return True
        if isinstance(block, dict) and block.get("type") in ("tool_call", "tool_use"):
            return True
        if getattr(block, "type", "") in ("tool_call", "tool_use"):
            return True
    return False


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
    split_idx = _align_split(valid_messages, split_idx)
    if 0 < split_idx and not _has_substantive_messages(
        baseline.filter_legacy_messages(valid_messages[:split_idx])
    ):
        advanced = _advance_split_past_tool_round(valid_messages, split_idx)
        if split_idx < advanced and _has_substantive_messages(
            baseline.filter_legacy_messages(valid_messages[:advanced])
        ):
            logger.info(
                "[上下文] 旧区间仅含摘要/固定消息，切分前移过工具轮: split %s → %s",
                split_idx, advanced,
            )
            split_idx = advanced
    return split_idx


# 合成消息标记（非用户真实内容，也不算可摘要的实质内容）
_NON_SUBSTANTIVE_META = (
    "summary", "pinned", "dynamic_context", "time_context", "agent_wrapup",
    "context_warning", "loop_warning", "budget", "error_notice",
    "background_notification", "mode_change", "approval_change", "todo_stale",
)


def _is_substantive_message(msg: dict) -> bool:
    """是否是可摘要的实质内容（排除摘要/固定消息/系统事件/合成注入）。"""
    if msg.get("role") == "system":
        return False
    meta = msg.get("_meta") or {}
    return not any(meta.get(key) for key in _NON_SUBSTANTIVE_META)


def _has_substantive_messages(messages: list[dict]) -> bool:
    """切片中是否存在摘要/固定消息之外的可摘要内容。"""
    return any(_is_substantive_message(msg) for msg in messages)


def _is_tool_use_message(msg: dict) -> bool:
    content = msg.get("content")
    return (
        msg.get("role") == "assistant"
        and isinstance(content, list)
        and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)
    )


def _is_tool_result_message(msg: dict) -> bool:
    content = msg.get("content")
    return (
        msg.get("role") == "user"
        and isinstance(content, list)
        and bool(content)
        and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    )


def _advance_split_past_tool_round(valid_messages: list[dict], split_idx: int) -> int:
    """旧区间只剩摘要/固定消息时，把切分点前移跳过紧随的合成消息与一整轮工具调用。

    只跳过 tool_use/tool_result 与合成消息，遇到真实 user/assistant 内容即停；
    不能把紧跟 tool_result 的真实 user 消息也吞进旧区间（它属于要保留的尾部）。
    返回 ``len(valid_messages)`` 表示旧区间可覆盖全量（尾部只剩工具轮）。
    """
    from core.session_runner_runtime.conversation import ConversationStore

    n = len(valid_messages)
    idx = max(0, min(int(split_idx), n))
    while idx < n and (
        not _is_substantive_message(valid_messages[idx])
        or _is_tool_use_message(valid_messages[idx])
        or _is_tool_result_message(valid_messages[idx])
    ):
        idx += 1
    if idx >= n:
        return n
    return ConversationStore.adjust_split_for_tool_rounds(valid_messages, idx)


def _align_split(valid_messages: list[dict], split_idx: int) -> int:
    """对齐切分点：不拆开 tool_use/tool_result 轮次，不落在连续 user 合并边界前。

    摘要快照分支不做悬挂 tool_use 补全，切在 assistant(tool_use) 与它的
    tool_result 之间会把无回应的 tool_use 发给 API（400）；连续 user 在 wire
    上会合并，切在合并边界前会让摘要前缀与主请求不一致。
    """
    from core.session_runner_runtime.conversation import ConversationStore

    split_idx = ConversationStore.adjust_split_for_tool_rounds(valid_messages, split_idx)
    while (
        0 < split_idx < len(valid_messages)
        and valid_messages[split_idx - 1].get("role") == "user"
        and valid_messages[split_idx].get("role") == "user"
    ):
        split_idx += 1
    return split_idx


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


def _insert_summary_message(runner, summary: str) -> dict:
    """把摘要作为普通 user 消息置顶插入，返回摘要消息（旧格式兼容路径）。"""
    # 摘要作为 user 角色上下文置顶（不伪造 assistant，避免 thinking 块回传 400）；
    # 基线内容（system/user_blocks）由 baseline.jsonl + 请求视图注入，不再写进消息。
    runner.insert_message(
        0, "user", "[Previous conversation summary]\n\n" + summary,
        meta={"summary": True, "persist_history": True},
    )
    return runner.messages[0]


def _make_new_summary_message(summary: str) -> dict:
    """新格式摘要消息：普通自描述行，追加在 messages.jsonl 末尾（seq 落盘时分配）。"""
    from core.session.session import generate_short_id

    return {
        "role": "user",
        "content": "[Previous conversation summary]\n\n" + summary,
        "_meta": {
            "id": generate_short_id(),
            "created_at": now_str(),
            "summary": True,
            "persist_history": True,
        },
    }


def _collect_new_kept_messages(
    runner, all_messages: list[dict], valid_messages: list[dict], split_idx: int,
) -> tuple[list[dict], list[str], int]:
    """新格式 L2：收集压缩后仍在上下文的原消息（pinned 旧锚点在前 + 保留尾巴）。

    返回 (kept_messages, kept_ids, invalidated_count)。与旧路径的游标口径一致：
    ``valid_messages`` 是 ``all_messages`` 中满足 ``is_message_in_context`` 的子序列。
    """
    from core.session.session import generate_short_id

    pinned_positions = {
        pos for pos, msg in enumerate(valid_messages[:split_idx])
        if (msg.get("_meta") or {}).get("pinned")
    }
    kept_msgs: list[dict] = []
    cursor = 0
    pinned_count = 0
    for msg in all_messages:
        if not isinstance(msg, dict):
            continue
        if not runner.is_message_in_context(msg):
            continue
        meta = msg.setdefault("_meta", {})
        if not isinstance(meta.get("id"), str) or not meta.get("id"):
            meta["id"] = generate_short_id()
        if cursor < split_idx:
            if cursor in pinned_positions:
                kept_msgs.append(msg)
                pinned_count += 1
        else:
            kept_msgs.append(msg)
        cursor += 1
    invalidated_count = max(0, split_idx - pinned_count)
    kept_ids = [
        str((msg.get("_meta") or {}).get("id"))
        for msg in kept_msgs
        if isinstance((msg.get("_meta") or {}).get("id"), str)
    ]
    return kept_msgs, kept_ids, invalidated_count


def _attach_compaction_meta(
    summary_msg: dict, session, valid_messages: list[dict], split_idx: int,
    total_tokens: int, new_tokens: int, invalidated_count: int,
    reason: str, keep_user_messages: int,
) -> dict:
    """写入摘要消息的 compaction 元数据并返回该元数据（供 checkpoint 共用）。"""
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

    # 旧格式兼容：报告据此判断 last_server_usage 是否早于压缩（stale）；
    # 新格式 last_compact_at 由最新 compaction checkpoint 推导，不写 metadata。
    if session is not None and getattr(session, "_new_format", False) is not True:
        session.metadata["last_compact_at"] = now_str()
    return compaction_meta


def _overhead_tokens(executor, record) -> int:
    """调用 executor._prompt_overhead_tokens(record)，兼容零参测试替身。"""
    try:
        return executor._prompt_overhead_tokens(record)
    except TypeError:
        return executor._prompt_overhead_tokens()


def _summary_output_budget(
    runner, executor, valid_messages: list[dict], split_idx: int,
    record: dict | None, total_tokens: int, instruction: str | None = None,
) -> int | None:
    """摘要请求的输出上限：输入 + 输出不得超过工作预算。

    100% 强制压缩时摘要请求自身已接近窗口，不设上限会让输出被窗口截断
    （stop_reason=length → 摘要失败）。摘要请求输入 = 完整请求 − 保留尾巴 −
    user_blocks + 摘要指令；完整请求取 usage 锚点口径（与压力检查同口径），
    尾巴解析外置工具结果后按实际发送内容计。返回 None 表示窗口未知，
    由客户端用模型默认上限。
    """
    runner = as_turn_context(runner)
    model = getattr(runner, "model", None)
    max_ctx = int(getattr(model, "max_context_tokens", 0) or 0)
    if max_ctx <= 0:
        return None
    max_out = int(getattr(model, "max_output_tokens", 0) or 0)
    try:
        full = int(executor._measure_context(executor.build_projected_messages(), record))
    except Exception:  # noqa: BLE001 —— 估算失败退回本地 total
        full = int(total_tokens)
    tail_msgs = valid_messages[split_idx:]
    try:
        resolved = executor._resolve_tool_results(copy.deepcopy(tail_msgs))
        tail = int(runner.count_messages_tokens(resolved))
    except Exception:  # noqa: BLE001 —— 测试替身缺能力时退回原始估算
        try:
            tail = int(runner.count_messages_tokens(tail_msgs))
        except Exception:  # noqa: BLE001
            tail = 0
    blocks = 0
    if record:
        try:
            blocks = int(baseline.overhead_breakdown(record["state"])["baseline_context_tokens"])
        except Exception:  # noqa: BLE001
            blocks = 0
    instruction_tokens = count_tokens_approx(instruction) if instruction else 0
    est_input = max(0, full - tail - blocks) + instruction_tokens
    budget = max_ctx - est_input - _SUMMARY_OUTPUT_RESERVE
    floor = _SUMMARY_OUTPUT_FLOOR
    if max_out > 0:
        budget = min(budget, max_out)
        floor = min(floor, max_out)
    return max(floor, budget)


def _with_budget_hint(instruction: str, budget: int | None) -> str:
    """输出预算偏小时追加篇幅约束，避免默认字数上限超出 max_tokens 被截断。"""
    if budget is None or budget >= _SUMMARY_SHORT_BUDGET:
        return instruction
    # 保守按 1 token ≈ 1 字符估算（中文正文接近这个比例，英文能容纳更多），
    # 预扣模板结构/标题/标点占用的 token
    max_chars = max(300, budget - 400)
    return (
        f"{instruction}\n\nNOTE: the output budget for this summary is about {budget} tokens "
        f"(anything beyond it will be truncated). Keep the document body within {max_chars} "
        "characters and retain only the most critical information."
    )


def _build_summary_client(runner):
    """摘要请求的客户端：思考降到最低开启档位，失败返回 None 退回主客户端。

    不能把思考关掉（reasoning=off）：关闭思考时适配器会丢弃全部历史 thinking 块，
    摘要请求的消息前缀从第一条 assistant 起就与主请求分叉，prompt cache 只剩
    system+tools。降到最低非 off 档位既保留历史 thinking 块（与主请求前缀一致，
    是后续缓存复用的前提），又尽量少生成思考 token。
    仅当主客户端是按当前模型配置构造的 LLMClient、且主请求当前档位高于该最低
    档位时才重建；测试替身 / 自定义客户端、模型不是可替换 dataclass、主请求
    已关闭思考或本就处于最低档位时返回 None（沿用主客户端）。
    """
    model = getattr(runner, "model", None)
    base_client = getattr(runner, "client", None)
    if model is None or not isinstance(base_client, LLMClient):
        return None
    try:
        enabled = [lv for lv in supported_levels(model) if lv != "off"]
        if not enabled:
            return None
        lowest = enabled[0]
        current = resolve_level(model, getattr(model, "reasoning", None))
        if current == "off" or current == lowest:
            return None
        summary_model = replace(model, reasoning=lowest)
    except Exception:  # noqa: BLE001 —— 非常规模型对象（测试替身等）退回主客户端
        return None
    try:
        workspace_uuid = getattr(runner, "workspace_uuid", "") or ""
        sensitive_dir = (
            get_workspace_data_dir(workspace_uuid) if workspace_uuid else None
        )
        return create_llm_client(summary_model, sensitive_dir=sensitive_dir)
    except Exception as exc:  # noqa: BLE001 —— 构造失败退回主客户端仍可完成摘要
        logger.warning("[上下文] 构造摘要客户端失败，退回主客户端: %s", exc)
        return None


def _prefix_record(runner) -> dict | None:
    """摘要请求的基线记录：宿主基线优先，测试替身按当前 system/tools 合成。"""
    aux = getattr(runner, "baseline_for_aux", None)
    if callable(aux):
        try:
            candidate = aux()
        except Exception:  # noqa: BLE001
            candidate = None
        if baseline.is_valid_record(candidate):
            return candidate
    try:
        system = runner.build_system_prompt()
        tools = list(runner.tool_schemas or [])
        state = baseline.normalize_state(
            {"system": system, "tools": tools, "user_blocks": []}
        )
        return baseline.make_record(state, {})
    except Exception:  # noqa: BLE001
        return None


def _request_view_prefix(valid_messages: list[dict], split_idx: int) -> list[dict]:
    """旧区间按主请求同口径取前缀：对前缀本身做 turn 级投影。

    投影边界取前缀内最后一个真实 user 回合，正好是历史那次主请求结束在
    split 边界时的投影结果；若对全量消息投影，后续回合的真实 user 会把
    旧区间内本属于当时请求的 scope:"turn" 合成消息也丢掉，反而与历史缓存前缀错位。
    """
    from core.session_runner_runtime.conversation import _project_request_messages

    return _project_request_messages(valid_messages[:split_idx])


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
    record: dict | None = None,
) -> tuple[int, int]:
    """Full auto compact：按新会话重建，摘要排最前，保留尾部。

    不保留原首条 user：摘要消息追加进 jsonl（新 seq），在 index commits 中
    排到最前；原消息只标记 ``valid=False``，jsonl 行保留给 UI 历史。
    摘要消息是普通纯文本 user 消息；基线不随压缩变化。

    ``split_idx`` 可显式指定切分点（相对有效视图）；摘要复用主对话的
    system+tools+messages prefix，末尾追加摘要指令（cache prefix 共享）。
    """
    runner = as_turn_context(runner)
    all_messages = runner.messages
    total_tokens = (
        runner.count_messages_tokens(executor.build_projected_messages())
        + _overhead_tokens(executor, record)
    )

    # 切分必须基于与下面「按 is_message_in_context 游标标记」一致的原消息列表：
    # 用请求视图（虚拟注入 user_blocks / turn 投影少几条）会让下标错位，
    # 误标最后一条真实 user 或漏标 tool_result 的配对 tool_use。
    valid_messages = runner.get_valid_messages(strip_meta=False)
    split_idx = _resolve_compact_split(
        runner, executor, valid_messages, split_idx,
        keep_user_messages, keep_tokens,
    )
    if split_idx <= 0:
        return total_tokens, total_tokens

    # Summarize old messages FIRST — only invalidate them after the summary
    # succeeds. Invalidating before summarizing would permanently hide the
    # old history if the summary LLM call fails.
    # 摘要载荷取纯消息副本：旧注入块 / 旧 diff / 旧环境 system 不进摘要。
    old_messages = baseline.filter_legacy_messages(_request_view_prefix(valid_messages, split_idx))
    if not old_messages:
        # Nothing to summarize
        return total_tokens, total_tokens
    if not _has_substantive_messages(old_messages):
        logger.info("[上下文] 旧区间仅含摘要/固定消息，跳过压缩")
        return total_tokens, total_tokens

    # Cache-aware 摘要：复用主对话 prefix 共享缓存
    if instruction is None:
        instruction = (
            build_handoff_document(next_steps, reason)
            if next_steps
            else None
        )
    base_instruction = instruction or SUMMARY_INSTRUCTION_TEMPLATE.format(split_idx=split_idx)
    budget = _summary_output_budget(
        runner, executor, valid_messages, split_idx, record, total_tokens,
        instruction=base_instruction,
    )
    summary = runner.summarize_messages(
        split_idx=split_idx,
        instruction=_with_budget_hint(base_instruction, budget),
        messages_snapshot=old_messages,
        image_state=executor._summary_image_state(),
        max_tokens=budget,
    )
    summary_err = str(getattr(executor, "_last_summary_error", "") or "")
    if (
        summary.startswith("(摘要生成失败")
        or summary.startswith("（摘要生成失败")
    ) and (summary_err.startswith("stop_reason=") or summary_err == "exception"):
        # 摘要请求自身超窗/被截断（或调用异常）：旧区间减半重试一次，
        # 输入变小后窗口余量变大；仍失败再放弃。
        retry_split = _align_split(valid_messages, split_idx // 2)
        if 0 < retry_split < split_idx:
            retry_old = baseline.filter_legacy_messages(
                _request_view_prefix(valid_messages, retry_split)
            )
            if retry_old and _has_substantive_messages(retry_old):
                logger.warning(
                    "[上下文] 摘要失败（%s），缩小旧区间重试: split %s → %s",
                    summary_err, split_idx, retry_split,
                )
                retry_budget = _summary_output_budget(
                    runner, executor, valid_messages, retry_split, record, total_tokens,
                    instruction=base_instruction,
                )
                summary = runner.summarize_messages(
                    split_idx=retry_split,
                    instruction=_with_budget_hint(base_instruction, retry_budget),
                    messages_snapshot=retry_old,
                    image_state=executor._summary_image_state(),
                    max_tokens=retry_budget,
                )
                if not summary.startswith("(摘要生成失败") and not summary.startswith("（摘要生成失败"):
                    old_messages = retry_old
                    split_idx = retry_split
            else:
                logger.info("[上下文] 减半重试旧区间仅含摘要/固定消息，跳过重试")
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

    from core.session_runner_runtime.events import clear_context_warnings

    is_new_format = bool(
        session is not None and getattr(session, "_new_format", False) is True
    )
    if is_new_format:
        # 新格式：先把已有待写消息行落盘，保证摘要行是 checkpoint 时刻文件最后一行
        try:
            session.save(force=True)
        except Exception as exc:  # noqa: BLE001 —— 落盘失败仍继续压缩
            logger.warning("[上下文] 压缩前落盘失败: %s", exc)
        # 旧阶段失效 id 在本次 checkpoint 归零；压缩掉的消息不在 kept_ids 里
        session.clear_invalidated_ids()
        kept_msgs, kept_ids, invalidated_count = _collect_new_kept_messages(
            runner, all_messages, valid_messages, split_idx
        )
        summary_msg = _make_new_summary_message(summary)
        # 内存视图 = 摘要 → kept（与加载重建一致）；旧行保留在磁盘供 UI/审计
        all_messages[:] = [summary_msg, *kept_msgs]
        if hasattr(session, "_pending_seq_start"):
            session._pending_seq_start = 0
        try:
            epoch = int((session.get_context_state() or {}).get("epoch") or 0)
            session.set_context_epoch(epoch + 1)
        except Exception:  # noqa: BLE001 —— 元数据异常不影响压缩结果
            pass
        runner.invalidate_message_cache()
        # 先把旧阶段失效 id 清空再清 warning：warning 的阶段失效记入新阶段
        clear_context_warnings(runner)
        new_tokens = (
            runner.count_messages_tokens(executor.build_projected_messages())
            + _overhead_tokens(executor, record)
        )
        compaction_meta = _attach_compaction_meta(
            summary_msg, session, valid_messages, split_idx,
            total_tokens, new_tokens, invalidated_count, reason, keep_user_messages,
        )
        session.add_checkpoint(
            reason="compaction",
            summary_id=str((summary_msg.get("_meta") or {}).get("id") or ""),
            kept_ids=kept_ids,
            compaction=compaction_meta,
            reset_invalidated=False,
        )
        session.mark_dirty()
    else:
        invalidated_count = _invalidate_compact_range(
            runner, all_messages, valid_messages, split_idx
        )
        summary_msg = _insert_summary_message(runner, summary)

        runner.invalidate_message_cache()
        if session is not None:
            # 旧格式兼容：压缩周期编号 +1，并清掉保留尾巴里有效 assistant 的
            # context_usage（双保险，index 重建也不会复活）。
            try:
                session.metadata["context_usage_epoch"] = (
                    int(session.metadata.get("context_usage_epoch") or 0) + 1
                )
            except Exception:  # noqa: BLE001 —— 元数据异常不影响压缩结果
                pass
            for msg in all_messages:
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                meta = msg.get("_meta")
                if isinstance(meta, dict):
                    meta.pop("context_usage", None)
        clear_context_warnings(runner)
        new_tokens = (
            runner.count_messages_tokens(executor.build_projected_messages())
            + _overhead_tokens(executor, record)
        )
        _attach_compaction_meta(
            summary_msg, session, valid_messages, split_idx,
            total_tokens, new_tokens, invalidated_count, reason, keep_user_messages,
        )

    # 压缩成功后立即 checkpoint：失效标记/摘要置顶只存在于内存，下一次
    # checkpoint save() 可能在数十分钟后（长回合）；期间崩溃重载会丢压缩状态，
    # 未提交尾部的外置工具结果还会退化成占位符。
    if session is not None and callable(getattr(session, "save", None)):
        try:
            session.save()
        except Exception as exc:  # noqa: BLE001 —— 落盘失败不影响压缩结果
            logger.warning("[上下文] 压缩后 checkpoint 失败: %s", exc)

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
    max_tokens: int | None = None,
) -> str:
    """Cache-aware 摘要：复用主对话的 system+tools+messages prefix 共享缓存。

    ``instruction`` 为空时用压缩模板；handoff 传入已填充的指令（不再次 format）。
    ``pending_tool_use_id`` 非空时闭合快照里的当前 tool_use，不污染原消息。
    ``messages_snapshot`` 非空时只序列化该区间（全压缩 fork 旧区间用），
    ``image_state`` 复用上一请求的 (turn_id, demoted_carriers) 快照。
    ``max_tokens`` 为摘要输出上限（None 用模型默认），由调用方按窗口余量计算。
    摘要请求思考降到最低开启档位（保留历史 thinking 块以对齐主请求缓存前缀）；
    模型配置无法构造或主请求已关闭思考时退回主客户端。
    仅文本、且须通过模板章节校验（`_validate_summary`）；首次空文本 / 只返回
    tool_use / 结构不符时去掉工具重试一次（结构不符额外追加纠正说明）。
    """
    runner = as_turn_context(runner)
    executor._last_summary_error = ""
    rec = _prefix_record(runner)
    user_blocks = rec["state"].get("user_blocks") if rec else []

    def build_messages(text: str) -> list[Message]:
        if messages_snapshot is not None:
            snapshot = copy.deepcopy(messages_snapshot)
            # 与主请求前缀对齐：主请求在首条可锚定 user 消息上虚拟注入基线
            # user_blocks（项目指令等）；快照漏注入会让消息前缀从第 0 条起就
            # 与缓存不一致，prompt cache 只命中 system+tools 段。
            if user_blocks and baseline.has_anchorable_user(snapshot):
                snapshot = baseline.inject_user_blocks(snapshot, user_blocks)
            state = image_state or {}
            api_messages = executor._messages_to_api(
                snapshot,
                resolve_results=True,
                force_reference=False,
                image_turn_id=state.get("turn_id"),
                demoted_ids=state.get("demoted_carriers"),
                latch_budget=False,
            )
            api_messages.append(Message(role="user", content=text))
            return api_messages
        if pending_tool_use_id:
            api_messages = executor._prepare_messages_for_llm(
                pad_dangling=False, force_reference=True, include_baseline=False
            )
            executor.pad_dangling_in_messages(
                api_messages, exclude_ids={pending_tool_use_id}
            )
            api_messages.append(Message(role="user", content=[
                ToolResultBlock(
                    tool_use_id=pending_tool_use_id,
                    content="[handoff: generating handoff document]",
                    is_error=False,
                ),
                TextBlock(text=text),
            ]))
            return api_messages
        api_messages = executor._prepare_messages_for_llm(
            pad_dangling=True, force_reference=True, include_baseline=False
        )
        api_messages.append(Message(role="user", content=text))
        return api_messages

    if system_prompt is None:
        system_prompt = rec["state"]["system"] if rec else []
    tools = rec["state"]["tools"] if rec else []

    summary_client = _build_summary_client(runner)
    client = summary_client if summary_client is not None else runner.client
    base_text = instruction or SUMMARY_INSTRUCTION_TEMPLATE.format(split_idx=split_idx)

    def call_model(messages: list[Message], use_tools, budget):
        call_start = time.monotonic()
        response = client.chat(
            messages=messages,
            system=system_prompt,
            tools=use_tools,
            max_tokens=budget,
            session_id=runner.master_session_id,
        )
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
        return response, str(getattr(response, "stop_reason", "") or "")

    def classify(response, stop_reason: str) -> tuple[str, str]:
        """返回 (text, error)；error 为空表示可用。"""
        if stop_reason in ("length", "max_tokens"):
            logger.error("[上下文] 摘要被截断: %s", stop_reason)
            return "", f"stop_reason={stop_reason}"
        text = response.get_text() or ""
        if not text.strip() or _has_tool_use(response):
            logger.error("[上下文] 摘要为空（可能只有 tool_use）")
            return "", "empty_summary"
        if not _validate_summary(text):
            logger.warning("[上下文] 摘要结构不符（缺少模板章节标题），拒绝落盘")
            return text, "invalid_summary"
        return text, ""

    try:
        try:
            response, stop_reason = call_model(build_messages(base_text), tools, max_tokens)
        except Exception as exc:  # noqa: BLE001 —— 网关拒收工具 schema 时去 tools 重试
            from core.tools.server_web import classify_rejected_server_tool

            if not tools or not classify_rejected_server_tool(exc, tools):
                raise
            logger.warning("[上下文] 摘要请求被网关拒收服务端联网工具，去掉 tools 重试一次")
            response, stop_reason = call_model(build_messages(base_text), None, max_tokens)
        text, error = classify(response, stop_reason)
        if not error:
            return text
        if error in ("empty_summary", "invalid_summary"):
            retry_text = base_text
            if error == "invalid_summary":
                logger.info("[上下文] 摘要结构不符（invalid_summary），追加纠正说明重试一次")
                retry_text += (
                    "\n\nNOTE: your previous reply was not a valid summary/handoff document "
                    "following the template (it lacked the required section headings or read "
                    "like an answer to the user's question). This time, follow the template "
                    "strictly: start with the first `## ` heading and keep every heading "
                    "exactly as written in the template (do not translate or rename them), "
                    "cover the main sections, do not answer the user's question, do not "
                    "call any tools, and output only the document body."
                )
            else:
                logger.info("[上下文] 摘要返回工具调用/空文本，去掉工具重试一次")
            response, stop_reason = call_model(build_messages(retry_text), None, max_tokens)
            text, error = classify(response, stop_reason)
            if not error:
                logger.info("[上下文] 摘要恢复重试成功")
                return text
        executor._last_summary_error = error
        if error in ("empty_summary", "invalid_summary"):
            logger.error("[上下文] 摘要恢复重试失败: %s", error)
        return _SUMMARY_FAILURE_MARKER
    except Exception:
        executor._last_summary_error = "exception"
        logger.error("[上下文] 摘要生成失败")
        return _SUMMARY_FAILURE_MARKER
    finally:
        if summary_client is not None:
            try:
                summary_client.close()
            except Exception:  # noqa: BLE001
                pass


