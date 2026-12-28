"""迭代额度预警：接近上限时注入一次 warn、一次 final。

原实现是 ``SessionRunner._inject_budget_notice``，由 loop 在每轮迭代顶部调用。
搬到这里后由 ``agent/pre-step`` 钩子驱动。

**范围说明**：本模块只承接「注入提示」，不含 ``PhaseMachine``。
阶段机（无工具调用时该交付/进检查）是控制流决策——loop 必须直接知道
「这一步之后停不停」，它不是可替换的行为策略，留在 loop 里。
设计文档 §五 的原始划分把两者并在一起，P1 第 2 步按语义拆开了。
"""

from __future__ import annotations

import logging

from core.kernel import PRE_STEP_BUDGET, HookBus
from core.kernel.turn_context import as_turn_context

logger = logging.getLogger(__name__)

BUDGET_WARN_RATIO = 0.8   # 达到 80% 时注入一次预警提示
BUDGET_FINAL_RATIO = 0.95  # 达到 95% 时跳过检查阶段，直接兜底总结交付

BUDGET_WARN_PROMPT = (
    "## Budget Warning\n\n"
    "Iteration budget used: {used}/{total}. Assess your current progress:\n"
    "- Do not start any new workstreams\n"
    "- Finish what you have started as soon as possible and prepare your wrap-up summary"
)

BUDGET_FINAL_PROMPT = (
    "## Budget Nearly Exhausted\n\n"
    "The iteration budget is nearly exhausted ({used}/{total}). **Stop making new tool calls immediately** "
    "and output the final summary report directly; it must include:\n"
    "1. Completed work and artifact locations\n"
    "2. Unfinished / unverified parts and why\n"
    "3. Suggested next steps for the parent agent to continue"
)


def inject(host, i: int) -> None:
    """额度临近耗尽时注入预警 system 事件（final 优先，各只触发一次）。

    ``i`` 是本轮迭代号（1 基，与 ``max_iterations`` 同量纲）。
    ``host`` 是宿主或 ``core.kernel.TurnContext``：额度标记经显式方法读写。
    """
    from core.session_runner_runtime.events import add_system_event

    runner = as_turn_context(host)
    max_iterations = runner.max_iterations
    if not runner.budget_triggered("final") and i >= int(max_iterations * BUDGET_FINAL_RATIO):
        runner.mark_budget_triggered("final")
        add_system_event(
            runner,
            BUDGET_FINAL_PROMPT.format(used=i, total=max_iterations),
            {"budget": "final", "scope": "turn"},
        )
    elif not runner.budget_triggered("warn") and i >= int(max_iterations * BUDGET_WARN_RATIO):
        runner.mark_budget_triggered("warn")
        add_system_event(
            runner,
            BUDGET_WARN_PROMPT.format(used=i, total=max_iterations),
            {"budget": "warn", "scope": "turn"},
        )


def register(bus: HookBus) -> None:
    """注册到 ``agent/pre-step``，仅 autonomous 生效（与原来 loop 的条件一致）。"""

    def on_pre_step(state, n=None, **kw):
        policy = getattr(getattr(state, "loop", None), "policy", None)
        # 只有 autonomous 且开启 budget_notice 才注入
        if policy is None or policy.mode != "autonomous" or not policy.budget_notice:
            return
        if n is not None:
            # 原实现先注入、后 n += 1，i 是「已完成迭代数」。pre-step 在自增之后，
            # 所以这里传 n - 1 才与原语义一致（影响阈值命中时刻与文案里的 used）。
            inject(state, n - 1)

    bus.on("agent/pre-step", on_pre_step, priority=PRE_STEP_BUDGET)
