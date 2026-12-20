"""TurnContext：内核（providers / loop / executor）依赖的宿主契约。

内核不伸手进宿主：行为提供者、循环编排、回合执行只通过本对象读写宿主状态。
每个成员都对应一个真实调用方，不预置「将来可能用到」的接口。

两类成员：

- **只读访问器**：``messages`` / ``model`` / ``tool_schemas`` / ``is_stopped`` /
  ``budget_triggered(kind)`` 等。返回内部对象的引用（消息列表、工具 schema）
  是刻意为之——内核要就地改写消息，复制会让宿主与内核看到两份状态。
- **显式变更方法**：``mark_budget_triggered(kind)`` / ``reset_usage_anchor()`` /
  ``reset_turn_image_state()`` 等。写状态必须显式命名，读代码时能看出「这里是副作用」。

实现是一个适配器（``TurnContext(host)``），知道宿主当前的属性名；宿主负责构造。
本模块零 IO：不读文件、不读配置、不碰网络。
"""

from __future__ import annotations

from typing import Any


def as_turn_context(obj: Any) -> "TurnContext":
    """把宿主（或已是契约的对象）归一化为 ``TurnContext``。

    宿主自己持有 ``turn_context`` 时返回**同一个实例**——循环、执行器、测试
    钉住的都是它，替换契约上的方法对三方同时生效。
    """
    if isinstance(obj, TurnContext):
        return obj
    owned = getattr(obj, "turn_context", None)
    if isinstance(owned, TurnContext):
        return owned
    return TurnContext(obj)


