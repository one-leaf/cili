"""HookBus：钩子注册与分发。

四种语义（§4.1）：

- ``emit``：全部调用，忽略返回值，异常记日志后吞掉（观察点不能拖垮主流程）。
- ``waterfall``：顺序调用；监听器返回非 ``None`` 即短路，值为最终结果。
  传入 ``on_deny`` 时改为 ``deny_wins`` 聚合：任一监听器否决即返回，其余继续
  执行也不影响结论（安全类点用）。
  监听器抛异常默认记日志跳过；``fail_closed=True`` 时抛出（安全类钩子用）。
  注意：当前没有调用点传 ``fail_closed``，安全点 ``tools/pre-execute`` 仍是预留点。
- ``around``：中间件链，每层拿到 ``call_next`` 可包装执行。
- ``serial``：顺序调用，异常传播（收口决策不允许被静默吞掉）。

分发方法会校验自身语义与 ``HOOK_POINTS`` 的声明一致，不符即抛 ``RuntimeError``。
``freeze()`` 时按 ``priority``（小者先，步长 10）排序并编译成元组；分发期不排序。
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable

from core.kernel.contracts import (
    HOOK_POINTS,
    RESERVED_HOOK_POINTS,
    HookSemantics,
)

logger = logging.getLogger(__name__)

Listener = Callable[..., Any]


class HookRegistrationError(Exception):
    """注册了未声明的钩子点，或语义不匹配。"""


@dataclass(order=True)
class _Entry:
    priority: int
    seq: int
    listener: Listener = field(compare=False)


class HookBus:
    """按钩子点注册监听器并分发。

    线程安全：注册发生在装配期（单线程），分发发生在回合线程。注册完成后
    ``freeze()`` 把监听器编译成只读元组，分发期无锁。
    """

    def __init__(self) -> None:
        self._entries: dict[str, list[_Entry]] = {}
        self._compiled: dict[str, tuple[Listener, ...]] = {}
        self._seq = 0
        self._lock = threading.Lock()
        self._frozen = False

    def on(self, hook: str, listener: Listener, *, priority: int = 50) -> None:
        """注册监听器。``priority`` 小者先执行；同值按注册顺序。

        注册到 ``RESERVED_HOOK_POINTS`` 的点会告警而不是静默接受：这些点当前
        没有分发调用，监听器永远不触发。拒绝注册会让「先写好监听器、等接线」
        的用法无法表达，因此选择告警 + 保留（``has()`` 如实反映已注册）。
        """
        if hook not in HOOK_POINTS:
            raise HookRegistrationError(f"未声明的钩子点: {hook}")
        if self._frozen:
            raise HookRegistrationError("HookBus 已冻结，不能再注册监听器")
        if hook in RESERVED_HOOK_POINTS:
            logger.warning(
                "[hook] %s 是预留钩子点，当前没有分发调用：监听器注册成功但不会被触发",
                hook,
            )
        with self._lock:
            self._seq += 1
            self._entries.setdefault(hook, []).append(
                _Entry(priority=priority, seq=self._seq, listener=listener)
            )

    def freeze(self) -> None:
        """编译监听器元组，之后分发无锁。装配结束后必须调用一次。"""
        with self._lock:
            self._compiled = {
                hook: tuple(e.listener for e in sorted(entries))
                for hook, entries in self._entries.items()
            }
            self._frozen = True

    def _listeners(self, hook: str, semantics: HookSemantics) -> tuple[Listener, ...]:
        if not self._frozen:
            raise RuntimeError("HookBus 未冻结：装配结束后必须调用 freeze()")
        declared = HOOK_POINTS.get(hook)
        if declared is not None and declared is not semantics:
            raise RuntimeError(
                f"钩子点 {hook} 声明的语义是 {declared.value}，却用 {semantics.value} 分发"
            )
        return self._compiled.get(hook, ())

    def has(self, hook: str) -> bool:
        """该钩子点是否有监听器。热路径据此跳过分发调用。"""
        return bool(self._compiled.get(hook, ()))

    # ─── 四种分发 ───────────────────────────────────────────────────

    def emit(self, hook: str, **payload: Any) -> None:
        """全部调用，忽略返回值；异常只记日志。"""
        for listener in self._listeners(hook, HookSemantics.EMIT):
            try:
                listener(**payload)
            except Exception:  # noqa: BLE001 —— 观察点异常不得影响主流程
                logger.exception("[hook] %s 监听器异常（已忽略）", hook)

    def waterfall(
        self,
        hook: str,
        *,
        fail_closed: bool = False,
        default: Any = None,
        on_deny: Callable[[Any], bool] | None = None,
        **payload: Any,
    ) -> Any:
        """顺序调用；聚合策略由 ``on_deny`` 选择。

        - ``on_deny is None``（默认）：首个非 ``None`` 即短路，值为结果（``first``）。
        - ``on_deny`` 给出时：逐个调用，命中 ``on_deny(result)`` 的返回值即为结果
          （``deny_wins``）。用于「任一监听器禁止就禁止」的安全类点；此时首个
          非 ``None`` **不再**短路。

        ``fail_closed``：监听器抛异常时直接抛出（安全类钩子用），否则记日志跳过。
        无监听器时返回 ``default``，与聚合策略无关。
        """
        for listener in self._listeners(hook, HookSemantics.WATERFALL):
            try:
                result = listener(**payload)
            except Exception:
                if fail_closed:
                    logger.exception("[hook] %s 监听器异常（fail-closed 抛出）", hook)
                    raise
                logger.exception("[hook] %s 监听器异常（已跳过）", hook)
                continue
            if result is None:
                continue
            if on_deny is None or on_deny(result):
                return result
        return default

    def around(self, hook: str, call: Callable[[], Any], **payload: Any) -> Any:
        """中间件链：最内层是 ``call``，每层监听器接收 ``call_next``。"""
        listeners = self._listeners(hook, HookSemantics.AROUND)

        def build(index: int) -> Callable[[], Any]:
            if index >= len(listeners):
                return call
            nxt = build(index + 1)
            return lambda: listeners[index](**payload, call_next=nxt)

        return build(0)()

    def serial(self, hook: str, **payload: Any) -> None:
        """顺序调用，异常传播（收口决策不允许被静默吞掉）。"""
        for listener in self._listeners(hook, HookSemantics.SERIAL):
            listener(**payload)
