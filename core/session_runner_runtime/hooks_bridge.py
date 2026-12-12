"""循环与内核对钩子总线的桥接。

P0 阶段：钩子总线可能尚未装配（宿主上的 ``_hook_bus`` 为 ``None``），所有调用必须
退化为零开销的空操作。测试替身（SimpleNamespace 假 runner）没有这个属性，同样跳过。

热路径（``llm/stream`` 每个 token 一次）要求「没有监听器时连函数调用都省掉」，
所以先取总线、再判断是否有该钩子的监听器，最后才分发。
"""

from __future__ import annotations

from typing import Any


def bus_of(runner: Any):
    """取 runner 上的钩子总线；未装配返回 None。"""
    return getattr(runner, "_hook_bus", None)


def has(runner: Any, hook: str) -> bool:
    """该钩子点是否至少有一个监听器（热路径的前置判断）。"""
    bus = bus_of(runner)
    return bus is not None and bus.has(hook)


def emit(runner: Any, hook: str, **payload: Any) -> None:
    bus = bus_of(runner)
    if bus is not None:
        bus.emit(hook, **payload)


def waterfall(runner: Any, hook: str, *, fail_closed: bool = False, default: Any = None,
              on_deny=None, **payload: Any) -> Any:
    bus = bus_of(runner)
    if bus is None:
        return default
    return bus.waterfall(
        hook, fail_closed=fail_closed, default=default, on_deny=on_deny, **payload
    )


def around(runner: Any, hook: str, call, **payload: Any) -> Any:
    bus = bus_of(runner)
    if bus is None:
        return call()
    return bus.around(hook, call, **payload)


def serial(runner: Any, hook: str, **payload: Any) -> None:
    bus = bus_of(runner)
    if bus is not None:
        bus.serial(hook, **payload)
