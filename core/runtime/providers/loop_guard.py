"""循环重复检测：同一操作连续重复时注入警告。

原实现是 ``Loop._check_loop_repetition``。搬到这里后由 ``agent/pre-step`` 钩子驱动，
行为与原来一致（阈值 3/6/10、等待类调用豁免）。

设计见设计文档 §五 ``loop_guard`` 提供者。
"""

from __future__ import annotations

import json
import logging
import re

from core.kernel import PRE_STEP_LOOP_GUARD, HookBus
from core.kernel.turn_context import as_turn_context

logger = logging.getLogger(__name__)

# 合理等待/轮询：重复调用不算死循环
LOOP_REPEAT_EXEMPT_ACTIONS: dict[str, frozenset[str]] = {
    "clock": frozenset({"sleep"}),
    "agent": frozenset({"status", "list"}),
    "message_bus": frozenset({"check", "receive"}),
    "workflow": frozenset({"status", "list", "get"}),
    "cron": frozenset({"history"}),
}
_BASH_SLEEP_RE = re.compile(r"^\s*sleep\s+\d+(?:\.\d+)?\s*$")

LOOP_REPEAT_WARNING = (
    "## ⚠️ 操作重复警告\n\n"
    "检测到你在最近 **{count} 次**连续迭代中重复执行了以下操作，但未能取得实质进展：\n\n"
    "> {detail}\n\n"
    "**请立即改变策略**：\n"
    "- 反复调用同一工具结果相同 → 换一种查询方式或完全不同的工具\n"
    "- 确实无法继续 → 直接输出当前已知内容的总结报告，**不要继续重复**\n"
)

LOOP_REPEAT_STRONG_WARNING = (
    "## 🛑 严重重复警告（第 {strong_count} 次）\n\n"
    "你已连续 **{count} 次**重复执行以下操作，系统已多次警告但未见改善：\n\n"
    "> {detail}\n\n"
    "**必须立即停止当前策略，重新评估任务**：\n"
    "1. 停止当前方法，回顾任务目标和已有进展\n"
    "2. 采用完全不同的工具或方法（例如：用 browser 替代 browser_web_search）\n"
    "3. 如果判断无法继续，直接输出总结报告，不要再次重复\n"
)

_THRESHOLDS = (3, 6, 10)


def _is_wait_call(name: str, args_json: str) -> bool:
    """单个工具调用是否是合理等待/轮询。"""
    try:
        args = json.loads(args_json) if args_json else {}
    except (json.JSONDecodeError, TypeError):
        args = {}
    if not isinstance(args, dict):
        args = {}
    if name == "bash":
        return bool(_BASH_SLEEP_RE.match(str(args.get("command") or "")))
    if name == "browser_wait_for":
        return True
    exempt = LOOP_REPEAT_EXEMPT_ACTIONS.get(name)
    if not exempt:
        return False
    return str(args.get("action") or "") in exempt


def is_wait_signature(tool_sig: tuple) -> bool:
    """整批工具调用是否全为合理等待。"""
    return bool(tool_sig) and all(_is_wait_call(name, args) for name, args in tool_sig)


def format_tool_sig(tool_sig: tuple) -> str:
    """把 tool_sig 格式化为可读描述，用于警告消息。

    ``tool_sig`` 格式：``((name, args_json), ...)`` 有序元组。
    输出示例：``Grep``(pattern="foo", path="src/")
    """
    def fmt_one(name: str, args_json: str) -> str:
        try:
            args = json.loads(args_json) if args_json else {}
        except (json.JSONDecodeError, TypeError):
            args = {}
        if not args:
            return f"`{name}`"
        parts = []
        for k, v in list(args.items())[:5]:
            vstr = str(v)
            if len(vstr) > 40:
                vstr = vstr[:37] + "..."
            parts.append(f'{k}="{vstr}"')
        arg_str = ", ".join(parts)
        suffix = ", ..." if len(args) > 5 else ""
        return f"`{name}`({arg_str}{suffix})"

    return "、".join(fmt_one(n, a) for n, a in tool_sig)


def check(runner, state) -> None:
    """检测连续相同操作并注入警告。

    ``state`` 是 ``LoopTurnState``：读 ``loop_history``，写 ``loop_warned_at``。
    ``runner`` 是 ``TurnContext``（role / exec_id / system 事件写入）。
    """
    runner = as_turn_context(runner)
    history = state.loop_history
    if len(history) < 3:
        return
    last = history[-1]
    if is_wait_signature(last[1]):
        return  # clock sleep / agent status / message_bus check 等合理等待

    # 末尾「连续」相同签名的次数：中途夹了其他操作即中断计数
    count = 0
    for sig in reversed(history):
        if sig != last:
            break
        count += 1
    if count < 3:
        return

    # 按阈值警告，避免每轮都注入（阈值：3 / 6 / 10）
    last_warned = state.loop_warned_at
    next_threshold = next((t for t in _THRESHOLDS if t > last_warned), None)
    if next_threshold is None or count < next_threshold:
        return
    state.loop_warned_at = count

    detail = format_tool_sig(last[1])
    if count >= 10:
        strong_count = count // 5  # 大约第几次强警告
        warning = LOOP_REPEAT_STRONG_WARNING.format(
            count=count, strong_count=strong_count, detail=detail
        )
    else:
        warning = LOOP_REPEAT_WARNING.format(count=count, detail=detail)

    from core.session_runner_runtime.events import add_system_event

    add_system_event(runner, warning, {"loop_warning": True, "scope": "turn"})
    logger.warning(
        f"[SessionRunner:{runner.role}] 循环重复检测: 连续 {count} 次相同操作 "
        f"({detail}, exec={runner.exec_id or '?'})"
    )


def register(bus: HookBus) -> None:
    """注册到 ``agent/pre-step``。

    载荷：``state`` 是 runner（提供者写消息要用），``loop_state`` 是
    ``LoopTurnState``（历史与警告计数在这里）。loop 不再内联调用 ``check``。
    """
    def on_pre_step(state, loop_state=None, **kw):
        if loop_state is not None:
            check(state, loop_state)
        else:
            # 载荷缺 loop_state（新入口忘了传）：不炸，但重复检测会静默失效
            logger.debug("[loop_guard] agent/pre-step 未带 loop_state，跳过重复检测")

    bus.on("agent/pre-step", on_pre_step, priority=PRE_STEP_LOOP_GUARD)
