"""TurnExecutor - runner 单回合执行层（Step 3 抽取）。

从 BaseSessionRunner 抽出的执行逻辑：LLM 调用（streaming/non-streaming + 413 去图重试）、
工具执行与外部文件存储、消息修复与两层压缩。持 runner 引用访问共享状态（messages/client/
tools/回调），不自己持有会话状态 —— 会话状态归 ConversationStore。

`run_round()` = 压缩 + LLM 调用，是 Loop 的回合单位；BaseSessionRunner 的 `_call_llm`
转发至此，保证 loop 每轮 LLM 前触发压缩的语义不变，且测试对 `BaseSessionRunner._call_llm`
的 patch 仍生效（patch 会整体替换转发入口）。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from core.compression import (
    approx_token_count,
    truncate_middle_with_offset,
    truncate_result,
)
from core.config import DEFAULT_MAX_CONTEXT_TOKENS
from core.context_budget import (
    CONTEXT_USAGE_VERSION,
    MAX_CONSECUTIVE_COMPACT_FAILURES,
    ContextBudget,
    approx_messages_tokens,
    compute_budget,
    find_usage_anchor,
    match_server_usage,
    measure_context,
)
from core.kernel import RequestSpec
from core.kernel.turn_context import as_turn_context
from core.llm import (
    LLMResponse,
    Message,
    TextBlock,
    ToolCallBlock,
    ToolResultBlock,
    classify_llm_error,
)
from core.llm.types import ImageBlock
from core.media.image_budget import (
    collect_image_carriers,
    demoted_carrier_ids,
    set_image_watermark,
)
from core.media.image_pipeline import (
    collect_current_turn_image_keys,
    collect_image_keys,
    collect_inline_image_entries,
    project_images_for_request,
)
from core.media.text_extract import real_user_text
from core.runtime.providers import (
    compaction,
    image_budget,
    llm_retry,
    message_repair,
    tool_result_images,
)
from core.session import baseline
from core.session.session import INTERNAL_META_FIELDS as INTERNAL_META
from core.session.session import USER_TEXT_SKIP_META
from core.time_utils import now_str
from core.tool_limits import LARGE_OUTPUT_EXTERNALIZE_CHARS
from core.tools.base import Tool
from core.tools.call_context import current_tool_call
from core.tools.permission import META_KEY as PERMISSION_META_KEY
from core.tools.result import Await, ToolResult
from core.tools.server_web import classify_rejected_server_tool
from core.turn.handoff import build_handoff_document
from core.usage import format_usage_summary

logger = logging.getLogger(__name__)


def _log_call_usage(runner, usage, protocol: str, model: str, *, stop_reason: str = "") -> None:
    """每次主 LLM 调用后打一行 token/缓存日志，便于跟踪缓存命中与异常。

    口径与 suggest / 标题日志一致（core.usage.format_usage_summary）：
    ``in`` 是完整输入（协议感知，缓存不重复计），命中率 = 缓存读取 / 完整输入。
    ``stop=`` 记录 stop_reason（输出顶满时是 max_tokens/length），缺失时不打。
    """
    try:
        summary = format_usage_summary(usage.to_dict(), protocol)
        stop_suffix = f" stop={stop_reason}" if stop_reason else ""
        logger.info(
            "[LLM] role=%s iter=%d model=%s %s%s",
            getattr(runner, "role", ""), as_turn_context(runner).turn_iterations,
            model or getattr(getattr(runner, "client", None), "model_name", ""),
            summary, stop_suffix,
        )
    except Exception:  # noqa: BLE001 —— 日志失败不影响主流程
        pass


# 兜底锁：仅用于不继承 Tool 基类的鸭子类型工具（如测试替身），真实工具均有 _exec_lock
_FALLBACK_EXEC_LOCK = threading.Lock()

# 压缩常量（阈值线与缓冲见 core/context_budget.py）
KEEP_USER_MESSAGES = 3
# 子代理（worker/lite）迭代额度达到该比例时插入收尾提示
SUBAGENT_WRAPUP_RATIO = 0.90
# 完整压缩后保留的原文上限（默认读 context.keep_tokens）
COMPACT_KEEP_MAX_TOKENS = 32000
# L1 图片压缩应急降级请求体阈值：仅 full 模式生效（current_turn 由请求级图片预算负责）
MAX_REQUEST_BODY_EMERGENCY_BYTES = 10_000_000
_LARGE_OUTPUT_THRESHOLD = LARGE_OUTPUT_EXTERNALIZE_CHARS


class ContextBlockedError(RuntimeError):
    """上下文已达阻断线且自动压缩未生效：不发主请求，回合以错误终态结束。"""

# tool_use_id 白名单：只允许字母、数字、下划线、短横线，防止恶意 ID 路径穿越
_SAFE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")

# 工具能力来自 ``Tool.streams_output`` / ``Tool.placeholder_output`` 类属性
def _tool_flag(tool, attr: str) -> bool:
    """读工具类属性（测试替身 MagicMock 实例不会伪装出真值）。"""
    return bool(getattr(type(tool), attr, False))


# on_text 回调哨兵：413 去图/延迟重试时发出，通知前端清空已流式输出的文本
RETRY_CLEAR_SENTINEL = "\x00RETRY_CLEAR\x00"

# 估算 JSON 请求体大小时，为 system prompt + tools 预留的保守字节开销
_SYSTEM_OVERHEAD_BYTES = 10_000


def estimate_request_body_size(messages: list[dict]) -> int:
    """估算 JSON 请求体大小（字节）。

    模块级函数：无 runner 的只读路径（如上下文占用接口）也要同一口径；
    ``TurnExecutor._estimate_request_body_size`` 委托到这里，避免两份实现漂移。
    """
    size = 0
    for btype, data in TurnExecutor.iter_content_blocks(messages):
        if btype == "text":
            size += len(data) * 2
        elif btype == "tool_use":
            size += len(json.dumps(data.get("input", {}), ensure_ascii=False)) * 2
        elif btype == "tool_result_text":
            size += len(data) * 2
        elif btype in ("tool_result_image", "image"):
            size += len(data)
        elif btype == "tool_result_str":
            size += len(data) * 2
    size += _SYSTEM_OVERHEAD_BYTES
    return size


TOOL_RESULT_PREVIEW_LIMIT = 500


def emit_tool_result(
    sink, name: str, text: str, is_error: bool, tool_use_id: str
) -> None:
    """工具结果预览（截 500 字符）。

    执行路径与权限补发路径共用同一格式。模块级函数：loop 手里只有 sink、
    没有 TurnExecutor（伪造 runner 的测试也只有 sink），不必为此穿透两层。
    """
    if len(text) > TOOL_RESULT_PREVIEW_LIMIT:
        text = text[:TOOL_RESULT_PREVIEW_LIMIT] + f"\n... ({len(text)} chars total)"
    sink.on_tool_result(name, text, is_error, tool_use_id)


class TurnExecutor:
    """单回合执行层：压缩 → LLM 调用 → 工具执行。"""

    def __init__(self, runner: Any) -> None:
        self.runner = runner
        # 复用宿主持有的契约实例：测试/循环/执行器钉住同一个对象
        self.ctx = as_turn_context(runner)
        # 本轮已广播过 tool_use 的 tool_use_id：权限判定放行后会原地重执行同一
        # 调用，不能再次 on_tool_call（否则前端重复画调用卡、IM 端重复计数）
        self._announced_tool_ids: set[str] = set()
        self._announce_lock = threading.Lock()
        # 上下文窗口缺失/非正数告警只打一次
        self._window_warned: bool = False
        # L2 连续失败熔断（成功后或模型/端点/会话切换后清零）
        self._compact_failures: int = 0
        self._compact_failure_scope: str = ""
        # 同一请求轮次内 L2 最多执行一次
        self._l2_attempted_round: bool = False
        # 最近一次计量的来源（usage | estimate），供 _context_budget 读取
        self._measure_source: str = "estimate"

    # ========== 输出（收口 sink 调用点） ==========
    #
    # 三个方法承载流式输出的三种语义；其它 sink 回调（on_tool_call /
    # on_tool_result / on_tool_output）各自只有一个调用点，保留就地调用。
    # OutputSink 的签名由接入端约定（§九），这里不做抽象层。

    def emit_text_delta(self, text: str) -> None:
        """流式文本增量。非法字节替换后再下发，避免前端解码失败。"""
        self.runner.sink.on_text(text.encode("utf-8", errors="replace").decode("utf-8"))

    def emit_thinking_delta(self, thinking: str) -> None:
        """流式思考增量。"""
        self.runner.sink.on_thinking(thinking)

    def emit_retry_clear(self) -> None:
        """通知前端清空已渲染的流式文本（重试前复位）。"""
        self.runner.sink.on_text(RETRY_CLEAR_SENTINEL)

    def emit_tool_result(self, name: str, text: str, is_error: bool, tool_use_id: str) -> None:
        """工具结果预览；格式见模块级 ``emit_tool_result``。"""
        emit_tool_result(self.runner.sink, name, text, is_error, tool_use_id)

    # ========== 回合单位 ==========

    def run_round(self, streaming: bool = False, system_prompt: str | list[str] = "") -> LLMResponse:
        """执行一个完整回合：flush 待发 system 事件 → 修复 → 基线 → 压缩 → ``llm/pre-call`` → 调用 LLM。

        基线记录在主请求前采集/比较/追加；``system``/``tools`` 以该记录为准（显式非空
        ``system_prompt`` 仅作兼容覆盖，hook 覆盖优先）。``llm/pre-call`` 分发放在压缩
        **之后**（缺陷 B）：监听器拿到的是真正要发出的请求规格，而不是压缩前的旧消息。
        """
        from core.session_runner_runtime import hooks_bridge
        from core.session_runner_runtime.events import flush_pending_system_events

        self._announced_tool_ids.clear()
        flush_pending_system_events(self.runner)
        self._repair_messages()
        record = self._ensure_round_baseline()
        self.ctx.check_and_compress(record)
        state = record["state"] if record else None
        initial_system = system_prompt if system_prompt else (
            state["system"] if state else ""
        )
        tools = list(state["tools"]) if state else None
        spec = hooks_bridge.waterfall(
            self.runner, "llm/pre-call", state=self.runner,
            spec=RequestSpec(system=initial_system),
        )
        final_system = initial_system
        overrides: dict[str, Any] = {}
        if isinstance(spec, RequestSpec):
            if spec.system is not None:
                final_system = spec.system
            if spec.messages is not None or spec.max_tokens is not None:
                overrides = {
                    "messages": spec.messages,
                    "max_tokens": spec.max_tokens,
                }
        return self._call_llm(
            streaming=streaming,
            system_prompt=final_system,
            tools=tools,
            record=record,
            **overrides,
        )

    def _image_mode(self) -> str:
        """图片历史策略：full | current_turn（与 runner 共用同一读取口径）。"""
        getter = getattr(self.runner, "_image_history_mode", None)
        if callable(getter):
            return getter()
        # BaseSessionRunner（测试/极简运行器）没有该方法：直接读配置
        return getattr(
            getattr(getattr(self.runner, "config", None), "images", None),
            "history_mode", "current_turn",
        )

    def _effective_turn_id(self) -> str:
        """当前回合 id；恢复路径从最近 user 消息的 meta.turn_id 推导。"""
        turn_id = self.ctx.current_turn_id
        if turn_id:
            return str(turn_id)
        for msg in reversed(self.runner.messages):
            meta = msg.get("meta") or {}
            if msg.get("role") == "user" and meta.get("turn_id"):
                return str(meta["turn_id"])
        return ""

    def _current_last_prefix(self) -> dict:
        """返回仍与当前客户端匹配的上次请求前缀快照；换模型/端点后返回空。"""
        prefix = self.ctx.last_request_prefix
        if not isinstance(prefix, dict):
            return {}
        client = self.runner.client
        if str(prefix.get("model") or "") != str(getattr(client, "model_name", "") or ""):
            return {}
        if (prefix.get("base_url") or "") != str(getattr(client, "base_url", "") or ""):
            return {}
        return prefix

    def _demoted_carrier_ids(self) -> set[str]:
        """当前水位前缀内被降级的图片载体 id 集合。"""
        return demoted_carrier_ids(self.runner)

    def _set_image_watermark(self, carrier_id: str | None) -> None:
        """推进图片降级水位（新格式落 state.json.context.pruned_images）。"""
        set_image_watermark(self.runner, carrier_id)

    def _is_carrier_demoted(self, carrier_id: str) -> bool:
        return bool(carrier_id) and carrier_id in self._demoted_carrier_ids()

    def _summary_image_state(self) -> dict:
        """摘要 fork 用的图片状态：同回合用实时状态，跨回合用上一请求快照。"""
        last_prefix = self._current_last_prefix()
        state = last_prefix.get("image_state")
        live_turn = self._effective_turn_id()
        if isinstance(state, dict) and state.get("turn_id") not in (None, "", live_turn):
            return state
        return {
            "turn_id": live_turn,
            "demoted_carriers": set(self._demoted_carrier_ids()),
        }

    def _resolved_messages(self) -> list[dict]:
        """有效消息 + 外部工具结果解析；保留 meta，供投影/降级使用。"""
        messages = self.ctx.get_messages_with_header()
        return self._resolve_tool_results(messages)

    def build_projected_messages(self, *, force_reference: bool = False) -> list[dict]:
        """构建与实际发送一致的投影消息。

        流程：有效消息 -> 外部工具结果解析 -> 图片按回合投影 -> 剥离内部 meta。
        """
        return self._project_resolved_messages(
            self._resolved_messages(), force_reference=force_reference,
            latch_budget=False,
        )

    def _project_images(
        self, messages: list[dict], *, force_reference: bool = False,
        latch_budget: bool = False,
        demoted_ids: set[str] | None = None,
    ) -> list[dict]:
        """图片投影 + 请求级预算（不剥 meta），与 _messages_to_api 同口径。"""
        mode = self._image_mode()
        demoted = (
            set(demoted_ids) if demoted_ids is not None
            else self._demoted_carrier_ids()
        )
        if mode == "current_turn" or force_reference or demoted:
            turn_id = self._effective_turn_id() if mode == "current_turn" else ""
            messages = project_images_for_request(
                messages,
                turn_id,
                force_reference=force_reference,
                demoted_ids=demoted,
            )
        if not force_reference:
            messages = self._apply_image_budget(
                messages, latch=latch_budget, demoted_ids=demoted,
            )
        return messages

    def _project_resolved_messages(
        self, messages: list[dict], *, force_reference: bool = False,
        latch_budget: bool = True,
        demoted_ids: set[str] | None = None,
    ) -> list[dict]:
        """对已解析消息做图片投影、请求预算与 meta 剥离（不含磁盘读取）。

        ``latch_budget=False`` 用于 UI/估算等只读路径：预算照常计算，
        但不把新退役的载体写入 runner 状态/水位。
        """
        messages = self._project_images(
            messages, force_reference=force_reference, latch_budget=latch_budget,
            demoted_ids=demoted_ids,
        )
        return self._strip_meta_from_messages(messages)

    def _apply_image_budget(
        self,
        messages: list[dict],
        *,
        latch: bool,
        demoted_ids: set[str] | None = None,
        retired_ids: set[str] | None = None,
    ) -> list[dict]:
        """请求级图片预算（委托 image_budget 提供者）。"""
        return image_budget.apply_budget(
            self.runner, messages, latch=latch,
            demoted_ids=demoted_ids, retired_ids=retired_ids,
        )

    def _collect_current_turn_image_keys(self, messages: list[dict]) -> list[str]:
        """收集投影消息中属于当前回合、仍为图片的稳定 key，按出现顺序。"""
        return collect_current_turn_image_keys(messages, self._effective_turn_id())

    def _inline_carrier_info(self) -> list[tuple[str, int, int]]:
        """当前请求投影后仍内联的图片载体 [(carrier_id, 图片数, 字节数)]，旧→新。"""
        resolved = copy.deepcopy(self._resolved_messages())
        projected = self._project_images(
            resolved, force_reference=False, latch_budget=False,
        )
        return [
            (c.carrier_id, c.block_count, c.byte_size)
            for c in collect_image_carriers(projected)
            if c.carrier_id
        ]

    def _demote_current_turn_images(self, max_body_size: int) -> int:
        """把当前回合最旧图片载体整体降级为引用，直到请求体小于上限或全部降级。"""
        if self._image_mode() != "current_turn":
            return 0
        entries = self._inline_carrier_info()
        if not entries:
            return 0
        if max_body_size <= 0:
            # 413 兜底：一次推进到最后一个内联载体
            self._set_image_watermark(entries[-1][0])
            return sum(c for _, c, _ in entries)
        projected = self._project_resolved_messages(
            self._resolved_messages(), latch_budget=False,
        )
        if self._estimate_request_body_size(projected) <= max_body_size:
            return 0
        added = 0
        for cid, count, _size in entries:
            self._set_image_watermark(cid)
            added += count
            projected = self._project_resolved_messages(
                self._resolved_messages(), latch_budget=False,
            )
            if self._estimate_request_body_size(projected) <= max_body_size:
                break
        return added

    def _demote_all_current_turn_images(self) -> int:
        """413 兜底：当前回合图片全部转引用；历史图本来已是引用。"""
        if self._image_mode() != "current_turn":
            return 0
        return self._demote_current_turn_images(max_body_size=0)

    def _collect_inline_image_keys(self) -> list[str]:
        """收集请求投影后仍内联的图片 key（L1 降级与锚点图片扣减用）。"""
        resolved = copy.deepcopy(self._resolved_messages())
        resolved = self._project_images(
            resolved, force_reference=False, latch_budget=False,
        )
        return collect_image_keys(resolved, turn_id=None)

    def _demote_oldest_images(
        self, batch: int = 8, soft_limit: int | None = None,
        *, target: int | None = None, record: dict | None = None,
    ) -> int:
        """按最早顺序把图片载体整组转引用（每批 ``batch`` 个载体），直到降到目标线。

        ``soft_limit`` 缺省取当前预算的 L1 线、``target`` 取 L1 滞回目标线；
        显式传 ``soft_limit`` 而不传 ``target`` 时以 ``soft_limit`` 为目标。
        返回降级的图片张数。
        """
        if soft_limit is None:
            budget = self._context_budget(self.build_projected_messages(), record)
            soft_limit = budget.l1_line
            if target is None:
                target = budget.l1_target
        elif target is None:
            target = soft_limit
        added = 0
        batch = max(1, int(batch or 1))
        for _ in range(1000):
            entries = self._inline_carrier_info()
            if not entries:
                break
            chunk = entries[:batch]
            if not chunk:
                break
            self._set_image_watermark(chunk[-1][0])
            added += sum(c for _, c, _ in chunk)
            messages = self.build_projected_messages()
            if self._measure_context(messages, record) <= target:
                break
        return added

    # ========== 工具执行 ==========

    @staticmethod
    def _safe_output_filename(tool_use_id: str) -> str:
        """按 tool_use_id 生成确定性安全输出文件名（共用 safe_filename）。"""
        if not tool_use_id:
            return ""
        from core.session.session_format import safe_filename

        return f"{safe_filename(tool_use_id)}.txt"

    def _get_tool_by_name(self, name: str) -> Tool | None:
        """Find tool by name."""
        for tool in self.runner.tools:
            if tool.name == name:
                return tool
        return None

    def execute_tool(self, name: str, input_data: dict, tool_use_id: str) -> dict:
        """Execute a tool and return result metadata.

        Tool output is saved to external file {session_dir}/{tool_use_id}.txt only when needed:
        - Streaming tools (bash, pwsh) for real-time frontend polling
        - Large outputs (exceeds threshold, will be truncated)
        - Multimodal content (images, saved as .json)
        Returns result dict with meta containing internal fields.
        Uses Anthropic format: tool_use_id (not tool_call_id), is_error (not _is_error).

        并发：标记为 concurrency_safe 的纯读工具可跨线程并行（其 execute 不读写
        output_file/on_output）；其余工具经同实例 _exec_lock 串行化，防止并行批中
        output_file/on_output 两个实例属性被互相覆盖。
        """
        tool = self._get_tool_by_name(name)

        if tool is None:
            return {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": f"Error: unknown tool '{name}'",
                "is_error": True,
                "meta": {"tool_name": name},
            }

        # 参数 JSON 解析失败（响应在参数中途被截断 / 模型输出非法 JSON）：
        # 直接报「缺必填参数」会让模型以为是自己漏了字段而原样重发，
        # 给出可行动的提示（拆分调用）才能让它真正绕开截断。
        # 截断内容一律不执行：半截的 write 会写出不符合预期的文件，
        # 半截的 bash/edit 更危险；宁可这一步失败，让模型拆小重发。
        if isinstance(input_data, dict) and input_data.get("_parse_error"):
            return {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": (
                    f"Error: '{name}' 的参数不是合法 JSON，响应在生成参数途中被截断，"
                    "本次调用未执行（文件未被写入或修改）。\n"
                    "不要把截断内容当作完整内容重发；请把内容拆小后重试："
                    "先写入开头部分，再用 edit 分批补齐剩余内容。"
                ),
                "is_error": True,
                "meta": {"tool_name": name},
            }

        logger.debug(f"[工具调用] {name}")

        call_ctx = current_tool_call()
        if call_ctx is not None:
            return self._execute_tool_new(name, tool, input_data, tool_use_id, call_ctx)

        if _tool_flag(tool, "concurrency_safe") and not _tool_flag(tool, "streams_output"):
            return self._execute_tool_impl(
                name, tool, input_data, tool_use_id
            )
        with getattr(tool, "_exec_lock", _FALLBACK_EXEC_LOCK):
            return self._execute_tool_impl(
                name, tool, input_data, tool_use_id
            )

    # ── 新两阶段路径（ToolCallContext 存在时） ────────────────────

    def _execute_tool_new(
        self,
        name: str,
        tool: Tool,
        input_data: dict,
        tool_use_id: str,
        call_ctx,
    ) -> dict:
        """新执行模型：阶段 A 不持实例 _exec_lock；输出/文件创建移入准入后。"""
        try:
            if isinstance(input_data, dict) and input_data.get("_parse_error"):
                return {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": (
                        f"Error: '{name}' 的参数不是合法 JSON，响应在生成参数途中被截断，"
                        "本次调用未执行（文件未被写入或修改）。\n"
                        "不要把截断内容当作完整内容重发；请把内容拆小后重试："
                        "先写入开头部分，再用 edit 分批补齐剩余内容。"
                    ),
                    "is_error": True,
                    "meta": {"tool_name": name},
                }

            gate_managed = bool(
                call_ctx.permission_gated
                and getattr(tool, "approval_runtime", None) is not None
            )
            if not call_ctx.suspends_before_execution and not gate_managed:
                if not call_ctx.enter_group():
                    return {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": "Error: 操作已取消（未执行）",
                        "is_error": True,
                        "meta": {"tool_name": name},
                    }
                if self.ctx.is_stopped:
                    return {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": "Error: 操作已取消（未执行）",
                        "is_error": True,
                        "meta": {"tool_name": name},
                    }
            prepared = self._prepare_call_output(name, tool, tool_use_id, call_ctx)
            return self._execute_tool_impl(
                name, tool, input_data, tool_use_id, prepared=prepared
            )
        finally:
            call_ctx.finish()

    def _prepare_call_output(self, name: str, tool: Tool, tool_use_id: str, call_ctx):
        """新路径输出准备：只登记 output_file/on_output 到调用上下文，不提前写盘。"""
        output_filename = self._safe_output_filename(tool_use_id)
        session_dir = self.ctx.session_dir or getattr(self.runner, "session_dir", None)
        output_dir = self._tool_output_dir() if session_dir else None
        output_file_path = ""
        if output_dir and output_filename and not _tool_flag(tool, "placeholder_output"):
            output_file_path = str(output_dir / output_filename)
            if _tool_flag(tool, "streams_output"):
                on_output = None
                if self.runner.sink.on_tool_output:
                    def _on_output(chunk, offset, _n=name, _id=tool_use_id):
                        return self.runner.sink.on_tool_output(_n, chunk, offset, _id)

                    on_output = _on_output
                call_ctx.set_output(output_file_path, on_output)

                def _touch_after_admission(_path=output_file_path):
                    try:
                        os.makedirs(os.path.dirname(_path), exist_ok=True)
                        with open(_path, "w", encoding="utf-8"):
                            pass
                    except Exception:  # noqa: BLE001 —— 空文件只是前端运行信号
                        pass

                call_ctx.add_after_admission(_touch_after_admission)
        else:
            call_ctx.set_output(None, None)
        return output_filename, output_dir

    def _execute_tool_impl(
        self,
        name: str,
        tool: Tool,
        input_data: dict,
        tool_use_id: str,
        *,
        prepared: tuple | None = None,
    ) -> dict:
        """工具执行主体（并发安全与否共用同一实现）。

        并发安全工具在其 execute 中不读写 output_file/on_output，故不设实例属性；
        非流式工具的输出落盘统一走显式路径，避免并行时实例属性互覆。
        """
        if prepared is None:
            output_filename, output_dir = self._prepare_tool_output(name, tool, tool_use_id)
        else:
            output_filename, output_dir = prepared
        result, elapsed, output_filename = self._invoke_tool(
            name, tool, input_data, tool_use_id, output_filename
        )

        # 空输出兜底：任何工具返回空内容时（竞态、空结果、无输出），统一补非空
        # 哨兵，避免实时流显示空白、会话重载被 hydration 误标为"[工具输出文件路径缺失]"
        if not result.output:
            # 注意：不要在此处局部 import TextBlock —— 局部导入会把它变成整个
            # 函数的局部名，模块级导入被遮蔽；result.output 非空时该分支不执行，
            # 后面的限量/去重分支再引用 TextBlock 就抛 UnboundLocalError。
            result.blocks.append(TextBlock(text="(no output)"))

        image_refs = self._finalize_tool_result(
            name, result, tool_use_id, output_dir, elapsed
        )
        return self._build_tool_result_dict(
            name, tool, result, tool_use_id, output_dir,
            output_filename, elapsed, image_refs,
        )

    def _prepare_tool_output(self, name: str, tool: Tool, tool_use_id: str):
        """准备输出文件与流式回调，返回 (output_filename, output_dir)。"""
        # 净化 tool_use_id：不合法（含路径分隔符/`..` 等）用确定性哈希文件名，
        # 防止路径穿越且仍可按 id 推导；消息体里的 tool_use_id 保持原样。
        output_filename = self._safe_output_filename(tool_use_id)
        output_file_path = ""
        session_dir = self.ctx.session_dir or getattr(self.runner, "session_dir", None)
        output_dir = self._tool_output_dir() if session_dir else None
        if output_dir and output_filename and not _tool_flag(tool, "placeholder_output"):
            output_file_path = str(output_dir / output_filename)
            # 仅流式工具（bash/pwsh）需要实例属性实时写 + 前端轮询文件；
            # 并发安全工具（纯读）execute 不读 output_file，不设实例属性防互覆。
            if _tool_flag(tool, "streams_output"):
                tool.output_file = output_file_path

                # Create empty file only for streaming tools (signals tool is running)
                try:
                    with open(output_file_path, "w", encoding="utf-8") as f:
                        f.write("")
                except Exception:
                    pass
                # 全局事件流：流式工具的实时输出增量 → sink.on_tool_output
                if self.runner.sink.on_tool_output:
                    tool.on_output = (
                        lambda chunk, offset, _n=name, _id=tool_use_id:
                        self.runner.sink.on_tool_output(_n, chunk, offset, _id)
                    )
                else:
                    tool.on_output = None
        return output_filename, output_dir

    def _invoke_tool(
        self, name: str, tool: Tool, input_data: dict,
        tool_use_id: str, output_filename: str,
    ):
        """通知开始并执行工具，返回 (result, elapsed, output_filename)。"""
        # Notify callback（同一 tool_use 只广播一次：权限放行重执行时跳过）
        lock = getattr(self, "_announce_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._announce_lock = lock
        with lock:
            first_announce = tool_use_id not in self._announced_tool_ids
            if first_announce:
                self._announced_tool_ids.add(tool_use_id)
        if first_announce:
            self.runner.sink.on_tool_call(name, input_data, tool_use_id)

        # Execute tool
        start_time = time.perf_counter()
        result = ToolResult("Error: tool execution was interrupted", error=True)

        try:
            input_data = tool.coerce_input(input_data)
            # coerce_input 可能返回 ToolResult（参数校验失败）
            if isinstance(input_data, ToolResult):
                result = input_data
            else:
                # agent/handoff snapshots need the current tool_use_id to close the snapshot pair
                if name in ("handoff", "agent"):
                    tool.current_tool_use_id = tool_use_id
                result = tool.execute(**input_data)
        except Exception as e:
            import traceback
            logger.error(f"Tool '{name}' raised exception:\n{traceback.format_exc()}")
            result = ToolResult(f"Error executing tool: {e}", error=True)
        finally:
            # Only save external file for streaming tools
            # Non-streaming tools save lazily based on output size (see below)
            if _tool_flag(tool, "streams_output"):
                tool.save_output_to_file(result)
                # 更新 _output_path 为实际保存的文件路径（可能是 .json）
                output_filename = os.path.basename(tool.output_file) if tool.output_file else output_filename
            tool.output_file = None
            tool.on_output = None
        return result, time.perf_counter() - start_time, output_filename

    def _finalize_tool_result(
        self, name: str, result: ToolResult, tool_use_id: str,
        output_dir, elapsed: float,
    ):
        """日志、补发 tool_result 与图片处理；返回 image_refs。"""
        # Log result
        status = "失败" if result.error else "完成"
        logger.debug(f"[工具结果] {name} {status} ({elapsed:.2f}s)")

        # Notify callback。autonomous 权限门占位不在这里发：此刻判定结果未知，
        # 循环在 _resolve_permission_results 之后补发最终结果。
        # 权限门占位：结论是 Await(approval) 且带审批 meta
        permission_placeholder = (
            isinstance(result.conclusion, Await)
            and result.conclusion.kind == "approval"
            and result.meta is not None
            and PERMISSION_META_KEY in result.meta
        )
        # 工作流运行表单占位由前端表单卡代表，不渲染成空的结果气泡
        workflow_inputs_placeholder = (
            isinstance(result.conclusion, Await)
            and result.conclusion.kind == "workflow_inputs"
        )
        if not permission_placeholder and not workflow_inputs_placeholder:
            self.emit_tool_result(name, result.output, result.error, tool_use_id)

        # 图片归一化 / 重读去重 / 单批上限 / sidecar（委托 tool_result_images 提供者）
        session_dir = self.ctx.session_dir or getattr(self.runner, "session_dir", None)
        return tool_result_images.process_result_images(
            self.runner, result, output_dir=output_dir, tool_use_id=tool_use_id,
            session_dir=session_dir, is_carrier_demoted=self._is_carrier_demoted,
        )

    @staticmethod
    def _storage_image_block(block: ImageBlock) -> dict:
        """ImageBlock → 持久化 path 图片块（无路径时退回 base64，仅无会话目录兜底）。"""
        if block.path:
            src: dict[str, Any] = {
                "type": "path",
                "path": block.path,
                "media_type": block.mime_type,
            }
            out: dict[str, Any] = {"type": "image", "source": src}
            if isinstance(block.width, int) and block.width > 0:
                out["width"] = block.width
            if isinstance(block.height, int) and block.height > 0:
                out["height"] = block.height
            return out
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": block.mime_type,
                "data": block.data,
            },
        }

    def _write_external_text(self, output_dir, output_filename: str, text: str) -> Path | None:
        """把工具文本写入 ``tool-results/{safe}.txt``（已有非空文件则保留流式全文）。"""
        if not output_dir or not output_filename:
            return None
        save_path = Path(output_dir) / output_filename
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            if save_path.exists() and save_path.stat().st_size > 0:
                return save_path
            save_path.write_text(text, encoding="utf-8")
            return save_path
        except Exception as exc:  # noqa: BLE001 —— 外置写失败不影响工具结果
            logger.warning("[工具输出] 写入外置文本失败: %s", exc)
            return None

    def _build_tool_result_dict(
        self, name: str, tool: Tool, result: ToolResult, tool_use_id: str,
        output_dir, output_filename: str, elapsed: float, image_refs=None,
    ) -> dict:
        """组装 tool_result dict（含保存必需的外部文本与清理）。

        新格式：纯文本超 50,000 字符（或 shell 自截断 ``meta.truncated``）写
        ``tool-results/{safe}.txt``，``content=None`` + ``meta{truncated,file_size}``；
        含图结果 content 为 text 块 + path 图片块（不写 output_path/image_refs），
        文本部分超 50,000 字符时文本落 ``.txt``、content 只留 path 图片块 +
        ``meta{truncated:true}``。不写多模态 ``.json``。
        """
        text = result.output
        result_meta = dict(result.meta or {})
        has_images = any(isinstance(block, ImageBlock) for block in result.blocks)
        text_truncated = len(text) > _LARGE_OUTPUT_THRESHOLD

        meta: dict[str, Any] = {
            "tool_name": name,
            # 前端结果卡显示耗时；历史重载后仍可用
            "duration_ms": int(elapsed * 1000),
        }

        wrote_external = False
        if has_images:
            if text_truncated:
                if self._write_external_text(output_dir, output_filename, text) is not None:
                    wrote_external = True
                meta["truncated"] = True
            content_blocks: list[dict] = []
            for block in result.blocks:
                if isinstance(block, ImageBlock):
                    content_blocks.append(self._storage_image_block(block))
                elif isinstance(block, TextBlock):
                    if text_truncated:
                        continue
                    content_blocks.append({"type": "text", "text": block.text})
                elif hasattr(block, "to_dict"):
                    content_blocks.append(block.to_dict())
            inline_content: Any = content_blocks
            needs_external_file = text_truncated
        else:
            truncated = text_truncated or bool(result_meta.get("truncated"))
            if truncated:
                save_path = self._write_external_text(output_dir, output_filename, text)
                if save_path is not None:
                    wrote_external = True
                try:
                    file_size = (
                        save_path.stat().st_size if save_path is not None else
                        len(text.encode("utf-8", errors="replace"))
                    )
                except OSError:
                    file_size = len(text.encode("utf-8", errors="replace"))
                meta["truncated"] = True
                meta["file_size"] = file_size
                inline_content = None
                needs_external_file = True
            else:
                inline_content = text
                needs_external_file = False

        # 透传工具自有 meta（路径/尺寸等由本函数统一接管，不信任工具写入）
        for key, value in result_meta.items():
            if key in ("output_path", "image_refs", "file_size", "truncated"):
                continue
            meta[key] = value
        # 子代理/工作流结果由运行记录提供真实耗时；工具调用耗时不能覆盖卡片时长
        if "exec_id" in meta and "duration_ms" not in result_meta:
            meta.pop("duration_ms", None)

        result_dict: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": inline_content,
            "is_error": result.error,
        }
        result_dict["meta"] = {"turn_id": self.ctx.current_turn_id, **meta}

        # 占位工具（ask_user/审批）待答标记：专用键，落盘协议不变。
        if result.conclusion is not None:
            result_dict["meta"]["ask_user_completed"] = False
            result_dict["meta"]["conclusion"] = result.conclusion

        # 清理不再外置的流式空文件（bash/pwsh 实时流会先建文件）
        if not needs_external_file and not wrote_external and output_dir and output_filename:
            orphan_path = Path(output_dir) / output_filename
            try:
                if orphan_path.exists():
                    orphan_path.unlink()
            except Exception:
                pass

        return result_dict

    def _tool_output_dir(self):
        """工具输出目录：``{session_dir}/tool-results``（新写入统一位置）。"""
        session_dir = self.ctx.session_dir or getattr(self.runner, "session_dir", None)
        if not session_dir:
            return None
        path = Path(session_dir) / "tool-results"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def _workspace_dir(self) -> str:
        return str(
            getattr(self.runner, "cwd", "") or getattr(self.ctx, "cwd", "") or ""
        )

    def _resolve_nested_images(
        self, nested: list, parent_meta: dict, session_dir, workspace_dir: str,
    ) -> list:
        """把嵌套 content 里的 path 图片块回填为 base64 图片块（只改副本）。"""
        from core.session.session_format import (
            expand_session_rel,
            resolve_inside_session,
        )

        out: list = []
        for sub in nested:
            if not isinstance(sub, dict) or sub.get("type") != "image":
                out.append(sub)
                continue
            source = sub.get("source") if isinstance(sub.get("source"), dict) else {}
            rel = ""
            if source.get("type") == "path" and source.get("path"):
                rel = str(source.get("path") or "")
            elif sub.get("path"):
                rel = str(sub.get("path") or "")
            if not rel or not session_dir:
                out.append(sub)
                continue
            resolved = resolve_inside_session(session_dir, rel)
            if resolved is None or not resolved.is_file():
                out.append({"type": "text", "text": f"[image unavailable: {rel}]"})
                continue
            try:
                raw = resolved.read_bytes()
            except OSError:
                out.append({"type": "text", "text": f"[image unavailable: {rel}]"})
                continue
            import base64

            mime = str(
                source.get("media_type") or sub.get("media_type")
                or (sub.get("meta") or {}).get("media_type") or "image/png"
            )
            expanded = expand_session_rel(
                session_dir, rel, workspace_dir=workspace_dir or None,
            )
            width = sub.get("width") if isinstance(sub.get("width"), int) else None
            height = sub.get("height") if isinstance(sub.get("height"), int) else None
            runtime_meta: dict[str, Any] = {
                "path": expanded or rel,
                "media_type": mime,
            }
            if isinstance(width, int) and width > 0:
                runtime_meta["width"] = width
            if isinstance(height, int) and height > 0:
                runtime_meta["height"] = height
            if isinstance(parent_meta.get("turn_id"), str) and parent_meta.get("turn_id"):
                runtime_meta["turn_id"] = parent_meta["turn_id"]
            runtime: dict[str, Any] = {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": mime,
                    "data": base64.b64encode(raw).decode("ascii"),
                },
                "meta": runtime_meta,
            }
            if isinstance(width, int) and width > 0:
                runtime["width"] = width
            if isinstance(height, int) and height > 0:
                runtime["height"] = height
            out.append(runtime)
        return out

    def _format_truncated_result_text(
        self, file_path, file_content: str, block_meta: dict, tool_use_id: str,
    ) -> str:
        shown, offset = truncate_middle_with_offset(file_content, 8000)
        if not offset:
            return shown
        file_size = block_meta.get("file_size")
        if not isinstance(file_size, int) or file_size <= 0:
            try:
                file_size = file_path.stat().st_size
            except OSError:
                file_size = len(file_content.encode("utf-8", errors="replace"))
        try:
            abs_path = str(Path(file_path).resolve())
        except OSError:
            abs_path = str(file_path)
        guide = (
            f"\n\n---\n"
            f"[提示] 工具输出过长（{int(file_size):,} 字节 / {len(file_content):,} 字符），已截断显示。"
            f'如需查看完整内容，请调用 read_tool_result('
            f'tool_use_id="{tool_use_id}", offset={offset}) '
            f"继续分段读取；完整输出也保存在文件: {abs_path}。"
        )
        return shown + guide

    def _resolve_tool_results(self, messages: list[dict]) -> list[dict]:
        """读取外置工具输出/回复文件并回填图片字节（只改传入副本的块）。

        新格式：
        - 纯文本外置按 ``tool_use_id`` 推导 ``tool-results/{safe}.txt``；
        - 含图结果 content 列表里的 path 图片块从 ``{session_dir}/attachments`` 回填
          base64（附展开后的 path/turn_id 供投影与降级判定）；文本超限的含图结果
          懒读 ``tool-results/{safe}.txt`` 前部截断文本；
        - 旧 ``output_path``（含 ``.json`` 多模态）与根目录/``exec_*``/cache 兜底。
        """
        session_dir = getattr(self.runner, "session_dir", None) or self.ctx.session_dir
        workspace_dir = self._workspace_dir()
        workspace_uuid = str(getattr(self.ctx, "workspace_uuid", "") or "")
        key = str(getattr(self.ctx, "session_id", "") or "")
        from core.tool_output import find_tool_output_file, find_tool_result_file

        for msg in messages:
            if msg.get("role") != "user":
                continue
            content = msg.get("content", "")
            if not isinstance(content, list):
                continue
            for idx, block in enumerate(content):
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                block_meta = block.get("meta") if isinstance(block.get("meta"), dict) else {}
                output_path = str(block_meta.get("output_path") or "")
                tool_use_id = str(
                    block.get("tool_use_id") or block.get("tool_call_id") or ""
                )
                current_content = block.get("content")

                # 已结算占位卡（ask_user / 审批 / 工作流表单）：回复 JSON 的 text 为准。
                # 占位行未叠加（内存行或直接构造）时也按 id 读回复文件；旧行内结算
                # 字段 / output_path txt / .json 走下方兼容分支。
                if session_dir and tool_use_id and (
                    not current_content
                    or block_meta.get("ask_user_completed") is False
                ):
                    from core.session.session_format import read_reply_json

                    reply = read_reply_json(session_dir, tool_use_id)
                    if reply is not None:
                        block["content"] = reply["text"]
                        continue

                if isinstance(current_content, list):
                    nested = self._resolve_nested_images(
                        list(current_content), block_meta, session_dir, workspace_dir,
                    )
                    if block_meta.get("truncated") and session_dir:
                        has_text = any(
                            isinstance(sub, dict) and sub.get("type") == "text"
                            for sub in nested
                        )
                        if not has_text:
                            file_path = find_tool_result_file(
                                session_dir, tool_use_id, output_path, ext="txt",
                                workspace_uuid=workspace_uuid, key=key,
                            )
                            if file_path is not None:
                                try:
                                    file_content = file_path.read_text(
                                        encoding="utf-8", errors="replace",
                                    )
                                except OSError:
                                    file_content = ""
                                if file_content:
                                    nested = [{
                                        "type": "text",
                                        "text": self._format_truncated_result_text(
                                            file_path, file_content,
                                            block_meta, tool_use_id,
                                        ),
                                    }] + [
                                        sub for sub in nested
                                        if not (isinstance(sub, dict) and sub.get("type") == "text")
                                    ]
                    block["content"] = nested
                    continue
                if current_content:
                    continue

                if not session_dir:
                    block["content"] = (
                        "[工具正在执行中...]" if output_path else "[工具输出文件路径缺失]"
                    )
                    continue

                if output_path.lower().endswith(".json"):
                    file_path = find_tool_output_file(
                        session_dir, output_path,
                        workspace_uuid=workspace_uuid, key=key,
                    )
                    if file_path is None:
                        file_path = find_tool_result_file(
                            session_dir, tool_use_id, output_path, ext="json",
                            workspace_uuid=workspace_uuid, key=key,
                        )
                    if file_path is None:
                        block["content"] = "[工具正在执行中...]"
                        continue
                    try:
                        data = json.loads(file_path.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and data.get("type") == "multimodal":
                            from core.llm.types import block_from_dict

                            raw_blocks: list = []
                            for block_data in data.get("blocks", []):
                                try:
                                    parsed = block_from_dict(block_data)
                                    raw_blocks.append(
                                        parsed.to_dict() if hasattr(parsed, "to_dict") else parsed
                                    )
                                except Exception:
                                    continue
                            block["content"] = self._resolve_nested_images(
                                raw_blocks, block_meta, session_dir, workspace_dir,
                            )
                        else:
                            block["content"] = "[工具输出格式错误]"
                    except Exception as e:  # noqa: BLE001
                        block["content"] = f"[读取工具输出失败: {e}]"
                    continue

                file_path = find_tool_result_file(
                    session_dir, tool_use_id, output_path, ext="txt",
                    workspace_uuid=workspace_uuid, key=key,
                )
                if file_path is None:
                    block["content"] = (
                        "[工具正在执行中...]" if output_path else "[工具输出文件路径缺失]"
                    )
                    continue
                try:
                    file_content = file_path.read_text(encoding="utf-8", errors="replace")
                    if not file_content:
                        block["content"] = "[工具正在执行中...]"
                        continue
                    if block_meta.get("truncated"):
                        block["content"] = self._format_truncated_result_text(
                            file_path, file_content, block_meta, tool_use_id,
                        )
                    else:
                        block["content"] = truncate_result(
                            file_content, Tool.MAX_TOOL_RESULT_SIZE_CHARS,
                        )
                except Exception as e:  # noqa: BLE001
                    block["content"] = f"[读取工具输出失败: {e}]"

        return messages

    def _strip_meta_from_messages(self, messages: list[dict]) -> list[dict]:
        """Strip internal meta fields from messages before sending to LLM API.

        Recursively strips nested ``tool_result`` content as well, so image path
        metadata attached for projection never reaches the provider.
        """
        def strip_block_meta(block: Any) -> None:
            if not isinstance(block, dict):
                return
            if "meta" in block:
                stripped = {k: v for k, v in block["meta"].items() if k not in INTERNAL_META}
                if stripped:
                    block["meta"] = stripped
                else:
                    del block["meta"]
            nested = block.get("content")
            if isinstance(nested, list):
                for sub in nested:
                    strip_block_meta(sub)

        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, list):
                for block in content:
                    strip_block_meta(block)
            if "meta" in msg:
                stripped = {k: v for k, v in msg["meta"].items() if k not in INTERNAL_META}
                if stripped:
                    msg["meta"] = stripped
                else:
                    del msg["meta"]
        return messages

    # ========== 压缩 ==========

    def _record_compaction_event(self, content: str, event: dict) -> None:
        """把 L1 图片压缩记为仅 UI 可见的事件行（有 SessionStore 时）。"""
        session = self.ctx.session
        append = getattr(session, "append_ui_event", None)
        if not callable(append):
            return
        try:
            append(content, event)
        except Exception as exc:  # noqa: BLE001 —— 记录失败不影响压缩主流程
            logger.warning("[上下文] 记录压缩事件失败: %s", exc)

    def _compact_keep_tokens(self) -> int:
        cfg = getattr(self.ctx.config, "context", None)
        keep = int(getattr(cfg, "keep_tokens", 20000) or 20000)
        max_tokens = self._window_tokens()
        if max_tokens > 0:
            # 小窗口模型（8k/16k）上固定 20k 尾巴会导致 split=0、永远压不动；
            # 尾巴最多占窗口的 25%，下限降到 1k。
            keep = min(keep, max(1000, int(max_tokens * 0.25)))
        return max(1000, min(keep, COMPACT_KEEP_MAX_TOKENS))

    def _ensure_round_baseline(self) -> dict | None:
        """主请求前幂等采集/追加基线记录；宿主缺能力或采集失败返回 None。"""
        try:
            rec = self.ctx.ensure_baseline_record()
        except Exception:  # noqa: BLE001 —— 基线异常不阻断主请求
            logger.debug("[baseline] 采集基线失败", exc_info=True)
            return None
        return rec if baseline.is_valid_record(rec) else None

    def _collect_ephemeral_baseline(self) -> dict | None:
        """按当前状态临时只读采集基线记录（不写盘、不覆盖内存 last）；无能力返回 None。"""
        try:
            rec = self.ctx.ephemeral_baseline_record()
        except Exception:  # noqa: BLE001
            rec = None
        if baseline.is_valid_record(rec):
            return rec
        try:
            build = getattr(self.ctx, "build_system_prompt", None)
            system = build() if callable(build) else ""
            tools = list(self.ctx.tool_schemas or [])
            state = baseline.normalize_state(
                {"system": system, "tools": tools, "user_blocks": []}
            )
            return baseline.make_record(state, {})
        except Exception:  # noqa: BLE001 —— 宿主缺提示词能力（BaseSessionRunner 等）降级
            return None

    def _resolve_baseline_record(self, record: dict | None = None) -> dict | None:
        """解析可用基线记录：显式传入 → 最后基线（内存/读盘）→ 临时只读采集。"""
        if baseline.is_valid_record(record):
            return record
        try:
            last = self.ctx.last_baseline_for_aux()
        except Exception:  # noqa: BLE001
            last = None
        if baseline.is_valid_record(last):
            return last
        try:
            raw = getattr(self.ctx.host, "_last_baseline_record", None)
        except Exception:  # noqa: BLE001
            raw = None
        if baseline.is_valid_record(raw):
            return raw
        return self._collect_ephemeral_baseline()

    def _aux_baseline_record(self) -> dict | None:
        """辅助请求基线：模型/端点匹配的最后记录，否则临时只读采集。"""
        try:
            rec = self.ctx.baseline_for_aux()
        except Exception:  # noqa: BLE001
            rec = None
        if baseline.is_valid_record(rec):
            return rec
        return self._collect_ephemeral_baseline()

    def _prompt_overhead_tokens(self, record: dict | None = None) -> int:
        """基线 overhead 估算（system + tools + user_blocks）；无记录/能力时降级 0。"""
        try:
            rec = self._resolve_baseline_record(record)
            if not baseline.is_valid_record(rec):
                return 0
            return baseline.overhead_breakdown(rec["state"])["overhead_tokens"]
        except Exception:
            return 0

    def _context_epoch(self) -> int:
        """当前压缩周期编号（新格式 state.json.context.epoch；旧格式 metadata）。"""
        session = self.ctx.session
        if session is not None and getattr(session, "_new_format", False) is True:
            getter = getattr(session, "get_context_state", None)
            if callable(getter):
                try:
                    return int((getter() or {}).get("epoch") or 0)
                except Exception:  # noqa: BLE001 —— 会话替身异常时回退 0
                    pass
        metadata = getattr(session, "metadata", None) if session is not None else None
        if isinstance(metadata, dict):
            try:
                return int(metadata.get("context_usage_epoch") or 0)
            except (TypeError, ValueError):
                return 0
        return 0

    def _state_server_usage(self) -> dict | None:
        """新格式会话的 state.json.context.usage 锚点（旧格式/无会话返回 None）。"""
        session = self.ctx.session
        if session is None or getattr(session, "_new_format", False) is not True:
            return None
        getter = getattr(session, "get_server_usage", None)
        if not callable(getter):
            return None
        try:
            usage = getter()
        except Exception:  # noqa: BLE001 —— 读取异常按无锚点处理
            return None
        return usage if isinstance(usage, dict) else None

    def _record_invalidated_message(self, msg: dict) -> None:
        """新格式阶段内失效写入 state.json.context.invalidated_ids。"""
        session = self.ctx.session
        if session is None or getattr(session, "_new_format", False) is not True:
            return
        mid = (msg.get("meta") or {}).get("id")
        addr = getattr(session, "add_invalidated_ids", None)
        if callable(addr) and isinstance(mid, str) and mid:
            addr([mid])

    def _measure_fingerprint(self, rec: dict | None) -> str:
        """计量时的请求前缀指纹（与写入 usage 时的 _prefix_fingerprint 同口径）。

        计算失败返回空串（正常指纹是 sha256 十六进制，永不匹配），让计量退回
        全量估算；不能用 None——None 在 measure_context 里表示「跳过指纹校验」。
        """
        try:
            if rec is not None and baseline.is_valid_record(rec):
                state = rec["state"]
                return self._prefix_fingerprint(
                    state.get("system"), rec, state.get("tools") or []
                )
            return self._prefix_fingerprint("", None, [])
        except Exception:  # noqa: BLE001 —— 指纹失败退回全量估算
            return ""

    def _measure_usage(self, messages: list[dict], record: dict | None = None) -> tuple[int, str]:
        """返回 (used, source)：最后一条带 usage 的 assistant 锚点 + 其后增量。"""
        rec = self._resolve_baseline_record(record)
        try:
            overhead = self._prompt_overhead_tokens(rec)
        except TypeError:
            # 兼容测试中替换成零参数 callable 的 _prompt_overhead_tokens
            overhead = self._prompt_overhead_tokens()
        try:
            raw = self.ctx.get_messages_with_header()
        except Exception:  # noqa: BLE001 —— 取不到原始视图时退回全量估算
            raw = None
        raw_messages = raw if isinstance(raw, list) else None
        fingerprint = self._measure_fingerprint(rec)
        epoch = self._context_epoch()
        client = getattr(self.runner, "client", None)
        model_name = str(getattr(client, "model_name", "") or "")
        base_url = str(getattr(client, "base_url", "") or "")
        server_usage = self._state_server_usage()
        inline_keys: set[str] | None = None
        try:
            anchor_usage = None
            matched = match_server_usage(
                server_usage,
                fingerprint=fingerprint,
                epoch=epoch,
                model=model_name,
                base_url=base_url,
                allow_relaxed=True,
            )
            if matched is not None:
                anchor_usage = matched
            else:
                anchor = find_usage_anchor(
                    raw_messages if raw_messages is not None else messages,
                    fingerprint=fingerprint,
                    epoch=epoch,
                    model=model_name,
                    base_url=base_url,
                    allow_relaxed=True,
                )
                if anchor is not None:
                    anchor_usage = anchor[1]
            if anchor_usage is not None and anchor_usage.get("inline_images"):
                inline_keys = set(self._collect_inline_image_keys())
        except Exception:  # noqa: BLE001 —— 取不到当前内联集合时退回规则判断
            inline_keys = None
        try:
            used, source = measure_context(
                messages,
                raw_messages=raw_messages,
                server_usage=server_usage,
                fingerprint=fingerprint,
                epoch=epoch,
                overhead=int(overhead or 0),
                demoted_paths=set(),
                image_mode=self._image_mode(),
                current_turn_id=self._effective_turn_id(),
                inline_keys=inline_keys,
                count=self.ctx.count_messages_tokens,
                model=model_name,
                base_url=base_url,
            )
        except Exception:  # noqa: BLE001 —— 计量异常退回全量估算
            used, source = self.ctx.count_messages_tokens(messages) + int(overhead or 0), "estimate"
        self._measure_source = source
        return used, source

    def _measure_context(self, messages: list[dict], record: dict | None = None) -> int:
        """完整请求 token 估算：usage 锚点 + 新增消息；不满足条件时全量估算。"""
        used, _ = self._measure_usage(messages, record)
        return used

    def _context_budget(self, messages: list[dict],
                        record: dict | None = None) -> ContextBudget:
        """当前上下文预算（计量 + 阈值线）；触发、日志、/context 共用。"""
        self._measure_source = "estimate"
        used = self._measure_context(messages, record)
        return compute_budget(
            used,
            self._window_tokens(),
            getattr(getattr(self.runner, "model", None), "max_output_tokens", 0),
            source=getattr(self, "_measure_source", "estimate"),
        )

    def _window_tokens(self) -> int:
        """模型上下文工作预算；配置缺失/非正数时回退默认值并告警一次。

        路由/模型配置异常时不能让压缩守卫静默失明（窗口 0 会让阈值变 0、
        或让压力检查直接 return False）；统一兜底到 DEFAULT_MAX_CONTEXT_TOKENS。
        """
        raw = getattr(getattr(self.runner, "model", None), "max_context_tokens", 0)
        try:
            tokens = int(raw or 0)
        except (TypeError, ValueError):
            tokens = 0
        if tokens > 0:
            return tokens
        if not self._window_warned:
            self._window_warned = True
            logger.warning(
                "[上下文] 模型 max_context_tokens 缺失或非正数（%r），回退默认 %s token",
                raw, DEFAULT_MAX_CONTEXT_TOKENS,
            )
        return DEFAULT_MAX_CONTEXT_TOKENS

    def _context_ratio(self, messages: list[dict],
                       record: dict | None = None) -> tuple[int, int, float]:
        """完整请求估算 token / 模型工作预算，返回 (tokens, max_tokens, ratio)。"""
        max_tokens = self._window_tokens()
        tokens = self._measure_context(messages, record)
        return tokens, max_tokens, tokens / max_tokens

    def _last_user_input_message(self) -> tuple[int, str]:
        """最近一次真实用户输入（all_messages 下标 + 文本）；无则 (-1, "")。

        跳过工具结果、摘要、循环警告、后台通知等合成消息——它们是本轮中途产物，
        不是「本轮初始用户输入」。
        """
        # 与 is_real_user_input 的区别：保留 pinned（任务锚点也是本轮的初始输入）。
        attachment_idx: int | None = None
        for idx in range(len(self.runner.messages) - 1, -1, -1):
            msg = self.runner.messages[idx]
            if not self.runner.context.is_message_in_context(msg):
                continue
            role = msg.get("role")
            if role != "user":
                # 已越过附件又遇到 assistant/system：说明附件后没有正文，
                # 不回退到上一轮的任务描述
                if attachment_idx is not None:
                    return attachment_idx, "（用户发送了附件）"
                continue
            meta = msg.get("meta") or {}
            if meta.get("attachment") or meta.get("separate"):
                if attachment_idx is None:
                    attachment_idx = idx
                continue
            if any(meta.get(key) for key in USER_TEXT_SKIP_META):
                continue
            content = msg.get("content")
            if isinstance(content, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content
            ):
                continue
            text = real_user_text(msg, join_all=True)
            if text.strip():
                return idx, text
            if attachment_idx is not None:
                # 纯附件回合（正文为空）：不要回退到上一轮的任务描述
                return attachment_idx, "（用户发送了附件）"
        if attachment_idx is not None:
            return attachment_idx, "（用户发送了附件）"
        return -1, ""

    def _last_user_input_text(self) -> str:
        return self._last_user_input_message()[1]

    def _maybe_subagent_wrapup(self, budget: ContextBudget) -> bool:
        """worker/lite 收尾提示（用量达到警告线或迭代额度 90%，每次执行一次）。"""
        runner = self.runner
        iterations = int(self.ctx.turn_iterations or 0)
        max_iter = int(getattr(runner, "max_iterations", 0) or 0)
        iter_ratio = iterations / max_iter if max_iter > 0 else 0.0
        token_hit = budget.max_tokens > 0 and budget.used >= budget.warn_line
        if not token_hit and iter_ratio < SUBAGENT_WRAPUP_RATIO:
            return False
        if self.ctx.wrapup_triggered:
            return False
        self.ctx.wrapup_triggered = True
        from core.session_runner_runtime.events import prepare_turn_boundary
        from core.session_runner_runtime.prompts import SUBAGENT_WRAPUP_PROMPT

        # 尾部可能刚插入 system 事件（预算 / 循环警告）：先转 pending，
        # 下一次 run_round 会把它排在 wrapup 用户消息之后，保持 user → system → assistant。
        prepare_turn_boundary(runner)
        runner.add_message("user", SUBAGENT_WRAPUP_PROMPT, meta={"agent_wrapup": True})
        logger.info(
            f"[上下文] 子代理收尾提示: used={budget.used:,} warn_line={budget.warn_line:,} "
            f"iterations={iterations}/{max_iter}"
        )
        return True

    def _sync_compact_breaker_scope(self) -> None:
        """模型/端点/会话切换后清零 L2 连续失败计数。"""
        client = getattr(self.runner, "client", None)
        scope = "|".join([
            str(getattr(client, "model_name", "") or ""),
            str(getattr(client, "base_url", "") or ""),
            str(getattr(self.runner, "master_session_id", "") or ""),
        ])
        if scope != self._compact_failure_scope:
            self._compact_failure_scope = scope
            self._compact_failures = 0

    def _maybe_emit_context_warning(self, budget: ContextBudget) -> None:
        """达到警告线且本压缩周期未发过时，插入一条模型可见 [context] 警告。"""
        from core.session_runner_runtime.events import (
            add_system_event,
            has_context_warning,
        )

        if has_context_warning(self.runner):
            return
        ratio = budget.ratio
        add_system_event(
            self.runner,
            f"[context] 估算上下文已用 {budget.used:,} / {budget.max_tokens:,}（{ratio:.0%}），"
            f"剩余 {budget.remaining:,}。\n"
            "即将自动压缩历史；请把关键状态写入文件，或先给出阶段总结，避免细节被摘要丢失。",
            {"context_warning": True},
        )

    def _auto_compact_instruction(self) -> str:
        """L2 压缩指令：摘要模板 + 当前任务原文（防回合中途压缩丢失当前目标）。"""
        _, user_text = self._last_user_input_message()
        instruction = self._SUMMARY_INSTRUCTION_TEMPLATE.format(split_idx=0)
        if user_text:
            instruction += (
                "\n\n## Current Task (Keep Verbatim, Do Not Summarize)\n"
                f"{user_text}\n"
            )
        return instruction

    def _try_auto_compact(self, record: dict | None = None) -> bool:
        """L2 full compact；成功返回 True（同一请求轮次最多执行一次）。"""
        self._sync_compact_breaker_scope()
        if self._compact_failures >= MAX_CONSECUTIVE_COMPACT_FAILURES:
            logger.warning(
                "[上下文] L2 自动压缩连续失败 %d 次，跳过本次尝试",
                self._compact_failures,
            )
            return False
        if self._l2_attempted_round:
            return False
        self._l2_attempted_round = True
        try:
            before, after = self._perform_full_compact(
                KEEP_USER_MESSAGES,
                reason="上下文达到 L2 自动压缩线",
                instruction=self._auto_compact_instruction(),
                record=record,
            )
        except Exception as e:  # noqa: BLE001 —— 压缩失败不直接中断，交给阻断线兜底
            self._compact_failures += 1
            logger.warning(f"[上下文] L2 自动压缩失败: {e}")
            return False
        if after < before:
            self._compact_failures = 0
            from core.session_runner_runtime.events import clear_context_warnings

            clear_context_warnings(self.runner)
            # 保留上一次响应的 cache_read 基线：下一轮响应据此检测压缩造成的
            # 缓存失效并归因 L2（压缩标记只解释紧接着的一次响应）
            self.runner.cache_state.on_compression(2)
            return True
        self._compact_failures += 1
        logger.warning("[上下文] L2 自动压缩未生效（消息不足或摘要失败）")
        return False

    @staticmethod
    def _context_blocked_message(budget: ContextBudget) -> str:
        return (
            f"上下文已满且自动压缩未生效（已用 {budget.used:,} / {budget.max_tokens:,}），"
            "请清理历史、手动压缩或换模型"
        )

    def _enforce_context_pressure(self, messages: list[dict],
                                  record: dict | None = None,
                                  budget: ContextBudget | None = None) -> bool:
        """请求前上下文阈值处理；返回消息是否被修改（需要重新投影）。

        - worker/lite：不做警告/L2/阻断，满足警告线或迭代 90% 时插入收尾提示；
        - master：达到警告线发一次 [context] 警告；达到 L2 线立即全压缩（允许回合
          中途）；达到阻断线且无法完成压缩时抛 ContextBlockedError（不发主请求）。
        """
        if budget is None:
            budget = self._context_budget(messages, record)

        if self.ctx.mode == "autonomous":
            return self._maybe_subagent_wrapup(budget)

        self._sync_compact_breaker_scope()
        if budget.max_tokens > 0 and budget.used >= budget.warn_line:
            self._maybe_emit_context_warning(budget)

        changed = False
        if budget.max_tokens > 0 and budget.used >= budget.compact_line:
            changed = self._try_auto_compact(record)
            if changed:
                refreshed = self.build_projected_messages()
                budget = self._context_budget(refreshed, record)

        if budget.max_tokens > 0 and budget.used >= budget.block_line:
            raise ContextBlockedError(self._context_blocked_message(budget))
        return changed

    def _repair_messages(self) -> None:
        """正常修复环节（每轮 LLM 调用前）：修复 tool_use / tool_result 配对。

        修复只保证消息序列满足 API 的配对要求，不缩减上下文、不记入压缩时间线；
        悬挂 tool_use 的占位仍由 ``_prepare_messages_for_llm(pad_dangling=True)`` 补。
        """
        invalidated = message_repair.repair_tool_pairs(
            self.runner.messages, on_invalidate=self._record_invalidated_message,
        )
        if invalidated > 0:
            logger.info(f"[消息修复] 标记 {invalidated} 条消息无效")
            self.ctx.invalidate_message_cache()
            cache_state = getattr(self.runner, "cache_state", None)
            on_repair = getattr(cache_state, "on_repair", None)
            if callable(on_repair):
                on_repair()

    def _check_and_compress(self, record: dict | None = None) -> None:
        """每次主请求前的两层压缩。

        L1：达到 L1 线时按最早顺序降级图片（8 张一批，直到滞回目标线或无图）；
        master：警告线发 [context] 警告、L2 线立即全压缩、阻断线抛错不发请求；
        worker/lite：仅 L1 + 收尾提示（见 _enforce_context_pressure）。
        请求体超 10MB 的应急图片替换保留作兜底。
        """
        self._l2_attempted_round = False
        messages = self.build_projected_messages()
        budget = self._context_budget(messages, record)

        if budget.max_tokens > 0 and budget.used >= budget.l1_line:
            added = self._demote_oldest_images(
                record=record, soft_limit=budget.l1_line, target=budget.l1_target,
            )
            if added:
                logger.info(
                    f"[上下文] L1 图片降级: {added} 张（used={budget.used:,} / "
                    f"{budget.max_tokens:,}，线 {budget.l1_line:,} → 目标 {budget.l1_target:,}）"
                )
                self._record_compaction_event(
                    f"[上下文压缩] L1 图片压缩：降级 {added} 张图片",
                    {"layer": 1, "images_demoted": added},
                )
                cache_state = getattr(self.runner, "cache_state", None)
                on_compression = getattr(cache_state, "on_compression", None)
                if callable(on_compression):
                    on_compression(1)
                messages = self.build_projected_messages()
                budget = self._context_budget(messages, record)

        if self._enforce_context_pressure(messages, record, budget=budget):
            messages = self.build_projected_messages()

        # Layer 1（应急）：请求体过大时替换旧图片
        body_size = self._estimate_request_body_size(messages)
        logger.debug(f"[上下文] 估算请求体大小: {body_size:,} 字节 ({body_size/1024/1024:.2f} MB)")

        if body_size > MAX_REQUEST_BODY_EMERGENCY_BYTES:
            if logger.isEnabledFor(logging.DEBUG):
                # 详细分析大小分布
                text_size = 0
                image_size = 0
                tool_size = 0
                for btype, data in self.iter_content_blocks(messages):
                    if btype in ("text", "tool_result_text", "tool_result_str"):
                        text_size += len(data.encode('utf-8')) if isinstance(data, str) else len(data)
                    elif btype == "tool_use":
                        tool_size += len(json.dumps(data.get("input", {}), ensure_ascii=False).encode('utf-8'))
                    elif btype in ("tool_result_image", "image"):
                        image_size += len(data)
                logger.debug(f"[上下文] 大小分布: 文本={text_size:,}B, 图片={image_size:,}B, 工具={tool_size:,}B")

            logger.info("[上下文] 请求体过大，正在降级图片为引用...")
            if self._image_mode() == "current_turn":
                # current_turn：数量/字节预算已在上一步执行；这里只记录，不重复降级
                logger.debug("[上下文] current_turn 模式由请求级图片预算处理，跳过 L1 图片压缩")
            else:
                saved = self._mark_old_images_invalid(max_body_size=MAX_REQUEST_BODY_EMERGENCY_BYTES)
                if saved > 0:
                    logger.info(f"[上下文] 图片替换完成，节省 {saved} 字节")
                    self.runner.cache_state.on_compression(1)
                    self._record_compaction_event(
                        f"[上下文压缩] L1 图片压缩：替换旧图片，节省 {saved} 字节",
                        {"layer": 1, "bytes_saved": saved},
                    )

        # 上述各层压缩都可能原地修改 self.messages，统一失效 valid 缓存
        self.ctx.invalidate_message_cache()

    def _perform_full_compact(
        self,
        keep_user_messages: int,
        *,
        next_steps: str | None = None,
        reason: str = "",
        split_idx: int | None = None,
        keep_tokens: int | None = None,
        instruction: str | None = None,
        record: dict | None = None,
    ) -> tuple[int, int]:
        """Full auto compact（委托 compaction 提供者）。"""
        return compaction.perform_full_compact(
            self.runner, self, keep_user_messages,
            next_steps=next_steps, reason=reason, split_idx=split_idx,
            keep_tokens=keep_tokens, instruction=instruction,
            record=record,
        )

    _SUMMARY_INSTRUCTION_TEMPLATE = compaction.SUMMARY_INSTRUCTION_TEMPLATE

    def _summarize_messages(
        self,
        split_idx: int = 0,
        *,
        instruction: str | None = None,
        pending_tool_use_id: str = "",
        system_prompt: str | list[str] | None = None,
        messages_snapshot: list[dict] | None = None,
        image_state: dict | None = None,
        max_tokens: int | None = None,
    ) -> str:
        """Cache-aware 摘要（委托 compaction 提供者）。"""
        return compaction.summarize_messages(
            self.runner, self,
            split_idx=split_idx,
            instruction=instruction,
            pending_tool_use_id=pending_tool_use_id,
            system_prompt=system_prompt,
            messages_snapshot=messages_snapshot,
            image_state=image_state,
            max_tokens=max_tokens,
        )

    @staticmethod
    def pad_dangling_in_messages(
        messages: list[Message],
        exclude_ids: set[str] | None = None,
    ) -> None:
        """为快照副本里的悬挂 tool_use 补占位，可排除当前调用 id。"""
        exclude = exclude_ids or set()
        answered: set[str] = set()
        for msg in messages:
            if not isinstance(msg.content, list):
                continue
            for block in msg.content:
                if isinstance(block, ToolResultBlock) and block.tool_use_id:
                    answered.add(block.tool_use_id)

        pending: list[tuple[int, list[str]]] = []
        for idx, msg in enumerate(messages):
            if not isinstance(msg.content, list):
                continue
            ids = [
                block.id for block in msg.content
                if isinstance(block, ToolCallBlock) and block.id
                and block.id not in answered and block.id not in exclude
            ]
            if ids:
                pending.append((idx, ids))

        for idx, ids in reversed(pending):
            messages.insert(
                idx + 1,
                Message(role="user", content=[
                    ToolResultBlock(
                        tool_use_id=tool_use_id,
                        content="[interrupted]",
                        is_error=True,
                    )
                    for tool_use_id in ids
                ]),
            )

    def summarize_for_handoff(
        self,
        next_steps: str,
        reason: str = "",
        pending_tool_use_id: str = "",
    ) -> str:
        """Build a handoff document with cache-aware prefix sharing."""
        instruction = build_handoff_document(next_steps, reason)
        return self._summarize_messages(
            instruction=instruction,
            pending_tool_use_id=pending_tool_use_id,
            system_prompt=None,
        )

    def summarize_for_exhaustion(self) -> str:
        """迭代额度耗尽时的兜底交接总结（单次无工具 LLM 调用，不占迭代）。

        模型一直调工具直到额度用尽时，消息里往往没有可用的收尾正文；
        直接回给主代理只剩「Exceeded max iterations」，主代理无从判断进度，
        只会原样重派同一任务。这里以 ``tools=None`` 发起一次 LLM 调用，
        杜绝兜底调用再次触发工具循环；失败/为空返回 ""，由调用方回退。
        """
        runner = self.runner
        ctx = self.ctx
        if ctx.is_stopped:
            return ""
        from core.session_runner_runtime.prompts import EXHAUSTION_SUMMARY_PROMPT

        # 尾部悬挂的 tool_use 必须补占位，否则请求被 API 拒绝
        self.ctx.pad_dangling_tool_results()
        api_messages = self._prepare_messages_for_llm(
            pad_dangling=False, force_reference=True, include_baseline=False
        )
        api_messages.append(Message(role="user", content=EXHAUSTION_SUMMARY_PROMPT))
        record = self._aux_baseline_record()
        system_prompt = record["state"]["system"] if record else ""
        try:
            response = runner.client.chat(
                messages=api_messages,
                system=system_prompt,
                tools=None,
                session_id=ctx.master_session_id,
            )
        except Exception as e:  # noqa: BLE001 —— 兜底总结失败不阻断收尾
            logger.warning(f"[SessionRunner:{ctx.role}] 兜底总结调用失败: {e}")
            return ""

        usage = getattr(response, "usage", None)
        model = getattr(response, "model", "") or ""
        if not isinstance(model, str):
            model = ""
        if usage is not None:
            try:
                ctx.update_usage(
                    input_tokens=int(usage.input_tokens or 0),
                    output_tokens=int(usage.output_tokens or 0),
                    api_calls=1,
                    cache_read_tokens=int(usage.cache_read_tokens or 0),
                    cache_creation_tokens=int(usage.cache_write_tokens or 0),
                    model=model,
                    kind="compact",
                )
            except (AttributeError, TypeError, ValueError):
                pass

        text = response.get_text()
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            return ""
        # 成功才写入历史：失败时不留下无回复的收尾提示
        runner.add_message(
            "user", [{"type": "text", "text": EXHAUSTION_SUMMARY_PROMPT}],
            meta={"budget": "wrapup"},
        )
        runner.add_message("assistant", text, meta={"model": model})
        return text

    def maybe_full_compact_for_user_input(
        self, user_text: str, extra_messages: list[dict] | None = None,
    ) -> None:
        """Compact before a new user turn, using the input as the next task."""
        if not user_text or not user_text.strip():
            return
        if not self.runner.get_valid_messages():
            return
        record = self._ensure_round_baseline()
        self._repair_messages()

        messages = self.build_projected_messages()
        budget = self._context_budget(messages, record)
        projected = (
            budget.used
            + approx_token_count(user_text)
            + approx_messages_tokens(extra_messages)
        )
        if projected < budget.compact_line:
            return

        self._sync_compact_breaker_scope()
        if self._compact_failures >= MAX_CONSECUTIVE_COMPACT_FAILURES:
            logger.warning(
                "[上下文] L2 自动压缩连续失败 %d 次，跳过用户输入前的压缩尝试",
                self._compact_failures,
            )
            return
        logger.info(
            f"[上下文] 用户输入触发 L2 全压缩: projected={projected:,} >= "
            f"{budget.compact_line:,}（used={budget.used:,} {budget.source}）"
        )
        try:
            before, after = self._perform_full_compact(
                KEEP_USER_MESSAGES,
                next_steps=user_text,
                reason="用户新输入触发的全压缩",
                record=record,
            )
        except Exception as e:
            self._compact_failures += 1
            logger.warning(f"[上下文] 用户输入全压缩失败: {e}")
            return
        if after < before:
            self._compact_failures = 0
            from core.session_runner_runtime.events import clear_context_warnings

            clear_context_warnings(self.runner)
            self.runner.cache_state.on_compression(2)
        else:
            self._compact_failures += 1

    def _mark_old_images_invalid(self, max_body_size: int = 3_000_000) -> int:
        """请求体应急：按载体从旧到新推进水位，直到估算请求体低于上限。

        只改请求副本与水位（``state.json.context.pruned_images``），不再改写
        存储消息；返回节省的估算字节数。
        """
        entries = self._inline_carrier_info()
        if not entries:
            return 0
        projected = self._project_resolved_messages(
            self._resolved_messages(), latch_budget=False,
        )
        initial = self._estimate_request_body_size(projected)
        if initial <= max_body_size:
            return 0
        body = initial
        for cid, _count, _size in entries:
            if body <= max_body_size:
                break
            self._set_image_watermark(cid)
            projected = self._project_resolved_messages(
                self._resolved_messages(), latch_budget=False,
            )
            body = self._estimate_request_body_size(projected)
        return max(0, initial - body)

    def _mark_all_images_invalid(self) -> int:
        """413 去图重试：水位推进到最后一个内联载体，返回降级的图片张数。"""
        entries = self._inline_carrier_info()
        if not entries:
            return 0
        self._set_image_watermark(entries[-1][0])
        return sum(c for _, c, _ in entries)

    # ========== Token 计数 & 请求体大小 ==========

    @staticmethod
    def iter_content_blocks(messages: list[dict]):
        """Yield (block_type, data) for each content element."""
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, str):
                yield ("text", content)
            elif isinstance(content, list):
                for block in content:
                    btype = block.get("type", "")
                    if btype == "text":
                        yield ("text", block.get("text", ""))
                    elif btype == "image":
                        yield ("image", block.get("source", {}).get("data", ""))
                    elif btype == "tool_use":
                        yield ("tool_use", block)
                    elif btype == "tool_result":
                        rc = block.get("content", "")
                        if isinstance(rc, list):
                            for sub in rc:
                                stype = sub.get("type", "")
                                if stype == "text":
                                    yield ("tool_result_text", sub.get("text", ""))
                                elif stype == "image":
                                    yield ("tool_result_image", sub.get("source", {}).get("data", ""))
                        else:
                            yield ("tool_result_str", str(rc))

    def _estimate_request_body_size(self, messages: list[dict]) -> int:
        """Estimate JSON request body size in bytes (delegates to module helper)."""
        return estimate_request_body_size(messages)

    @staticmethod
    def _image_omitted_text(block: dict) -> str:
        """非多模态模型的图片降级文本；能取到路径时带上，便于模型/用户定位文件。"""
        meta = block.get("meta")
        source = block.get("source") if isinstance(block.get("source"), dict) else {}
        path = str(
            (meta.get("path") if isinstance(meta, dict) else "")
            or source.get("path") or block.get("path") or ""
        )
        if path:
            return f"[image not sent: model has no image input; file: {path}]"
        return "[image not sent: model has no image input]"

    def _strip_images_from_messages(self, messages: list[dict]) -> list[dict]:
        """Strip images from messages for non-multimodal models."""
        result = []
        for msg in messages:
            content = msg.get("content", "")
            if not isinstance(content, list):
                result.append(msg)
                continue

            changed = False
            new_content = []
            for block in content:
                if not isinstance(block, dict):
                    new_content.append(block)
                    continue
                if block.get("type") == "image":
                    changed = True
                    new_content.append({
                        "type": "text",
                        "text": self._image_omitted_text(block),
                    })
                    continue
                if block.get("type") != "tool_result":
                    new_content.append(block)
                    continue
                rc = block.get("content", "")
                if not isinstance(rc, list):
                    new_content.append(block)
                    continue
                new_sub = []
                for sub in rc:
                    if isinstance(sub, dict) and sub.get("type") == "image":
                        changed = True
                        new_sub.append({
                            "type": "text",
                            "text": self._image_omitted_text(sub),
                        })
                    else:
                        new_sub.append(sub)
                new_content.append({**block, "content": new_sub})
            result.append({**msg, "content": new_content} if changed else msg)
        return result

    # ========== LLM 调用 ==========

    @staticmethod
    def _convert_to_message_objects(messages: list[dict]) -> list[Message]:
        """Convert dict-based messages to Message objects.

        Internal helper for passing messages to LLMClient.
        """
        return [Message.from_dict(msg) for msg in messages]

    def _prepare_messages_for_llm(
        self,
        *,
        pad_dangling: bool = True,
        resolve_results: bool = True,
        force_reference: bool = False,
        include_baseline: bool = True,
        record: dict | None = None,
        inline_images_out: list[dict] | None = None,
    ) -> list[Message]:
        """Build Message objects for the LLM API from runner.messages.

        共享的消息预处理管道（non-streaming / streaming / 413 重试 / 超时兜底）。
        ``pad_dangling``：为悬挂 tool_use 补占位（重试或超时兜底路径已修补过，跳过）。
        ``resolve_results``：从外部文件解析工具输出并剥离内部 meta
        （413 重试路径会重复调用，已解析过的 block 会被跳过，保持幂等）。
        ``force_reference``：图片全部降级为路径引用（摘要/交接用，避免重复发送 base64）。
        ``include_baseline``：是否虚拟注入基线 ``user_blocks`` 到请求消息视图
        （仅注入一次；``record=None`` 取最后基线记录或临时只读采集，不写盘）。
        """
        if pad_dangling:
            self.ctx.pad_dangling_tool_results()
        messages = self.ctx.get_messages_with_header()
        if include_baseline:
            rec = self._resolve_baseline_record(record)
            if baseline.is_valid_record(rec):
                messages = baseline.inject_user_blocks(
                    messages, rec["state"].get("user_blocks") or []
                )
        return self._messages_to_api(
            messages,
            resolve_results=resolve_results,
            force_reference=force_reference,
            inline_images_out=inline_images_out,
        )

    def _messages_to_api(
        self,
        messages: list[dict],
        *,
        resolve_results: bool = True,
        force_reference: bool = False,
        image_turn_id: str | None = None,
        demoted_ids: set[str] | None = None,
        latch_budget: bool = True,
        inline_images_out: list[dict] | None = None,
    ) -> list[Message]:
        """消息列表 → API Message 对象；主请求与摘要快照共用同一条管道。"""
        if resolve_results:
            messages = self._resolve_tool_results(messages)
        # 图片投影/预算依赖 meta（turn_id/path），必须在剥离内部元数据之前执行
        demoted = (
            set(demoted_ids) if demoted_ids is not None
            else self._demoted_carrier_ids()
        )
        if self._image_mode() == "current_turn" or force_reference or demoted:
            # full 模式不按 turn 投影，只应用水位/超大图；current_turn 才按回合
            turn_id = (
                image_turn_id if image_turn_id is not None
                else self._effective_turn_id()
            ) if self._image_mode() == "current_turn" else ""
            messages = project_images_for_request(
                messages,
                turn_id,
                force_reference=force_reference,
                demoted_ids=demoted,
            )
        if not force_reference:
            messages = self._apply_image_budget(
                messages, latch=latch_budget, demoted_ids=demoted,
            )
        if "image" not in (self.runner.model.input or []):
            # 先降级再剥 meta：降级文本要读 meta.path
            messages = self._strip_images_from_messages(messages)
        if inline_images_out is not None:
            inline_images_out[:] = collect_inline_image_entries(messages)
        if resolve_results:
            messages = self._strip_meta_from_messages(messages)
        return self._convert_to_message_objects(messages)

    def _call_llm(
        self,
        streaming: bool = False,
        system_prompt: str | list[str] = "",
        *,
        messages=None,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
        record: dict | None = None,
    ) -> LLMResponse:
        """Call LLM with optional streaming.

        Args:
            streaming: Whether to use streaming mode
            system_prompt: System prompt to use
            messages: ``llm/pre-call`` 监听器给出的消息覆盖（None = 现算）
            max_tokens: 监听器给出的输出上限覆盖
            tools: 本次请求的 tools schema（None 回退 ``runner.tool_schemas``）
            record: 本次请求使用的基线记录（传给消息视图注入与前缀捕获）

        Returns:
            LLMResponse with content and usage

        Raises:
            RuntimeError: LLM 调用最终失败（内部重试耗尽后抛出，
                消息为 format_llm_error 生成的友好文本）。
                调用方需自行捕获处理——不抛会导致 Agent 把错误
                误判为正常完成。用户停止不视为错误（返回 stop_reason="stopped"）。
        """
        if streaming:
            return self._call_llm_streaming(
                system_prompt, messages=messages, max_tokens=max_tokens,
                tools=tools, record=record,
            )
        return self._call_llm_non_streaming(
            system_prompt, messages=messages, max_tokens=max_tokens,
            tools=tools, record=record,
        )

    def _drop_rejected_server_tool(self, exc: Exception, call_tools: list[dict]) -> str | None:
        """主请求 400 点名服务端联网工具（如网关误改写成 web_search_preview）时，
        把该工具在当前模型下标为不支持并重算可见性；返回被摘除的工具名（可重试），
        未命中返回 None。

        主请求不经过 ``server_web._run`` 的能力缺失处理，网关在对话请求这一层拒绝
        时没人能摘掉它；这里补上兜底，避免基线恢复的激活工具让每回合都 400。
        """
        from core.llm import server_web_capabilities as capabilities

        name = classify_rejected_server_tool(exc, call_tools)
        if name is None:
            return None
        if not any(isinstance(s, dict) and s.get("name") == name for s in call_tools):
            return None  # 本次请求里已经没有它（已摘除过），不再重复标记
        model = getattr(self.runner, "model", None)
        if not capabilities.mark_tool_unsupported(model, name):
            return None
        logger.warning(
            f"[LLM] 当前模型不支持服务端联网工具 {name!r}（主请求 400），"
            f"已摘除并重试一次: {str(exc)[:200]}"
        )
        fn = getattr(self.runner, "_apply_tool_visibility", None)
        if callable(fn):
            try:
                fn()
            except Exception:  # noqa: BLE001 —— 刷新失败不阻断重试
                logger.exception("[LLM] 刷新工具可见性失败")
        return name

    def _record_413_image_demotion(self, demoted) -> None:
        """413 去图重试属于 L1 图片压缩：记录事件并归因 L1。"""
        if not isinstance(demoted, int) or demoted <= 0:
            return
        logger.info(f"[上下文压缩] L1 图片压缩：413 降级 {demoted} 张图片")
        self._record_compaction_event(
            f"[上下文压缩] L1 图片压缩：降级 {demoted} 张图片",
            {"layer": 1, "images_demoted": demoted},
        )
        cache_state = getattr(self.runner, "cache_state", None)
        on_compression = getattr(cache_state, "on_compression", None)
        if callable(on_compression):
            on_compression(1)

    def _persist_before_retry(self) -> None:
        """413 去图重试前落盘：autonomous 写 exec 进度，interactive 写会话 schema。"""
        if self.ctx.mode == "autonomous":
            self.ctx.save_progress(self.ctx.turn_iterations, phase="running")
        else:
            self.runner.save_messages()

    def _prefix_fingerprint(self, system_prompt, record: dict | None = None,
                            tools: list[dict] | None = None) -> str:
        """请求前缀指纹：基线状态指纹 + 实际发送的 system/tools + 模型/端点。

        不含 ``baseline.id``：仅 ``request.interface`` 变化、state 未变时锚点仍有效。
        """
        rec = record if baseline.is_valid_record(record) else None
        client = getattr(self.runner, "client", None)
        payload = {
            "state": baseline.state_fingerprint(rec["state"]) if rec else "",
            "system": system_prompt if isinstance(system_prompt, (str, list)) else "",
            "tools": tools if isinstance(tools, list) else [],
            "model": str(getattr(client, "model_name", "") or ""),
            "base_url": str(getattr(client, "base_url", "") or ""),
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _capture_request_prefix(self, system_prompt, response, *,
                                record: dict | None = None,
                                tools: list[dict] | None = None,
                                inline_images: list[dict] | None = None) -> None:
        """记录本次请求的基线 id / 缓存统计 / 图片状态 / usage 锚点。

        必须捕获而不是事后重算：回合结束路由会把接口重置为 None，接口专属工具与
        system 的 interface_caps 段会变，重算出来的字节与上一次请求不同会静默 miss。
        新格式：usage 锚点写 ``state.json.context.usage``（仅有效返回覆盖，不写消息
        meta）；旧格式/无会话：保留 ``response.context_usage`` 与
        ``last_server_usage`` 兼容写入。
        """
        try:
            client = self.runner.client
            usage = getattr(response, "usage", None)
            rec = record if baseline.is_valid_record(record) else None
            prefix_tools = tools if tools is not None else self.runner.tool_schemas
            self.ctx.last_request_prefix = {
                "baseline_id": str(rec.get("id") or "") if rec else "",
                "model": str(getattr(client, "model_name", "") or ""),
                "base_url": str(getattr(client, "base_url", "") or ""),
                "session_id": self.runner.master_session_id,
                "cache_read": int(getattr(usage, "cache_read_tokens", 0) or 0) if usage else 0,
                "cache_write": int(getattr(usage, "cache_write_tokens", 0) or 0) if usage else 0,
                "image_state": {
                    "turn_id": self._effective_turn_id(),
                    "demoted_carriers": set(self._demoted_carrier_ids()),
                },
            }
            if usage:
                protocol = getattr(self.runner.model, "protocol", "")
                prompt_tokens = usage.prompt_tokens_total(protocol)
                raw_stop = getattr(response, "stop_reason", "")
                _log_call_usage(self.runner, usage, protocol,
                                getattr(response, "model", ""),
                                stop_reason=raw_stop if isinstance(raw_stop, str) else "")
                output_tokens = int(usage.output_tokens or 0)
                total = prompt_tokens + output_tokens
                session = self.ctx.session
                new_format = bool(
                    session is not None
                    and getattr(session, "_new_format", False) is True
                )
                if total > 0 and raw_stop != "stopped":
                    try:
                        overhead_tokens = int(self._prompt_overhead_tokens(rec) or 0)
                    except TypeError:
                        # 测试中替换成零参数 callable 的 _prompt_overhead_tokens
                        overhead_tokens = 0
                    captured_at = now_str()
                    context_usage = {
                        "version": CONTEXT_USAGE_VERSION,
                        "epoch": self._context_epoch(),
                        "total": total,
                        "prompt_tokens": prompt_tokens,
                        "output_tokens": output_tokens,
                        "input_tokens": int(usage.input_tokens or 0),
                        "cache_read_tokens": int(usage.cache_read_tokens or 0),
                        "cache_write_tokens": int(usage.cache_write_tokens or 0),
                        "model": str(getattr(client, "model_name", "") or ""),
                        "base_url": str(getattr(client, "base_url", "") or ""),
                        "protocol": protocol,
                        "fingerprint": self._prefix_fingerprint(
                            system_prompt, rec, prefix_tools or []
                        ),
                        "overhead_tokens": overhead_tokens,
                        "inline_images": list(inline_images or []),
                        "captured_at": captured_at,
                    }
                    if new_format:
                        session.set_server_usage(context_usage)
                        try:
                            response._usage_anchor_pending = True
                        except Exception:  # noqa: BLE001 —— 测试替身可能不支持赋值
                            pass
                    else:
                        try:
                            response.context_usage = context_usage
                        except Exception:  # noqa: BLE001 —— 测试替身可能不支持赋值
                            pass
                        # 旧格式/无会话：兼容保留 last_server_usage 展示口径
                        server_usage = {
                            "prompt_tokens": prompt_tokens,
                            "output_tokens": output_tokens,
                            "total_tokens": total,
                            "input_tokens": int(usage.input_tokens or 0),
                            "cache_read_tokens": int(usage.cache_read_tokens or 0),
                            "cache_write_tokens": int(usage.cache_write_tokens or 0),
                            "model": response.model or str(getattr(client, "model_name", "") or ""),
                            "protocol": protocol,
                            "captured_at": captured_at,
                        }
                        self.ctx.last_server_usage = server_usage
                        if session is not None:
                            session.metadata["last_server_usage"] = dict(server_usage)
        except Exception:  # noqa: BLE001 —— 捕获失败不影响主流程
            logger.debug("[suggest] 捕获请求前缀失败", exc_info=True)

    def _call_llm_non_streaming(
        self,
        system_prompt: str | list[str],
        *,
        messages=None,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
        record: dict | None = None,
    ) -> LLMResponse:
        """Non-streaming LLM call。``messages`` 非 None 时用它替代现算的请求体。"""
        call_tools = tools if tools is not None else self.runner.tool_schemas
        inline_images: list[dict] = []
        message_objects = (
            messages if messages is not None else self._prepare_messages_for_llm(
                include_baseline=True, record=record,
                inline_images_out=inline_images,
            )
        )

        try:
            call_start = time.monotonic()
            while True:
                try:
                    response = self.runner.client.chat(
                        messages=message_objects,
                        system=system_prompt,
                        tools=call_tools,
                        max_tokens=max_tokens,
                        session_id=self.runner.master_session_id,
                    )
                    break
                except Exception as drop_e:
                    # 主请求 400 点名服务端联网工具：标为不支持、摘除后原地重试一次
                    dropped = self._drop_rejected_server_tool(drop_e, call_tools)
                    if dropped is None:
                        raise
                    call_tools = [
                        s for s in call_tools
                        if not (isinstance(s, dict) and s.get("name") == dropped)
                    ]
            llm_retry.track_usage(
                self.runner, response, duration=time.monotonic() - call_start,
            )
            self._capture_request_prefix(
                system_prompt, response, record=record, tools=call_tools,
                inline_images=inline_images,
            )
            return response
        except Exception as e:
            # 413（请求体过大）应急去图重试；图片类 400 由请求预算提前避免
            if llm_retry.is_413_error(e):
                logger.warning("[LLM] 请求体过大，正在去图重试...")
                self._record_413_image_demotion(llm_retry.demote_images(self.runner))
                self._persist_before_retry()

                # 重新解析并按需降级当前回合图片；禁止发送 content=None。
                retry_inline_images: list[dict] = []
                retry_message_objects = self._prepare_messages_for_llm(
                    pad_dangling=False, include_baseline=True, record=record,
                    inline_images_out=retry_inline_images,
                )
                try:
                    retry_start = time.monotonic()
                    response = self.runner.client.chat(
                        messages=retry_message_objects,
                        system=system_prompt,
                        tools=call_tools,
                        session_id=self.runner.master_session_id,
                    )
                    llm_retry.track_usage(
                        self.runner, response,
                        duration=time.monotonic() - retry_start,
                    )
                    self._capture_request_prefix(
                        system_prompt, response, record=record, tools=call_tools,
                        inline_images=retry_inline_images,
                    )
                    return response
                except Exception as retry_e:
                    err_msg = self._format_llm_error(retry_e)
                    logger.error(f"[LLM] {err_msg}")
                    raise RuntimeError(err_msg) from retry_e

            err_msg = self._format_llm_error(e)
            logger.error(f"[LLM] {err_msg}")
            raise RuntimeError(err_msg) from e

    def _format_llm_error(self, e: Exception, info=None) -> str:
        """统一错误文案（委托 llm_retry 提供者）。"""
        return llm_retry.format_error(self.runner, e, info)

    def _call_llm_streaming(
        self,
        system_prompt: str | list[str],
        *,
        messages=None,
        max_tokens: int | None = None,
        tools: list[dict] | None = None,
        record: dict | None = None,
    ) -> LLMResponse:
        """Streaming LLM call. Think content passes through as-is."""
        call_tools = tools if tools is not None else self.runner.tool_schemas
        text_parts: list[str] = []
        # 首 token 时刻（thinking/text 任一 delta 先到者），用于拆分预填充与生成时段
        first_delta_at: list[float | None] = [None]
        # 思考耗时：首个 thinking delta → 首个 text delta；无正文（思考后直接调工具）
        # 时取最后一个 thinking delta，避免把工具参数生成时间算进思考。
        first_thinking_at: list[float | None] = [None]
        thinking_end_at: list[float | None] = [None]

        def on_text_delta(text: str):
            if first_delta_at[0] is None:
                first_delta_at[0] = time.monotonic()
            if first_thinking_at[0] is not None:
                thinking_end_at[0] = time.monotonic()
            text_parts.append(text)
            if text:
                self.emit_text_delta(text)

        def on_thinking_delta(thinking: str):
            if first_delta_at[0] is None:
                first_delta_at[0] = time.monotonic()
            if first_thinking_at[0] is None:
                first_thinking_at[0] = time.monotonic()
            thinking_end_at[0] = time.monotonic()
            self.emit_thinking_delta(thinking)

        inline_images: list[dict] = []
        message_objects = (
            messages if messages is not None else self._prepare_messages_for_llm(
                include_baseline=True, record=record,
                inline_images_out=inline_images,
            )
        )

        # 重试配置（常量归 llm_retry 提供者，避免两处漂移）
        max_retries = llm_retry.MAX_RETRIES
        retry_delays = list(llm_retry.RETRY_DELAYS)
        images_stripped = False
        attempt_start = time.monotonic()

        for attempt in range(max_retries + 1):
            try:
                attempt_start = time.monotonic()
                first_delta_at[0] = None
                first_thinking_at[0] = None
                thinking_end_at[0] = None
                while True:
                    try:
                        response = self.runner.client.chat_stream(
                            messages=message_objects,
                            system=system_prompt,
                            tools=call_tools,
                            max_tokens=max_tokens,
                            on_text=on_text_delta,
                            on_thinking=on_thinking_delta,
                            stop_check=lambda: self.ctx.is_stopped,
                            session_id=self.runner.master_session_id,
                        )
                        break
                    except Exception as drop_e:
                        # 主请求 400 点名服务端联网工具：标为不支持、摘除后原地重试。
                        # 典型：网关把普通 function 工具 web_search 误改写成
                        # web_search_preview。每轮摘掉一个，工具不在列表即跳出。
                        dropped = self._drop_rejected_server_tool(drop_e, call_tools)
                        if dropped is None:
                            raise
                        call_tools = [
                            s for s in call_tools
                            if not (isinstance(s, dict) and s.get("name") == dropped)
                        ]
                if first_thinking_at[0] is not None:
                    ended = thinking_end_at[0] or time.monotonic()
                    response.thinking_duration_ms = max(
                        0, int((ended - first_thinking_at[0]) * 1000)
                    )
                # 成功，跳出重试循环
                break
            except InterruptedError:
                logger.info("[LLM] 已中断")
                return LLMResponse(
                    content=[TextBlock(text="".join(text_parts))],
                    stop_reason="stopped",
                )
            except Exception as e:
                # 最后一次重试仍失败
                if attempt == max_retries:
                    err_msg = self._format_llm_error(e)
                    logger.error(f"[LLM] {err_msg}")
                    raise RuntimeError(err_msg) from e

                # 413：去掉图片后重试（只做一次）
                if llm_retry.is_413_error(e) and not images_stripped:
                    logger.warning("[LLM] 请求体过大，正在去掉图片重试...")
                    self._record_413_image_demotion(llm_retry.demote_images(self.runner))
                    self._persist_before_retry()
                    self.emit_retry_clear()
                    text_parts.clear()
                    images_stripped = True

                    # 重新组装；当前模式只降级当前回合图片，历史图已是引用。
                    inline_images = []
                    message_objects = self._prepare_messages_for_llm(
                        pad_dangling=False, include_baseline=True, record=record,
                        inline_images_out=inline_images,
                    )
                else:
                    # 统一 taxonomy（三态之二/三）：非瞬态（quota/auth/context_length/
                    # bad_request）立即放弃，不消耗剩余重试次数——原来 quota 429 也会空等 3 次。
                    info = classify_llm_error(e, self.runner.client.base_url if self.runner.client else "")
                    if not info.should_retry:
                        err_msg = self._format_llm_error(e, info)
                        logger.error(f"[LLM] {err_msg}")
                        raise RuntimeError(err_msg) from e

                    # 瞬态错误：退避重试（尊重 Retry-After），分段 sleep 期间响应停止请求
                    delay = info.retry_after_s if info.retry_after_s is not None else retry_delays[attempt]
                    logger.warning(f"[LLM] 请求失败 ({info.kind}，尝试 {attempt + 1}/{max_retries + 1})，{delay:.0f}s 后重试")
                    for _ in range(int(delay * 10)):
                        if self.ctx.is_stopped:
                            return LLMResponse(
                                content=[TextBlock(text="".join(text_parts))],
                                stop_reason="stopped",
                            )
                        time.sleep(0.1)
                    text_parts.clear()
                    self.emit_retry_clear()

        ttft = None
        if first_delta_at[0] is not None:
            ttft = first_delta_at[0] - attempt_start
        llm_retry.track_usage(
            self.runner, response,
            duration=time.monotonic() - attempt_start, ttft=ttft,
        )

        self._capture_request_prefix(
            system_prompt, response, record=record, tools=call_tools,
            inline_images=inline_images,
        )
        return response

    @staticmethod
    def _is_413_error(e: Exception) -> bool:
        """判断是否 413 请求体过大（委托 llm_retry 提供者）。"""
        return llm_retry.is_413_error(e)
