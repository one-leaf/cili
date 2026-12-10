"""kernel.run_turn / run_resume：只按序触发钩子点。

P0 阶段是空转骨架：循环里按固定顺序触发钩子，无监听器时行为等同于「一次 LLM 调用
+ 一次工具批」的最小循环。真正的行为由提供者通过 HookBus 注入。

当前尚未接入 SessionRunner（P1/P2 逐步替换内联实现），所以这里只保留结构，
不实现完整回合语义——避免出现「两套真循环」长期并存（设计文档 §八 风险表）。
"""

from __future__ import annotations

from core.kernel.contracts import TurnOutcome
from core.kernel.hooks import HookBus
from core.kernel.state import KernelState


def run_turn(bus: HookBus, state: KernelState) -> TurnOutcome:
    """执行一个交互回合。

    P0 骨架：只校验装配与钩子点，不做真实 LLM/工具调用。
    接入真实执行在 P1（loop_guard 等提供者就位后）。
    """
    if state.abort:
        return TurnOutcome(status="stopped", summary="Stopped by user")

    bus.waterfall("turn/start", state=state)
    bus.emit("turn/end", state=state, status="running", summary="")
    return TurnOutcome(status="running")


def run_resume(bus: HookBus, state: KernelState, reason: str) -> TurnOutcome:
    """恢复一个带占位符的会话（审批答复、后台通知、看门狗超时）。"""
    if state.abort:
        return TurnOutcome(status="stopped", summary="Stopped by user")

    bus.waterfall("turn/resume", state=state, reason=reason, pending=[])
    return TurnOutcome(status="running")
