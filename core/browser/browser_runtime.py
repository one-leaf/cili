"""BrowserService 的 browser-runtime 方法组（mixin）。

方法从 browser_service.py 机械拆出，行为不变；跨方法调用经 self。
"""

from __future__ import annotations

import threading
import time
from contextlib import (
    contextmanager,
)
from typing import TYPE_CHECKING

from core.tools.result import (
    ToolResult,
)

from .browser_session import (
    BrowserSession,
)
from .browser_support import (
    _IDLE_CHECK_INTERVAL_S,
    _RECOVERY_MIN_INTERVAL_S,
    _RECOVERY_WORKER_GRACE_S,
    _WORKER_TASK_TIMEOUT,
    IDLE_CLOSE_SECONDS,
    MAX_TABS,
    logger,
)
from .browser_tabs import (
    TabPool,
)
from .browser_worker import (
    WorkerExecutor,
)

if TYPE_CHECKING:
    pass


class BrowserRuntimeMixin:
    _PLAYWRIGHT_POISONED_MARKER = "inside the asyncio loop"

    def _read_session(self) -> BrowserSession:
        sess = getattr(self._session_local, "session", None)
        if sess is None:
            sess = self._session_for(self._current_session_key())
            self._session_local.session = sess
        return sess

    def _write_session(self) -> BrowserSession:
        return self._read_session()

    def _session_for(self, key: str) -> BrowserSession:
        """返回共享的浏览器状态容器（所有会话同一条连接、同一个固定页池）。

        为什么不再每会话一条连接：页面 target 虽能被多条 Playwright 连接
        看到，但一条连接在页上装的 ``page.route``（SSRF 守卫）会让**别的
        连接**对该页的导航永久超时（实测 ERR_ABORTED / 20s 超时）。页池因此
        只能由唯一连接独占，所有会话的浏览器操作串行到同一条 worker。调用方
        传入的 ``key`` 仅用于日志与诊断归属。
        """
        sessions = object.__getattribute__(self, "_sessions")
        with object.__getattribute__(self, "_sessions_lock"):
            shared = sessions.get(self._default_session_key)
            if shared is None:
                shared = BrowserSession(self._default_session_key)
                shared.tabs = TabPool(max_tabs=MAX_TABS)
                sess_ref = shared
                shared.worker = WorkerExecutor(
                    name="BrowserService",
                    task_timeout=_WORKER_TASK_TIMEOUT,
                    on_timeout=lambda reason: self._schedule_recovery(reason),
                    before_task=lambda s=sess_ref: self._run_before_task(s),
                )
                sessions[self._default_session_key] = shared
            return shared

    def _run_before_task(self, sess: BrowserSession) -> None:
        self._session_local.session = sess
        self._cleanup_expired_tabs()

    def _remember_session_tab(self, tab_index: int) -> None:
        """记录本会话最近使用的 tab（池跨会话共享，按会话回退定位）。"""
        self._read_session().session_tabs[self._current_session_key()] = tab_index
        self._tabs.active = tab_index

    def _session_tab(self) -> int | None:
        """本会话最近使用的 tab（无效/已关返回 None）。"""
        idx = self._read_session().session_tabs.get(self._current_session_key())
        if idx is None:
            return None
        entry = self._page_pool.get(idx)
        if not entry:
            return None
        try:
            return None if entry[0].is_closed() else idx
        except Exception:
            return None

    @contextmanager
    def session_scope(self, key: str | None = None):
        """在调用线程标注本次浏览器操作属于哪个 cili 会话。"""
        prev = getattr(self._session_local, "key", None)
        self._session_local.key = key or self._default_session_key
        try:
            yield
        finally:
            self._session_local.key = prev

    def _current_session_key(self) -> str:
        return getattr(self._session_local, "key", None) or self._default_session_key

    @property
    def _worker(self) -> WorkerExecutor:
        return self._read_session().worker

    @property
    def _page_pool(self) -> dict[int, tuple]:
        return self._tabs.pages

    @_page_pool.setter
    def _page_pool(self, value: dict[int, tuple]) -> None:
        if getattr(self, "_tabs", None) is None:
            self._tabs = TabPool(max_tabs=MAX_TABS)
        self._tabs.pages = value

    @property
    def _next_tab_index(self) -> int:
        return self._tabs.next_index

    @_next_tab_index.setter
    def _next_tab_index(self, value: int) -> None:
        if getattr(self, "_tabs", None) is None:
            self._tabs = TabPool(max_tabs=MAX_TABS)
        self._tabs.next_index = value

    @property
    def _free_tab_indices(self) -> list[int]:
        return self._tabs.free

    @_free_tab_indices.setter
    def _free_tab_indices(self, value: list[int]) -> None:
        if getattr(self, "_tabs", None) is None:
            self._tabs = TabPool(max_tabs=MAX_TABS)
        self._tabs.free = value

    @property
    def _active_tab_index(self) -> int | None:
        return self._tabs.active

    @_active_tab_index.setter
    def _active_tab_index(self, value: int | None) -> None:
        if getattr(self, "_tabs", None) is None:
            self._tabs = TabPool(max_tabs=MAX_TABS)
        self._tabs.active = value

    @property
    def _worker_thread(self) -> threading.Thread | None:
        """当前工作线程（测试与自愈流程只读）。"""
        return self._worker.thread

    @property
    def _worker_generation(self) -> int:
        """工作线程代号（每次换代 +1；测试与自愈流程只读）。"""
        return self._worker.generation

    def _run_in_worker(self, func, *args, timeout: float | None = None,
                       session_key: str | None = None, recover: bool = True,
                       **kwargs):
        """在共享浏览器工作线程中执行函数（全进程一个 Playwright 连接）。

        ``recover=False`` 用于清理类调用（会话释放）：超时只放弃本次结果，
        不触发全局恢复（恢复会杀掉共享 Chrome 并作废所有会话的页面）。
        """
        key = session_key or self._current_session_key()
        sess = self._session_for(key)

        def _scoped():
            self._session_local.session = sess
            self._session_local.key = key
            return func(*args, **kwargs)

        self._last_activity_ts = time.monotonic()
        with self._ops_lock:
            self._active_ops += 1
        try:
            return sess.worker.submit(_scoped, timeout=timeout,
                                      notify_timeout=recover)
        finally:
            with self._ops_lock:
                self._active_ops -= 1
            self._last_activity_ts = time.monotonic()

    def _schedule_recovery(self, reason: str, session_key: str | None = None) -> None:
        """异步恢复卡死的会话（流程见 ``_recover``）。

        恢复以「杀掉共享 Chrome」为前提——这是唯一能打断阻塞中 sync 调用的
        手段，因此同一浏览器的其他会话页面也会失效。同一会话在冷却窗口内
        只恢复一次。
        """
        key = session_key or self._current_session_key()
        if self._stopping:
            return
        with self._recovery_lock:
            now = time.time()
            if key in self._recovering_sessions:
                return
            if (now - self._last_recovery_by_session.get(key, 0.0)
                    < _RECOVERY_MIN_INTERVAL_S):
                return
            self._recovering_sessions.add(key)
            self._last_recovery_by_session[key] = now
            self._last_recovery_ts = now
            self._recovering = True
        threading.Thread(
            target=self._recover,
            args=(reason, key),
            name=f"BrowserService-Recovery-{key}",
            daemon=True,
        ).start()

    def _recovery_block_result(self, operation_name: str,
                               exc: BaseException | None = None) -> ToolResult | None:
        """恢复进行中时快速失败：排队等恢复毫无意义，只会拖满自己的预算。

        恢复要杀 Chrome 并重启它，期间任何操作都注定失败；以前这些调用会
        排进卡死的 worker 队列，60s 后报「页面被弹窗卡住」——把复位误报成
        页面故障。这里直接说明原因，让调用方几秒后重试即可。
        """
        # 连接与页池是进程级共享的：任一会话触发恢复时所有会话的操作都该快速失败
        if not getattr(self, "_recovering_sessions", set()):
            return None
        elapsed = max(0.0, time.time() - getattr(self, "_last_recovery_ts", 0.0))
        detail = f" ({exc})" if exc else ""
        return ToolResult(
            f"Browser {operation_name} did not run: the browser is being recovered "
            f"(started {elapsed:.0f}s ago){detail}.\n"
            "Recovery restarts the shared Chrome (all tabs are gone). Retry the call "
            "in a few seconds — it will reconnect automatically.",
            error=True,
        )

    def _recover(self, reason: str, session_key: str) -> None:
        """复位超时会话：打断卡死的调用，换代 worker，作废连接与 tab 池。

        Playwright sync 调用一旦在协议层阻塞（原生弹窗/冻结渲染器），外部无法
        中断它——只能让它的对端消失。所以这里必须**杀掉 Chrome 进程**：仅把
        ``sess.playwright`` 置 None 再换代，新线程仍会连回同一个卡死的 CDP
        连接，第二次调用照旧超时（实测 60s 连续两次，只有手动 reset 能恢复）。

        代价是共享 Chrome 被重启，其他会话的页面一并消失；它们下一次操作会
        自动重连。卡死已经意味着共享浏览器不可用，这比反复超时更可接受。
        """
        sess = self._session_for(session_key)
        try:
            # 恢复是全局操作（杀共享 Chrome + 全套换代），多个会话同时超时
            # 会各自起一个恢复线程。若不加互斥，它们会同时 _kill_chrome_internal
            # 并各自换代，把浏览器服务撕成不可恢复状态（实测 8 会话并发全崩后
            # 连单次导航都超时）。用非阻塞锁：后到者看到已有恢复在跑就直接跳过，
            # 因为那次恢复已经把 Chrome 换掉，本会话只需等下一条指令重连。
            if not self._recovery_serial.acquire(blocking=False):
                logger.info(
                    f"[BrowserService] 恢复会话 {session_key} 跳过："
                    "另一场恢复正在进行（共享 Chrome 将被统一替换）"
                )
                return
            try:
                self._recover_serial(sess, session_key, reason)
            finally:
                self._recovery_serial.release()
        finally:
            with self._recovery_lock:
                self._recovering_sessions.discard(session_key)
                if not self._recovering_sessions:
                    self._recovering = False

    def _recover_serial(self, sess, session_key: str, reason: str) -> None:
        """真正执行恢复（调用方已持有 ``_recovery_serial``）。"""
        logger.warning(
            f"[BrowserService] 恢复会话 {session_key}（{reason}）"
        )
        sess.recoveries += 1
        worker = sess.worker
        thread = worker.thread

        # 1) 杀 Chrome：这是唯一能打断阻塞中的 sync 调用的手段。
        killed = self._kill_chrome_internal()
        if not killed and thread is not None:
            # 杀不到（外部附着的用户浏览器）：只能寄希望于 join 让线程退出。
            logger.warning(
                f"[BrowserService] 会话 {session_key} 卡死但未找到本项目 Chrome "
                "进程（可能是外部附着），无法主动打断"
            )

        # 2) 让旧线程在 Chrome 消失后自行抛错退出；超时则放弃（daemon）。
        if thread is not None:
            thread.join(timeout=_RECOVERY_WORKER_GRACE_S)
            if thread.is_alive():
                logger.warning(
                    f"[BrowserService] 会话 {session_key} 旧 worker 仍存活，"
                    "放弃该线程（daemon），由 OS 回收"
                )

        # 3) 换代。连接与页池是共享的：杀掉 Chrome 后（或外部附着无法打断时）
        #    统一换代唯一的共享 worker，下一次操作会重新连接并预建池。
        #    这里是超时自愈：worker 正卡死，投递 stop 只会白等，直接换代。
        self._restart_worker(stop_playwright=False)

    def _stop_playwright_in_worker(self, sess: BrowserSession,
                                   timeout: float = 10) -> None:
        """在工作线程内停掉会话的 Playwright 连接。

        必须先 ``stop()`` 再丢弃引用：Playwright 同步 API 的 dispatcher
        greenlet 会永久留在创建它的线程里，只置空不 stop 会让该线程再也起不了
        Playwright（之后 ``sync_playwright().start()`` 报
        「using Playwright Sync API inside the asyncio loop」）。worker 线程按
        会话长期复用，一次不 stop 就让该会话的所有浏览器操作永久失败。

        stop 只能在创建它的线程里调（greenlet 不能跨线程 switch），所以这里
        统一投递进 worker 执行；worker 已卡死时超时放弃，由换代兜底。
        """
        pw = sess.playwright
        if pw is None or sess.worker is None:
            return

        def _stop():
            try:
                pw.stop()
            except Exception as e:  # noqa: BLE001 —— 已断/已死的连接 stop 会抛
                logger.debug(f"[BrowserService] Playwright stop failed (ignored): {e}")
            self._playwright = None
            return None

        try:
            self._run_in_worker(_stop, timeout=timeout, session_key=sess.key,
                                recover=False)
        except Exception as e:  # noqa: BLE001 —— 卡死的 worker：换代即可
            logger.debug(f"[BrowserService] Playwright stop skipped: {e}")
            sess.playwright = None

    def _clear_connection_state(self, sess: BrowserSession) -> None:
        """清连接级状态但保留仍在运行的 Playwright 实例（断连重建用）。"""
        sess.browser = None
        sess.context = None
        sess.external_cdp = False
        sess.tabs.clear(reset_indices=True)
        sess.listener_pages.clear()
        sess.snapshot_refs.clear()
        sess.snapshot_gen.clear()
        sess.doc_generation.clear()
        sess.console_buffers.clear()
        sess.request_buffers.clear()
        sess.dialog_buffers.clear()
        sess.page_error_buffers.clear()
        sess.ws_buffers.clear()
        sess.file_choosers.clear()
        sess.dialog_responses.clear()
        sess.console_nav_mark.clear()
        sess.tab_contexts.clear()
        sess.extra_contexts.clear()
        sess.evidence_dir = None
        sess.evidence_tab = None
        sess.evidence_since = 0.0
        sess.evidence_context = None
        sess.last_url = ""
        sess.last_error = ""
        sess.tab_urls.clear()
        sess.session_tabs.clear()

    def _clear_session_state(self, sess: BrowserSession,
                             stop_playwright: bool = True) -> None:
        # 先 stop 再置空：只置空会毒化 worker 线程（见 _stop_playwright_in_worker）。
        # 已经 stop 过的（重新换代路径）这里是幂等空操作。
        if stop_playwright:
            self._stop_playwright_in_worker(sess)
        sess.playwright = None
        self._clear_connection_state(sess)

    def _restart_worker(self, stop_playwright: bool = True) -> None:
        """全局重置：换代所有会话 worker（Chrome 重启后调用）。

        ``stop_playwright`` 指是否在旧 worker 线程里停 Playwright：

        - 空闲关闭 / 手动 reset / 毒化自愈：worker 可能还活着，先 stop 才不会
          留下 driver 子进程与被毒化的线程；
        - 超时自愈（auto recover）：worker 正卡在阻塞调用里，投递 stop 只会白等
          自己的超时预算，直接换代即可（旧线程与连接由 OS/驱动回收）。
        """
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for sess in sessions:
            self._restart_session_worker(sess, stop_playwright=stop_playwright)

    def _restart_session_worker(self, sess: BrowserSession,
                                stop_playwright: bool = True) -> None:
        # _clear_session_state 会先 stop Playwright（在旧 worker 线程里）再清
        # 引用，避免留下 driver 子进程与被毒化的线程；随后换代。
        with sess.worker.start_lock:
            self._clear_session_state(sess, stop_playwright=stop_playwright)
            sess.worker.replace_locked()

    def _reset_state_in_worker(self) -> None:
        """作废所有会话的连接与 page 池（Chrome 已停止后调用）。

        走「换代」而不是只清引用：worker 线程里可能还留着 Playwright 的
        dispatcher greenlet，换代可保证下次调用拿到干净线程。
        """
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for sess in sessions:
            if sess.worker is not None:
                self._restart_session_worker(sess)
            else:
                self._clear_session_state(sess)

    def reset(self, reason: str = "manual", force: bool = False) -> ToolResult:
        """强制恢复浏览器：杀 Chrome、作废连接；卡死的工作线程会被换代重建。

        刻意不走工作线程——卡死时工作线程已不可用。供 ``browser_debug(action="reset")``
        在页面被原生弹窗/渲染器阻塞、操作持续超时时手动恢复。

        ``force=True`` 时抢占进行中的自动恢复：自动恢复是超时触发的，反复超时
        会让它一直处于 "in progress"，手动入口不能被它锁死。
        """
        with self._recovery_lock:
            if self._recovering and not force:
                elapsed = max(0.0, time.time() - self._last_recovery_ts)
                return ToolResult(
                    f"Browser recovery is still in progress ({elapsed:.0f}s); "
                    "retry shortly, or call browser_debug(action=\"reset\", force=true) "
                    "to stop Chrome now.",
                    error=True,
                )
            preempted = self._recovering
            self._recovering = True
            self._last_recovery_ts = time.time()
        logger.warning(
            f"[BrowserService] 手动重置浏览器（{reason}）"
            + ("，抢占进行中的自动恢复" if preempted else "")
        )
        try:
            self._kill_chrome_internal()
            self._restart_worker()
        finally:
            with self._recovery_lock:
                self._recovering = False
        return ToolResult(
            "Browser reset: the browser process (Edge or Chrome) was stopped and all "
            "session connections were invalidated. The next browser action will restart "
            "it automatically."
        )

    def close_browser(self) -> ToolResult:
        """关闭浏览器及全部 tab（browser_close）：下次浏览器动作会自动重启。"""
        logger.info("[BrowserService] 关闭浏览器（browser_close）")
        try:
            self._kill_chrome_internal()
            self._restart_worker()
        except Exception as e:  # noqa: BLE001
            return ToolResult(f"Browser close failed: {e}", error=True)
        return ToolResult(
            "Browser closed and all tabs were closed. The next browser action will "
            "start the browser again automatically."
        )

    def _start_playwright_error(self) -> str:
        """最近一次 Playwright 启动失败的原始异常文本（空串表示没有失败）。"""
        return getattr(self, "_pw_start_error", "") or ""

    def _ensure_playwright(self) -> bool:
        """确保 Playwright 已启动（延迟初始化）。

        「inside the asyncio loop」是 worker 线程里残留了被遗弃的 sync 实例，
        与是否安装 playwright 无关。换代必须在 worker 线程**之外**做：在 worker
        内换代旧线程会让 greenlet 跨线程切换（Cannot switch to a different
        thread）。所以这里交给独立线程换代并重试，本次调用先返回失败、由调用方
        重试——下次调用落在干净线程上即可成功。
        """
        if self._playwright is not None:
            return True

        def _start_playwright():
            from playwright.sync_api import sync_playwright
            self._playwright = sync_playwright().start()
            self._running = True
            logger.debug("[BrowserService] Playwright started successfully")
            return True

        try:
            ok = self._run_in_worker(_start_playwright)
            self._pw_start_error = ""
            return ok
        except Exception as e:
            error_text = str(e)
            self._pw_start_error = f"{type(e).__name__}: {error_text}"
            logger.error(f"[BrowserService] Failed to start Playwright: {error_text}")
            if self._PLAYWRIGHT_POISONED_MARKER in error_text:
                self._schedule_worker_rebuild()
            return False

    def _schedule_worker_rebuild(self) -> None:
        """在独立线程换代 worker（不阻塞当前调用，避开跨线程 greenlet 切换）。"""
        with self._rebuild_lock:
            if self._rebuild_thread is not None and self._rebuild_thread.is_alive():
                return

            def _run():
                try:
                    logger.warning(
                        "[BrowserService] Playwright 启动失败来自线程残留实例，换代 worker 以恢复"
                    )
                    self._restart_worker()
                except Exception as e:  # noqa: BLE001 —— 恢复失败留给下一次调用
                    logger.error(f"[BrowserService] Worker rebuild failed: {e}")

            self._rebuild_thread = threading.Thread(
                target=_run, name="BrowserService-WorkerRebuild", daemon=True
            )
            self._rebuild_thread.start()

    def _ensure_idle_monitor(self) -> None:
        """启动空闲检查线程（幂等）。"""
        if self._idle_thread is not None and self._idle_thread.is_alive():
            return
        self._idle_stop.clear()

        def _monitor():
            while not self._idle_stop.wait(_IDLE_CHECK_INTERVAL_S):
                if self._stopping:
                    return
                with self._ops_lock:
                    busy = self._active_ops > 0
                if busy or self._recovering:
                    continue
                if time.monotonic() - self._last_activity_ts < IDLE_CLOSE_SECONDS:
                    continue
                # 只有真的开着浏览器（任一 CDP 连接或 Chrome 进程）才需要空闲关闭；
                # 仅 Playwright 驱动在跑时关闭流程是空操作，不打日志。
                with self._sessions_lock:
                    any_browser = any(
                        s.browser for s in self._sessions.values())
                if not (any_browser or self._chrome_process):
                    continue
                self._close_idle_browser()

        self._idle_thread = threading.Thread(
            target=_monitor, name="BrowserService-Idle", daemon=True
        )
        self._idle_thread.start()

    def _close_idle_browser(self) -> None:
        """30 分钟无调用后释放浏览器；不误伤外部附着的用户浏览器。"""
        with self._recovery_lock:
            if self._recovering or self._stopping:
                return
            # 在锁内复核在途操作：monitor 在锁外读过一次，边界上可能有新调用进入。
            with self._ops_lock:
                if self._active_ops:
                    return
            self._recovering = True
            self._last_recovery_ts = time.time()
        try:
            killed = self._kill_chrome_internal()
            if killed:
                logger.info(
                    f"[BrowserService] 超过 {IDLE_CLOSE_SECONDS // 60} 分钟无调用，关闭浏览器"
                )
            self._reset_state_in_worker()
        finally:
            with self._recovery_lock:
                self._recovering = False

    def start(self) -> None:
        """启动 Playwright 服务（兼容旧调用）。

        注意：此方法现在只是设置标志位，Playwright 会在首次操作时延迟启动。
        """
        self._running = True
        self._ensure_idle_monitor()

    def stop(self) -> None:
        """完整清理：断各会话连接 -> 停 Playwright -> 杀 Chrome。"""
        self._stopping = True
        self._idle_stop.set()
        with self._lock:
            with self._sessions_lock:
                sessions = list(self._sessions.values())

            def _cleanup():
                self._disconnect_internal()
                if self._playwright:
                    try:
                        self._playwright.stop()
                    except Exception:
                        pass
                    self._playwright = None
                return None

            for sess in sessions:
                try:
                    self._run_in_worker(_cleanup, timeout=15, session_key=sess.key)
                except Exception as e:
                    logger.warning(
                        f"[BrowserService] Error during cleanup ({sess.key}): {e}")

            self._kill_chrome_internal()
            self._running = False

            # 停止各会话工作线程；卡死的 sync 调用无法从外部中断，杀 Chrome 后
            # 放弃旧线程（daemon），进程退出时由 OS 回收
            for sess in sessions:
                if sess.worker is not None and sess.worker.stop(join_timeout=5):
                    logger.warning(
                        "[BrowserService] Worker thread did not exit; abandoning it"
                    )
                self._clear_session_state(sess)
            self._running = False

    def is_running(self) -> bool:
        """检查服务是否可用。

        返回 True 表示服务实例存在（Playwright 会在首次操作时启动）。
        """
        return self._running

    def session_status(self, key: str) -> dict:
        """返回指定会话的浏览器诊断信息（不启动浏览器，不触碰 Page）。"""
        sess = self._sessions.get(self._default_session_key)
        if sess is None:
            return {"active": False}
        worker = sess.worker
        active_tab = sess.session_tabs.get(key)
        if active_tab is not None and active_tab not in sess.tabs.pages:
            active_tab = None
        # 先复制键再排序：请求线程与浏览器 worker 线程并发读写 tab 池，直接
        # sorted(dict) 可能在字典扩容时抛 "changed size during iteration"。
        tab_indices = list(sess.tabs.pages)
        tabs = [
            {"index": idx, "url": sess.tab_urls.get(idx, ""),
             "active": idx == active_tab}
            for idx in sorted(tab_indices)
        ]
        return {
            "active": True,
            "tabs": len(tabs),
            "tab_list": tabs,
            "active_tab": active_tab,
            "url": sess.last_url,
            "worker_alive": bool(worker and worker.thread and worker.thread.is_alive()),
            "generation": worker.generation if worker else 0,
            "recoveries": sess.recoveries,
            "last_error": sess.last_error,
            "chrome_pid": (self._chrome_process.pid
                           if self._chrome_process is not None else None),
            "port": self._cdp_port,
        }

    def release_session(self, key: str) -> None:
        """释放一个 cili 会话的浏览器归属（幂等）。

        runner 淘汰/关闭时调用：只解除该会话的 tab 映射并把它的 tab 回收为空闲
        （重置为 about:blank）；共享连接、固定页池和其他会话不受影响。
        """
        sess = self._sessions.get(self._default_session_key)
        if sess is None:
            return
        with self._sessions_lock:
            tab_index = sess.session_tabs.pop(key, None)
        if tab_index is None:
            return

        def _recycle():
            # Page 对象只能在 worker 线程访问（Playwright sync API 线程绑定）
            entry = self._tabs.pages.get(tab_index)
            if entry is None:
                return None
            page = entry[0]
            try:
                closed = page.is_closed()
            except Exception:
                closed = True
            if closed:
                self._close_page_internal(tab_index, page)
                return None
            self._reset_tab_page(tab_index, page)
            self._tabs.pages[tab_index] = (page, time.time())
            self._tabs.mark_free(tab_index)
            return None

        try:
            self._run_in_worker(_recycle, timeout=8, session_key=key, recover=False)
        except Exception as e:  # noqa: BLE001 —— worker 不可用就等空闲回收兜底
            logger.debug(f"[BrowserService] release_session recycle failed: {e}")
