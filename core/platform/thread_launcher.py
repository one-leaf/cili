"""接口无关的 daemon 线程启动原语与关闭登记。

只提供「启动 / 命名 / 计数 / 限时等待」原语；Web 的 claim 释放、SSE 哨兵、队列泵
与 IM 的入站编排仍留在各接入端，不强行统一。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

_lock = threading.RLock()
_threads: set[threading.Thread] = set()


def spawn_thread(
    target: Callable[..., Any],
    *,
    name: str = "cili-worker",
    args: tuple = (),
    kwargs: dict | None = None,
    on_done: Callable[[], None] | None = None,
) -> threading.Thread:
    """启动 daemon 线程并登记到关闭表；异常记日志不冒泡。"""

    def _run() -> None:
        try:
            target(*args, **(kwargs or {}))
        except BaseException:  # noqa: BLE001 —— 后台线程异常记录后退出
            logger.exception("[thread] %s 执行异常", name)
        finally:
            with _lock:
                _threads.discard(thread)
            if on_done is not None:
                try:
                    on_done()
                except Exception:  # noqa: BLE001
                    logger.exception("[thread] %s on_done 回调失败", name)

    thread = threading.Thread(target=_run, name=name, daemon=True)
    with _lock:
        _threads.add(thread)
    thread.start()
    return thread


def active_threads() -> list[threading.Thread]:
    with _lock:
        return [t for t in _threads if t.is_alive()]


def wait_for_threads(timeout: float = 5.0) -> bool:
    """限时等待登记线程退出；返回是否全部结束。"""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        with _lock:
            alive = [t for t in _threads if t.is_alive() and t is not threading.current_thread()]
        if not alive:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        alive[0].join(min(remaining, 0.05))
