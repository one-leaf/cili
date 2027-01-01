"""待答交互中心（纯叶子包）。

本包只依赖标准库：不 import 其它 ``core.*`` 模块。队列状态机见 ``hub.py``，
持久化投影见 ``store.py``，崩溃恢复纯函数见 ``recovery.py``。
"""

from .hub import PendingHub
from .model import (
    DECISIONS,
    KIND_APPROVAL,
    KIND_QUESTION,
    KIND_WORKFLOW_INPUTS,
    AlreadyHandled,
    HandlerFailed,
    PendingCard,
    PendingExpired,
    PendingInteraction,
    PendingNotFound,
    PendingResolution,
)

__all__ = [
    "DECISIONS",
    "KIND_APPROVAL",
    "KIND_QUESTION",
    "KIND_WORKFLOW_INPUTS",
    "AlreadyHandled",
    "HandlerFailed",
    "PendingCard",
    "PendingExpired",
    "PendingInteraction",
    "PendingNotFound",
    "PendingResolution",
    "PendingHub",
]
