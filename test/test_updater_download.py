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


class TestDownloadUpgradeZip:
    """下载升级包到脚本目录（只下载，不应用）"""

    def test_download_writes_zip_to_script_dir(self, tmp_path, monkeypatch):
        """下载成功后升级包落在脚本目录（项目根），且不改动本地代码"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260912")

        real_zip = _make_remote_zip(tmp_path, "v20260912", "remote code")

        def fake_download(urls, dest, timeout=120):
            with open(dest, "wb") as f:
                f.write(real_zip.read_bytes())
            return True, ""

        monkeypatch.setattr(updater, "_download_zip", fake_download)

        result = updater.download_upgrade_zip()
        assert result["success"] is True
        dest = project_root / updater.UPGRADE_ZIP_NAME
        assert dest.exists()
        assert updater.read_zip_version(str(dest)) == "v20260912"
        assert updater.is_downloading() is False
        # 只下载：本地代码不变
        assert (project_root / "main.py").read_text(encoding="utf-8") == "old main"

    def test_download_skips_same_version(self, tmp_path, monkeypatch):
        """已有相同版本的升级包时跳过重复下载"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260912")

        real_zip = _make_remote_zip(tmp_path, "v20260912")
        dest = project_root / updater.UPGRADE_ZIP_NAME
        shutil.copy(real_zip, dest)

        def fail_download(urls, dest_path, timeout=120):
            raise AssertionError("不应重复下载")

        monkeypatch.setattr(updater, "_download_zip", fail_download)

        result = updater.download_upgrade_zip()
        assert result["success"] is True
        assert result.get("skipped") is True
        assert dest.exists()

    def test_download_replaces_older_zip(self, tmp_path, monkeypatch):
        """已有更旧版本的升级包时重新下载替换"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260913")

        real_zip = _make_remote_zip(tmp_path, "v20260913")

        def fake_download(urls, dest, timeout=120):
            with open(dest, "wb") as f:
                f.write(real_zip.read_bytes())
            return True, ""

        monkeypatch.setattr(updater, "_download_zip", fake_download)

        dest = project_root / updater.UPGRADE_ZIP_NAME
        dest.write_bytes(b"stale old zip")

        result = updater.download_upgrade_zip()
        assert result["success"] is True
        assert updater.read_zip_version(str(dest)) == "v20260913"

    def test_download_remote_check_failed(self, tmp_path, monkeypatch):
        """远端版本检查失败时不落盘"""
        project_root = _make_project(tmp_path, monkeypatch)
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: None)

        result = updater.download_upgrade_zip()
        assert result["success"] is False
        assert not (project_root / updater.UPGRADE_ZIP_NAME).exists()

    def test_download_invalid_package_rejected(self, tmp_path, monkeypatch):
        """下载内容无效（缺版本信息）时不占用升级包路径"""
        project_root = _make_project(tmp_path, monkeypatch)
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260912")

        def fake_download(urls, dest, timeout=120):
            with open(dest, "wb") as f:
                f.write(b"garbage not a zip")
            return True, ""

        monkeypatch.setattr(updater, "_download_zip", fake_download)

        result = updater.download_upgrade_zip()
        assert result["success"] is False
        assert not (project_root / updater.UPGRADE_ZIP_NAME).exists()
        assert updater.is_downloading() is False

    def test_download_records_shared_result(self, tmp_path, monkeypatch):
        """下载结果记录在模块级（自动 worker 与手动下载共用，UI 轮询读取）"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260912")
        real_zip = _make_remote_zip(tmp_path, "v20260912")

        def fake_download(urls, dest, timeout=120):
            with open(dest, "wb") as f:
                f.write(real_zip.read_bytes())
            return True, ""

        monkeypatch.setattr(updater, "_download_zip", fake_download)
        updater.reset_last_download_result()

        result = updater.download_upgrade_zip()
        assert result["success"] is True
        assert updater.get_last_download_result() == result

    def test_busy_does_not_overwrite_result(self, monkeypatch):
        """抢锁失败（另一线程正在下载）时不写共享结果——否则会覆盖真实结果"""
        updater.reset_last_download_result()
        assert updater._download_lock.acquire(blocking=False)
        try:
            result = updater.download_upgrade_zip("v20260912")
            assert result.get("busy") is True
            assert updater.get_last_download_result() is None
        finally:
            updater._download_lock.release()

    def test_exception_becomes_recorded_result(self, monkeypatch):
        """下载流程抛异常也要变成可展示的结果并记录，且释放进行中标记"""
        updater.reset_last_download_result()

        def boom(remote_version):
            raise RuntimeError("network down")

        monkeypatch.setattr(updater, "_do_download", boom)
        result = updater.download_upgrade_zip("v20260912")
        assert result["success"] is False
        assert "network down" in result["error"]
        assert updater.get_last_download_result()["success"] is False
        assert updater.is_downloading() is False


