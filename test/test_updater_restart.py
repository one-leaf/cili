"""自动升级模块测试"""

import json
import os
import shutil
import time
import zipfile
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

import core.session.session_control as session_control_mod
from core.platform import restart as restart_mod
from core.platform import updater


@pytest.fixture(autouse=True)
def _no_upgrade_network(monkeypatch):
    """默认切断外网：GitHub API 拉取返回空，用例需要时自行覆盖 _download_text。"""
    monkeypatch.setattr(updater, "_download_text", lambda *args, **kwargs: None)


def _make_commit(subject, sha="", parents=1, date="2026-09-12T00:00:00Z"):
    """构造 GitHub commits API 的单条提交（parents>1 表示 merge）。"""
    return {
        "sha": sha,
        "parents": [{"sha": "p"} for _ in range(parents)],
        "commit": {"message": subject + "\n", "committer": {"date": date}},
    }


def _make_remote_zip(tmp_path, version="v20260912", main_content="new main", extra=None, root="cili-main"):
    """构造一个升级包 zip（{root}/main.py + version.json + extra 相对路径文件），返回 zip 路径。"""
    zip_path = tmp_path / "remote.zip"
    src = tmp_path / "pkg"
    src.mkdir(parents=True, exist_ok=True)
    (src / "main.py").write_text(main_content, encoding="utf-8")
    (src / "web" / "static").mkdir(parents=True, exist_ok=True)
    (src / "web" / "static" / "version.json").write_text(
        f'{{"version": "{version}"}}', encoding="utf-8")
    for rel, content in (extra or {}).items():
        f = src / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
    with zipfile.ZipFile(zip_path, "w") as zf:
        for r, _, files in os.walk(src):
            for name in files:
                full = os.path.join(r, name)
                rel = os.path.relpath(full, src)
                zf.write(full, f"{root}/{rel}")
    return zip_path


def _make_project(tmp_path, monkeypatch, version="v20260911"):
    """构造一个最小"项目"目录（version.json + main.py），返回根路径。

    同时把 updater 的 PROJECT_ROOT / VERSION_FILE 指向该目录，版本读取不落到真实项目。
    """
    project_root = tmp_path / "project"
    (project_root / "web" / "static").mkdir(parents=True)
    (project_root / "web" / "static" / "version.json").write_text(
        f'{{"version": "{version}"}}', encoding="utf-8")
    (project_root / "main.py").write_text("old main", encoding="utf-8")
    monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)
    monkeypatch.setattr(updater, "VERSION_FILE", project_root / "web" / "static" / "version.json")
    return project_root


def _wait_idle_restart_done(timeout: float = 5.0) -> None:
    """等待空闲重启等待任务结束（标志复位），避免影响后续测试"""
    deadline = time.time() + timeout
    while restart_mod.is_idle_restart_waiting() and time.time() < deadline:
        time.sleep(0.02)


