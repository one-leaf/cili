"""内核：钩子点契约、分发器与回合状态。

设计见 ``workspaces/default/docs/design/kernel-hooks-design.md`` §四、§五。

内核本身不做 IO、不读配置、不知道权限——只按序触发钩子点。
具体行为由 ``core/runtime/providers`` 里的提供者注册监听器实现。
"""

from core.kernel.contracts import (
    HOOK_POINTS,
    Await,
    Conclude,
    HookOutcome,
    TurnOutcome,
)
from core.kernel.hooks import HookBus
from core.kernel.kernel import run_resume, run_turn
from core.kernel.state import KernelState

__all__ = [
    "HOOK_POINTS",
    "Await",
    "Conclude",
    "HookOutcome",
    "HookBus",
    "KernelState",
    "TurnOutcome",
    "run_turn",
    "run_resume",
]