class TurnContext:
    """宿主状态的只读视图 + 显式变更方法。"""

    def __init__(self, host: Any) -> None:
        self._host = host

    def _delegate(self, name: str):
        """取执行器方法的转发：优先宿主同名方法，退回宿主的 ``executor``。

        宿主（``BaseSessionRunner``）对执行器能力做了转发，但「只有 executor
        的极简宿主/测试替身」也仍要能用——退回旧路径，不硬性要求转发存在。
        """
        fn = getattr(self._host, name, None)
        if callable(fn):
            return fn
        return getattr(self._host.executor, name)

    @property
    def host(self) -> Any:
        """被包装的宿主对象。

        仅供「尚未迁移到契约」的兄弟模块使用（如 ``dynamic_context`` / ``events``
        仍按宿主签名调用）。内核自身不得通过它绕过契约。
        """
        return self._host

    # ─── 身份与静态信息 ─────────────────────────────────────────────

    @property
    def role(self) -> str:
        return getattr(self._host, "role", "")

    @property
    def role_cfg(self) -> Any:
        return getattr(self._host, "role_cfg", None)

    @property
    def config(self) -> Any:
        return getattr(self._host, "config", None)

    @property
    def cwd(self) -> str:
        return getattr(self._host, "cwd", "")

    @property
    def workspace_uuid(self) -> str:
        return getattr(self._host, "workspace_uuid", "")

    @property
    def session_id(self) -> str:
        """当前会话/执行 id（interactive 是会话 id，autonomous 是 exec id）。"""
        return (
            getattr(self._host, "current_session_id", "")
            or getattr(self._host, "_session_id", "")
        )

    @property
    def master_session_id(self) -> str:
        return getattr(self._host, "master_session_id", "")

    @property
    def exec_id(self) -> str:
        return getattr(self._host, "_exec_id", "")

    @property
    def task(self) -> str:
        return getattr(self._host, "task", "")

    @property
    def mode(self) -> str:
        """``interactive`` / ``autonomous``。"""
        return getattr(self._host, "_mode", "")

    @property
    def session(self) -> Any:
        """SessionStore；autonomous 直连时为 None。"""
        return getattr(self._host, "session", None)

    @property
    def session_dir(self) -> Any:
        return getattr(self._host, "session_dir", None)

    @property
    def model(self) -> Any:
        return getattr(self._host, "model", None)

    @property
    def model_ref(self) -> str:
        return getattr(self._host, "model_ref", "") or ""

    @property
    def client(self) -> Any:
        return getattr(self._host, "client", None)

    @property
    def cache_state(self) -> Any:
        return getattr(self._host, "cache_state", None)

    @property
    def sink(self) -> Any:
        return getattr(self._host, "sink", None)

    @property
    def tools(self) -> list:
        return getattr(self._host, "tools", [])

    @property
    def tool_schemas(self) -> list[dict]:
        return getattr(self._host, "tool_schemas", [])

    @property
    def max_iterations(self) -> int:
        return getattr(self._host, "max_iterations", 0)

    @property
    def epoch(self) -> int:
        return getattr(self._host, "epoch", 1)

    @property
    def max_epochs(self) -> int:
        return getattr(self._host, "max_epochs", 1)

    @property
    def current_turn_id(self) -> str:
        return getattr(self._host, "current_turn_id", "")

    @current_turn_id.setter
    def current_turn_id(self, value: str) -> None:
        self._host.current_turn_id = value

    def stats(self, iterations: int) -> Any:
        fn = getattr(self._host, "stats", None)
        return fn(iterations) if fn is not None else None

    # ─── 消息 ───────────────────────────────────────────────────────

    @property
    def messages(self) -> list[dict]:
        return self._host.messages

    @property
    def turn_iterations(self) -> int:
        return getattr(self._host, "_turn_iterations", 0)

    @turn_iterations.setter
    def turn_iterations(self, value: int) -> None:
        self._host._turn_iterations = int(value)

    @property
    def tool_call_count(self) -> int:
        """本执行累计工具调用数（workflow 步骤统计用）。"""
        return int(getattr(self._host, "_tool_call_count", 0) or 0)

    def count_messages_tokens(self, messages: list[dict]) -> int:
        return self._host._count_messages_tokens(messages)

    def get_messages_with_header(self) -> list[dict]:
        """发给 LLM 的有效消息（含旧会话 overlay、字段头）。"""
        return self._host._get_messages_with_header()

    def context_messages_with_header(self) -> list[dict]:
        """会话本体消息（不含 overlay）：``overlay_messages`` 自己叠加时用。"""
        return self._host.context.get_messages_with_header()

    def get_valid_messages(self, strip_meta: bool = True) -> list[dict]:
        return self._host.get_valid_messages(strip_meta=strip_meta)

    def is_message_in_context(self, msg: dict) -> bool:
        return self._host.context.is_message_in_context(msg)

    @property
    def pending_system_events(self) -> list | None:
        return getattr(self._host, "_pending_system_events", None)

    @pending_system_events.setter
    def pending_system_events(self, value: list | None) -> None:
        self._host._pending_system_events = value

    def build_system_prompt(self) -> list[str]:
        return self._host._build_system_prompt()

    def add_message(self, role: str, content: Any, meta: dict | None = None) -> None:
        self._host.add_message(role, content, meta=meta)

    def insert_message(self, index: int, role: str, content: Any,
                       meta: dict | None = None) -> None:
        self._host.insert_message(index, role, content, meta=meta)

    def invalidate_all_messages(self) -> int:
        return self._host.invalidate_all_messages()

    def invalidate_message_cache(self) -> None:
        self._host._invalidate_message_cache()

    # ─── 压缩 ───────────────────────────────────────────────────────

    def find_split_by_user_messages(self, messages: list[dict], keep_user_count: int) -> int:
        return self._host._find_split_by_user_messages(messages, keep_user_count)

    def find_split_by_token_budget(self, messages: list[dict], keep_tokens: int) -> int:
        return self._host._find_split_by_token_budget(messages, keep_tokens)

    def summarize_messages(self, **kwargs: Any) -> str:
        return self._host._summarize_messages(**kwargs)

    # ─── usage ──────────────────────────────────────────────────────

    @property
    def usage(self) -> dict:
        return self._host._usage

    def get_usage(self) -> dict:
        return self._host.get_usage()

    def update_usage(self, **kwargs: Any) -> None:
        self._host._update_usage(**kwargs)

    @property
    def started_at(self) -> Any:
        return getattr(self._host, "_started_at", None)

    @started_at.setter
    def started_at(self, value: Any) -> None:
        self._host._started_at = value

    def elapsed_seconds(self) -> float:
        return self._host._elapsed_seconds()

    def sync_to_session(self) -> None:
        self._host._sync_to_session()

    # ─── 额度与压缩标记（写成员）───────────────────────────────────

    def budget_triggered(self, kind: str) -> bool:
        """``kind`` ∈ ``warn`` / ``final``。"""
        return bool(getattr(self._host, f"_budget_{kind}_triggered", False))

    def mark_budget_triggered(self, kind: str) -> None:
        setattr(self._host, f"_budget_{kind}_triggered", True)

    def reset_budget_flags(self) -> None:
        self._host._budget_warn_triggered = False
        self._host._budget_final_triggered = False

    @property
    def pending_compact_notified(self) -> bool:
        return bool(getattr(self._host, "_pending_compact_notified", False))

    @pending_compact_notified.setter
    def pending_compact_notified(self, value: bool) -> None:
        self._host._pending_compact_notified = bool(value)

    @property
    def force_compact_failed(self) -> bool:
        return bool(getattr(self._host, "_force_compact_failed", False))

    @force_compact_failed.setter
    def force_compact_failed(self, value: bool) -> None:
        self._host._force_compact_failed = bool(value)

    # ─── usage 锚点（写成员）───────────────────────────────────────

    @property
    def last_usage_anchor(self) -> dict | None:
        return getattr(self._host, "_last_usage_anchor", None)

    @last_usage_anchor.setter
    def last_usage_anchor(self, value: dict | None) -> None:
        self._host._last_usage_anchor = value

    @property
    def pending_usage_anchor(self) -> dict | None:
        return getattr(self._host, "_pending_usage_anchor", None)

    @pending_usage_anchor.setter
    def pending_usage_anchor(self, value: dict | None) -> None:
        self._host._pending_usage_anchor = value

    def reset_usage_anchor(self) -> None:
        self._host._reset_usage_anchor()

    # ─── 图片状态（写成员）─────────────────────────────────────────

    def image_history_mode(self) -> str:
        return self._host._image_history_mode()

    @property
    def demoted_image_paths(self) -> set:
        return getattr(self._host, "_demoted_image_paths", None)

    @demoted_image_paths.setter
    def demoted_image_paths(self, value: set) -> None:
        self._host._demoted_image_paths = value

    @property
    def retired_image_carriers(self) -> set:
        return getattr(self._host, "_retired_image_carriers", None)

    @retired_image_carriers.setter
    def retired_image_carriers(self, value: set) -> None:
        self._host._retired_image_carriers = value

    @property
    def turn_image_index(self) -> dict:
        return getattr(self._host, "_turn_image_index", None)

    @turn_image_index.setter
    def turn_image_index(self, value: dict) -> None:
        self._host._turn_image_index = value

    def reset_turn_image_state(self) -> None:
        """新用户回合：清空降级路径、退役载体与内联索引。"""
        for attr in ("_demoted_image_paths", "_retired_image_carriers", "_turn_image_index"):
            container = getattr(self._host, attr, None)
            if container is not None:
                container.clear()

    def demote_all_current_turn_images(self) -> int:
        return self._delegate("_demote_all_current_turn_images")()

    def mark_all_images_invalid(self) -> None:
        self._delegate("_mark_all_images_invalid")()

    # ─── 运行时状态 ─────────────────────────────────────────────────

    @property
    def is_stopped(self) -> bool:
        return bool(getattr(self._host, "_stopped", False))

    def stop(self) -> None:
        self._host._stopped = True

    def reset_stopped(self) -> None:
        self._host._stopped = False

    @property
    def is_running(self) -> bool:
        return bool(getattr(self._host, "_running", False))

    @is_running.setter
    def is_running(self, value: bool) -> None:
        self._host._running = bool(value)

    @property
    def wrapup_triggered(self) -> bool:
        return bool(getattr(self._host, "_wrapup_triggered", False))

    @wrapup_triggered.setter
    def wrapup_triggered(self, value: bool) -> None:
        self._host._wrapup_triggered = bool(value)

    @property
    def last_request_prefix(self) -> dict | None:
        return getattr(self._host, "_last_request_prefix", None)

    @last_request_prefix.setter
    def last_request_prefix(self, value: dict | None) -> None:
        self._host._last_request_prefix = value

    @property
    def last_server_usage(self) -> dict | None:
        return getattr(self._host, "_last_server_usage", None)

    @last_server_usage.setter
    def last_server_usage(self, value: dict | None) -> None:
        self._host._last_server_usage = value

    @property
    def system_prompt(self) -> Any:
        return getattr(self._host, "_system_prompt", "")

    @system_prompt.setter
    def system_prompt(self, value: Any) -> None:
        self._host._system_prompt = value

    def call_llm(self, streaming: bool = False, system_prompt: Any = "") -> Any:
        return self._host._call_llm(streaming=streaming, system_prompt=system_prompt)

    def check_and_compress(self) -> None:
        """三层压缩（回合单位 ``run_round`` 在 LLM 调用前执行）。"""
        self._delegate("_check_and_compress")()

    def prepare_messages_for_llm(self, **kwargs: Any) -> list:
        return self._host._prepare_messages_for_llm(**kwargs)

    @property
    def turn_complete_seq(self) -> int:
        return int(getattr(self._host, "_turn_complete_seq", 0) or 0)

    @turn_complete_seq.setter
    def turn_complete_seq(self, value: int) -> None:
        self._host._turn_complete_seq = int(value)

    @property
    def turn_interface(self) -> str | None:
        return getattr(self._host, "_turn_interface", None)

    def build_task_message(self) -> str:
        return self._host._build_task_message()

    def pad_dangling_tool_results(self) -> None:
        self._host._pad_dangling_tool_results()

    def downgrade_permission_result(self, result: dict) -> None:
        self._host._downgrade_permission_result(result)

    def handle_permission_required(self, permission: dict) -> None:
        self._host._handle_permission_required(permission)

    @property
    def stop_check(self) -> Any:
        return getattr(self._host, "stop_check", None)

    def last_user_input_text(self) -> str:
        return self._delegate("_last_user_input_text")()

    def summarize_for_exhaustion(self) -> str:
        """迭代额度耗尽时的兜底交接总结；失败或为空返回 ""。"""
        return self._delegate("_summarize_for_exhaustion")()

    # ─── 钩子总线与 overlay ────────────────────────────────────────

    @property
    def hook_bus(self) -> Any:
        return getattr(self._host, "_hook_bus", None)

    @property
    def overlay_blocks(self) -> Any:
        return getattr(self._host, "_overlay_blocks", None)

    @overlay_blocks.setter
    def overlay_blocks(self, value: Any) -> None:
        self._host._overlay_blocks = value

    @property
    def overlay_user_layer(self) -> list:
        return getattr(self._host, "_overlay_user_layer", None) or []

    @overlay_user_layer.setter
    def overlay_user_layer(self, value: list) -> None:
        self._host._overlay_user_layer = value

    @property
    def overlay_env(self) -> str:
        return getattr(self._host, "_overlay_env", "")

    @overlay_env.setter
    def overlay_env(self, value: str) -> None:
        self._host._overlay_env = value

    @property
    def active_tools(self) -> list:
        """本回合对模型可见的工具（deferred 之外）；未构建时为 None。"""
        return getattr(self._host, "_active_tools", None)

    @property
    def deferred_tools(self) -> list:
        """本回合放进 tool_search 的工具；未构建时为 None。"""
        return getattr(self._host, "_deferred_tools", None)

    @property
    def eligible_tools(self) -> list | None:
        """本回合可用工具（active + deferred，已完成接口/模型门控）；未构建时为 None。"""
        active = self.active_tools
        deferred = self.deferred_tools
        if active is None and deferred is None:
            return None
        return list(active or []) + list(deferred or [])

    @property
    def prompt_section_cache(self) -> dict:
        return getattr(self._host, "_prompt_section_cache", {})

    @prompt_section_cache.setter
    def prompt_section_cache(self, value: dict) -> None:
        self._host._prompt_section_cache = value

    # ─── 执行日志 ───────────────────────────────────────────────────

    def save_progress(self, iterations: int, **kwargs: Any) -> None:
        self._host._save_progress(iterations, **kwargs)

    def finalize(self, status: str, summary: str, iterations: int) -> None:
        self._host._finalize(status, summary, iterations)

    def persist_exec_messages(self) -> None:
        self._host._persist_exec_messages()

    @property
    def event_publisher(self) -> Any:
        return getattr(self._host, "_event_publisher", None)

    @event_publisher.setter
    def event_publisher(self, value: Any) -> None:
        self._host._event_publisher = value

    # ─── 工具执行 ───────────────────────────────────────────────────

    def execute_tool(self, name: str, input_data: dict, tool_use_id: str) -> dict:
        return self._host._execute_tool(name, input_data, tool_use_id)

    def activate_tools(self, names: list[str]) -> None:
        self._host._activate_tools(names)

    def apply_tool_visibility(self) -> None:
        self._host._apply_tool_visibility()
