"""会话自动标题：复用主会话上一次请求的前缀，做一次「吃缓存」的一次性调用。

设计要点（见 workspaces/default/session-auto-title-plan-2026-12-08.md）：

- **不建 runner、不 claim 执行权、不落盘**：只读会话消息，调一次模型，丢弃结果。
  调用范式与 ``core/suggest_service`` 一致——复用 ``_last_request_prefix``
  （上次主请求的 system/tools/model 逐字节快照），前缀相同所以服务端缓存命中，
  成本只有尾部几十个 token。
- **只读保证**：走 ``build_projected_messages()``（``latch_budget=False``），
  图片按引用投影、不把新退役的载体写进 runner 状态。代价：当前回合的图片在主
  请求里是 base64、这里变成引用文本，缓存只能命中第一张图之前的前缀。历史图片
  本来就已被主请求转成引用，字节一致，仍完整命中。
- **不污染统计**：不调 ``_update_usage``、不写 ``_last_server_usage``、不经过
  ``_capture_request_prefix``，否则 ``/context`` 面板会被标题调用混入。

调用方（``core/turn/turn_hooks.py``）负责判断触发时机与写回会话。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from core.compression import count_prompt_overhead
from core.kernel.turn_context import as_turn_context
from core.llm.types import Message
from core.suggest_service import _append_instruction, _select_prefix
from core.usage import format_usage_summary

logger = logging.getLogger(__name__)

# 标题本身很短；留余量给少数模型把标题包在代码块或 JSON 里。
# 小声明的依赖：max_tokens <= 64 属于探测级请求，各适配器会跳过思考参数
# （core/llm/thinking.py::is_probe_request），因此推理模型也不会把预算耗在思考上。
_TITLE_MAX_TOKENS = 64

# 标题上限：CJK 按字符、西文按词（20 个英文字符会把正常标题拦腰砍断）。
# 侧栏一行放得下；参考实现取 10–36 字，这里折中取 20 字 / 8 词。
_MAX_TITLE_CHARS = 20
_MAX_TITLE_WORDS = 8

# 输入预算：留 10% 给输出与估算误差。超窗时从头部裁剪而不是直接失败。
_INPUT_BUDGET_RATIO = 0.9

_INSTRUCTION = """给这段对话起一个标题，让用户在会话列表里能认出来。

规则：
- 只输出标题本身：不要引号、不要标点结尾、不要解释、不要 "标题：" 前缀。
- 不超过 {n} 个汉字（英文不超过 {w} 个词）。
- 用与用户消息相同的语言。
- 概括用户想「做什么」，而不是复述他问了个问题。
- 保留技术术语、文件名、数字、错误码的原样。
- 不要回答消息内容，只给它命名。"""

# 稳定性规则：没有它，「每回合更新」会退化成「每回合抖动」。
_STABILITY_RULE = """