class TestLauncherRestartProtocol:
    """启动脚本托管的重启协议（退出码 42 + 空闲等待自动重启）"""

    def test_is_launcher_managed(self, monkeypatch):
        """CILI_LAUNCHER=ps1 表示由启动脚本托管，未设置时不托管"""
        monkeypatch.setenv("CILI_LAUNCHER", "ps1")
        assert restart_mod.is_launcher_managed() is True
        monkeypatch.delenv("CILI_LAUNCHER", raising=False)
        assert restart_mod.is_launcher_managed() is False

    def test_apply_pending_upgrade_sets_restart_flag(self, tmp_path, monkeypatch):
        """应用成功且升级包删除成功时置 restart 标记（启动循环据此重启进程）"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        zip_path = _make_remote_zip(tmp_path, "v20260912", "new main")
        dest = project_root / updater.UPGRADE_ZIP_NAME
        shutil.copy(zip_path, dest)

        result = updater.apply_pending_upgrade()
        assert result["success"] is True
        assert result.get("restart") is True

    def test_apply_no_restart_when_unlink_fails(self, tmp_path, monkeypatch):
        """升级包删除失败时不置 restart 标记——包残留会导致启动循环反复应用"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        zip_path = _make_remote_zip(tmp_path, "v20260912", "new main")
        shutil.copy(zip_path, project_root / updater.UPGRADE_ZIP_NAME)
        monkeypatch.setattr(updater, "_safe_unlink", lambda p: False)

        result = updater.apply_pending_upgrade()
        assert result["success"] is True
        assert result.get("restart") is None

    def test_request_restart_requires_launcher(self, monkeypatch):
        """非启动脚本托管时拒绝重启（进程退出后无人拉起）"""
        monkeypatch.delenv("CILI_LAUNCHER", raising=False)
        monkeypatch.setattr(restart_mod, "_uvicorn_server", None)
        monkeypatch.setattr(restart_mod, "_restart_requested", None)
        assert restart_mod.request_restart("测试") is False
        assert restart_mod._restart_requested is None

    def test_set_uvicorn_server_replays_pending_restart(self, monkeypatch):
        """重启请求早于 server 句柄注入时，注入后补发停机通知"""
        monkeypatch.setattr(restart_mod, "_restart_requested", "启动窗口中触发的重启")
        sentinel = SimpleNamespace(should_exit=False)
        restart_mod.set_uvicorn_server(sentinel)
        assert sentinel.should_exit is True

    def test_request_restart_sets_flag_and_notifies_uvicorn(self, monkeypatch):
        """托管下请求重启：置原因标记并通知 uvicorn 优雅停机，幂等"""
        monkeypatch.setenv("CILI_LAUNCHER", "ps1")
        sentinel = SimpleNamespace(should_exit=False)
        monkeypatch.setattr(restart_mod, "_uvicorn_server", None)
        monkeypatch.setattr(restart_mod, "_restart_requested", None)
        restart_mod.set_uvicorn_server(sentinel)

        assert restart_mod.request_restart("测试重启") is True
        assert sentinel.should_exit is True
        assert restart_mod._restart_requested == "测试重启"
        # 幂等：已在重启流程中时再次请求不覆盖原因
        assert restart_mod.request_restart("再次请求") is True
        assert restart_mod._restart_requested == "测试重启"

    def test_shutdown_and_restart_exits_with_code(self, monkeypatch):
        """uvicorn 退出后有未决重启请求时以退出码 42 交回启动循环"""
        monkeypatch.setattr(restart_mod, "_restart_requested", "升级包已下载")
        with pytest.raises(SystemExit) as exc_info:
            restart_mod.shutdown_and_restart_if_requested()
        assert exc_info.value.code == restart_mod.RESTART_EXIT_CODE
        # 请求已消费：再次调用不再退出
        restart_mod.shutdown_and_restart_if_requested()

    def test_auto_restart_enabled_setting(self, monkeypatch):
        """system.auto_restart_after_upgrade 未配置默认开启，false 关闭"""
        import core.config as config_mod

        monkeypatch.setattr(
            config_mod, "load_global_config",
            lambda: {"system": {"auto_restart_after_upgrade": False}})
        assert restart_mod._auto_restart_enabled() is False
        monkeypatch.setattr(config_mod, "load_global_config", lambda: {})
        assert restart_mod._auto_restart_enabled() is True

    def test_apply_failure_marks_boot_and_blocks_auto_restart(self, tmp_path, monkeypatch):
        """应用失败后记录标记，不再安排自动重启（避免「重启→失败→再重启」循环）"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        zip_path = _make_remote_zip(tmp_path, "v20260912", "new main")
        shutil.copy(zip_path, project_root / updater.UPGRADE_ZIP_NAME)
        monkeypatch.setattr(restart_mod, "_apply_failed_this_boot", False)
        monkeypatch.setattr(
            updater, "apply_zip", lambda p: {"success": False, "error": "文件被占用"})

        result = updater.apply_pending_upgrade()
        assert result["success"] is False
        assert restart_mod._apply_failed_this_boot is True

        monkeypatch.setenv("CILI_LAUNCHER", "ps1")
        monkeypatch.setattr(restart_mod, "_auto_restart_enabled", lambda: True)
        assert restart_mod.schedule_idle_restart(
            "测试", poll_interval=0.01, max_wait=0.05) is False

    def test_apply_success_clears_failed_marker(self, tmp_path, monkeypatch):
        """应用成功后清除失败标记，自动重启恢复可用"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        zip_path = _make_remote_zip(tmp_path, "v20260912", "new main")
        shutil.copy(zip_path, project_root / updater.UPGRADE_ZIP_NAME)
        monkeypatch.setattr(restart_mod, "_apply_failed_this_boot", True)

        result = updater.apply_pending_upgrade()
        assert result["success"] is True
        assert restart_mod._apply_failed_this_boot is False


