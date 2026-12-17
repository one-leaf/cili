"""Browser Service - 全局浏览器服务，管理唯一的 Playwright 实例和 Chrome 进程。

方法按职责拆在 core/browser/ 的 mixin 模块里，本文件保留：公共生命周期容器
（__init__、会话属性代理）、类组合、全局单例 get_service / stop_browser_service。
共享常量与无状态 helper 在 browser_support.py。
"""

from __future__ import annotations

import os
import subprocess
import threading
import time
from collections import deque

from core.paths import project_root

from .browser_context_data import BrowserContextDataMixin
from .browser_interact import BrowserInteractMixin
from .browser_lifecycle import BrowserLifecycleMixin
from .browser_observe import BrowserObserveMixin
from .browser_page_ops import BrowserPageOpsMixin
from .browser_runtime import BrowserRuntimeMixin
from .browser_support import (
    _SESSION_ATTR_MAP,
    DEFAULT_CDP_PORT,
    MAX_TABS,
)
from .browser_tabs import TabPool


class BrowserService(
    BrowserRuntimeMixin,
    BrowserLifecycleMixin,
    BrowserPageOpsMixin,
    BrowserObserveMixin,
    BrowserInteractMixin,
    BrowserContextDataMixin,
):
    """全局浏览器服务 — 管理唯一的 Playwright 实例和 Chrome 进程。

    生命周期：
    - start(): 设置标志位（Playwright 延迟到首次操作时启动）
    - stop(): 完整清理（断连接 -> 停 Playwright -> 杀 Chrome）
    - disconnect(): 仅断连接，保持 Chrome 运行

    线程安全：所有公共操作通过专用线程执行，避免 greenlet 线程绑定问题
    """

    def __init__(self):
        # 会话状态容器必须最先建立：下面所有 _SESSION_ATTR_MAP 中的赋值都会
        # 通过 __setattr__ 落到当前会话（默认会话）。
        object.__setattr__(self, "_sessions", {})
        object.__setattr__(self, "_sessions_lock", threading.RLock())
        object.__setattr__(self, "_session_local", threading.local())
        object.__setattr__(self, "_default_session_key", "default")
        object.__setattr__(self, "_chrome_lock", threading.RLock())
        object.__setattr__(self, "_recovering_sessions", set())
        object.__setattr__(self, "_last_recovery_by_session", {})

        # Playwright 连接（所有会话共享同一条，见 _session_for）
        self._playwright = None
        self._browser = None
        self._context = None

        # 固定容量 Tab 池：页码分配/回收、空闲过期（见 core.browser.browser_tabs）
        self._tabs = TabPool(max_tabs=MAX_TABS)

        # Chrome 进程（全局唯一）
        self._chrome_process: subprocess.Popen | None = None

        # CDP 调试端口（默认 9222；被外部进程/非本项目 Chrome 占用时切换到随机端口）
        self._cdp_port: int = DEFAULT_CDP_PORT
        # 当前连接是否接到用户自己的 CDP 浏览器（外部附着）：reset 时不能 close 掉它
        self._external_cdp: bool = False

        # 线程安全
        self._lock = threading.Lock()

        # 状态
        self._running = False
        # 最近一次 Playwright 启动失败的原始异常（工具回执带上真实原因）
        self._pw_start_error = ""
        # 毒化线程的后台换代（同一时刻只允许一个）
        self._rebuild_lock = threading.Lock()
        self._rebuild_thread: threading.Thread | None = None

        # 项目路径
        self._project_root = str(project_root())

        # Chrome profile 目录（缓存避免重复拼接）
        self._chrome_profile_dir = os.path.join(self._project_root, "data", "deps", "browser")

        # 环境变量（用于 Chrome 启动）
        self._env = os.environ.copy()

        # 专用工作线程在共享会话创建时建立（全进程一个）。

        # ref 定位：(tab_index, frame_index) → {ref: {ref, role, name}}；
        # frame_index None/0 均归一为主 frame（None 为默认主 frame 上下文）。
        # ref 由 Playwright 原生 AI 快照分配，定位走 aria-ref=。
        self._snapshot_refs: dict[tuple[int, int | None], dict[str, dict]] = {}
        # 文档代际：主 frame 每次导航 +1；快照记录当时的代际，旧代际的 ref 拒绝使用
        self._doc_generation: dict[int, int] = {}
        self._snapshot_gen: dict[tuple[int, int | None], int] = {}
        # console / 网络请求 / dialog 缓冲：tab_index → deque[(type, text)] /
        # deque[dict]（请求详情）/ deque[(type, message)]
        self._console_buffers: dict[int, deque] = {}
        self._request_buffers: dict[int, deque] = {}
        self._dialog_buffers: dict[int, deque] = {}
        self._page_error_buffers: dict[int, deque] = {}
        self._ws_buffers: dict[int, deque] = {}
        # 已挂监听器的 page（按 id(page) 去重）
        self._listener_pages: set[int] = set()
        # 额外隔离 context：id → context；tab → 所属 context（默认 context 不登记）
        self._extra_contexts: dict[str, object] = {}
        self._tab_contexts: dict[int, object] = {}
        # 证据目录（browser_debug evidence 设置），capture 回调据此落 body 文件
        self._evidence_dir: str | None = None

        # 自愈状态：工作线程卡死（被原生弹窗/渲染器阻塞的 sync 调用占住）时，
        # 杀 Chrome 让卡住的调用失败；仍未退出则换代重建 worker
        self._recovery_lock = threading.Lock()
        # 恢复是全局操作：同一时刻只允许一场恢复真正执行，否则多个会话同时
        # 超时会把共享 Chrome 来回杀/重启，撕成不可恢复状态。
        self._recovery_serial = threading.Lock()
        self._recovering = False
        self._last_recovery_ts = 0.0
        self._stopping = False

        # 空闲关闭：记录最近一次浏览器操作与在途操作数，避免 30 分钟无调用后
        # 把 Chrome 长期挂在后台。
        self._last_activity_ts = time.monotonic()
        self._active_ops = 0
        self._ops_lock = threading.Lock()
        self._idle_stop = threading.Event()
        self._idle_thread: threading.Thread | None = None
    def __getattr__(self, name):
        mapped = _SESSION_ATTR_MAP.get(name)
        if mapped is None or "_session_local" not in self.__dict__:
            raise AttributeError(name)
        return getattr(self._read_session(), mapped)

    def __setattr__(self, name, value):
        mapped = _SESSION_ATTR_MAP.get(name)
        if mapped is not None and "_session_local" in self.__dict__:
            setattr(self._write_session(), mapped, value)
        else:
            object.__setattr__(self, name, value)


def __getattr__(name):
    """兼容旧调用方从 browser_service 读取常量/辅助函数（已迁到 browser_support）。"""
    from . import browser_support

    try:
        return getattr(browser_support, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


# ==================== 模块级 API（遵循 CronScheduler 模式）====================

_service: BrowserService | None = None
_service_lock = threading.Lock()


def get_service() -> BrowserService:
    """获取全局浏览器服务实例。

    如果服务未启动，会自动创建并启动（容错设计）。
    双重检查加锁，避免多线程并发首次调用时重复创建实例和 Chrome 进程（SEC-21）。
    """
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = BrowserService()
                _service.start()
    return _service


def stop_browser_service() -> None:
    """停止全局浏览器服务。"""
    global _service
    if _service:
        _service.stop()
        _service = None
