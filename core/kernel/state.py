"""KernelState：内核在回合间持有的一切（§五）。

不含 IO、不含配置、不含权限知识。消息用纯 dict（现有落盘格式），
``steer()`` 只入队，真正插入消息由提供者在下一轮边界执行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class KernelState:
    """一个回合的运行状态。"""

    messages: list[dict] = field(default_factory=list)
    model_ref: Any = None            # 模型引用；内核不解释其结构
    tools: list[Any] = field(default_factory=list)
    turn_id: str = ""
    n: int = 0                       # 本轮迭代计数
    abort: bool = False              # 中断标志（stop / 看门狗）
    interface: str | None = None     # 驱动接口名（web / qq / wechat / email / cron）

    _steering: list[Any] = field(default_factory=list, repr=False)

    def steer(self, message: Any) -> None:
        """请求在下一个安全边界插入一条消息。"""
        self._steering.append(message)

    def take_steering(self) -> list[Any]:
        """取走待插入消息（提供者在轮次边界调用）。"""
        pending = list(self._steering)
        self._steering.clear()
        return pending

    @property
    def has_steering(self) -> bool:
        return bool(self._steering)
