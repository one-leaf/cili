"""Tests for core/browser_service.py — pure logic methods (no Playwright needed)."""

import logging
import sys
from unittest.mock import MagicMock, patch

import pytest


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
