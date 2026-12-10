"""内置提供者集合。

新增提供者 = 新建模块 + 在 ``active`` 里加一行注册，不改内核。
"""

from __future__ import annotations

from core.kernel import HookBus


def active_names() -> tuple[str, ...]:
    """已接入 hook 总线的提供者名（P1 逐个增加）。"""
    return ("loop_guard", "budget_phase", "notifications", "user_queue", "persistence",
            "llm_retry", "image_budget", "compaction", "tool_result_images")


def register_all(bus: HookBus) -> None:
    """把已接入的提供者注册到总线。"""
    from core.runtime.providers import (
        budget_phase,
        compaction,
        image_budget,
        llm_retry,
        loop_guard,
        notifications,
        persistence,
        tool_result_images,
        user_queue,
    )

    loop_guard.register(bus)
    budget_phase.register(bus)
    notifications.register(bus)
    user_queue.register(bus)
    persistence.register(bus)
    llm_retry.register(bus)
    image_budget.register(bus)
    compaction.register(bus)
    tool_result_images.register(bus)