def _wait_idle_restart_done(timeout: float = 5.0) -> None:
    """等待空闲重启等待任务结束（标志复位），避免影响后续测试"""
    deadline = time.time() + timeout
    while restart_mod.is_idle_restart_waiting() and time.time() < deadline:
        time.sleep(0.02)


class TestScheduleIdleRestart:
    """下载完成后的「等空闲自动重启」调度"""

    def test_disabled_without_launcher(self, monkeypatch):
        """非启动脚本托管时不安排自动重启"""
        monkeypatch.delenv("CILI_LAUNCHER", raising=False)
        assert restart_mod.schedule_idle_restart("x", poll_interval=0.01, max_wait=0.05) is False
        assert restart_mod.is_idle_restart_waiting() is False

    def test_disabled_by_setting(self, monkeypatch):
        """system.auto_restart_after_upgrade=false 时不安排"""
        monkeypatch.setenv("CILI_LAUNCHER", "ps1")
        monkeypatch.setattr(restart_mod, "_auto_restart_enabled", lambda: False)
        assert restart_mod.schedule_idle_restart("x", poll_interval=0.01, max_wait=0.05) is False

    def test_fires_when_idle(self, monkeypatch):
        """空闲时触发 request_restart 并结束等待"""
        monkeypatch.setenv("CILI_LAUNCHER", "ps1")
        monkeypatch.setattr(restart_mod, "_auto_restart_enabled", lambda: True)
        monkeypatch.setattr(session_control_mod, "all_sessions_idle", lambda: True)
        called = []
        monkeypatch.setattr(
            restart_mod, "request_restart", lambda reason: called.append(reason) or True)

        assert restart_mod.schedule_idle_restart(
            "测试", poll_interval=0.02, max_wait=5.0, confirm_delay=0.01) is True
        deadline = time.time() + 5
        while not called and time.time() < deadline:
            time.sleep(0.02)
        assert called
        _wait_idle_restart_done()
        assert restart_mod.is_idle_restart_waiting() is False

    def test_gives_up_when_busy_until_timeout(self, monkeypatch):
        """一直忙碌时等待超时放弃，不触发重启"""
        monkeypatch.setenv("CILI_LAUNCHER", "ps1")
        monkeypatch.setattr(restart_mod, "_auto_restart_enabled", lambda: True)
        monkeypatch.setattr(session_control_mod, "all_sessions_idle", lambda: False)
        called = []
        monkeypatch.setattr(
            restart_mod, "request_restart", lambda reason: called.append(reason) or True)

        assert restart_mod.schedule_idle_restart(
            "测试", poll_interval=0.02, max_wait=0.15, confirm_delay=0.01) is True
        _wait_idle_restart_done()
        assert not called
        assert restart_mod.is_idle_restart_waiting() is False

    def test_dedup_while_waiting(self, monkeypatch):
        """已有等待任务时拒绝重复安排，任务结束后可再次安排"""
        monkeypatch.setenv("CILI_LAUNCHER", "ps1")
        monkeypatch.setattr(restart_mod, "_auto_restart_enabled", lambda: True)
        monkeypatch.setattr(session_control_mod, "all_sessions_idle", lambda: False)
        monkeypatch.setattr(
            restart_mod, "request_restart", lambda reason: True)

        assert restart_mod.schedule_idle_restart(
            "第一次", poll_interval=0.05, max_wait=0.3, confirm_delay=0.01) is True
        assert restart_mod.schedule_idle_restart(
            "第二次", poll_interval=0.05, max_wait=0.3, confirm_delay=0.01) is False
        _wait_idle_restart_done()
        assert restart_mod.schedule_idle_restart(
            "第三次", poll_interval=0.05, max_wait=0.3, confirm_delay=0.01) is True
        _wait_idle_restart_done()


