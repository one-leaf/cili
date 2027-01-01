"""回合级工具协调器：两阶段执行（准入前并发登记 / 执行按组屏障保序）。

挂到 TurnContext / runner 使用；自身不解析权限卡片或消息，只负责：
- 计算 call_index 与执行组（复用 partition_tool_batches 语义）；
- 每个调用一个工作线程 + 不可变 ToolCallContext（contextvars 隔离）；
- ExecutionAdmission：所有组等前置组完成；finish_call 任何出口必调；
- stop / end_after_batch 标记、线程回收与只读诊断快照。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from core.kernel.turn_context import as_turn_context
from core.platform.thread_launcher import spawn_thread
from core.tools.call_context import (
    ToolCallContext,
    reset_current_tool_call,
    set_current_tool_call,
)

logger = logging.getLogger(__name__)


@dataclass
class _CallState:
    index: int
    tc: Any
    tool_name: str
    tool_use_id: str
    group_index: int
    concurrency_safe: bool
    permission_gated: bool
    suspends_before_execution: bool
    state: str = "pending"
    reason: str = ""
    started_at: float = field(default_factory=time.monotonic)
    finished: bool = False
    admitted: bool = False
    result: dict | None = None


def _cancelled_result(tool_name: str, tool_use_id: str, message: str = "操作已取消（未执行）") -> dict:
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": f"Error: {message}",
        "is_error": True,
        "meta": {"tool_name": tool_name},
    }


def _error_result(tool_name: str, tool_use_id: str, message: str) -> dict:
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": f"Error: {message}",
        "is_error": True,
        "meta": {"tool_name": tool_name},
    }


class TurnInteractionCoordinator:
    """一个回合的工具批执行协调器（可复用多个批；每批调用 execute_batch）。"""

    def __init__(
        self,
        runner,
        tool_calls: list | None = None,
        *,
        session_key: str = "",
        turn_id: str = "",
        interface: str = "",
        hub=None,
        parallel: bool = True,
        execute_fn: Callable[[str, dict, str], dict] | None = None,
    ) -> None:
        self.runner = runner
        self.tool_calls = list(tool_calls or [])
        self.session_key = session_key or str(
            getattr(runner, "pending_session_key", "")
            or getattr(runner, "_session_key", "")
            or ""
        )
        self.turn_id = turn_id or str(getattr(runner, "current_turn_id", "") or "")
        self.interface = interface or str(getattr(runner, "_turn_interface", "") or "")
        self.hub = hub
        self._parallel = bool(parallel)
        self._execute_fn = execute_fn
        self._cond = threading.Condition()
        self._cancelled = False
        self._end_after_batch = False
        self._calls: list[_CallState] = []
        self._groups: list[list[_CallState]] = []
        self._remaining: list[int] = []
        self._active_group = 0
        self._threads: list[threading.Thread] = []
        self._closed = False

    # ── 分组与执行 ────────────────────────────────────────────

    def _build_calls(self) -> None:
        from core.session_runner_runtime.tool_batch import partition_tool_batches

        tools = list(getattr(self.runner, "tools", None) or [])
        tool_map = {getattr(t, "name", ""): t for t in tools}
        batches = partition_tool_batches(tools, self.tool_calls)
        if not self._parallel:
            # 配置关闭并行：每个调用单独成组，强制全顺序执行
            batches = [[tc] for batch in batches for tc in batch]
        self._calls = []
        self._groups = []
        idx = 0
        for gi, batch in enumerate(batches):
            group: list[_CallState] = []
            for tc in batch:
                name = str(getattr(tc, "name", "") or "")
                tool_use_id = str(getattr(tc, "id", "") or "")
                tool = tool_map.get(name)
                safe = bool(getattr(tool, "concurrency_safe", False)) if tool is not None else False
                if not safe and _is_safe_by_type(tool):
                    safe = True
                perm = getattr(tool, "permission_gated", False) if tool is not None else False
                if perm is None:
                    perm = _gated_by_registry(name)
                susp = bool(getattr(tool, "suspends_before_execution", False)) if tool is not None else False
                cs = _CallState(
                    index=idx,
                    tc=tc,
                    tool_name=name,
                    tool_use_id=tool_use_id,
                    group_index=gi,
                    concurrency_safe=safe,
                    permission_gated=bool(perm),
                    suspends_before_execution=susp,
                )
                idx += 1
                group.append(cs)
                self._calls.append(cs)
            if group:
                self._groups.append(group)
        self._remaining = [len(g) for g in self._groups]
        self._active_group = 0
        self._advance_unlocked()

    def _advance_unlocked(self) -> None:
        n = len(self._groups)
        while self._active_group < n and self._remaining[self._active_group] <= 0:
            self._active_group += 1

    def execute_batch(self) -> list[dict]:
        """并发启动全部调用并等待全部返回，结果按输入顺序聚合。"""
        self._build_calls()
        if not self._calls:
            return []
        for call in self._calls:
            name = f"cili-tool-{call.index}-{call.tool_name}"
            th = spawn_thread(
                self._worker,
                name=name,
                args=(call,),
                on_done=None,
            )
            self._threads.append(th)
        for th in self._threads:
            th.join()
        results: list[dict] = []
        for call in self._calls:
            if call.result is None:
                call.result = _error_result(call.tool_name, call.tool_use_id, "工具线程未返回结果")
            results.append(call.result)
        return results

    def _worker(self, call: _CallState) -> None:
        call.state = "phase_a"
        call.reason = "准入前阶段"
        call.started_at = time.monotonic()
        tool = self._find_tool(call.tool_name)
        ctx = ToolCallContext(
            session_key=self.session_key,
            turn_id=self.turn_id,
            call_index=call.index,
            tool_use_id=call.tool_use_id,
            tool_name=call.tool_name,
            interface=self.interface,
            group_index=call.group_index,
            concurrency_safe=call.concurrency_safe,
            permission_gated=call.permission_gated,
            suspends_before_execution=call.suspends_before_execution,
            pending_hub=self.hub,
            _enter_group=lambda c=call: self._enter_group(c),
            _finish_call=lambda c=call: self._finish_call(c),
            _mark_state=lambda state, label, c=call: self._mark_state(c, state, label),
            _is_cancelled=self._is_cancelled,
        )
        # 供工具 / ToolGate 读取运行时（不在 Tool 实例属性上存 call 状态）
        if tool is not None:
            ctx.approval_runtime = getattr(tool, "approval_runtime", None)
            ctx.interaction_runtime = getattr(tool, "interaction_runtime", None)
        token = set_current_tool_call(ctx)
        try:
            execute_fn = self._execute_fn or (lambda n, a, tid: as_turn_context(self.runner).execute_tool(n, a, tid))
            try:
                args = call.tc.parse_arguments()
            except Exception as exc:  # noqa: BLE001 —— 参数解析失败不执行
                call.result = _error_result(call.tool_name, call.tool_use_id, f"参数解析失败: {exc}")
                return
            if isinstance(args, dict):
                ctx.tool_input = args
            if self._is_cancelled() and not ctx._admitted:
                call.result = _cancelled_result(call.tool_name, call.tool_use_id)
                return
            call.result = execute_fn(call.tool_name, args, call.tool_use_id)
            if not isinstance(call.result, dict):
                call.result = _error_result(call.tool_name, call.tool_use_id, "工具返回非法结果")
        except Exception as exc:  # noqa: BLE001
            logger.exception("[tool-coordinator] 工具 %s 执行异常", call.tool_name)
            call.result = _error_result(call.tool_name, call.tool_use_id, f"执行异常: {exc}")
        finally:
            ctx.finish()
            reset_current_tool_call(token)

    def _find_tool(self, name: str):
        for tool in getattr(self.runner, "tools", None) or []:
            if getattr(tool, "name", "") == name:
                return tool
        return None

    # ── 准入回调 ──────────────────────────────────────────────

    def _enter_group(self, call: _CallState) -> bool:
        with self._cond:
            while (
                not self._cancelled
                and not self._end_after_batch
                and self._active_group < call.group_index
            ):
                self._cond.wait(timeout=0.1)
            if self._cancelled or self._end_after_batch:
                call.state = "cancelled"
                call.reason = "已停止/结束批"
                return False
            call.admitted = True
            if call.state not in ("executing",):
                call.state = "admission"
                call.reason = "已获准进入执行"
            return True

    def _finish_call(self, call: _CallState) -> None:
        with self._cond:
            if call.finished:
                return
            call.finished = True
            if call.state not in ("cancelled",):
                call.state = "done"
                call.reason = ""
            gi = call.group_index
            if 0 <= gi < len(self._remaining):
                self._remaining[gi] = max(0, self._remaining[gi] - 1)
            self._advance_unlocked()
            self._cond.notify_all()

    def _mark_state(self, call: _CallState, state: str, label: str = "") -> None:
        with self._cond:
            if not call.finished:
                call.state = state
                call.reason = label or state
                self._cond.notify_all()

    # ── 停止 / 诊断 / 关闭 ────────────────────────────────────

    def _is_cancelled(self) -> bool:
        return self._cancelled or self._end_after_batch or bool(getattr(self.runner, "_stopped", False))

    def request_stop(self) -> None:
        """非阻塞停止：置标记 + 唤醒准入等待 + 取消本会话全部 pending。"""
        with self._cond:
            self._cancelled = True
            self._end_after_batch = True
            self._cond.notify_all()
        if self.hub is not None:
            try:
                self.hub.cancel_all(outcome="cancelled", source="cancel")
            except Exception:  # noqa: BLE001
                logger.exception("[tool-coordinator] 取消 pending 失败")

    def mark_end_after_batch(self) -> None:
        """只置止批标记并唤醒准入等待（由看门狗在超时结算前调用）。"""
        with self._cond:
            self._end_after_batch = True
            self._cond.notify_all()

    def set_end_after_batch(self) -> None:
        """超时 / auto_resume=none 不可推送接口：本批结束后不再请求模型。"""
        self.mark_end_after_batch()
        if self.hub is not None:
            try:
                self.hub.cancel_all(outcome="cancelled", source="timeout")
            except Exception:  # noqa: BLE001
                logger.exception("[tool-coordinator] 超时取消 pending 失败")

    @property
    def end_after_batch(self) -> bool:
        return self._end_after_batch

    @property
    def stopped(self) -> bool:
        return self._cancelled

    def has_executing_tools(self) -> bool:
        """是否有调用正处于工具执行阶段（区别于等待待答 / 等待准入）。"""
        with self._cond:
            return any(
                not c.finished and c.state == "executing"
                for c in self._calls
            )

    def diagnostics(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._cond:
            calls = [
                {
                    "call_index": c.index,
                    "tool_name": c.tool_name,
                    "tool_use_id": c.tool_use_id,
                    "group_index": c.group_index,
                    "state": c.state,
                    "waiting": c.reason,
                    "waited_seconds": round(now - c.started_at, 2),
                    "finished": c.finished,
                    "admitted": c.admitted,
                }
                for c in self._calls
            ]
        return {
            "session_key": self.session_key,
            "turn_id": self.turn_id,
            "interface": self.interface,
            "end_after_batch": self._end_after_batch,
            "stopped": self._cancelled,
            "calls": calls,
        }

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()


def _is_safe_by_type(tool) -> bool:
    from core.session_runner_runtime.executor import _tool_flag

    return _tool_flag(tool, "concurrency_safe") if tool is not None else False


def _gated_by_registry(name: str) -> bool:
    try:
        from core.tools import registry as tool_registry

        spec = tool_registry._spec(name)
        return bool(spec[3]) if spec is not None else False
    except Exception:  # noqa: BLE001
        return False


def make_call_context(**kwargs) -> ToolCallContext:
    """测试 / 外部构造辅助。"""
    return ToolCallContext(**kwargs)
