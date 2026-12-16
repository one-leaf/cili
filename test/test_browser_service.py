"""Tests for core/browser_service.py — pure logic methods (no Playwright needed)."""

import logging
import sys
from unittest.mock import MagicMock, patch

import pytest


class TestFindBrowser:
    """_find_browser() platform-specific path lookup."""

    def test_returns_string_or_none(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService.__new__(BrowserService)
        result = service._find_browser()
        # Returns a path string or None
        assert result is None or isinstance(result, str)

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_windows_chrome_path_format(self):
        """On Windows, Chrome paths should be .exe files."""
        from core.browser.browser_service import BrowserService
        service = BrowserService.__new__(BrowserService)
        result = service._find_browser()
        if result is not None:
            assert result.endswith(".exe")

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
    def test_windows_edge_when_configured(self):
        """When browser_path is set to Edge path, should return that path."""
        from core.browser.browser_service import BrowserService
        service = BrowserService.__new__(BrowserService)
        mock_config = MagicMock()
        # Use actual Edge path on Windows
        edge_path = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
        import os
        if os.path.exists(edge_path):
            mock_config.system.browser_path = edge_path
            with patch("core.config.load_config", return_value=mock_config):
                result = service._find_browser()
                assert result == edge_path


class TestIsPortListening:
    """_is_port_listening() socket check."""

    def test_returns_false_for_unused_port(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService.__new__(BrowserService)
        # Port 1 is almost certainly not listening
        assert service._is_port_listening(1) is False

    def test_returns_bool(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService.__new__(BrowserService)
        result = service._is_port_listening(65535)
        assert isinstance(result, bool)


class TestBrowserServiceInit:
    """BrowserService initialization."""

    def test_default_state(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        assert service._playwright is None
        assert service._browser is None
        assert service._running is False

    def test_is_running_false_by_default(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        assert service.is_running() is False


class TestGetService:
    """get_service() singleton pattern."""

    def test_returns_same_instance(self):
        # Reset module state for test isolation
        import core.browser.browser_service as bs_module
        from core.browser.browser_service import get_service
        original = bs_module._service
        try:
            bs_module._service = None
            s1 = get_service()
            s2 = get_service()
            assert s1 is s2
        finally:
            bs_module._service = original


class TestDisconnectInternal:
    """_disconnect_internal() resets connection state."""

    def test_resets_references(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        # Pretend we have connections
        service._browser = MagicMock()
        service._context = MagicMock()
        mock_page = MagicMock()
        service._page_pool = {1: (mock_page, 1234567890.0)}
        service._active_tab_index = 1

        service._disconnect_internal()

        assert service._context is None
        assert service._browser is None
        assert service._page_pool == {}
        assert service._active_tab_index is None

    def test_handles_close_error(self):
        """browser.close() failure should not raise."""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._browser = MagicMock()
        service._browser.close.side_effect = Exception("close failed")
        # Should not raise
        service._disconnect_internal()
        assert service._browser is None


class TestDefaultCdpPort:
    """DEFAULT_CDP_PORT constant."""

    def test_port_value(self):
        from core.browser.browser_service import DEFAULT_CDP_PORT
        assert DEFAULT_CDP_PORT == 9222


class TestTabIdleTimeout:
    """TAB_IDLE_TIMEOUT constant."""

    def test_timeout_value(self):
        from core.browser.browser_service import TAB_IDLE_TIMEOUT
        assert TAB_IDLE_TIMEOUT == 600  # 10 minutes


class TestPagePool:
    """Page pool initialization."""

    def test_default_pool_empty(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        assert service._page_pool == {}
        assert service._active_tab_index is None

    def test_next_tab_index_starts_at_1(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        assert service._next_tab_index == 1


class TestGetPage:
    """_get_page() with tab_index parameter."""

    def test_get_page_with_valid_tab_index(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        mock_page = MagicMock()
        mock_page.is_closed.return_value = False
        service._page_pool = {1: (mock_page, 1234567890.0)}

        result = service._get_page(1)
        assert result is mock_page

    def test_get_page_with_invalid_tab_index(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        result = service._get_page(999)
        assert result is None

    def test_get_page_with_none_uses_session_tab(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        mock_page = MagicMock()
        mock_page.is_closed.return_value = False
        service._page_pool = {1: (mock_page, 1234567890.0)}
        service._remember_session_tab(1)

        result = service._get_page(None)
        assert result is mock_page

    def test_get_page_with_none_no_active(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        result = service._get_page(None)
        assert result is None


class TestClosePageInternal:
    """_close_page_internal() removes from pool and closes page."""

    def test_removes_from_pool(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        mock_page = MagicMock()
        mock_page.is_closed.return_value = False
        service._page_pool = {1: (mock_page, 1234567890.0)}
        service._active_tab_index = 1

        service._close_page_internal(1, mock_page)

        assert 1 not in service._page_pool
        assert service._active_tab_index is None
        mock_page.close.assert_called_once()


class TestGetCookiesScope:
    """get_cookies 只读当前站点，敏感值掩码。"""

    def _service(self, page):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._execute_operation = lambda name, func, tab_index=None: func(page)
        return service

    def test_filters_current_site_and_masks_sensitive(self):
        page = MagicMock()
        page.url = "https://example.com/page"
        page.context.cookies.return_value = [
            {"name": "session", "value": "secret", "domain": "example.com",
             "path": "/", "secure": True, "httpOnly": True, "sameSite": "Lax"},
            {"name": "MSPAuth", "value": "mssecret", "domain": "example.com",
             "path": "/", "secure": True, "httpOnly": False, "sameSite": "Lax"},
            {"name": "theme", "value": "dark", "domain": "example.com",
             "path": "/", "secure": False, "httpOnly": False, "sameSite": "Lax"},
        ]
        service = self._service(page)

        result = service.get_cookies()

        assert not result.error
        assert "Cookies for example.com (3)" in result.output
        assert "session = ***" in result.output
        assert "MSPAuth = ***" in result.output
        assert "theme = dark" in result.output
        assert "secret" not in result.output
        page.context.cookies.assert_called_once_with(urls=["https://example.com/page"])

    def test_refuses_cross_site_url(self):
        page = MagicMock()
        page.url = "https://example.com/page"
        service = self._service(page)

        result = service.get_cookies(url="https://evil.example.org/cookies")

        assert result.error
        assert "refusing" in result.output
        page.context.cookies.assert_not_called()

    def test_allows_parent_domain(self):
        page = MagicMock()
        page.url = "https://www.example.com/page"
        page.context.cookies.return_value = []
        service = self._service(page)

        result = service.get_cookies(url="https://example.com/")

        assert not result.error
        page.context.cookies.assert_called_once_with(urls=["https://example.com/"])

    def test_no_current_site_returns_error(self):
        page = MagicMock()
        page.url = "about:blank"
        service = self._service(page)

        result = service.get_cookies()

        assert result.error
        assert "navigate" in result.output


class TestExecuteScriptErrors:
    """execute_script 对顶层 return 给出可操作提示。"""

    def test_illegal_return_hint(self):
        from core.browser.browser_service import BrowserService
        page = MagicMock()
        page.evaluate.side_effect = Exception("SyntaxError: Illegal return statement")
        service = BrowserService()
        service._execute_operation = lambda name, func, tab_index=None: func(page)

        result = service.execute_script("return JSON.stringify({a: 1})")

        assert result.error
        assert "IIFE" in result.output


class TestCloseTabDefault:
    """close_tab() 不传 tab_index 时关闭本会话当前使用的 tab。"""

    def test_defaults_to_session_tab(self):
        from unittest.mock import MagicMock

        from core.browser.browser_service import BrowserService
        service = BrowserService()
        page = MagicMock()
        page.is_closed.return_value = False
        page.url = "https://example.com"
        service._page_pool = {1: (page, 1234567890.0)}
        service._remember_session_tab(1)
        service._run_in_worker = lambda func: func()

        result = service.close_tab()

        assert not result.error
        assert "Closed tab 1" in result.output
        assert 1 not in service._page_pool

    def test_no_active_tab_returns_error(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._run_in_worker = lambda func: func()

        result = service.close_tab()

        assert result.error
        assert "No active tab" in result.output


class TestValidateNavigateUrl:
    """check_navigate_url() scheme/SSRF 过滤（A30/SEC-17）。"""

    def _validate(self, url):
        from core.browser.browser_url_policy import check_navigate_url
        return check_navigate_url(url)

    def test_public_http_https_allowed(self):
        assert self._validate("https://example.com/page") is None
        assert self._validate("http://example.com") is None

    def test_file_scheme_rejected(self):
        reason = self._validate("file:///etc/passwd")
        assert reason and "scheme" in reason

    def test_data_scheme_rejected(self):
        reason = self._validate("data:text/html,<script>alert(1)</script>")
        assert reason and "scheme" in reason

    def test_javascript_scheme_rejected(self):
        reason = self._validate("javascript:alert(1)")
        assert reason and "scheme" in reason

    def test_empty_scheme_rejected(self):
        reason = self._validate("example.com")
        assert reason and "scheme" in reason

    def test_loopback_ip_rejected(self):
        reason = self._validate("http://127.0.0.1:9222/")
        assert reason and "SSRF" in reason

    def test_localhost_rejected(self):
        reason = self._validate("http://localhost:8080/")
        assert reason and "SSRF" in reason

    def test_private_ip_rejected(self):
        reason = self._validate("http://192.168.1.5/")
        assert reason and "SSRF" in reason

    def test_link_local_metadata_rejected(self):
        reason = self._validate("http://169.254.169.254/latest/meta-data/")
        assert reason and "SSRF" in reason

    def test_ipv6_loopback_rejected(self):
        reason = self._validate("http://[::1]/")
        assert reason and "SSRF" in reason

    def test_missing_hostname_rejected(self):
        reason = self._validate("https:///path")
        assert reason and "主机名" in reason

    # ─── 批准（allow_non_public）只解锁私网判定 ───────────────────

    def test_private_allowed_when_approved(self):
        from core.browser.browser_url_policy import check_navigate_url
        for url in ("http://127.0.0.1:8080/", "http://192.168.1.5/", "http://localhost:9000/"):
            assert check_navigate_url(url, allow_non_public=True) is None

    def test_scheme_still_rejected_when_approved(self):
        from core.browser.browser_url_policy import check_navigate_url
        for url in ("file:///etc/passwd", "data:text/html,x", "javascript:alert(1)"):
            reason = check_navigate_url(url, allow_non_public=True)
            assert reason and "scheme" in reason

    def test_metadata_endpoints_rejected_even_when_approved(self):
        from core.browser.browser_url_policy import check_navigate_url
        for url in (
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/",
            "http://100.100.100.200/latest/meta-data/",
        ):
            reason = check_navigate_url(url, allow_non_public=True)
            assert reason and "硬拒绝" in reason


class TestCdpPortFallback:
    """W11/W12: CDP 端口占用/冲突处理（不启动真实 Chrome）。"""

    def test_cdp_port_defaults_to_9222(self):
        from core.browser.browser_service import DEFAULT_CDP_PORT, BrowserService
        service = BrowserService()
        assert service._cdp_port == DEFAULT_CDP_PORT

    def test_pick_free_port_returns_unlistening_port(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        with patch.object(service, "_is_port_listening", return_value=False):
            port = service._pick_free_port()
        assert 9300 <= port <= 9900

    def test_find_pid_by_port_parses_netstat(self):
        """从 netstat 输出解析出监听端口的 PID（Windows）。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        fake_output = (
            "  TCP    127.0.0.1:9222    0.0.0.0:0    LISTENING    4321\n"
            "  TCP    127.0.0.1:8080    0.0.0.0:0    LISTENING    1234\n"
        )
        with patch("core.browser.browser_chrome.sys.platform", "win32"), \
             patch("core.browser.browser_chrome.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout=fake_output, text=True)
            assert service._find_pid_by_port(9222) == 4321
            assert service._find_pid_by_port(9999) is None

    def test_pid_uses_our_profile_true_when_matching(self):
        """进程命令行包含本项目 profile 时判定为自有 Chrome。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        profile = service._chrome_profile_dir.replace("/", "\\").lower()
        cmdline = f'"C:\\fake\\chrome.exe" --user-data-dir={profile}'
        with patch("core.browser.browser_chrome.sys.platform", "win32"), \
             patch("core.browser.browser_chrome.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout=cmdline, text=True)
            assert service._pid_uses_our_profile(4321) is True

    def test_pid_uses_our_profile_false_when_foreign(self):
        """进程命令行是用户个人 Chrome profile 时判定为外部进程。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        cmdline = (
            '"C:\\Users\\me\\chrome.exe" '
            '--user-data-dir=C:\\Users\\me\\AppData\\Local\\Google\\Chrome\\User Data'
        )
        with patch("core.browser.browser_chrome.sys.platform", "win32"), \
             patch("core.browser.browser_chrome.subprocess.run") as mock_run:
            mock_run.return_value = MagicMock(stdout=cmdline, text=True)
            assert service._pid_uses_our_profile(4321) is False

    def test_start_chrome_foreign_chrome_switches_to_random_port(self, tmp_path):
        """W12: 端口上是非本项目 Chrome（foreign profile）时，切换到随机端口启动自己的 Chrome。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._chrome_process = None
        service._cdp_port = 9222
        service._project_root = str(tmp_path)  # 重定向 profile 目录，避免动真实 data/deps/browser

        mock_proc = MagicMock()
        mock_proc.poll.return_value = None  # 进程存活

        with patch.object(service, "_is_port_listening", return_value=True), \
             patch.object(service, "_try_cdp_connect", return_value=True), \
             patch.object(service, "_find_chrome_process_by_profile", return_value=None), \
             patch.object(service, "_pick_free_port", return_value=9500), \
             patch.object(service, "_find_browser", return_value="C:\\fake\\chrome.exe"), \
             patch("core.browser.browser_service.subprocess.Popen", return_value=mock_proc), \
             patch("core.browser.browser_service.time.sleep"):
            success, _msg = service._start_chrome(9222)

        assert success is True
        assert service._cdp_port == 9500
        assert service._chrome_process is mock_proc

    def test_start_chrome_kills_stale_own_chrome_on_cdp_failure(self):
        """W11: 端口被本项目 profile 的旧 Chrome 占用且 CDP 连不上时，记录 PID 并 kill。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._chrome_process = None
        service._cdp_port = 9222

        with patch.object(service, "_is_port_listening", side_effect=[True, False]), \
             patch.object(service, "_try_cdp_connect", return_value=False), \
             patch.object(service, "_find_pid_by_port", return_value=4321), \
             patch.object(service, "_pid_uses_our_profile", return_value=True), \
             patch.object(service, "_find_browser", return_value=None), \
             patch.object(service, "_kill_chrome_internal") as mock_kill:
            service._start_chrome(9222)

        assert mock_kill.call_count == 1
        assert service._chrome_process is not None
        assert service._chrome_process.pid == 4321

    def test_start_chrome_launcher_exit_waits_for_browser(self, tmp_path):
        """launcher 以 code 0 退出后继续等 CDP：reset 后首次启动的偶发失败。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._chrome_process = None
        service._cdp_port = 9222
        service._project_root = str(tmp_path)

        mock_proc = MagicMock()
        mock_proc.poll.return_value = 0
        mock_proc.returncode = 0
        browser_ref = MagicMock()

        with patch.object(service, "_is_port_listening", return_value=False), \
             patch.object(service, "_try_cdp_connect", return_value=True), \
             patch.object(service, "_find_chrome_process_by_profile",
                          return_value=browser_ref), \
             patch.object(service, "_find_browser", return_value="C:\\fake\\chrome.exe"), \
             patch("core.browser.browser_service.subprocess.Popen", return_value=mock_proc), \
             patch("core.browser.browser_service.time.sleep"):
            success, msg = service._start_chrome(9222)

        assert success is True, msg
        assert service._chrome_process is browser_ref

    def test_start_chrome_foreign_process_not_killed_switches_port(self):
        """W11: 端口被非本项目进程占用且 CDP 连不上时，不误杀，改用随机端口。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._chrome_process = None
        service._cdp_port = 9222

        with patch.object(service, "_is_port_listening", return_value=True), \
             patch.object(service, "_try_cdp_connect", return_value=False), \
             patch.object(service, "_find_pid_by_port", return_value=9999), \
             patch.object(service, "_pid_uses_our_profile", return_value=False), \
             patch.object(service, "_pick_free_port", return_value=9500), \
             patch.object(service, "_find_browser", return_value=None), \
             patch.object(service, "_kill_chrome_internal") as mock_kill:
            service._start_chrome(9222)

        assert mock_kill.call_count == 0
        assert service._cdp_port == 9500


class TestWaitForTimeoutAlignment:
    """wait_for 的等待必须小于 worker 预算，否则结果被丢弃、线程继续被占住。"""

    def test_clamps_model_timeout_to_worker_budget(self):
        from core.browser.browser_service import (
            _WAIT_FOR_MAX_TIMEOUT_MS,
            BrowserService,
        )

        service = BrowserService.__new__(BrowserService)
        captured = {}

        def fake_execute(name, func, tab_index=None, timeout=None):
            captured["worker_timeout"] = timeout
            return MagicMock()

        service._execute_operation = fake_execute
        service.wait_for("#x", timeout=600000)  # 模型传 10 分钟

        assert captured["worker_timeout"] is not None
        # worker 等待必须严格大于操作自身等待，否则结果必然被丢弃
        assert captured["worker_timeout"] > _WAIT_FOR_MAX_TIMEOUT_MS / 1000
        assert captured["worker_timeout"] < 120

    def test_short_timeout_kept(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService.__new__(BrowserService)
        captured = {}

        def fake_execute(name, func, tab_index=None, timeout=None):
            captured["worker_timeout"] = timeout
            return MagicMock()

        service._execute_operation = fake_execute
        service.wait_for("#x", timeout=5000)
        assert captured["worker_timeout"] == pytest.approx(20.0)


class TestWorkerTimeoutMessaging:
    """worker 超时返回可操作错误（弹窗提示 + reset 指引）。"""

    def test_operation_timeout_returns_actionable_error(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        with patch.object(service, "_run_in_worker",
                          side_effect=TimeoutError("Task execution timeout (60s)")):
            result = service._execute_operation("snapshot", lambda page: None)
        assert result.error
        assert "reset" in result.output
        assert "native dialog" in result.output

    def test_navigate_timeout_returns_actionable_error(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        with patch.object(service, "_run_in_worker",
                          side_effect=TimeoutError("Task execution timeout (80s)")):
            result = service.navigate("https://example.com")
        assert result.error
        assert "reset" in result.output

    def test_navigate_worker_budget_follows_timeout_ms(self):
        """显式传入的 timeout_ms 必须放大 worker 预算，否则在默认 80s 就被截断。"""
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        with patch.object(service, "_run_in_worker",
                          return_value=None) as run_mock:
            service.navigate("https://example.com")
            assert run_mock.call_args.kwargs["timeout"] == pytest.approx(80)

            service.navigate("https://example.com", timeout_ms=180000)
            assert run_mock.call_args.kwargs["timeout"] == pytest.approx(200)


class TestWorkerRecovery:
    """超时自愈：杀 Chrome 打断卡死调用，再换代 worker。

    为什么必须杀 Chrome：Playwright sync 调用阻塞在协议层时（原生弹窗/冻结
    渲染器），外部无法中断它。只把会话的 ``playwright`` 引用置 None 再换代，
    新线程仍会连回同一个卡死的 CDP，第二次调用照旧超时（实测连续两次 60s，
    只有手动 reset 能恢复）。"""

    def test_timeout_recovers_and_restarts_wedged_worker(self):
        import threading as _threading
        import time

        import core.browser.browser_service as mod
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        block = _threading.Event()

        def stuck():
            block.wait(10)  # 模拟被原生弹窗/渲染器挡住的 sync 调用
            return "late"

        with patch.object(service, "_kill_chrome_internal") as kill, \
             patch("core.browser.browser_runtime._RECOVERY_WORKER_GRACE_S", 0.1):
            with pytest.raises(TimeoutError):
                service._run_in_worker(stuck, timeout=0.2)

            deadline = time.time() + 5
            while service._worker_generation < 2 and time.time() < deadline:
                time.sleep(0.01)

        assert kill.called, "卡死调用的唯一打断手段是让 Chrome 消失"
        assert service._worker_generation >= 2, "卡死的线程应被换代重建"
        assert service._worker_thread is not None and service._worker_thread.is_alive()

        block.set()
        # 新 worker 能继续执行任务（旧队列/旧实例已被替代）
        assert service._run_in_worker(lambda: "ok", timeout=5) == "ok"

    def test_queued_task_fails_fast_on_worker_restart(self):
        """换代前排队未跑的任务立即失败，不让调用方空等满自己的超时预算。"""
        import threading as _threading
        import time as _time

        from core.browser.browser_worker import WorkerExecutor

        worker = WorkerExecutor(name="t", task_timeout=5, on_timeout=None)
        gate = _threading.Event()
        # 占住 worker 的任务放后台线程，否则 submit 自己会阻塞测试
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
        for _ in range(200):                  # 等排队任务进入队列
            if worker._queue.qsize() >= 1:
                break
            _time.sleep(0.01)
        started = _time.monotonic()
        worker.replace_locked()
        t.join(timeout=5)
        gate.set()
        assert errors, "排队任务应被唤醒并失败"
        assert "replaced" in str(errors[0])
        assert _time.monotonic() - started < 3, "应立刻失败，而不是等满 30s 预算"

    def test_stop_fails_queued_tasks(self):
        """stop() 丢弃排队任务时也要唤醒等待方，不能只丢进废队列。"""
        import threading as _threading
        import time as _time

        from core.browser.browser_worker import WorkerExecutor

        worker = WorkerExecutor(name="t", task_timeout=5, on_timeout=None)
        gate = _threading.Event()
        started = _threading.Event()

        def first():
            started.set()
            return gate.wait(10)

        _threading.Thread(target=worker.submit, args=(first,), daemon=True).start()
        assert started.wait(5)
        errors: list = []

        def queued():
            try:
                worker.submit(lambda: "never", timeout=30)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        t = _threading.Thread(target=queued, daemon=True)
        t.start()
        for _ in range(200):
            if worker._queue.qsize() >= 1:
                break
            _time.sleep(0.01)
        worker.stop(join_timeout=0.1)
        t.join(timeout=5)
        gate.set()
        assert errors and "replaced" in str(errors[0])

    def test_operation_during_recovery_fails_fast(self):
        """恢复进行中不再排队等满超时，直接说明原因。"""
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        service._recovering = True
        service._recovering_sessions = {"default"}
        service._last_recovery_ts = 0.0
        with patch.object(service, "_run_in_worker") as run:
            result = service._execute_operation("click", lambda page: None)
        assert result.error
        assert "being recovered" in result.output
        run.assert_not_called()

    def test_recovery_blocks_all_sessions(self):
        """连接与页池是共享的：恢复进行中别的会话也不能排队，直接失败。"""
        from core.browser.browser_service import BrowserService
        from core.tools.result import ToolResult

        service = BrowserService()
        service._recovering = True
        service._recovering_sessions = {"session-a"}
        service._session_local.key = "session-b"
        service._ensure_connected = lambda: None
        service._ensure_page = lambda tab_index=None: 0
        service._get_page = lambda tab_index=None: object()
        with patch.object(service, "_run_in_worker",
                          side_effect=lambda fn, timeout=None: fn()) as run, \
                patch.object(service, "_pump_events"):
            result = service._execute_operation(
                "requests", lambda page: ToolResult("ok"))
        assert result.error
        assert "being recovered" in result.output
        run.assert_not_called()


class TestResetAction:
    """browser(action='reset')：手动恢复入口。"""

    def test_reset_invalidates_and_returns_ok(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        with patch.object(service, "_kill_chrome_internal") as kill, \
             patch.object(service, "_run_in_worker", return_value=None):
            result = service.reset()
        assert not result.error
        assert "reset" in result.output.lower()
        kill.assert_called_once()

    def test_reset_while_recovering_is_rejected(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        service._recovering = True
        result = service.reset()
        assert result.error
        assert "in progress" in result.output.lower()


class TestKillChromeSafety:
    """_kill_chrome_internal 的 PID 复用防护：只杀确认属于本项目的 Chrome。

    Windows 会复用 PID：服务运行久了，记录的旧 PID 可能已属于用户自己的浏览器
    或其他程序。杀前必须重新校验（存活 + 命令行含本项目 profile），
    拿不到身份就跳过，绝不能误杀。
    """

    @staticmethod
    def _service_with_process(pid=4321, alive=True):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        proc = MagicMock()
        proc.pid = pid
        proc.poll.return_value = None if alive else 0
        service._chrome_process = proc
        return service

    def test_returns_false_when_nothing_to_kill(self):
        """没有可杀的进程：返回 False（调用方据此决定是否报「关闭浏览器」）。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        with patch.object(service, "_find_chrome_process_by_profile", return_value=None), \
             patch.object(service, "_is_port_listening", return_value=False), \
             patch.object(service, "_remove_chrome_locks"):
            assert service._kill_chrome_internal() is False

    def test_skips_when_profile_unverifiable(self):
        service = self._service_with_process()
        with patch.object(service, "_pid_uses_our_profile", return_value=False), \
             patch.object(service, "_remove_chrome_locks") as locks, \
             patch("core.browser.browser_chrome.subprocess.run") as run:
            service._kill_chrome_internal()

        run.assert_not_called()  # 没有 taskkill / os.kill
        locks.assert_not_called()  # 无法确认已死，不碰 profile 锁文件
        assert service._chrome_process is None

    def test_skips_when_process_already_exited(self):
        service = self._service_with_process(alive=False)
        with patch.object(service, "_pid_uses_our_profile") as profile, \
             patch.object(service, "_remove_chrome_locks"), \
             patch("core.browser.browser_chrome.subprocess.run") as run:
            service._kill_chrome_internal()

        profile.assert_not_called()  # 已退出：不再按旧 PID 探测/杀
        run.assert_not_called()
        assert service._chrome_process is None

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows taskkill")
    def test_kills_only_verified_profile(self):
        service = self._service_with_process(pid=777)
        with patch.object(service, "_pid_uses_our_profile", return_value=True), \
             patch.object(service, "_is_port_listening", return_value=False), \
             patch.object(service, "_remove_chrome_locks"), \
             patch("core.browser.browser_chrome.subprocess.run") as run:
            run.return_value = MagicMock(returncode=0)
            service._kill_chrome_internal()

        argv = run.call_args[0][0]
        assert argv[0] == "taskkill"
        assert "/T" in argv
        assert argv[-1] == "777"
        assert service._chrome_process is None


class TestIdleCloseAndExternalAttach:
    def test_disconnect_does_not_close_external_browser(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        browser = MagicMock()
        service._browser = browser
        service._external_cdp = True
        service._disconnect_internal()
        browser.close.assert_not_called()
        assert service._browser is None
        assert service._external_cdp is False

    def test_close_idle_browser_kills_chrome(self, caplog):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._browser = MagicMock()
        service._chrome_process = MagicMock()
        with patch.object(service, "_kill_chrome_internal", return_value=True) as kill, \
             caplog.at_level(logging.INFO, logger="core.browser.browser_service"):
            service._close_idle_browser()
        kill.assert_called_once()
        assert "关闭浏览器" in caplog.text
        assert service._browser is None

    def test_close_idle_browser_no_log_when_nothing_killed(self, caplog):
        """浏览器没开（未杀到 Chrome）：不能打印「关闭浏览器」。"""
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        service._playwright = MagicMock()  # 只有 Playwright 驱动在跑
        with patch.object(service, "_kill_chrome_internal", return_value=False), \
             caplog.at_level(logging.INFO, logger="core.browser.browser_service"):
            service._close_idle_browser()
        assert "关闭浏览器" not in caplog.text


class TestAttachedBrowserLifecycle:
    def test_connect_browser_records_existing_pid(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        ref = MagicMock()
        service._playwright = MagicMock()
        service._run_in_worker = lambda func, *a, **k: True
        service._port_owner_is_foreign = lambda port: False
        service._find_chrome_process_by_profile = MagicMock(return_value=ref)
        assert service._connect_browser() is True
        assert service._chrome_process is ref
        assert service._external_cdp is False

    def test_new_page_retries_after_target_closed(self):
        from core.browser.browser_service import BrowserService
        service = BrowserService()
        old_context = MagicMock()
        old_context.new_page.side_effect = Exception(
            "Target page, context or browser has been closed"
        )
        new_context = MagicMock()
        service._context = old_context
        service._browser = MagicMock()
        service._touch_page = MagicMock()
        service._reconnect_after_target_closed = MagicMock(
            side_effect=lambda: setattr(service, "_context", new_context)
        )
        tab_index = service._open_new_page()
        assert tab_index == 1
        new_context.new_page.assert_called_once()


class TestSessionIsolation:
    """所有会话共享唯一连接/worker/固定页池，各会话只记自己的 tab。"""

    def test_sessions_share_connection_and_pool(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        a = service._session_for("session-a")
        b = service._session_for("session-b")
        assert a is b
        assert a.tabs is b.tabs
        assert a.worker is b.worker
        assert len(service._sessions) == 1

        def _touch(key):
            service._tabs.touch(1, "page-a", 0.0)
            service._remember_session_tab(1)

        service._run_in_worker(lambda: _touch("session-a"), session_key="session-a")
        assert a.session_tabs["session-a"] == 1
        assert "session-b" not in a.session_tabs

    def test_release_session_only_drops_session_mapping(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        sess = service._session_for("session-to-release")
        page = MagicMock()
        page.is_closed.return_value = False
        service._page_pool = {1: (page, 0.0)}
        sess.session_tabs["session-to-release"] = 1
        sess.session_tabs["other"] = 2
        service._reset_tab_page = MagicMock()

        service.release_session("session-to-release")

        assert "session-to-release" not in sess.session_tabs
        assert sess.session_tabs["other"] == 2
        assert 1 in sess.tabs.free
        assert "default" in service._sessions
        assert sess.worker.thread is not None
        # 幂等
        service.release_session("session-to-release")

    def test_timeout_restarts_shared_worker(self):
        import threading as _threading
        import time

        import core.browser.browser_service as mod
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        a = service._session_for("session-a")
        block = _threading.Event()

        def stuck():
            block.wait(10)
            return "late"

        # 恢复会杀 Chrome（打断卡死调用的唯一手段）；这里 patch 掉，避免
        # 真实进程探测（PowerShell 反查 profile 要数秒）拖过等待窗口。
        with patch("core.browser.browser_runtime._RECOVERY_WORKER_GRACE_S", 0.1), \
                patch.object(service, "_kill_chrome_internal", return_value=False):
            with pytest.raises(TimeoutError):
                service._run_in_worker(stuck, timeout=0.2, session_key="session-a")

            deadline = time.time() + 5
            while (a.worker.generation < 2 and time.time() < deadline):
                time.sleep(0.01)

        assert a.worker.generation >= 2
        # 共享 worker 换代后仍可继续执行任务
        assert service._run_in_worker(lambda: "ok", timeout=5,
                                      session_key="session-b") == "ok"
        block.set()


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

        service._cleanup_expired_tabs()

        assert idx in service._tabs.free
        assert len(service._page_pool) == MAX_TABS
        assert "a" not in service._read_session().session_tabs
        page.goto.assert_called_with("about:blank", timeout=5000)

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


class TestNavigateTabChoice:
    """navigate 的 tab 选择：默认新开；reuse_tab=True 复用本会话的页。"""

    def _service(self):
        from core.browser.browser_service import BrowserService

        service = BrowserService()
        service._ensure_connected = lambda: None
        page = MagicMock()
        page.title.return_value = "Example"
        page.inner_text.return_value = "body"
        calls = []
        service._ensure_page = lambda tab_index=None: calls.append(tab_index) or 1
        service._open_new_page = lambda: calls.append("new") or 2
        service._get_page = lambda idx=None: page
        service._run_in_worker = lambda fn, timeout=None: fn()
        return service, calls

    def test_default_none_opens_new_tab(self):
        service, calls = self._service()
        with patch("core.browser.browser_service.time.sleep"):
            result = service.navigate("https://example.com")
        assert not result.error
        assert calls == ["new"]

    def test_reuse_tab_uses_session_page(self):
        service, calls = self._service()
        with patch("core.browser.browser_service.time.sleep"):
            result = service.navigate("https://example.com", reuse_tab=True)
        assert not result.error
        assert calls == [None]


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
