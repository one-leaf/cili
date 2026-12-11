"""内核：钩子点契约与分发器。

设计见 ``workspaces/default/docs/design/kernel-hooks-design.md`` §四。

内核本身不做 IO、不读配置、不知道权限——只按序触发钩子点。
具体行为由 ``core/runtime/providers`` 里的提供者注册监听器实现。
真实的回合编排在 ``core.session_runner_runtime.loop``；内核不持有第二套循环。
"""

from core.kernel.contracts import (
    HOOK_POINTS,
    RESERVED_HOOK_POINTS,
    WIRED_HOOK_POINTS,
    HookSemantics,
)
from core.kernel.hooks import HookBus, HookRegistrationError

__all__ = [
    "HOOK_POINTS",
    "RESERVED_HOOK_POINTS",
    "WIRED_HOOK_POINTS",
    "HookRegistrationError",
    "HookBus",
    "HookSemantics",
]
