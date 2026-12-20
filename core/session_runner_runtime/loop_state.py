"""循环局部状态与 autonomous 执行/检查阶段状态机。

从 ``loop`` 拆出以控制单文件规模；``loop`` 重新导出供既有调用方使用。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class LoopTurnState:
    """循环内的跨轮临时状态（不落盘，每次 _run_loop 重建）。

    与 ``core.turn.exec_state.ExecStatus`` 无关：后者是落盘的执行生命周期，
    这里是熔断计数、审批待答等循环局部量。
    """

    consecutive_failures: int = 0
    wait_for_external: bool = False
    external_already: bool = False
    # 工具批带了 Conclude：本回合到此为止（不改等待语义，只是「不再请求」）
    conclude_turn: bool = False
    # 本批工具结果里的回合结论；loop 层据此在回合关闭时发 turn/stopping（§十三 #1）
    batch_conclusions: list = field(default_factory=list)
    loop_history: list[tuple[str, tuple]] = field(default_factory=list)
    loop_warned_at: int = 0


class NoToolCallOutcome:
    """无工具调用轮的后续动作决定（差异点①）。"""

    __slots__ = ("done", "action")

    def __init__(self, done: bool, action: str):
        self.done = done
        self.action = action  # complete/deliver/budget_wrapup/wrapup_deliver/enter_check/check_complete


class PhaseMachine:
    """autonomous 执行/检查阶段状态机；interactive 单相（无阶段转移）。"""

    def __init__(self, policy: Any):
        self.policy = policy
        self.in_check_phase = False
        self.check_iters = 0
        self.max_check_iterations: int | None = None

    def decide_no_tool_calls(
        self, budget_final_triggered: bool, wrapup_triggered: bool = False
    ) -> NoToolCallOutcome:
        """无工具调用轮：决定是交付/进入检查还是继续等待。

        90% 收尾提示已插入（``wrapup_triggered``）后模型不再调工具 → 直接以
        ``wrapup_deliver`` 交付交接总结，不再进检查阶段（检查阶段会要求模型
        继续调工具，与收尾提示矛盾）。
        """
        if self.policy.mode != "autonomous":
            return NoToolCallOutcome(done=True, action="complete")
        if wrapup_triggered:
            return NoToolCallOutcome(done=True, action="wrapup_deliver")
        if self.in_check_phase:
            return NoToolCallOutcome(done=True, action="check_complete")
        if self.policy.budget_notice and budget_final_triggered:
            # 额度兜底下跳过检查阶段，直接交付总结
            return NoToolCallOutcome(done=True, action="budget_wrapup")
        if not self.policy.check_phase:
            return NoToolCallOutcome(done=True, action="deliver")
        return NoToolCallOutcome(done=False, action="enter_check")

    def enter_check(self, current_iteration: int) -> None:
        """主阶段结束 → 进入检查阶段。

        current_iteration 为进入检查那一轮的 0 基迭代号；检查轮次上限
        以 max(已耗迭代, 配置) 起算，保证已耗用额度不会压缩检查轮次。
        None = 不设上限，仅由总迭代额度兜底。
        """
        self.in_check_phase = True
        self.check_iters = 0
        ci = self.policy.check_iterations
        self.max_check_iterations = max(current_iteration, ci) if ci is not None else None

    def on_tool_round(self) -> bool:
        """检查阶段工具调用轮：计数；返回 True 表示超上限应强制收尾。"""
        if not self.in_check_phase:
            return False
        self.check_iters += 1
        return self.max_check_iterations is not None and self.check_iters > self.max_check_iterations

    def mark_check_complete(self) -> None:
        """检查阶段文本收尾轮：计数（check_iterations 含收尾轮）。"""
        self.check_iters += 1
