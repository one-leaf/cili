"""活跃待答 hub 的薄查找（按 session_key / runner 定位，不持有业务状态）。

纯叶子模块：不 import core.session；runner 侧通过属性 ``pending_hub`` /
``pending_session_key`` 暴露，或显式注册。
"""

from __future__ import annotations

import threading
from typing import Any

from .hub import PendingHub

_lock = threading.RLock()
_hubs: dict[str, PendingHub] = {}
_owners: dict[str, Any] = {}


def register_hub(session_key: str, hub: PendingHub, *, owner: Any = None) -> None:
    if not session_key:
        return
    with _lock:
        _hubs[session_key] = hub
        _owners[session_key] = owner


def unregister_hub(session_key: str, hub: PendingHub | None = None) -> None:
    if not session_key:
        return
    with _lock:
        current = _hubs.get(session_key)
        if hub is None or current is hub:
            _hubs.pop(session_key, None)
            _owners.pop(session_key, None)


def get_hub_owner(session_key: str) -> Any:
    if not session_key:
        return None
    with _lock:
        return _owners.get(session_key)


def get_hub(session_key: str) -> PendingHub | None:
    if not session_key:
        return None
    with _lock:
        return _hubs.get(session_key)


def live_pending(runner: Any) -> PendingHub | None:
    """取 runner 的活跃 hub（有在队列中的项才返回，否则 None）。"""
    if runner is None:
        return None
    hub = getattr(runner, "pending_hub", None)
    if not isinstance(hub, PendingHub):
        key = getattr(runner, "pending_session_key", "") or ""
        hub = get_hub(key) if key else None
    if isinstance(hub, PendingHub) and hub.has_pending():
        return hub
    return None


def has_live_pending(runner: Any) -> bool:
    return live_pending(runner) is not None


def all_hubs() -> list[PendingHub]:
    with _lock:
        return list(_hubs.values())
