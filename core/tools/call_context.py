"""每工具调用上下文（contextvars 承载，工具实例共享时按线程隔离）。

工具实例在同批并发调用间共享，call 级状态（call_index / 准入回调 / 输出句柄 /
等待诊断）必须放在调用线程各自的 ``ToolCallContext`` 里，通过 ContextVar 读取。
"""

from __future__ import annotations

import contextvars
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

_current_call: contextvars.ContextVar["ToolCallContext | None"] = contextvars.ContextVar(
    "cili_tool_call_context", default=None
)


def current_tool_call() -> "ToolCallContext | None":
    return _current_call.get()


def set_current_tool_call(ctx: "ToolCallContext | None"):
    return _current_call.set(ctx)


def reset_current_tool_call(token) -> None:
    try:
        _current_call.reset(token)
    except ValueError:  # 跨线程 reset 等异常场景：忽略
        pass


@dataclass
class ToolCallContext:
    """一次工具调用的执行上下文。"""

    session_key: str = ""
    turn_id: str = ""
    call_index: int = 0
    tool_use_id: str = ""
    tool_name: str = ""
    tool_input: dict = field(default_factory=dict)
    interface: str = ""
    group_index: int = 0
    concurrency_safe: bool = False
    permission_gated: bool = False
    suspends_before_execution: bool = False
    # 输出隔离（新路径）：output_file / on_output 存在上下文，不写共享 Tool 实例属性
    isolate_output: bool = True
    output_file: str | None = None
    on_output: Callable[..., Any] | None = None
    approval_runtime: Any = None
    interaction_runtime: Any = None
    pending_hub: Any = None
    # 回调（由协调器注入）
    _enter_group: Callable[[], bool] | None = None
    _finish_call: Callable[[], None] | None = None
    _mark_state: Callable[[str, str], None] | None = None
    _is_cancelled: Callable[[], bool] | None = None
    _after_admission: list[Callable[[], None]] = field(default_factory=list)
    _admitted: bool = False
    _admitting: bool = False
    _after_ran: bool = False
    _finished: bool = False
    _waiting_reason: str = ""
    _created_at: float = field(default_factory=time.monotonic)
    _path_memo: dict = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock)

    # ── 准入 ──────────────────────────────────────────────────

    def enter_group(self) -> bool:
        """等待本组准入屏障（幂等）。返回 False 表示已被停止 / 结束批。"""
        with self._lock:
            if self._admitted:
                return True
            if self._admitting:
                return True
            self._admitting = True
            mark = self._mark_state
            enter = self._enter_group
        if mark:
            mark("admission", "等待准入")
        try:
            allowed = bool(enter()) if enter is not None else True
        except Exception:
            allowed = False
        with self._lock:
            self._admitting = False
            if allowed:
                self._admitted = True
            else:
                self._waiting_reason = "cancelled-before-admission"
        if allowed:
            if mark:
                mark("executing", "")
            self.run_after_admission()
        return allowed

    def add_after_admission(self, cb: Callable[[], None]) -> None:
        run_now = False
        with self._lock:
            if self._admitted and self._after_ran:
                run_now = True
            elif self._after_ran:
                run_now = True
            else:
                self._after_admission.append(cb)
        if run_now:
            try:
                cb()
            except Exception:  # noqa: BLE001 —— 副作用后置回调失败不影响主流程
                pass

    def run_after_admission(self) -> None:
        with self._lock:
            if self._after_ran:
                return
            self._after_ran = True
            cbs = list(self._after_admission)
            self._after_admission.clear()
        for cb in cbs:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    def is_cancelled(self) -> bool:
        """协调器是否已取消本批（没有回调时按未取消处理）。"""
        check = self._is_cancelled
        if not callable(check):
            return False
        try:
            return bool(check())
        except Exception:  # noqa: BLE001 —— 取消检查失败按未取消处理
            return False

    def mark_waiting(self, reason: str, label: str = "") -> None:
        with self._lock:
            self._waiting_reason = reason
            mark = self._mark_state
        if mark:
            mark(reason, label or reason)

    def mark_phase(self, state: str, label: str = "") -> None:
        with self._lock:
            self._waiting_reason = label or state
            mark = self._mark_state
        if mark:
            mark(state, label or state)

    def finish(self) -> None:
        """调用完成信号（任何出口都必须触发；幂等）。"""
        with self._lock:
            if self._finished:
                return
            self._finished = True
            finish = self._finish_call
        if finish is not None:
            try:
                finish()
            except Exception:  # noqa: BLE001 —— 推进组完成失败不得吞掉工具结果
                pass

    # ── 路径授权 memo（PathFence 放行后复核不重复判定） ───────────

    def remember_path(self, mode: str, resolved: str) -> None:
        if not resolved:
            return
        with self._lock:
            self._path_memo[(str(mode), str(resolved))] = True

    def is_path_authorized(self, mode: str, resolved: str) -> bool:
        if not resolved:
            return False
        with self._lock:
            return bool(self._path_memo.get((str(mode), str(resolved))))

    # ── 输出隔离属性 ──────────────────────────────────────────

    def set_output(self, path: str | None, on_output: Callable[..., Any] | None) -> None:
        with self._lock:
            self.output_file = path
            self.on_output = on_output

    def clear_output(self) -> None:
        with self._lock:
            self.output_file = None
            self.on_output = None

    @property
    def allocated_output_path(self) -> str | None:
        with self._lock:
            return self.output_file
