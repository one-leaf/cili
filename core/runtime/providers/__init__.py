"""运行时提供者集合。

两类模块：

- **挂钩子的提供者**（``loop_guard`` / ``budget_phase`` / ``notifications`` /
  ``user_queue`` / ``error_notice`` / ``cron_delivery``）：通过 ``register(bus)`` 向
  ``core.kernel.HookBus`` 注册监听器。
- **纯函数提供者**（``llm_retry`` / ``image_budget`` / ``compaction`` /
  ``persistence`` / ``tool_result_images``）：被 loop / executor 按需直接调用。
  它们没有注册函数——不挂钩子的模块不该为了「形态统一」留一个空壳。

新增挂钩子的提供者 = 新建模块 + 在 ``register_all`` 里加一行。
"""

from __future__ import annotations

from core.kernel import HookBus


def register_all(bus: HookBus) -> None:
    """把挂了钩子的提供者注册到总线。"""
    from core.runtime.providers import (
        budget_phase,
        cron_delivery,
        error_notice,
        loop_guard,
        notifications,
        time_context,
        user_queue,
    )

    loop_guard.register(bus)
    budget_phase.register(bus)
    notifications.register(bus)
    user_queue.register(bus)
    time_context.register(bus)
    error_notice.register(bus)
    cron_delivery.register(bus)
