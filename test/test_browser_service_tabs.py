"""Tests for core/browser_service.py — pure logic methods (no Playwright needed)."""

import logging
import sys
from unittest.mock import MagicMock, patch

import pytest


class TestFixedTabPool:
    """固定容量页池：预建 MAX_TABS 页、会话借用/复用、池满回收不新建页。"""

    def _service(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        service._ensure_listeners = lambda page, tab_index: None
        ctx = MagicMock()

        def new_page():
            page = MagicMock()
            page.is_closed.return_value = False
            page.url = "about:blank"
            return page

        ctx.new_page.side_effect = new_page
        service._context = ctx
        service._browser = MagicMock()
        return service

    def test_prefill_creates_max_tabs_free_pages(self):
        from core.browser.browser_service import MAX_TABS

        service = self._service()
        service._prefill_pool()
        assert len(service._page_pool) == MAX_TABS
        assert sorted(service._tabs.free) == list(range(1, MAX_TABS + 1))
        # 再次预建不重复创建
        service._prefill_pool()
        assert len(service._page_pool) == MAX_TABS
        assert service._context.new_page.call_count == MAX_TABS

    def test_sessions_borrow_distinct_tabs_and_reuse_them(self):
        service = self._service()
        service._prefill_pool()
        service._session_local.key = "a"
        ia = service._ensure_page(None)
        service._session_local.key = "b"
        ib = service._ensure_page(None)
        assert ia != ib
        assert service._ensure_page(None) == ib
        service._session_local.key = "a"
        assert service._ensure_page(None) == ia

    def test_full_pool_recycles_instead_of_creating_pages(self):
        from core.browser.browser_service import MAX_TABS

        service = self._service()
        service._prefill_pool()
        used = []
        for i in range(MAX_TABS):
            service._session_local.key = f"s{i}"
            used.append(service._ensure_page(None))
        assert len(set(used)) == MAX_TABS

        service._session_local.key = "overflow"
        idx = service._ensure_page(None)
        assert idx in set(used)
        assert len(service._page_pool) == MAX_TABS
        assert service._context.new_page.call_count == MAX_TABS
        # 被回收的旧会话映射已解除，下次它操作会重新借用
        assert sum(1 for key in service._read_session().session_tabs
                   if key != "overflow") == MAX_TABS - 1

    def test_expired_tab_recycled_to_free_pool(self):
        from core.browser.browser_service import MAX_TABS

        service = self._service()
        service._prefill_pool()
        service._session_local.key = "a"
        idx = service._ensure_page(None)
        page = service._page_pool[idx][0]
        page.url = "https://example.com"
        service._tabs.pages[idx] = (page, 0.0)
        service._tabs.active = None
        service._read_session().aux_tabs.add(idx)

        service._cleanup_expired_tabs()

        assert idx in service._tabs.free
        assert len(service._page_pool) == MAX_TABS
        assert "a" not in service._read_session().session_tabs
        assert idx not in service._read_session().aux_tabs
        page.goto.assert_called_with("about:blank", timeout=5000)

    def test_touch_page_activates_tab_in_browser(self):
        """访问/切换 tab 时把页面切到前台，方便直接观察 LLM 打开的页面。"""
        service = self._service()
        service._prefill_pool()
        service._session_local.key = "a"
        idx = service._ensure_page(None)
        page = service._page_pool[idx][0]
        page.bring_to_front.assert_called_once_with()

    def test_touch_removes_tab_from_free_list(self):
        """被使用中的页离开空闲队列：过期回收后显式指定 tab 不会再被 new 分配出去。"""
        from core.browser.browser_tabs import TabPool

        pool = TabPool(max_tabs=3)
        pool.pages = {1: ("a", 0.0), 2: ("b", 0.0), 3: ("c", 0.0)}
        pool.free = [1, 3]
        pool.touch(1, "a", 1.0)
        assert pool.free == [3]
        pool.touch(2, "b", 2.0)  # 不在 free 也不报错
        assert pool.free == [3]

    def test_explicit_tab_after_expired_recycle_not_reused_by_new_tab(self):
        """复现自检：过期回收 tab1 → 显式 navigate(tab_index=1) → tabs new 不得再拿到 1。"""
        service = self._service()
        service._prefill_pool()
        service._session_local.key = "a"
        idx = service._ensure_page(None)
        assert idx == 1
        page = service._page_pool[idx][0]
        page.url = "https://example.com"
        service._tabs.pages[idx] = (page, 0.0)
        service._tabs.active = None
        service._cleanup_expired_tabs()
        assert 1 in service._tabs.free

        assert service._ensure_page(1) == 1
        assert 1 not in service._tabs.free
        assert service._open_new_page() != 1

    def test_close_active_tab_migrates_session_pointer_to_recent_tab(self):
        """关闭会话活跃 tab 后，指针迁到最近使用的存活页，而非空闲空白页。"""
        service = self._service()
        service._prefill_pool()
        service._session_local.key = "s1"
        first = service._ensure_page(None)
        second = service._open_new_page()
        assert second != first
        # 已借用页视为最近使用；预建空闲页时间戳更新也不能抢走回退位置
        service._tabs.pages[first] = (service._page_pool[first][0], 10.0)
        service._tabs.pages[second] = (service._page_pool[second][0], 20.0)
        for idx, (page, _ts) in list(service._tabs.pages.items()):
            if idx not in (first, second):
                service._tabs.pages[idx] = (page, 999.0)
        service._remember_session_tab(second)
        page = service._page_pool[second][0]

        service._close_page_internal(second, page)

        assert service._active_tab_index == first
        assert service._session_tab() == first
        assert service._ensure_page(None) == first


class TestPollingTabChoice:
    """取 tab 轮询：未使用 / 最早使用的优先，辅助 tab 不抢占会话当前页。"""

    def _service(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        service._ensure_listeners = lambda page, tab_index: None
        ctx = MagicMock()

        def new_page():
            page = MagicMock()
            page.is_closed.return_value = False
            page.url = "about:blank"
            return page

        ctx.new_page.side_effect = new_page
        service._context = ctx
        service._browser = MagicMock()
        service._ensure_connected = lambda: None
        service._run_in_worker = lambda fn, *a, **k: fn()
        return service

    def test_pick_free_orders_by_last_used_then_index(self):
        from core.browser.browser_tabs import TabPool

        pool = TabPool(max_tabs=3)
        pool.pages = {1: ("p1", 30.0), 2: ("p2", 10.0), 3: ("p3", 20.0)}
        pool.free = [1, 3, 2]
        assert pool.free_order() == [2, 3, 1]
        assert pool.pick_free() == 2
        assert pool.allocate() == 2
        assert pool.free == [1, 3]

    def test_borrow_and_new_tab_poll_earliest_used(self):
        service = self._service()
        service._prefill_pool()
        service._tabs.free = [1, 2, 3]
        for idx, ts in ((1, 30.0), (2, 10.0), (3, 20.0)):
            page, _ = service._page_pool[idx]
            service._page_pool[idx] = (page, ts)

        service._session_local.key = "a"
        assert service._ensure_page(None) == 2
        service._session_local.key = "b"
        assert service._ensure_page(None) == 3
        service._session_local.key = "c"
        assert service._ensure_page(None) == 1

    def test_aux_tab_polls_free_and_does_not_steal_session_tab(self):
        service = self._service()
        service._prefill_pool()
        service._session_local.key = "s1"
        own = service._ensure_page(None)
        assert own == 1

        aux = service._ensure_aux_tab()
        assert aux == 2, "应轮询下一个未使用空闲页，而不是复用会话当前页"
        assert service._session_tab() == own
        assert aux in service._read_session().aux_tabs

        # 辅助 tab 上的后续显式操作（wait_for/execute_script）不抢会话页
        assert service._ensure_page(aux) == aux
        assert service._session_tab() == own

        # 下次辅助动作继续轮询下一个空闲页
        aux2 = service._ensure_aux_tab()
        assert aux2 == 3
        assert service._session_tab() == own

    def test_explicit_switch_or_navigate_takes_over_aux_tab(self):
        service = self._service()
        service._prefill_pool()
        service._session_local.key = "s1"
        own = service._ensure_page(None)
        aux = service._ensure_aux_tab()

        service.switch_tab(aux)
        assert service._session_tab() == aux
        assert aux not in service._read_session().aux_tabs

        other = service._ensure_aux_tab()
        with patch("core.browser.browser_service.time.sleep"):
            service.navigate("https://example.com", tab_index=other)
        assert service._session_tab() == other
        assert other not in service._read_session().aux_tabs
        assert own != aux

    def test_normal_new_page_reusing_dead_aux_slot_binds_session(self):
        """淘汰已死亡的辅助 tab 后重建普通页，不得残留 aux 标记导致不记会话 tab。"""
        service = self._service()
        service._prefill_pool()
        service._session_local.key = "s1"
        own = service._ensure_page(None)
        aux = service._ensure_aux_tab()
        assert aux != own
        service._page_pool[aux][0].is_closed.return_value = True
        service._tabs.free = []

        new_idx = service._open_new_page()

        assert new_idx == aux
        assert service._session_tab() == new_idx
        assert new_idx not in service._read_session().aux_tabs

    def test_aux_tab_evicts_lru_without_touching_own_tab(self):
        service = self._service()
        service._prefill_pool()
        service._session_local.key = "s1"
        own = service._ensure_page(None)
        service._tabs.free = []
        for idx in (1, 2, 3):
            page, _ = service._page_pool[idx]
            service._page_pool[idx] = (page, float(idx))
        service._tabs.pages[own] = (service._page_pool[own][0], 0.5)

        aux = service._ensure_aux_tab()
        assert aux == 2
        assert aux != own
        assert service._session_tab() == own
        assert aux in service._read_session().aux_tabs


class TestNavigateTabChoice:
    """navigate 的 tab 选择：默认新开；reuse_tab=True 借用辅助 tab。"""

    def _service(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        service._ensure_connected = lambda: None
        page = MagicMock()
        page.title.return_value = "Example"
        page.inner_text.return_value = "body"
        calls = []
        service._ensure_page = lambda tab_index=None: calls.append(tab_index) or 1
        service._ensure_aux_tab = lambda: calls.append("aux") or 1
        service._open_new_page = lambda aux=False: calls.append("new") or 2
        service._get_page = lambda idx=None: page
        service._run_in_worker = lambda fn, timeout=None: fn()
        return service, calls

    def test_default_none_opens_new_tab(self):
        service, calls = self._service()
        with patch("core.browser.browser_service.time.sleep"):
            result = service.navigate("https://example.com")
        assert not result.error
        assert calls == ["new"]

    def test_reuse_tab_uses_aux_tab(self):
        service, calls = self._service()
        with patch("core.browser.browser_service.time.sleep"):
            result = service.navigate("https://example.com", reuse_tab=True)
        assert not result.error
        assert calls == ["aux"]


class TestChromeCommand:
    """浏览器启动参数：HTTPS-First 与同步弹窗关闭。"""

    def test_disables_https_first_upgrade(self):
        from core.browser.browser_chrome import build_chrome_command
        cmd = build_chrome_command("msedge.exe", 9222, "C:/profile")
        features = next(a for a in cmd if a.startswith("--disable-features="))
        assert "HttpsFirstBalancedModeAutoEnable" in features

    def test_disables_sync_and_sync_consent(self):
        from core.browser.browser_chrome import build_chrome_command
        cmd = build_chrome_command("msedge.exe", 9222, "C:/profile")
        features = next(a for a in cmd if a.startswith("--disable-features="))
        assert "msEdgeSyncConsent" in features
        assert "--disable-sync" in cmd


class TestPlaywrightPoisonedThread:
    """被遗弃的 Playwright sync 实例会毒化 worker 线程（回归用例）。

    背景：cleanup 只把 sess.playwright 置空、不调 stop()，Playwright 的
    dispatcher greenlet 永远留在该线程里，之后同一线程任何
    sync_playwright().start() 都报
    「using Playwright Sync API inside the asyncio loop」——与是否安装了
    playwright 无关。worker 线程按会话长期复用，一次不 stop 就会让该会话的
    浏览器操作永久失败。
    """

    def test_clear_session_state_stops_playwright(self):
        """清会话状态必须在 worker 线程内 stop()，不能只置空引用。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        sess = service._session_for("s1")
        pw = MagicMock()
        sess.playwright = pw

        stopped = []
        with patch.object(service, "_run_in_worker",
                          lambda func, *a, **k: stopped.append(func()) or True):
            service._clear_session_state(sess)

        assert stopped, "Playwright stop() 没有被调用"
        pw.stop.assert_called_once()
        assert sess.playwright is None
        assert sess.context is None

    def test_clear_session_state_survives_stop_error(self):
        """stop() 抛错（连接已死）不能阻断状态清理。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        sess = service._session_for("s1")
        sess.playwright = MagicMock()
        sess.playwright.stop.side_effect = RuntimeError("already closed")

        with patch.object(service, "_run_in_worker",
                          lambda func, *a, **k: func()):
            service._clear_session_state(sess)

        assert sess.playwright is None
        assert sess.context is None

    def test_reset_state_replaces_worker_when_possible(self):
        """空闲关闭不能只清引用：有 worker 时必须换代拿干净线程。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        sess = service._session_for("s1")  # 共享会话
        rebuilt = []
        with patch.object(service, "_restart_session_worker",
                          lambda s: rebuilt.append(s.key)):
            service._reset_state_in_worker()
        assert rebuilt == [sess.key]

    def test_ensure_playwright_reports_real_error(self):
        """启动失败要把真实异常带给调用方，而不是固定文案。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._run_in_worker = MagicMock(
            side_effect=RuntimeError("driver crashed: boom"))
        assert service._ensure_playwright() is False
        assert "driver crashed: boom" in service._start_playwright_error()
        result = service._ensure_connected()
        assert result is not None and result.error
        assert "driver crashed: boom" in result.output
        assert "pip install playwright" not in result.output.split("Only if")[0]

    def test_poisoned_error_schedules_worker_rebuild(self):
        """毒化信号要在 worker 之外换代（worker 内换代会跨线程切换 greenlet）。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._run_in_worker = MagicMock(side_effect=RuntimeError(
            "It looks like you are using Playwright Sync API inside the "
            "asyncio loop."))
        rebuilt = []
        done = __import__("threading").Event()

        def _restart():
            rebuilt.append(True)
            done.set()

        service._restart_worker = _restart
        assert service._ensure_playwright() is False
        assert done.wait(timeout=5), "没有触发后台换代"
        assert rebuilt == [True]
        assert "asyncio loop" in service._start_playwright_error()


class TestConnectionInvalidationCleanup:
    """连接失效时清掉连接级残留（死 context / 页池 / 会话 tab 映射），保留 Playwright。"""

    def test_clear_connection_state_keeps_playwright(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        sess = service._session_for("s1")
        pw = MagicMock()
        sess.playwright = pw
        sess.browser = MagicMock()
        sess.context = MagicMock()
        sess.extra_contexts["c1"] = object()
        sess.tab_contexts[1] = object()
        sess.session_tabs["s1"] = 1
        sess.aux_tabs.add(1)
        sess.tabs.pages[1] = ("p", 0.0)
        sess.tabs.active = 1
        sess.tabs.free = [2]

        service._clear_connection_state(sess)

        assert sess.playwright is pw
        assert sess.browser is None
        assert sess.context is None
        assert sess.extra_contexts == {}
        assert sess.tab_contexts == {}
        assert sess.session_tabs == {}
        assert sess.aux_tabs == set()
        assert sess.tabs.pages == {}
        assert sess.tabs.active is None
        assert sess.tabs.free == []
        assert sess.tabs.next_index == 1

    def test_ensure_connected_invalid_connection_clears_stale_state(self):
        from core.browser.browser_service import BrowserService
        from core.tools.result import ToolResult

        service = BrowserService()
        sess = service._session_for("s1")
        sess.playwright = MagicMock()
        dead = MagicMock()
        dead.is_connected.return_value = False
        sess.browser = dead
        sess.extra_contexts["ctx1215"] = MagicMock()
        sess.tab_contexts[5] = object()
        sess.session_tabs["s1"] = 5
        sess.tabs.pages[5] = (MagicMock(), 0.0)
        service._external_cdp = False
        service._ensure_playwright = lambda: True
        service._run_in_worker = lambda func, *a, **k: func(*a, **k)
        service._ensure_chrome_transport = lambda: ToolResult("no chrome", error=True)

        result = service._ensure_connected()

        assert result is not None and result.error
        assert sess.browser is None
        assert sess.context is None
        assert sess.extra_contexts == {}
        assert sess.tab_contexts == {}
        assert sess.session_tabs == {}
        assert sess.tabs.pages == {}
        assert sess.playwright is not None


class TestChromeProcessRefPopenInterface:
    """ChromeProcessRef 必须实现调用方真正用到的 Popen 接口。

    历史 bug：注释说「模拟 Popen 接口」，但只实现了 pid / poll()。启动诊断在
    poll() 非 None 之后读 .returncode，附着到已存在浏览器（ref 由
    find_chrome_process_by_profile 返回）时抛 AttributeError，把真正的启动
    失败原因盖掉，工具层只看到「'ChromeProcessRef' object has no attribute
    'returncode'」。
    """

    def test_returncode_attribute_exists(self):
        from core.browser.browser_chrome import ChromeProcessRef
        ref = ChromeProcessRef(1234)
        assert ref.returncode is None  # 与 Popen 语义一致：运行中为 None

    def test_poll_records_exit_code(self, monkeypatch):
        from core.browser import browser_chrome
        ref = browser_chrome.ChromeProcessRef(1234)
        monkeypatch.setattr(browser_chrome.subprocess, "run",
                            lambda *a, **k: __import__("types").SimpleNamespace(
                                stdout="INFO: No tasks are running...", returncode=0))
        assert ref.poll() == 0
        assert ref.returncode == 0

    def test_killed_sets_returncode(self):
        from core.browser.browser_chrome import ChromeProcessRef
        ref = ChromeProcessRef(1234)
        ref._killed = True
        assert ref.poll() == 0
        assert ref.returncode == 0

    def test_start_chrome_reads_ref_returncode_safely(self, tmp_path):
        """附着到已存在的浏览器（ChromeProcessRef）时启动诊断不再崩。"""
        from core.browser.browser_chrome import ChromeProcessRef
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        ref = ChromeProcessRef(4242)
        service._chrome_process = ref

        with patch.object(service, "_is_port_listening", return_value=True), \
             patch.object(service, "_try_cdp_connect", return_value=True), \
             patch.object(service, "_find_chrome_process_by_profile", return_value=ref):
            success, msg = service._start_chrome(9222)

        assert success is True, msg
class TestWorkerQueueBudget:
    """排队超时（WorkerBusy）与执行超时（TimeoutError）必须区分开。

    以前两者共用同一个从提交时刻起算的计时器：并发任务在队列里排队久了，
    还没开始执行就报「超时」，进而触发自愈杀掉共享 Chrome，把整批并发任务
    一起废掉（实测 20 路并发搜索 20/20 失败）。
    """

    def test_queue_budget_derives_from_exec_budget(self):
        from core.browser.browser_worker import WorkerExecutor

        worker = WorkerExecutor(name="t", task_timeout=60, on_timeout=None)
        assert worker._queue_budget(None) == 240        # 默认 60 * 4
        assert worker._queue_budget(30) == 120          # 显式预算 30 * 4

    def test_explicit_queue_timeout_overrides(self):
        from core.browser.browser_worker import WorkerExecutor

        worker = WorkerExecutor(name="t", task_timeout=5, on_timeout=None,
                                queue_timeout=2)
        assert worker._queue_budget(30) == 2

    def test_queue_timeout_raises_worker_busy_not_exec_timeout(self):
        """排队超时报 WorkerBusy，且不触发 on_timeout（不杀 Chrome）。"""
        import threading as _threading

        from core.browser.browser_worker import WorkerBusy, WorkerExecutor

        fired: list = []
        worker = WorkerExecutor(name="t", task_timeout=5,
                                on_timeout=lambda r: fired.append(r),
                                queue_timeout=0.2)
        gate = _threading.Event()
        # 占住 worker，让后续任务只能排队
        _threading.Thread(target=worker.submit, args=(gate.wait, 10),
                          daemon=True).start()
        errors: list = []

        def queued():
            try:
                worker.submit(lambda: "never", timeout=30)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        t = _threading.Thread(target=queued, daemon=True)
        t.start()
        t.join(timeout=5)
        gate.set()
        worker.stop(join_timeout=0.1)
        assert errors and isinstance(errors[0], WorkerBusy)
        assert not fired, "排队超时是负载问题，绝不能触发自愈去杀共享 Chrome"

    def test_exec_timeout_still_triggers_recovery(self):
        """真正执行超时仍触发 on_timeout（保留原有自愈能力）。"""
        import threading as _threading

        from core.browser.browser_worker import WorkerExecutor

        fired: list = []
        worker = WorkerExecutor(name="t", task_timeout=0.2, on_timeout=fired.append)
        with pytest.raises(TimeoutError):
            worker.submit(lambda: _threading.Event().wait(5), timeout=0.2)
        assert fired, "卡死的执行超时仍应触发自愈"
        worker.stop(join_timeout=0.1)

    def test_abandoned_task_skipped_after_queue_timeout(self):
        """排队超时放弃的任务，worker 取到后跳过不执行（不白开 tab）。"""
        import threading as _threading
        import time as _time

        from core.browser.browser_worker import WorkerBusy, WorkerExecutor

        worker = WorkerExecutor(name="t", task_timeout=5, on_timeout=None,
                                queue_timeout=0.2)
        ran: list = []
        gate = _threading.Event()
        _threading.Thread(target=worker.submit, args=(gate.wait, 10),
                          daemon=True).start()

        def queued():
            try:
                worker.submit(lambda: ran.append(True), timeout=30)
            except Exception as e:  # noqa: BLE001
                assert isinstance(e, WorkerBusy)

        t = _threading.Thread(target=queued, daemon=True)
        t.start()
        for _ in range(200):
            if worker._queue.qsize() >= 1:
                break
            _time.sleep(0.01)
        t.join(timeout=5)           # 调用方已放弃（超时）
        _time.sleep(0.2)            # 给 worker 取到该任务的机会
        gate.set()
        worker.stop(join_timeout=0.1)
        assert ran == [], "已放弃的任务不应被执行"