class TestDownloadSnapshotRecording:
    """下载成功时记录 pending 快照"""

    def test_download_records_pending_snapshot(self, tmp_path, monkeypatch):
        """下载成功：pending 写入包内版本、HEAD SHA 与下载时刻"""
        _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260912")
        monkeypatch.setattr(updater, "_download_text",
                            lambda *args, **kwargs: '[{"sha": "abc123"}]')
        real_zip = _make_remote_zip(tmp_path, "v20260912", "remote code")

        def fake_download(urls, dest, timeout=120):
            with open(dest, "wb") as f:
                f.write(real_zip.read_bytes())
            return True, ""

        monkeypatch.setattr(updater, "_download_zip", fake_download)

        assert updater.download_upgrade_zip()["success"] is True
        pending = updater._load_upgrade_state()["pending"]
        assert pending["version"] == "v20260912"
        assert pending["sha"] == "abc123"
        assert pending["downloaded_at"].endswith("Z")

    def test_download_skip_records_pending_from_zip_mtime(self, tmp_path, monkeypatch):
        """同版本包已存在：用 zip mtime 补 pending；不发额外网络请求"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260912")
        dest = project_root / updater.UPGRADE_ZIP_NAME
        shutil.copy(_make_remote_zip(tmp_path, "v20260912"), dest)

        result = updater.download_upgrade_zip()
        assert result["success"] is True and result.get("skipped") is True
        pending = updater._load_upgrade_state()["pending"]
        assert pending["version"] == "v20260912"
        assert pending["sha"] == ""
        assert pending["downloaded_at"] == updater._file_mtime_utc(str(dest))

    def test_download_state_write_failure_does_not_fail_download(self, tmp_path, monkeypatch):
        """状态写失败只记日志，下载仍成功"""
        _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260912")
        real_zip = _make_remote_zip(tmp_path, "v20260912", "remote code")

        def fake_download(urls, dest, timeout=120):
            with open(dest, "wb") as f:
                f.write(real_zip.read_bytes())
            return True, ""

        monkeypatch.setattr(updater, "_download_zip", fake_download)

        def boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(updater, "atomic_write_json", boom)

        result = updater.download_upgrade_zip()
        assert result["success"] is True


class TestDownloadProgress:
    """下载进度（字节计数）：UI 百分比的数据源"""

    def test_download_zip_tracks_progress(self, tmp_path, monkeypatch):
        """分块下载时 downloaded 逐块累加，total 取 Content-Length"""
        snapshots = []

        class FakeResponse:
            headers = {"content-length": "6"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def raise_for_status(self):
                pass

            def iter_bytes(self, size=None):
                for chunk in (b"abc", b"def"):
                    yield chunk
                    snapshots.append(updater.get_download_progress())

        class FakeClient:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def stream(self, method, url, **kwargs):
                return FakeResponse()

            def close(self):
                pass

        # 传输循环已下沉到 core.net.download（模块级导入 httpx），直接替换其
        # httpx 属性。进度是模块级状态，测试结束后恢复，避免影响后续用例。
        import core.net.download as dl
        monkeypatch.setattr(updater, "_downloaded_bytes", 0)
        monkeypatch.setattr(updater, "_download_total_bytes", None)
        monkeypatch.setattr(dl, "httpx", SimpleNamespace(Client=FakeClient))
        dest = tmp_path / "pkg.zip"
        ok, err = updater._download_zip(["https://example.invalid/pkg.zip"], str(dest))
        assert ok and err == ""
        assert dest.read_bytes() == b"abcdef"
        assert snapshots[0] == {"downloaded": 3, "total": 6}
        assert snapshots[1] == {"downloaded": 6, "total": 6}

    def test_progress_cleared_after_download(self, tmp_path, monkeypatch):
        """下载结束（无论成败）进度清零，界面不会读到上次的残留值"""
        _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260912")

        def fake_download(urls, dest, timeout=120):
            # 模拟下载中途更新进度后失败：只有 finally 里的清零能让断言通过
            updater._downloaded_bytes = 123
            updater._download_total_bytes = 456
            return False, "boom"

        monkeypatch.setattr(updater, "_download_zip", fake_download)
        result = updater.download_upgrade_zip()
        assert result["success"] is False
        assert updater.get_download_progress() == {"downloaded": 0, "total": None}


class TestPruneStaleFiles:
    """升级残余文件清理"""

    def test_prune_removes_stale_files_in_shared_dir(self, tmp_path):
        """共享代码目录内部：新版本不存在的文件与 __pycache__ 被删除，新版本文件保留"""
        dst = tmp_path / "dst"
        src = tmp_path / "src"
        (dst / "core" / "cron.d").mkdir(parents=True)
        (dst / "core" / "cron.d" / "memory_consolidation.json").write_text("keep", encoding="utf-8")
        (dst / "core" / "cron.d" / "obsolete.json").write_text("stale", encoding="utf-8")
        (dst / "core" / "cron.d" / "__pycache__").mkdir()
        (dst / "core" / "cron.d" / "__pycache__" / "x.pyc").write_bytes(b"x")
        (src / "core" / "cron.d").mkdir(parents=True)
        (src / "core" / "cron.d" / "memory_consolidation.json").write_text("new", encoding="utf-8")

        updater._prune_stale_files(str(dst), str(src), updater._EXCLUDE_DIRS)

        assert (dst / "core" / "cron.d" / "memory_consolidation.json").exists()
        assert not (dst / "core" / "cron.d" / "obsolete.json").exists()
        assert not (dst / "core" / "cron.d" / "__pycache__").exists()

    def test_prune_preserves_local_top_level_dirs_and_files(self, tmp_path):
        """新代码包中不存在的顶层本地目录与文件整体保留"""
        dst = tmp_path / "dst"
        src = tmp_path / "src"
        (dst / ".claude").mkdir(parents=True)
        (dst / ".claude" / "settings.local.json").write_text("local", encoding="utf-8")
        (dst / "reference" / "nanobot").mkdir(parents=True)
        (dst / "reference" / "nanobot" / "main.py").write_text("ref", encoding="utf-8")
        (dst / "pytest.ini").write_text("[pytest]", encoding="utf-8")
        (dst / "core").mkdir(parents=True)
        (dst / "core" / "old.py").write_text("stale", encoding="utf-8")
        (src / "core").mkdir(parents=True)
        (src / "core" / "updater.py").write_text("code", encoding="utf-8")

        updater._prune_stale_files(str(dst), str(src), updater._EXCLUDE_DIRS)

        assert (dst / ".claude" / "settings.local.json").read_text(encoding="utf-8") == "local"
        assert (dst / "reference" / "nanobot" / "main.py").read_text(encoding="utf-8") == "ref"
        assert (dst / "pytest.ini").read_text(encoding="utf-8") == "[pytest]"
        assert not (dst / "core" / "old.py").exists()

    def test_prune_never_touches_excluded_dirs(self, tmp_path):
        """data/workspace/.git 等排除目录整体保留，即使新代码包中不存在"""
        dst = tmp_path / "dst"
        src = tmp_path / "src"
        (dst / "data" / "cili" / "cron.d").mkdir(parents=True)
        (dst / "data" / "cili" / "cron.d" / "user_tasks.json").write_text("keep", encoding="utf-8")
        (dst / "workspace").mkdir(parents=True)
        (dst / "workspace" / "note.txt").write_text("keep", encoding="utf-8")
        (src / "core").mkdir(parents=True)

        updater._prune_stale_files(str(dst), str(src), updater._EXCLUDE_DIRS)

        assert (dst / "data" / "cili" / "cron.d" / "user_tasks.json").exists()
        assert (dst / "workspace" / "note.txt").exists()

    def test_prune_removes_stale_nested_dirs(self, tmp_path):
        """共享目录内，新版本整体移除的子目录被删除"""
        dst = tmp_path / "dst"
        src = tmp_path / "src"
        (dst / "core" / "legacy" / "sub").mkdir(parents=True)
        (dst / "core" / "legacy" / "sub" / "a.py").write_text("stale", encoding="utf-8")
        (src / "core").mkdir(parents=True)
        (src / "core" / "updater.py").write_text("code", encoding="utf-8")

        updater._prune_stale_files(str(dst), str(src), updater._EXCLUDE_DIRS)

        assert not (dst / "core" / "legacy").exists()