class TestAutoUpgradeSchedule:
    """后台定时升级：启动延迟后首次检查，之后按间隔循环"""

    def test_default_cadence(self):
        """默认节奏：启动后 30 分钟首次检查，之后每 24 小时一次"""
        assert updater.AUTO_UPGRADE_STARTUP_DELAY == 30 * 60
        assert updater.AUTO_UPGRADE_INTERVAL == 24 * 60 * 60

    def test_single_check_downloads_and_schedules_restart(self, monkeypatch):
        """单次检查发现新版本：下载升级包并安排空闲重启"""
        monkeypatch.setattr(updater, "check_update", lambda: (True, "v1", "v2"))
        downloaded = []
        monkeypatch.setattr(
            updater, "download_upgrade_zip",
            lambda remote=None: downloaded.append(remote) or {"success": True, "message": "ok"})
        scheduled = []
        monkeypatch.setattr(
            restart_mod, "schedule_idle_restart",
            lambda reason, **kw: scheduled.append(reason) or True)

        updater._run_auto_upgrade_check()
        assert downloaded == ["v2"]
        assert len(scheduled) == 1

    def test_single_check_no_update_or_network_error_does_not_download(self, monkeypatch):
        """已是最新或版本检查失败时不下载"""
        downloaded = []
        monkeypatch.setattr(
            updater, "download_upgrade_zip",
            lambda remote=None: downloaded.append(remote) or {"success": True})

        monkeypatch.setattr(updater, "check_update", lambda: (False, "v1", "v1"))
        updater._run_auto_upgrade_check()
        monkeypatch.setattr(updater, "check_update", lambda: (False, "v1", None))
        updater._run_auto_upgrade_check()
        assert downloaded == []

    def test_single_check_exception_is_contained(self, monkeypatch):
        """单次检查抛异常被兜住，不向外传播（定时循环继续）"""
        def _boom():
            raise RuntimeError("网络断开")
        monkeypatch.setattr(updater, "check_update", _boom)
        updater._run_auto_upgrade_check()  # 不抛出即通过

    def test_worker_waits_then_repeats(self, monkeypatch):
        """启动延迟内不检查；延迟到达后按间隔重复检查；停止信号可结束循环"""
        import threading

        stop = threading.Event()
        monkeypatch.setattr(updater, "_auto_upgrade_stop", stop)
        monkeypatch.setattr(updater, "_cleanup_memory_git_dirs", lambda: 0)
        calls = []
        monkeypatch.setattr(
            updater, "_run_auto_upgrade_check", lambda: calls.append(time.monotonic()))

        started = time.monotonic()
        thread = threading.Thread(
            target=updater._auto_upgrade_worker, args=(0.15, 0.05), daemon=True)
        thread.start()
        try:
            time.sleep(0.05)
            assert calls == []
            deadline = time.time() + 3
            while len(calls) < 3 and time.time() < deadline:
                time.sleep(0.01)
            assert len(calls) >= 3
            # 启动延迟 0.15s；阈值留 50ms 余量。Event.wait 在 CI 上实测会
            # 提前约 10ms 返回，0.14 的断言会偶发失败。
            assert calls[0] - started >= 0.10
        finally:
            stop.set()
            thread.join(timeout=2)
        assert not thread.is_alive()

    def test_start_is_idempotent(self, monkeypatch):
        """重复调用 start_auto_upgrade 不启动第二个线程"""
        import threading

        stop = threading.Event()
        monkeypatch.setattr(updater, "_auto_upgrade_stop", stop)
        monkeypatch.setattr(updater, "_auto_upgrade_thread", None)
        monkeypatch.setattr(updater, "_cleanup_memory_git_dirs", lambda: 0)

        first = updater.start_auto_upgrade(startup_delay=60, interval=60)
        try:
            second = updater.start_auto_upgrade(startup_delay=60, interval=60)
            assert first is second
            assert first.daemon is True
            assert first.name == "AutoUpgrade"
        finally:
            stop.set()
            first.join(timeout=2)