当前标题：「{current}」
如果它仍然准确描述了会话主题，请**原样返回，不要改动**。
以下情况不构成改标题的理由：追问、同一主题下的补充细节、"谢谢"之类的回应、
要求继续。不要改写、润色、缩写或换同义词——保持原措辞优先于满足长度限制。
只有当对话**实质性地改变或扩展了主题**、导致现有标题不再准确时才修改。"""

_PREFIX_RE = re.compile(r"^(?:标题|title|Title)\s*[:：]\s*")
# 成对的外层引号：只剥两端，标题内部的引号（如 'foo' 命令）要保留
_WRAPPING_PAIRS = {'"': '"', "'": "'", "「": "」", "《": "》", "“": "”", "‘": "’"}
_CJK_RE = re.compile(r"[　-鿿＀-￯]")


def _strip_code_fence(text: str) -> str:
    if not text.startswith("```"):
        return text
    lines = text.splitlines()[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines)


def _extract_json_title(text: str) -> str:
    """模型偶尔会返回 ``{"title": "..."}``；取不到时返回空串。"""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return ""
    try:
        data = json.loads(text[start:end + 1])
    except (TypeError, ValueError):
        return ""
    value = data.get("title") if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _strip_wrapping_quotes(text: str) -> str:
    while len(text) >= 2 and _WRAPPING_PAIRS.get(text[0]) == text[-1]:
        text = text[1:-1].strip()
    return text


def _truncate_title(text: str) -> str:
    """CJK 按字符、西文按词：英文标题按 20 个字符截会把正常标题拦腰砍断。"""
    if _CJK_RE.search(text):
        return text[:_MAX_TITLE_CHARS].rstrip()
    words = text.split()
    if len(words) <= _MAX_TITLE_WORDS:
        return text
    return " ".join(words[:_MAX_TITLE_WORDS])


def _clean_title(raw: str) -> str | None:
    """清洗模型输出；不可用时返回 None。"""
    text = _strip_code_fence((raw or "").strip())
    if not text:
        return None
    # 只取第一行：模型偶尔会附带解释（JSON 分支先于分行，JSON 常跨行）
    text = _extract_json_title(text) or text.splitlines()[0].strip()
    text = _PREFIX_RE.sub("", text)
    text = _strip_wrapping_quotes(text)
    text = text.strip().strip("。.!！,，;；:：")
    text = _truncate_title(text)
    return text or None


def _system_text(system: Any) -> str:
    """system 可能是 str 或分段列表（含 DYNAMIC_BOUNDARY 标记）。"""
    if isinstance(system, str):
        return system
    if isinstance(system, list):
        return "\n".join(part for part in system if isinstance(part, str))
    return ""


def _trim_to_budget(runner, messages: list[dict], budget: int) -> list[dict] | None:
    """超预算时从头部丢弃历史，返回仍可发送的消息；无从下手时返回 None。

    只能整段丢到某条 user 消息上，且该条不能带 ``tool_result``——否则会把
    tool_result 与它的 tool_use 拆开，请求会被 API 拒绝。
    """
    if budget <= 0 or as_turn_context(runner).count_messages_tokens(messages) <= budget:
        return messages

    kept: list[dict] = []
    used = 0
    for msg in reversed(messages):
        cost = as_turn_context(runner).count_messages_tokens([msg])
        if kept and used + cost > budget:
            break
        kept.append(msg)
        used += cost
    kept.reverse()

    def _is_clean_head(msg: dict) -> bool:
        if msg.get("role") != "user":
            return False
        content = msg.get("content")
        if not isinstance(content, list):
            return True
        return not any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        )

    while kept and not _is_clean_head(kept[0]):
        used -= as_turn_context(runner).count_messages_tokens([kept[0]])
        kept.pop(0)
    if not kept:
        logger.info("[title] 上下文超窗且找不到可用的起始消息，跳过")
        return None
    logger.info("[title] 上下文超窗，裁到最近 %d 条消息（%d token）", len(kept), used)
    return kept


def _has_dangling_tool_use(messages: list[dict]) -> bool:
    """未配对的 tool_use 会让 API 拒绝请求；不修补（修补会写会话），直接跳过。"""
    pending: set[str] = set()
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                pending.add(str(block.get("id") or ""))
            elif block.get("type") == "tool_result":
                pending.discard(str(block.get("tool_use_id") or ""))
    return bool(pending)


def title_instruction(current_title: str = "") -> str:
    """拼装标题指令；已有自动标题时附带稳定性规则。"""
    text = _INSTRUCTION.format(n=_MAX_TITLE_CHARS, w=_MAX_TITLE_WORDS)
    current = (current_title or "").strip()
    if current:
        text += _STABILITY_RULE.format(current=current)
    return text


def generate_title(runner, *, current_title: str = "") -> str | None:
    """为会话生成标题；不可用时返回 None（不抛异常、不写会话）。

    ``current_title`` 非空时带上稳定性规则：主题没变就让模型原样返回。
    """
    try:
        if getattr(runner, "role", "master") != "master":
            return None
        client = getattr(runner, "client", None)
        if client is None:
            return None
        # 后台线程可能在下一回合已经开始后才跑到这里：先判一次，避免读一份
        # 正在被主回合改写的消息快照。
        is_running = getattr(runner, "is_running", None)
        if callable(is_running) and is_running():
            return None

        system, tools, session_id, route = _select_prefix(runner)
        # 只读投影：图片转引用、不写 runner 的退役状态
        messages = runner.build_projected_messages(force_reference=True)
        if not messages:
            return None
        if _has_dangling_tool_use(messages):
            logger.debug("[title] 会话存在未配对的 tool_use，跳过")
            return None

        max_ctx = int(getattr(getattr(runner, "model", None), "max_context_tokens", 0) or 0)
        if max_ctx > 0:
            overhead = count_prompt_overhead(_system_text(system), tools)["overhead_tokens"]
            budget = int(max_ctx * _INPUT_BUDGET_RATIO) - overhead
            if budget <= 0:
                return None
            messages = _trim_to_budget(runner, messages, budget)
            if not messages:
                return None

        objects = [Message.from_dict(msg) for msg in messages]
        _append_instruction(objects, title_instruction(current_title))

        response = client.chat(
            messages=objects,
            system=system,
            tools=tools,
            session_id=session_id,
            max_tokens=_TITLE_MAX_TOKENS,
        )

        usage = getattr(response, "usage", None)
        if usage is not None:
            protocol = getattr(getattr(runner, "model", None), "protocol", "") or ""
            logger.info("[title] route=%s %s", route,
                        format_usage_summary(usage.to_dict(), protocol))
        stop_reason = str(getattr(response, "stop_reason", "") or "")
        if stop_reason in ("length", "max_tokens"):
            logger.warning("[title] 输出被截断（stop_reason=%s）", stop_reason)
            return None
        return _clean_title(response.get_text() or "")
    except Exception:  # noqa: BLE001 —— 标题是尽力而为，绝不打断回合
        logger.warning("[title] 生成失败", exc_info=True)
        return None
