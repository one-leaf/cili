"""BrowserService 的 browser-lifecycle 方法组（mixin）。

方法从 browser_service.py 机械拆出，行为不变；跨方法调用经 self。
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

from core.tools.result import (
    ToolResult,
)

from .browser_chrome import (
    ChromeProcessRef as _ChromeProcessRef,
)
from .browser_chrome import (
    build_chrome_command,
    find_chrome_process_by_profile,
    find_pid_by_port,
    is_port_listening,
    kill_process_tree,
    pick_free_port,
    pid_uses_profile,
    probe_cdp,
    remove_chrome_locks,
    spawn_chrome,
)
from .browser_support import (
    _CHROME_POLL_INTERVAL_S,
    _CHROME_PROGRESS_EVERY_TICKS,
    _CHROME_START_TIMEOUT_S,
    _POLL_INTERVAL_S,
    _PORT_RELEASE_RETRIES,
    logger,
)

if TYPE_CHECKING:
    from playwright.sync_api import Page


class BrowserLifecycleMixin:
    def _disconnect_internal(self) -> None:
        """内部方法：断开连接（不持锁）。"""
        # 关闭池中所有 page
        for tab_index, (page, _) in list(self._page_pool.items()):
            try:
                page.close()
            except Exception:
                pass
        # 池已清空，编号可从 1 重新开始
        self._tabs.clear(reset_indices=True)

        try:
            # 外部附着的 CDP 浏览器属于用户：只断开引用，不 close 它的页面/进程。
            if self._browser and not self._external_cdp:
                self._browser.close()
        except Exception:
            pass

        # 重置所有连接相关引用
        self._context = None
        self._browser = None
        self._external_cdp = False

    def _find_browser(self) -> str | None:
        """获取配置的浏览器可执行文件路径。"""
        from core.config import load_config

        try:
            config = load_config()
            browser_path = config.system.browser_path or ""
        except Exception:
            browser_path = ""

        if browser_path and os.path.exists(browser_path):
            return browser_path
        return None

    def _is_port_listening(self, port: int) -> bool:
        """检查端口是否在监听（Chrome 是否在运行）。"""
        return is_port_listening(port)

    def _pick_free_port(self) -> int:
        """在 [9300, 9900] 内找一个当前未监听的端口，作为 CDP 端口替代。"""
        return pick_free_port(self._is_port_listening)

    def _find_pid_by_port(self, port: int) -> int | None:
        """找到监听指定端口（LISTENING）的进程 PID。"""
        return find_pid_by_port(port)

    def _pid_uses_our_profile(self, pid: int) -> bool:
        """判断指定 PID 的进程命令行是否使用本项目 Chrome profile。"""
        return pid_uses_profile(pid, self._chrome_profile_dir)

    def _try_cdp_connect(self) -> bool:
        """尝试通过 CDP 连接到 Chrome。返回 True 表示成功。"""
        return probe_cdp(self._playwright, self._cdp_port)

    def _find_chrome_process_by_profile(self):
        """查找使用指定 profile 的浏览器进程（Chrome 或 Edge）。"""
        return find_chrome_process_by_profile(self._chrome_profile_dir)

    def _start_chrome(self, port: int) -> tuple[bool, str]:
        """启动 Chrome 进程（带远程调试端口）。

        Returns:
            tuple[bool, str]: (成功标志, 错误信息)
        """
        # 检查 Chrome 是否已在运行
        if self._chrome_process is not None:
            if self._chrome_process.poll() is None:
                # 进程还在运行
                return True, ""
            else:
                # 进程已退出，清理引用
                logger.debug(f"[BrowserService] Chrome process exited with code {self._chrome_process.returncode}")
                self._chrome_process = None

        # 即使 _chrome_process 为 None，端口可能仍在监听
        # （例如：之前启动但引用丢失的 Chrome，或用户自己的 Chrome 恰好占用 9222）
        if self._is_port_listening(port):
            # 端口在监听 - 验证 CDP 是否可用
            if self._try_cdp_connect():
                # 尝试找到并记录这个 Chrome 进程的 PID
                self._chrome_process = self._find_chrome_process_by_profile()
                if self._chrome_process is None:
                    pid = self._find_pid_by_port(port)
                    if pid is not None and self._pid_uses_our_profile(pid):
                        self._chrome_process = _ChromeProcessRef(pid)
                if self._chrome_process:
                    logger.debug(f"[BrowserService] Reconnected to existing Chrome PID {self._chrome_process.pid}")
                    return True, ""
                # W12: 端口上是非本项目 profile 的 Chrome（很可能是用户个人 Chrome）。
                # 不共享其登录态/cookies，切换到随机端口启动本项目自己的 Chrome。
                logger.warning(
                    f"[BrowserService] Port {port} is occupied by a non-project Chrome "
                    f"(foreign profile), switching to a random port"
                )
                self._cdp_port = self._pick_free_port()
                port = self._cdp_port
            else:
                # W11: CDP 连接失败，端口被占用。找到占用进程的 PID；
                # 仅当确认是本项目 profile 的 Chrome 才 kill（避免误杀用户浏览器/其他程序）。
                if self._chrome_process is None:
                    pid = self._find_pid_by_port(port)
                    if pid is not None and self._pid_uses_our_profile(pid):
                        self._chrome_process = _ChromeProcessRef(pid)
                if self._chrome_process:
                    logger.warning(
                        f"[BrowserService] Port {port} is listening but CDP connection failed, "
                        f"killing stale Chrome PID {self._chrome_process.pid}"
                    )
                    self._kill_chrome_internal()
                    # 等待端口释放
                    for i in range(_PORT_RELEASE_RETRIES):
                        time.sleep(_POLL_INTERVAL_S)
                        if not self._is_port_listening(port):
                            logger.debug(f"[BrowserService] Port {port} released after {(i+1)*0.5:.1f}s")
                            break
                    else:
                        return False, f"Port {port} still in use after killing stale Chrome (waited 10s)"
                else:
                    # 占用端口的不是本项目 Chrome（其他程序/用户浏览器），不误杀，改用随机端口
                    logger.warning(
                        f"[BrowserService] Port {port} is occupied by a foreign process, "
                        f"switching to a random port"
                    )
                    self._cdp_port = self._pick_free_port()
                    port = self._cdp_port

        chrome_path = self._find_browser()
        if not chrome_path:
            return False, "Chrome executable not found"

        try:
            # 使用 data/deps/browser/ 作为共享的 Chrome profile
            user_data_dir = os.path.join(self._project_root, "data", "deps", "browser")
            os.makedirs(user_data_dir, exist_ok=True)

            # 启动前清理锁文件
            self._remove_chrome_locks(user_data_dir)

            # 启动 Chrome，带远程调试端口
            cmd = build_chrome_command(chrome_path, port, user_data_dir)

            logger.debug(f"[BrowserService] Starting Chrome: {chrome_path}")
            logger.debug(f"[BrowserService] Profile: {user_data_dir}, Port: {port}")
            logger.debug(f"[BrowserService] Command: {' '.join(cmd)}")

            self._external_cdp = False
            self._chrome_process = spawn_chrome(cmd, self._env)

            logger.debug(f"[BrowserService] Chrome started, PID: {self._chrome_process.pid}")

            # 等待 Chrome 启动并监听 CDP 端口（最多 _CHROME_START_TIMEOUT_S 秒）
            start = time.monotonic()
            ticks = 0
            while time.monotonic() - start < _CHROME_START_TIMEOUT_S:
                time.sleep(_CHROME_POLL_INTERVAL_S)
                ticks += 1

                # 先检查进程是否还活着。launcher 退出不代表启动失败：Windows 上
                # Edge/Chrome 可能把请求交给另一个实例后自己退出（code 0），真正的
                # 浏览器进程稍后才监听 CDP；给一个宽限窗口继续等 CDP。
                if self._chrome_process.poll() is not None:
                    code = self._chrome_process.returncode
                    logger.debug(
                        f"[BrowserService] Chrome launcher exited (code {code}), "
                        "waiting for the browser process"
                    )
                    # 用外层启动总预算继续等，不设独立短宽限：冷启动可能比固定
                    # 宽限慢，提前判失败会把本可成功的启动报成错误。
                    while time.monotonic() - start < _CHROME_START_TIMEOUT_S:
                        if self._try_cdp_connect():
                            self._chrome_process = self._find_chrome_process_by_profile()
                            logger.debug(
                                "[BrowserService] CDP ready via the browser process "
                                "started by the launcher"
                            )
                            return True, ""
                        time.sleep(_CHROME_POLL_INTERVAL_S)
                    return False, (
                        f"Chrome launcher exited with code {code} and CDP did not "
                        f"become ready within {_CHROME_START_TIMEOUT_S:.0f}s"
                    )

                # 尝试 CDP 连接
                if self._try_cdp_connect():
                    logger.debug(
                        f"[BrowserService] Chrome CDP connected after {time.monotonic() - start:.1f}s"
                    )
                    return True, ""

                # 每 5 秒输出一次进度
                if ticks % _CHROME_PROGRESS_EVERY_TICKS == 0:
                    logger.debug(f"[BrowserService] Waiting for CDP... {time.monotonic() - start:.0f}s")

            # 超时 - 检查进程状态
            if self._chrome_process.poll() is not None:
                return False, f"Chrome exited with code {self._chrome_process.returncode} after timeout"
            else:
                return False, (
                    f"Chrome running (PID {self._chrome_process.pid}) but CDP not ready "
                    f"after {_CHROME_START_TIMEOUT_S:.0f}s"
                )

        except Exception as e:
            return False, f"Failed to start Chrome: {e}"

    def _kill_chrome_internal(self) -> bool:
        """内部方法：终止本项目 Chrome 进程（不持锁）。

        返回是否真的终止了一个本项目 Chrome 进程（未找到/已退出/身份未验证
        都返回 False），调用方据此判断「是否关了浏览器」。

        安全边界：只终结「记录的 PID 仍存活且命令行确认使用本项目 profile」的
        进程。Windows 会复用 PID——服务运行久了，旧 PID 可能已属于用户自己的
        浏览器或其他程序；拿不到命令行（PowerShell 失败）时宁可不杀，也不能
        误伤。用户个人 Chrome 使用独立 profile，因此不会被这里的 tree kill 波及。
        """
        if not self._chrome_process:
            # 反向按 profile 查找：服务可能复用了已有的自家浏览器而没记录 PID。
            self._chrome_process = self._find_chrome_process_by_profile()
        if not self._chrome_process and self._is_port_listening(self._cdp_port):
            # profile 反查受 PowerShell 表格折行影响时，用端口 PID + 命令行再确认一次。
            pid = self._find_pid_by_port(self._cdp_port)
            if pid is not None and self._pid_uses_our_profile(pid):
                self._chrome_process = _ChromeProcessRef(pid)
        if not self._chrome_process:
            # 没有我们自己的进程，只清理本项目 profile 的锁文件
            self._remove_chrome_locks(self._chrome_profile_dir)
            return False

        pid = self._chrome_process.pid

        # 1) 进程已退出：PID 可能已被系统复用，绝不能按旧 PID 继续杀
        try:
            alive = self._chrome_process.poll() is None
        except Exception:
            alive = False
        if not alive:
            logger.debug(
                f"[BrowserService] Chrome PID {pid} already exited; skip kill"
            )
            self._chrome_process = None
            self._remove_chrome_locks(self._chrome_profile_dir)
            return False

        # 2) 身份校验：命令行必须包含本项目 profile（防 PID 复用误杀用户浏览器）
        if not self._pid_uses_our_profile(pid):
            logger.warning(
                f"[BrowserService] PID {pid} is not verified as this project's "
                "Chrome (possibly a reused PID); skip kill to avoid harming "
                "other browsers or programs"
            )
            self._chrome_process = None
            return False

        killed = False
        try:
            logger.debug(f"[BrowserService] Terminating Chrome PID {pid}")

            kill_process_tree(self._chrome_process)
            killed = True

            logger.debug(f"[BrowserService] Chrome PID {pid} killed")
        except Exception as e:
            logger.warning(f"[BrowserService] Error killing Chrome: {e}")
        finally:
            self._chrome_process = None

        # 删除 Chrome 的 singleton 锁定文件
        self._remove_chrome_locks(self._chrome_profile_dir)

        # 等待端口释放
        for i in range(_PORT_RELEASE_RETRIES):
            time.sleep(_POLL_INTERVAL_S)
            if not self._is_port_listening(self._cdp_port):
                logger.debug(f"[BrowserService] Port {self._cdp_port} released after {(i+1)*0.5:.1f}s")
                break
        else:
            logger.warning(f"[BrowserService] Port {self._cdp_port} still listening after 10s")

        return killed

    def _remove_chrome_locks(self, profile_dir: str) -> None:
        """删除 Chrome 的 singleton 锁定文件，防止 profile 被锁定。"""
        remove_chrome_locks(profile_dir)

    def _port_owner_is_foreign(self, port: int) -> bool:
        """端口上的浏览器是否不是本项目 profile（用户自己的浏览器）。"""
        pid = self._find_pid_by_port(port)
        return pid is not None and not self._pid_uses_our_profile(pid)

    def _connect_browser(self) -> bool:
        """尝试通过 CDP 连接到 Chrome。返回 True 表示成功。"""
        if self._playwright is None:
            return False

        # 端口归属判定要起 PowerShell 子进程（1-3s）。已持有本项目 Chrome 的
        # 进程句柄时无需重判：那说明 Chrome 就是本项目起的，绝不可能是外来浏览器。
        # 否则多会话首次并发连接时这些子进程互相争抢，把后到会话的 goto 预算耗尽。
        if self._chrome_process is not None and not self._external_cdp:
            external = False
        else:
            external = self._port_owner_is_foreign(self._cdp_port)

        def _do_connect():
            # 先关闭旧的 browser 对象（如果存在）
            if self._browser:
                try:
                    self._browser.close()
                except Exception:
                    pass
                self._browser = None
                # 重置 context（page 池由 _disconnect_internal 清理）
                self._context = None

            self._browser = self._playwright.chromium.connect_over_cdp(
                f"http://localhost:{self._cdp_port}"
            )
            logger.debug("[BrowserService] CDP connected successfully")
            return True

        try:
            ok = self._run_in_worker(_do_connect)
            if ok:
                self._external_cdp = external
                if not external and self._chrome_process is None:
                    # 复用已存在的自家浏览器时也要记录 PID，否则 reset/空闲关闭
                    # 杀不到旧进程，只能反复连接同一个坏实例。
                    # 用锁串行化：多会话并发首连时，这一段会起 PowerShell 查进程，
                    # 每个会话都跑一遍既慢又互相争抢。
                    with self._chrome_lock:
                        if self._chrome_process is None:
                            self._chrome_process = self._find_chrome_process_by_profile()
                            if self._chrome_process is None:
                                pid = self._find_pid_by_port(self._cdp_port)
                                if pid is not None and self._pid_uses_our_profile(pid):
                                    self._chrome_process = _ChromeProcessRef(pid)
            return ok
        except Exception as e:
            logger.debug(f"[BrowserService] CDP connect failed: {e}")
            self._browser = None
            return False

    def _prefill_pool_after_connect(self) -> None:
        """连接建立后确保池里预建好 MAX_TABS 个空闲页（失败不影响连接）。"""
        try:
            self._run_in_worker(self._prefill_pool)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[BrowserService] pool prefill failed: {e}")

    def _ensure_connected(self) -> ToolResult | None:
        """确保浏览器已连接，必要时启动 Chrome。失败时返回错误 ToolResult。"""
        # 确保 Playwright 已启动（延迟初始化）
        if not self._ensure_playwright():
            detail = self._start_playwright_error()
            return ToolResult(
                "Error: Failed to start Playwright.\n"
                f"Reason: {detail or 'unknown'}\n"
                "Importing playwright works but starting the driver failed; this is "
                "usually a stuck browser worker thread, not a missing package. "
                "browser_debug(action=\"reset\", force=true) recreates the workers. "
                "Only if the reason mentions a missing module, "
                "try: pip install playwright && playwright install chromium",
                error=True,
            )

        # 检查现有的 browser 对象是否还有效（在工作线程中检查）
        def _check_connection():
            if self._browser:
                try:
                    return self._browser.is_connected()
                except Exception:
                    return False
            return False

        def _invalidate_connection():
            # 必须走工作线程：_context/_browser 由工作线程的
            # _do_connect/_disconnect/_open_new_page 读写，在主调线程直接赋值
            # 会与之竞争（无锁）。连接已死：除 browser/context 外，页池、隔离
            # context、会话 tab 映射等连接级状态一并清掉，避免重连后列出死对象
            # 或旧映射落到重建后的新页上；Playwright 实例保留（仍可复用）。
            self._clear_connection_state(self._read_session())

        try:
            is_valid = self._run_in_worker(_check_connection)
            if is_valid and self._external_cdp:
                logger.warning(
                    "[BrowserService] Existing CDP connection is external; "
                    "disconnecting and switching to a dedicated Chrome"
                )
                self._run_in_worker(_invalidate_connection)
                self._external_cdp = False
                is_valid = False
            if is_valid:
                logger.debug("[BrowserService] Existing browser connection is valid")
                return None  # 已有有效连接
            logger.debug("[BrowserService] Existing browser connection invalid, reconnecting...")
            # 连接已失效，清理后重新连接
            self._run_in_worker(_invalidate_connection)
        except Exception as e:
            logger.warning(f"[BrowserService] Error checking connection: {e}")
            try:
                self._run_in_worker(_invalidate_connection)
            except Exception as inner:
                # 工作线程已不可用：此时不存在并发写，直接清空
                logger.debug(f"[BrowserService] 清理连接状态失败: {inner}")
                self._clear_connection_state(self._read_session())

        # 确保 Chrome 在跑（持锁，只做启动/端口判定），然后连接共享 CDP（连接后预建固定页池）。
        error = self._ensure_chrome_transport()
        if error is not None:
            return error
        if self._connect_browser():
            self._prefill_pool_after_connect()
            return None
        return ToolResult(
            f"Error: CDP connection failed.\n"
            f"Port: {self._cdp_port}\n"
            f"Chrome alive: {self._chrome_process.poll() is None if self._chrome_process else False}\n"
            f"Port listening: {self._is_port_listening(self._cdp_port)}",
            error=True,
        )

    def _ensure_chrome_transport(self) -> ToolResult | None:
        """确保共享 Chrome 进程在跑。

        启动 Chrome 由进程级锁串行化；CDP 连接在锁外由唯一的共享 worker 建立。
        """
        with self._chrome_lock:
            # 默认端口若被用户自己的浏览器占用，先切到随机端口，绝不复用其登录态。
            # 已持有本项目 Chrome 句柄时跳过这项探测（它要起 PowerShell 子进程）：
            # Chrome 就是本项目起的，端口一定不是外来的。
            if (self._chrome_process is None
                    and self._is_port_listening(self._cdp_port)
                    and self._port_owner_is_foreign(self._cdp_port)):
                logger.warning(
                    f"[BrowserService] Port {self._cdp_port} is owned by a foreign browser; "
                    f"switching to a dedicated port"
                )
                self._cdp_port = self._pick_free_port()

            # 端口没监听时不必尝试连接：connect_over_cdp 对 ECONNREFUSED 会
            # 重试约 2.5s 才返回失败，reset 后每次首连都白等。
            if self._is_port_listening(self._cdp_port):
                return None  # Chrome 在跑，连接交给锁外的 _ensure_connected

            # 没有 Chrome 在运行，先清理可能残留的锁文件
            self._remove_chrome_locks(self._chrome_profile_dir)

            # 启动 Chrome（锁内串行，避免每个会话各起一个实例）
            success, error_msg = self._start_chrome(self._cdp_port)
            if not success:
                chrome_path = self._find_browser()
                return ToolResult(
                    f"Error: Failed to start/connect Chrome.\n"
                    f"Detail: {error_msg}\n"
                    f"Chrome path: {chrome_path}\n"
                    f"Profile: {self._chrome_profile_dir}\n"
                    f"Port: {self._cdp_port}\n"
                    f"Playwright: {'OK' if self._playwright else 'NOT STARTED'}\n"
                    f"Chrome process: {self._chrome_process.pid if self._chrome_process else 'None'}\n"
                    f"Port listening: {self._is_port_listening(self._cdp_port)}",
                    error=True,
                )

            return None

    def _get_page(self, tab_index: int | None = None) -> "Page | None":
        """获取指定 tab_index 的 page，或本会话最近使用的 page。

        Args:
            tab_index: 指定 tab 编号，None 表示使用本会话的 tab

        Returns:
            Page 对象，无效时返回 None
        """
        if tab_index is None:
            tab_index = self._session_tab()
            if tab_index is None:
                return None
        entry = self._page_pool.get(tab_index)
        if entry:
            page, _ = entry
            try:
                if not page.is_closed():
                    return page
            except Exception:
                pass
        return None

    def _ensure_page(self, tab_index: int | None = None) -> int:
        """确保有可用的 page（tab），返回 tab_index。

        策略：
        - 如果指定了 tab_index，切换到该 tab（无效则报错）
        - 否则用本会话最近使用的 tab；没有则借用空闲池 tab
        - 仍没有则从池里分配/回收一个

        Returns:
            int: 使用的 tab_index
        """
        # 如果指定了 tab_index，检查并切换
        if tab_index is not None:
            page = self._get_page(tab_index)
            if page is None:
                raise ValueError(f"Tab {tab_index} not found or invalid")
            self._touch_page(tab_index, page)
            return tab_index

        # 本会话最近使用的 tab（池跨会话共享，不能看全局 active）
        own = self._session_tab()
        if own is not None:
            page = self._get_page(own)
            if page is not None:
                self._touch_page(own, page)
                return own

        # 借用空闲池 tab（预建页 / 已回收页）：按轮询顺序（未使用 / 最早使用的优先）
        for cand in self._tabs.free_order():
            entry = self._page_pool.get(cand)
            if entry is not None:
                try:
                    alive = not entry[0].is_closed()
                except Exception:
                    alive = False
                if alive:
                    self._tabs.free.remove(cand)
                    self._touch_page(cand, entry[0])
                    return cand

        # 无可用 tab，从池里分配或回收
        return self._open_new_page()

    def _ensure_aux_tab(self) -> int:
        """为内部辅助动作（如 web_search）取一个 tab，不占用会话当前浏览页。

        优先按轮询顺序借用空闲页（未使用 / 最早使用的优先）；空闲页用尽时由
        ``_open_new_page(aux=True)`` 按最久未用回收。
        """
        for cand in self._tabs.free_order():
            entry = self._page_pool.get(cand)
            if entry is None:
                continue
            try:
                alive = not entry[0].is_closed()
            except Exception:
                alive = False
            if alive:
                self._tabs.free.remove(cand)
                self._touch_aux_page(cand, entry[0])
                return cand
        return self._open_new_page(aux=True)

    @staticmethod
    def _is_target_closed_error(exc: Exception) -> bool:
        text = str(exc).lower()
        return "target page" in text or "target closed" in text or "browser has been closed" in text

    def _reconnect_after_target_closed(self) -> None:
        """在 worker 线程内重连 CDP，重建 context（不经过 _run_in_worker）。"""
        self._browser = None
        self._context = None
        if self._playwright is None:
            raise RuntimeError("Playwright is not running")
        self._browser = self._playwright.chromium.connect_over_cdp(
            f"http://localhost:{self._cdp_port}"
        )
        contexts = self._browser.contexts
        self._context = contexts[0] if contexts else self._browser.new_context()

    def _prefill_pool(self) -> None:
        """连接就绪后把页池预建到 MAX_TABS（固定页数，之后跨会话复用）。

        必须在 worker 线程调用。预建页保持 about:blank 并标记为空闲槽位。
        """
        if self._context is None:
            if self._browser is None:
                return
            contexts = self._browser.contexts
            if contexts:
                self._context = contexts[0]
            else:
                self._context = self._browser.new_context()
        # 重连后池里可能还留着旧连接的死页：先清掉，空出的槽位用来补页
        for idx, (old_page, _ts) in list(self._tabs.pages.items()):
            try:
                alive = not old_page.is_closed()
            except Exception:
                alive = False
            if not alive:
                self._close_page_internal(idx, old_page)
        created: list[int] = []
        try:
            while not self._tabs.at_capacity():
                tab_index = self._tabs.allocate()
                if tab_index is None:
                    break
                try:
                    page = self._context.new_page()
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"[BrowserService] 预建 tab 失败: {exc}")
                    break
                self._doc_generation[tab_index] = 0
                self._tabs.pages[tab_index] = (page, time.time())
                created.append(tab_index)
        finally:
            for tab_index in created:
                self._tabs.mark_free(tab_index)

    def _create_page_at(self, tab_index: int, aux: bool = False) -> int:
        """在指定槽位创建新 page 并登记到池。"""
        # 获取或创建 context
        if self._context is None:
            contexts = self._browser.contexts
            if contexts:
                self._context = contexts[0]
            else:
                self._context = self._browser.new_context()

        try:
            new_page = self._context.new_page()
        except Exception as exc:  # noqa: BLE001
            # reset 杀掉旧进程后，服务可能还持有死 context；自动重连一次。
            if not self._is_target_closed_error(exc):
                raise
            logger.warning(f"[BrowserService] new_page 遇到已关闭 context，重连一次: {exc}")
            self._reconnect_after_target_closed()
            new_page = self._context.new_page()

        self._doc_generation[tab_index] = 0
        # 槽位可能残留旧的辅助 tab 标记（如淘汰死亡辅助页后重建），先清掉；
        # aux=True 时 _touch_aux_page 会重新标记。
        self._read_session().aux_tabs.discard(tab_index)
        (self._touch_aux_page if aux else self._touch_page)(tab_index, new_page)
        self._add_evidence_tab(tab_index, new_page)
        return tab_index

    def _open_new_page(self, aux: bool = False) -> int:
        """从固定池取一个 tab：复用空闲槽位，池满则回收最久未用的 tab。

        Args:
            aux: True 时记为内部辅助 tab（不写入 session_tabs，见 _touch_aux_page）

        Returns:
            int: tab 的 index
        """
        touch = self._touch_aux_page if aux else self._touch_page
        # 空闲槽位：有存活页直接复用，页已关闭则补建
        while self._tabs.free:
            tab_index = self._tabs.pick_free()
            self._tabs.free.remove(tab_index)
            entry = self._page_pool.get(tab_index)
            if entry is not None:
                try:
                    alive = not entry[0].is_closed()
                except Exception:
                    alive = False
                if alive:
                    touch(tab_index, entry[0])
                    return tab_index
            return self._create_page_at(tab_index, aux=aux)

        tab_index = self._tabs.allocate()
        if tab_index is not None:
            return self._create_page_at(tab_index, aux=aux)

        # 池已满：回收最久未用的 tab（原地重置为 about:blank，不新建页）
        tab_index, page = self._evict_lru_tab()
        if page is None:
            # 淘汰的是隔离 context 的 tab：已关闭移除，槽位直接建新页
            if tab_index in self._tabs.free:
                self._tabs.free.remove(tab_index)
            return self._create_page_at(tab_index, aux=aux)
        try:
            alive = not page.is_closed()
        except Exception:
            alive = False
        if not alive:
            self._listener_pages.discard(id(page))
            return self._create_page_at(tab_index, aux=aux)
        self._reset_tab_page(tab_index, page)
        touch(tab_index, page)
        return tab_index

    def _evict_lru_tab(self) -> tuple[int, object | None]:
        """挑选可回收的 tab：已关闭的优先，否则最久未用的。

        优先回收不属于任何会话的 tab，其次非本会话的。隔离 context 的 tab
        不能转作默认 context 页；只有池里全是隔离 tab 时才关掉最久未用的一个
        释放槽位（返回 page=None，调用方负责新建页）。
        """
        sess = self._read_session()
        own = self._session_tab()
        owned = set(sess.session_tabs.values()) | sess.aux_tabs
        candidates = [idx for idx in self._page_pool
                      if idx not in self._tab_contexts and idx != own]
        if not candidates and not any(
                idx not in self._tab_contexts for idx in self._page_pool):
            victim = min(self._page_pool,
                         key=lambda idx: self._page_pool[idx][1])
            victim_page = self._page_pool[victim][0]
            self._close_page_internal(victim, victim_page)
            for key, mapped in list(sess.session_tabs.items()):
                if mapped == victim:
                    sess.session_tabs.pop(key, None)
            return victim, None
        if not candidates:
            candidates = [idx for idx in self._page_pool
                          if idx not in self._tab_contexts] or [own]

        def _dead(idx: int) -> bool:
            try:
                return self._page_pool[idx][0].is_closed()
            except Exception:
                return True

        dead = [idx for idx in candidates if _dead(idx)]
        preferred = [idx for idx in candidates if idx not in owned] or candidates
        if dead:
            tab_index = dead[0]
        else:
            tab_index = min(preferred, key=lambda idx: self._page_pool[idx][1])
        # 解除指向该 tab 的会话映射，避免旧会话继续落到回收后的页
        for key, mapped in list(sess.session_tabs.items()):
            if mapped == tab_index:
                sess.session_tabs.pop(key, None)
        if tab_index in self._tabs.free:
            self._tabs.free.remove(tab_index)
        return tab_index, self._page_pool[tab_index][0]

    def _reset_tab_page(self, tab_index: int, page) -> None:
        """原地回收一个 tab：回到 about:blank，清掉该 tab 的文档状态。

        监听器绑定的缓冲区保留对象、只清空内容；page 对象继续复用，
        不新建 CDP target。
        """
        try:
            if not page.is_closed() and (page.url or "") != "about:blank":
                page.goto("about:blank", timeout=5000)
        except Exception:
            pass
        self._doc_generation[tab_index] = 0
        self._snapshot_refs = {k: v for k, v in self._snapshot_refs.items() if k[0] != tab_index}
        self._snapshot_gen = {k: v for k, v in self._snapshot_gen.items() if k[0] != tab_index}
        for buffers in (self._console_buffers, self._request_buffers,
                        self._dialog_buffers, self._page_error_buffers,
                        self._ws_buffers):
            buf = buffers.get(tab_index)
            if buf is not None:
                buf.clear()
        choosers = self._file_choosers.get(tab_index)
        if choosers is not None:
            choosers.clear()
        self._dialog_responses.pop(tab_index, None)
        self._console_nav_mark[tab_index] = 0
        self._tab_contexts.pop(tab_index, None)
        try:
            sess = self._read_session()
            sess.tab_urls.pop(tab_index, None)
            sess.evidence_tabs.discard(tab_index)
            sess.aux_tabs.discard(tab_index)
        except Exception:
            pass

    def _add_evidence_tab(self, tab_index: int, page) -> None:
        """录制期间新开的 tab 纳入证据范围（仅限同一 context）。"""
        sess = self._read_session()
        if sess.evidence_since and sess.evidence_context is page.context:
            sess.evidence_tabs.add(tab_index)
