"""BaseSessionRunner - unified runner loop shared by the single SessionRunner class.

Provides shared infrastructure for runner execution:
- Message management (self.messages, delegated to ConversationStore)
- Tool execution / LLM calling / compression (delegated to TurnExecutor)

`core.session.session_runner.SessionRunner` subclasses this and customizes behavior via role JSON
(tools, system prompt blocks, user layers) instead of per-class overrides.

执行逻辑（LLM 调用/工具执行/压缩）已抽至 core.session_runner_runtime.TurnExecutor；
本类保留同名薄转发方法，web 层与测试对 runner 方法的调用接口不变。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from core.cache_state import CacheState
from core.config import Config
from core.kernel.turn_context import TurnContext
from core.llm import LLMClient, LLMResponse, Message
from core.media.image_pipeline import ensure_user_image_meta, read_image_budget
from core.output_sink import OutputSink
from core.session_runner_runtime.conversation import ConversationStore
from core.session_runner_runtime.executor import (
    RETRY_CLEAR_SENTINEL as RETRY_CLEAR_SENTINEL,
)
from core.session_runner_runtime.executor import (
    TurnExecutor,
)
from core.time_utils import now_str
from core.tools.base import Tool

from .session import generate_short_id

# 迭代上限默认值（Loop 层在 Step 4 接管计数）
_MAX_ITERATIONS = 50


class BaseSessionRunner:
    """Base class for session runners with unified execution loop."""

    def __init__(
        self,
        config: Config,
        workspace_uuid: str = "",
        cwd: str = "",
        session_dir: Path | None = None,
        stop_check: Callable[[], bool] | None = None,
        max_iterations: int = _MAX_ITERATIONS,
    ):
        """Initialize base session runner.

        Args:
            config: Configuration object
            workspace_uuid: Workspace UUID for tool creation
            cwd: Working directory
            session_dir: Directory for saving messages (None = no persistence)
            stop_check: Callable that returns True when parent agent stopped
            max_iterations: Maximum tool call iterations
        """
        self.config = config
        # 子类可能已按角色解析过 model（SessionRunner 在 super().__init__ 前设置），
        # 此时不得用全局默认覆盖（审查 P1-1：三处赋值需一致）
        if not getattr(self, "model", None):
            self.model = config.model_for_role("master")
        self.workspace_uuid = workspace_uuid
        self.cwd = cwd or os.getcwd()
        self.session_dir = session_dir
        self.stop_check = stop_check
        self.max_iterations = max_iterations

        # 当前用户回合的图片嵌入边界；由 SessionRunner / 队列投递更新。
        self.current_turn_id: str = ""
        # 当前回合被 3MB/413 降级为引用的图片 path/id。
        self._demoted_image_paths: set[str] = set()
        # 请求级图片预算状态：已退役的 tool_use_id 与本回合已内联图片摘要。
        # 新用户回合清空（见 SessionRunner / 队列投递）。
        self._retired_image_carriers: set[str] = set()
        self._turn_image_index: dict[str, str] = {}

        # 消息状态层：先建 context（Agent 的 _init_interactive 已在此前注入 session），
        # messages/_usage 属性转发到 context，保证后续所有直接赋值/读取一致
        self.context = ConversationStore(
            messages=[],
            session=getattr(self, "session", None),
            session_dir=session_dir,
        )

        # 内核（providers / loop / executor）依赖的契约对象：只读访问器 +
        # 显式变更方法，见 core/kernel/turn_context.py。活视图，不复制状态。
        # 必须在 executor 之前建：executor 复用它，保证全链路是同一个对象。
        self.turn_context = TurnContext(self)

        # 执行层：持本 agent 引用，压缩/LLM 调用/工具执行在回合运行时访问共享状态。
        # 字段名用 executor 而不是 runner——它是执行器，宿主才叫 runner。
        self.executor = TurnExecutor(self)

        # Prompt cache 状态追踪（压缩事件 + 缓存命中统计）
        self.cache_state = CacheState()

        # Message management (property → context.messages)
        self.messages: list[dict] = []

        # LLM client
        self.client: LLMClient | None = None

        # 上一次主请求的 system/tools 配置与缓存统计（建议生成原样复用，见 suggest_service）
        self._last_request_prefix: dict | None = None
        # 统一基线内存状态（完整实现见 SessionRunner；BaseSessionRunner 仅占位）
        self._last_baseline_record: dict | None = None

        # usage 锚点：上一次主请求的完整 prompt token + assistant 写入后的消息数。
        # _pending 由 _capture_request_prefix 写入，assistant 消息落盘后转成 _last。
        self._last_usage_anchor: dict | None = None
        self._pending_usage_anchor: dict | None = None
        # 最后一次主回合请求的服务端实际用量；不随 _reset_usage_anchor 清空。
        self._last_server_usage: dict | None = None

        # Tools
        self.tools: list[Tool] = []
        self.tool_schemas: list[dict] = []

        # Execution tracking
        self._stopped = False
        self._running = False

        # Usage tracking
        self._usage: dict[str, float] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "api_calls": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        }

        # 输出接收端：default_sink 随 runner 存活（如工具实时输出→全局事件总线），
        # sink 为本次运行的活动 sink（run/resume 时设置，未设置时回退 default_sink）。
        self.default_sink: OutputSink = OutputSink()
        self.sink: OutputSink = self.default_sink

        # Session ID for LLM routing — the unified Agent sets this before
        # super().__init__ (interactive: current session; autonomous: exec_id).
        if not getattr(self, "_session_id", None):
            self._session_id: str = ""

    @property
    def runner(self) -> TurnExecutor:
        """执行器别名（历史名字，保持既有调用方与测试可用）。"""
        return self.executor

    # ========== Message Management ==========

    @property
    def messages(self) -> list[dict]:
        """消息列表（转发到 context.messages，保持与 session 同一引用）。"""
        return self.context.messages

    @messages.setter
    def messages(self, value: list[dict]) -> None:
        self.context.messages = value

    @property
    def _usage(self) -> dict[str, float]:
        """usage 统计（转发到 context._usage）。"""
        return self.context._usage

    @_usage.setter
    def _usage(self, value: dict[str, float]) -> None:
        self.context._usage = value

    def add_message(self, role: str, content: Any, meta: dict | None = None) -> None:
        """Add a message to internal message list (delegated to ConversationStore)."""
        if role == "user" and isinstance(content, list) and self.current_turn_id:
            max_dimension, raw_target, jpeg_quality = read_image_budget(
                getattr(self, "config", None)
            )
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "image":
                    ensure_user_image_meta(
                        block,
                        cwd=self.cwd,
                        turn_id=self.current_turn_id,
                        max_dimension=max_dimension,
                        max_bytes=raw_target,
                        jpeg_quality=jpeg_quality,
                    )
                elif block.get("type") == "tool_result":
                    block.setdefault("_meta", {}).setdefault("turn_id", self.current_turn_id)
        self.context.add_message(role, content, meta)
        if role == "assistant":
            self._finalize_usage_anchor()

    def _finalize_usage_anchor(self) -> None:
        """assistant 消息写入后落定 usage 锚点（含 output，避免下一轮双计）。"""
        anchor = self._pending_usage_anchor
        if not anchor:
            return
        self._pending_usage_anchor = None
        try:
            # 只数消息条数：不要 build_projected_messages()，否则每轮都会重读
            # 外置工具结果并重建图片预算，长会话热点变慢。
            anchor["message_count"] = len(self._get_messages_with_header())
        except Exception:  # noqa: BLE001 —— 锚点失败不影响主流程
            return
        self._last_usage_anchor = anchor

    def _reset_usage_anchor(self) -> None:
        """新回合/切会话/图片投影变化后清空锚点，下一次退回全量估算。"""
        self._last_usage_anchor = None
        self._pending_usage_anchor = None

    def insert_message(self, index: int, role: str, content: Any,
                       meta: dict | None = None) -> None:
        """在消息列表中段插入一条消息（压缩摘要插到当前轮之前）。"""
        if getattr(self, "session", None) is not None:
            self.session.insert_message(index, role, content, meta=meta)
            return

        index = max(0, min(int(index), len(self.context.messages)))
        msg_meta = dict(meta or {})
        msg_meta.setdefault("id", generate_short_id())
        msg_meta.setdefault("created_at", now_str())
        self.context.messages.insert(index, {
            "role": role, "content": content, "_meta": msg_meta,
        })

    def build_projected_messages(self, *, force_reference: bool = False) -> list[dict]:
        """构建与实际请求一致的投影消息（委托 TurnExecutor）。"""
        return self.executor.build_projected_messages(force_reference=force_reference)

    def save_messages(self, metadata: dict | None = None) -> None:
        """Save messages (delegated to ConversationStore)."""
        self.context.save_messages(metadata, session_id=getattr(self, "_session_id", ""))

    def invalidate_all_messages(self) -> int:
        """Mark all messages as invalid (_meta.valid=False). Returns count."""
        return self.context.invalidate_all_messages()

    def get_valid_messages(self, strip_meta: bool = True) -> list[dict]:
        """Get messages with _meta.valid=False filtered out (delegated to ConversationStore)."""
        return self.context.get_valid_messages(strip_meta=strip_meta)

    # ========== Tool Execution ==========

    @staticmethod
    def _safe_output_filename(tool_use_id: str) -> str:
        """Generate a safe output filename for a tool_use_id (delegated to TurnExecutor)."""
        return TurnExecutor._safe_output_filename(tool_use_id)

    def _execute_tool(self, name: str, input_data: dict, tool_use_id: str) -> dict:
        """Execute a tool and return result metadata (delegated to TurnExecutor)."""
        return self.executor.execute_tool(name, input_data, tool_use_id)

    def _resolve_tool_results(self, messages: list[dict]) -> list[dict]:
        """Read tool output from external files before sending to LLM (delegated to TurnExecutor)."""
        return self.executor._resolve_tool_results(messages)

    # ========== Compression ==========

    def _invalidate_message_cache(self) -> None:
        """压缩等原地修改 self.messages 后，失效 session 的 valid 缓存。"""
        self.context.invalidate_message_cache()

    def _check_and_compress(self, record: dict | None = None) -> None:
        """Repair + 2-layer compression before LLM call (delegated to TurnExecutor)."""
        if record is None:
            self.executor._check_and_compress()
        else:
            self.executor._check_and_compress(record=record)

    def _perform_full_compact(self, keep_user_messages: int, *,
                              next_steps: str | None = None,
                              reason: str = "",
                              split_idx: int | None = None,
                              keep_tokens: int | None = None,
                              record: dict | None = None) -> tuple[int, int]:
        """Full auto compact: summarize old messages (delegated to TurnExecutor)."""
        kwargs: dict[str, Any] = {
            "next_steps": next_steps,
            "reason": reason,
            "split_idx": split_idx,
            "keep_tokens": keep_tokens,
        }
        if record is not None:
            kwargs["record"] = record
        return self.executor._perform_full_compact(keep_user_messages, **kwargs)

    @staticmethod
    def _find_split_by_user_messages(messages: list[dict], keep_user_count: int) -> int:
        """Find split point keeping last N user messages (delegated to ConversationStore)."""
        return ConversationStore.find_split_by_user_messages(messages, keep_user_count)

    def _find_split_by_token_budget(self, messages: list[dict], keep_tokens: int) -> int:
        """Keep the newest messages within a token budget (delegated to ConversationStore)."""
        return self.context.find_split_by_token_budget(messages, keep_tokens)

    def _summarize_messages(self, split_idx: int = 0, *,
                            instruction: str | None = None,
                            pending_tool_use_id: str = "",
                            system_prompt: str | list[str] | None = None,
                            messages_snapshot: list[dict] | None = None,
                            image_state: dict | None = None,
                            max_tokens: int | None = None) -> str:
        """Use LLM to summarize messages with cache-aware prefix sharing (delegated to TurnExecutor)."""
        return self.executor._summarize_messages(
            split_idx=split_idx,
            instruction=instruction,
            pending_tool_use_id=pending_tool_use_id,
            system_prompt=system_prompt,
            messages_snapshot=messages_snapshot,
            image_state=image_state,
            max_tokens=max_tokens,
        )

    def summarize_for_handoff(self, next_steps: str, reason: str = "",
                              pending_tool_use_id: str = "") -> str:
        """Build a handoff document (delegated to TurnExecutor)."""
        return self.executor.summarize_for_handoff(next_steps, reason, pending_tool_use_id)

    def _summarize_for_exhaustion(self) -> str:
        """迭代额度耗尽时的兜底交接总结（单次无工具 LLM 调用，delegated to TurnExecutor）。"""
        return self.executor.summarize_for_exhaustion()

    def maybe_full_compact_for_user_input(self, user_text: str) -> None:
        """Full compact before a new user turn (delegated to TurnExecutor)."""
        return self.executor.maybe_full_compact_for_user_input(user_text)

    def _mark_old_images_invalid(self, max_body_size: int = 3_000_000) -> int:
        """Replace old tool_result images until body < max_body_size (delegated to TurnExecutor)."""
        return self.executor._mark_old_images_invalid(max_body_size)

    def _mark_all_images_invalid(self) -> int:
        """Replace all tool_result images with text placeholders for 413 retry (delegated to TurnExecutor)."""
        return self.executor._mark_all_images_invalid()

    def _demote_all_current_turn_images(self) -> int:
        """当前回合图片全部转引用（413 兜底）；历史图本已是引用（delegated）。"""
        return self.executor._demote_all_current_turn_images()

    def _last_user_input_text(self) -> str:
        """最近一条用户输入文本（回合意图判定用，delegated to TurnExecutor）。"""
        return self.executor._last_user_input_text()

    # ========== Token Counting & Body Size ==========

    @staticmethod
    def iter_content_blocks(messages: list[dict]):
        """Yield (block_type, data) for each content element (delegated to TurnExecutor)."""
        return TurnExecutor.iter_content_blocks(messages)

    def _count_messages_tokens(self, messages: list[dict]) -> int:
        """Count total tokens in messages (delegated to ConversationStore)."""
        return self.context.count_messages_tokens(messages)

    def _estimate_request_body_size(self, messages: list[dict]) -> int:
        """Estimate JSON request body size in bytes (delegated to TurnExecutor)."""
        return self.executor._estimate_request_body_size(messages)

    def _get_messages_with_header(self) -> list[dict]:
        """Get valid messages for LLM call (delegated to ConversationStore).

        Returns messages with _meta intact; _meta is stripped later
        by _strip_meta_from_messages() after _resolve_tool_results() runs.
        """
        return self.context.get_messages_with_header()

    def _pad_dangling_tool_results(self) -> None:
        """为悬挂的 tool_use 补充占位 tool_result（原地修改 messages）。"""
        self.context.pad_dangling_tool_results()

    # ========== LLM Calling ==========

    def _call_llm(self, streaming: bool = False, system_prompt: str | list[str] = "") -> LLMResponse:
        """Call LLM with optional streaming.

        转发到 TurnExecutor.run_round：每轮先压缩再调用 LLM（压缩入口收敛在此，
        loop 不再显式调用 _check_and_compress）。测试 patch 本方法时整体替换
        回合入口，压缩与真实调用均被跳过。

        Raises:
            RuntimeError: LLM 调用最终失败（内部重试耗尽后抛出，
                消息为 format_llm_error 生成的友好文本）。
                调用方需自行捕获处理——不抛会导致 Agent 把错误
                误判为正常完成。用户停止不视为错误（返回 stop_reason="stopped"）。
        """
        return self.executor.run_round(streaming=streaming, system_prompt=system_prompt)

    def _prepare_messages_for_llm(
        self,
        *,
        pad_dangling: bool = True,
        resolve_results: bool = True,
        force_reference: bool = False,
        include_baseline: bool = True,
        record: dict | None = None,
    ) -> list[Message]:
        """Build Message objects for the LLM API from self.messages (delegated to TurnExecutor)."""
        kwargs: dict[str, Any] = {
            "pad_dangling": pad_dangling,
            "resolve_results": resolve_results,
        }
        if force_reference:
            kwargs["force_reference"] = True
        if not include_baseline:
            kwargs["include_baseline"] = False
        if record is not None:
            kwargs["record"] = record
        return self.executor._prepare_messages_for_llm(**kwargs)

    def _call_llm_streaming(self, system_prompt: str | list[str]) -> LLMResponse:
        """Streaming LLM call. Think content passes through as-is (delegated to TurnExecutor)."""
        return self.executor._call_llm_streaming(system_prompt)

    # ========== 统一基线（宿主兼容入口；SessionRunner 覆写完整实现） ==========

    def last_baseline_for_aux(self) -> dict | None:
        """最后一条有效基线记录（只读，不采集不写盘）。"""
        rec = getattr(self, "_last_baseline_record", None)
        return rec if isinstance(rec, dict) else None

    def ephemeral_baseline_record(self) -> dict | None:
        """BaseSessionRunner 无提示词/用户层采集能力，返回 None。"""
        return None

    def baseline_for_aux(self) -> dict | None:
        return self.last_baseline_for_aux()

    def ensure_baseline_record(self, *, persist: bool = True) -> dict | None:
        return self.last_baseline_for_aux()

    @staticmethod
    def _is_413_error(e: Exception) -> bool:
        """Check if exception is a 413 Entity Too Large error (delegated to TurnExecutor)."""
        return TurnExecutor._is_413_error(e)

    # ========== Usage Tracking ==========

    def _update_usage(
        self,
        input_tokens: int = 0,
        output_tokens: int = 0,
        api_calls: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        duration: float | None = None,
        ttft: float | None = None,
        model: str = "",
        kind: str = "main",
    ) -> None:
        """Update usage statistics (delegated to ConversationStore)."""
        self.context.update_usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            api_calls=api_calls,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            duration=duration,
            ttft=ttft,
            model=model,
            kind=kind,
        )

    def get_usage(self) -> dict[str, float]:
        """Get accumulated usage statistics (delegated to ConversationStore)."""
        return self.context.get_usage()

    # ========== Lifecycle ==========

    def stop(self) -> None:
        """Signal the agent to stop."""
        self._stopped = True

    def is_running(self) -> bool:
        """Check if agent is running."""
        return self._running

    def close(self) -> None:
        """Clean up resources."""
        for tool in self.tools:
            if hasattr(tool, 'close'):
                try:
                    tool.close()
                except Exception:
                    pass
        if self.client:
            self.client.close()
