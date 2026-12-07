"""本机页面 presence：SSE 订阅计数与心跳文件。

启动判定用：服务器重启时若已打开的页面能自动重连（presence 命中），就
不新开标签页。只看本机来源——远程访问本来就无法感知「用户的浏览器页面」。

presence 文件 ``data/cili/web_presence.json`` 的 mtime 由 SSE 心跳周期刷新；
进程崩溃残留超过 TTL 视为陈旧并删除，避免每次冷启动都白等宽限期。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path

from core.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

# 进程级启动标识：服务器重启即变化，前端据此丢弃在途状态
BOOT_ID = uuid.uuid4().hex

PRESENCE_FILE = Path(PROJECT_ROOT) / "data" / "cili" / "web_presence.json"
PRESENCE_TTL_SECONDS = 600
LOCAL_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

_lock = threading.Lock()
_local_clients: dict[str, int] = {}


def _is_local(host: str) -> bool:
    return host in LOCAL_HOSTS or host.startswith("127.")


def register(client_host: str | None) -> None:
    """登记一个 SSE 订阅；同一来源的多个页面/标签各计一次。"""
    host = (client_host or "").strip()
    if not host:
        return
    with _lock:
        _local_clients[host] = _local_clients.get(host, 0) + 1


def unregister(client_host: str | None) -> None:
    host = (client_host or "").strip()
    if not host:
        return
    with _lock:
        count = _local_clients.get(host, 0) - 1
        if count > 0:
            _local_clients[host] = count
        else:
            _local_clients.pop(host, None)


def has_local_client() -> bool:
    """当前是否有本机页面订阅着事件流。"""
    with _lock:
        return any(_is_local(host) and count > 0
                   for host, count in _local_clients.items())


def touch() -> None:
    """刷新 presence 文件 mtime（SSE 心跳周期调用；无本机页面时跳过）。"""
    if not has_local_client():
        return
    try:
        PRESENCE_FILE.parent.mkdir(parents=True, exist_ok=True)
        PRESENCE_FILE.write_text(
            json.dumps({"pid": os.getpid(), "ts": int(time.time())}),
            encoding="utf-8",
        )
    except OSError:
        logger.debug("[presence] 刷新心跳文件失败", exc_info=True)


def presence_exists() -> bool:
    """是否存在新鲜的 presence 文件；陈旧文件顺手删除。"""
    try:
        mtime = PRESENCE_FILE.stat().st_mtime
    except OSError:
        return False
    if time.time() - mtime <= PRESENCE_TTL_SECONDS:
        return True
    try:
        PRESENCE_FILE.unlink()
    except OSError:
        logger.debug("[presence] 删除陈旧心跳文件失败", exc_info=True)
    return False


def app_version() -> str:
    """当前运行版本（hello 帧用）；缺失时返回空串。"""
    try:
        data = json.loads(
            (Path(PROJECT_ROOT) / "web" / "static" / "version.json")
            .read_text(encoding="utf-8")
        )
        return str(data.get("version") or "")
    except (OSError, ValueError):
        return ""