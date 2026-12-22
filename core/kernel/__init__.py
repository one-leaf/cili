"""内核：钩子点契约与分发器。

设计见 ``workspaces/default/docs/design/kernel-hooks-design.md`` §四。

内核本身不做 IO、不读配置、不知道权限——只按序触发钩子点。
具体行为由 ``core/runtime/providers`` 里的提供者注册监听器实现。
真实的回合编排在 ``core.session_runner_runtime.loop``；内核不持有第二套循环。
"""

from core.kernel.contracts import (
    HOOK_POINTS,
    PRE_STEP_BUDGET,
    PRE_STEP_DEFAULT,
    PRE_STEP_LOOP_GUARD,
    PRE_STEP_NOTIFICATIONS,
    PRE_STEP_TIME_CONTEXT,
    PRE_STEP_USER_QUEUE,
    WIRED_HOOK_POINTS,
    Abort,
    Continue,
    Enter,
    HookSemantics,
    PredicateReject,
    Reject,
    RequestSpec,
    TurnStop,
)
from core.kernel.hooks import HookBus, HookRegistrationError
from core.kernel.turn_context import TurnContext

__all__ = [
    "HOOK_POINTS",
    "PRE_STEP_BUDGET",
    "PRE_STEP_DEFAULT",
    "PRE_STEP_LOOP_GUARD",
    "PRE_STEP_NOTIFICATIONS",
    "PRE_STEP_TIME_CONTEXT",
    "PRE_STEP_USER_QUEUE",
    "Abort",
    "Continue",
    "Enter",
    "PredicateReject",
    "WIRED_HOOK_POINTS",
    "HookRegistrationError",
    "HookBus",
    "HookSemantics",
    "Reject",
    "RequestSpec",
    "TurnStop",
    "TurnContext",
]
