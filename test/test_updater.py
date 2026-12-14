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


class TestVersion:
    """版本解析与比较"""

    def test_parse_version(self):
        """解析标准版本号"""
        assert updater.parse_version("1.2.3") == (1, 2, 3)
        assert updater.parse_version("10.0.0") == (10, 0, 0)
        assert updater.parse_version("1.0.0-beta") == (1, 0, 0)

    def test_parse_version_empty_segment(self):
        """空段或非数字段按 0 处理"""
        assert updater.parse_version("1..3") == (1, 0, 3)
        assert updater.parse_version("v2.0.0") == (2, 0, 0)
        assert updater.parse_version("abc") == (0,)

    def test_is_newer_version(self):
        """版本号大小比较"""
        assert updater.is_newer_version("1.1.0", "1.0.9") is True
        assert updater.is_newer_version("2.0.0", "1.9.9") is True
        assert updater.is_newer_version("1.0.0", "1.0.0") is False
        assert updater.is_newer_version("1.0.0", "1.0.1") is False

    def test_is_newer_version_padding(self):
        """段数不同的版本按 0 对齐比较"""
        assert updater.is_newer_version("1.2.0", "1.2") is False
        assert updater.is_newer_version("1.2", "1.2.0") is False
        assert updater.is_newer_version("1.3", "1.2.9") is True

    def test_is_newer_version_date(self):
        """vYYYYMMDD 日期格式版本比较（.githooks 自动生成的版本号）"""
        assert updater.is_newer_version("v20260912", "v20260911") is True
        assert updater.is_newer_version("v20260912", "v20260912") is False
        assert updater.is_newer_version("v20260910", "v20260912") is False

    def test_get_local_version(self, tmp_path, monkeypatch):
        """读取本地 version.json 的 version 字段"""
        version_file = tmp_path / "version.json"
        version_file.write_text('{"app_name": "草履虫", "version": "v20260912"}', encoding="utf-8")
        monkeypatch.setattr(updater, "VERSION_FILE", version_file)
        assert updater.get_local_version() == "v20260912"

    def test_get_local_version_missing(self, tmp_path, monkeypatch):
        """版本文件缺失时按 0.0.0 处理"""
        monkeypatch.setattr(updater, "VERSION_FILE", tmp_path / "nonexistent.json")
        assert updater.get_local_version() == "0.0.0"

    def test_check_update(self, tmp_path, monkeypatch):
        """远端版本高于本地时判定有更新"""
        version_file = tmp_path / "version.json"
        version_file.write_text('{"version": "v20260911"}', encoding="utf-8")
        monkeypatch.setattr(updater, "VERSION_FILE", version_file)
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: "v20260912")
        has_update, local, remote = updater.check_update()
        assert has_update is True
        assert local == "v20260911"
        assert remote == "v20260912"

    def test_check_update_fetch_failed(self, tmp_path, monkeypatch):
        """远端拉取失败时视为无更新，remote 为 None"""
        monkeypatch.setattr(updater, "VERSION_FILE", tmp_path / "version.json")
        monkeypatch.setattr(updater, "fetch_remote_version", lambda: None)
        has_update, local, remote = updater.check_update()
        assert has_update is False
        assert remote is None

    def test_fetch_remote_version_parses_json(self, monkeypatch):
        """远端 version.json 拉取后解析 version 字段"""
        monkeypatch.setattr(updater, "_download_text", lambda urls: '{"version": "v20260912"}')
        assert updater.fetch_remote_version() == "v20260912"

    def test_fetch_remote_version_invalid_json(self, monkeypatch):
        """远端内容非法时返回 None"""
        monkeypatch.setattr(updater, "_download_text", lambda urls: "not json")
        assert updater.fetch_remote_version() is None


class TestUpgradeZipVersion:
    """升级包版本读取"""

    def test_read_zip_version(self, tmp_path):
        """从标准结构（cili-main/web/static/version.json）读取版本"""
        zip_path = _make_remote_zip(tmp_path, "v20260912")
        assert updater.read_zip_version(str(zip_path)) == "v20260912"

    def test_read_zip_version_no_root(self, tmp_path):
        """无仓库根目录的包结构（web/static/version.json 在顶层）也能读取"""
        zip_path = _make_remote_zip(tmp_path, root="")
        assert updater.read_zip_version(str(zip_path)) == "v20260912"

    def test_read_zip_version_missing_entry(self, tmp_path):
        """包内没有 version.json 时返回 None"""
        zip_path = tmp_path / "no-version.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("cili-main/main.py", "code")
        assert updater.read_zip_version(str(zip_path)) is None

    def test_read_zip_version_corrupt(self, tmp_path):
        """损坏的 zip 返回 None"""
        zip_path = tmp_path / "corrupt.zip"
        zip_path.write_bytes(b"not a zip file")
        assert updater.read_zip_version(str(zip_path)) is None


class TestUpgrade:
    """升级文件操作"""

    def test_copy_tree_excludes_dirs(self, tmp_path):
        """复制时排除 data/workspace/.git，scripts 正常复制"""
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        (src / "data").mkdir(parents=True)
        (src / "workspace").mkdir()
        (src / ".git").mkdir()
        (src / "scripts").mkdir()
        (src / "core").mkdir()
        (src / "data" / "keep.txt").write_text("data", encoding="utf-8")
        (src / "workspace" / "keep.txt").write_text("ws", encoding="utf-8")
        (src / ".git" / "keep.txt").write_text("git", encoding="utf-8")
        (src / "scripts" / "upgrade.ps1").write_text("script", encoding="utf-8")
        (src / "core" / "updater.py").write_text("code", encoding="utf-8")
        (src / "main.py").write_text("main", encoding="utf-8")

        updater._copy_tree(str(src), str(dst), updater._EXCLUDE_DIRS)

        assert (dst / "main.py").read_text(encoding="utf-8") == "main"
        assert (dst / "core" / "updater.py").read_text(encoding="utf-8") == "code"
        assert (dst / "scripts" / "upgrade.ps1").read_text(encoding="utf-8") == "script"
        assert not (dst / "data").exists()
        assert not (dst / "workspace").exists()
        assert not (dst / ".git").exists()

    def test_copy_tree_excludes_nested_same_name_dirs(self, tmp_path):
        """排除名单只作用于顶层：代码包内的 workspace/workspaces/data 子目录不能被跳过

        （2026-12-14 事故：core/workspace/ 因撞名被整体跳过，升级后启动
        ModuleNotFoundError。目录已改名 core/ws，但排除名单仍含 workspace，
        这条规则必须一直成立。）
        """
        src = tmp_path / "src"
        dst = tmp_path / "dst"
        (src / "workspace").mkdir(parents=True)
        (src / "core" / "workspace").mkdir(parents=True)
        (src / "core" / "data").mkdir(parents=True)
        (src / "workspace" / "note.txt").write_text("user", encoding="utf-8")
        (src / "core" / "workspace" / "layout_migration.py").write_text("code", encoding="utf-8")
        (src / "core" / "data" / "builtin.json").write_text("pkg", encoding="utf-8")

        updater._copy_tree(str(src), str(dst), updater._EXCLUDE_DIRS)

        assert not (dst / "workspace").exists()
        assert (dst / "core" / "workspace" / "layout_migration.py").read_text(
            encoding="utf-8") == "code"
        assert (dst / "core" / "data" / "builtin.json").read_text(encoding="utf-8") == "pkg"

    def test_apply_zip_covers_core_ws(self, tmp_path, monkeypatch):
        """升级包内 core/ws/ 被完整覆盖（回归：漏覆盖导致启动 ModuleNotFoundError）"""
        project_root = _make_project(tmp_path, monkeypatch)
        zip_path = _make_remote_zip(tmp_path, "v20260912", extra={
            "core/ws/__init__.py": "",
            "core/ws/layout_migration.py": "def ensure_layout_migrated(): pass",
        })

        result = updater.apply_zip(str(zip_path))
        assert result["success"] is True
        assert (project_root / "core" / "ws" / "layout_migration.py").exists()
        assert "core/ws/layout_migration.py" in result["changes"]["added"]

    def test_prune_keeps_nested_dot_git(self, tmp_path):
        """嵌套 .git 是本地仓库，不随代码包缺失被当成残余删除"""
        dst = tmp_path / "dst"
        src = tmp_path / "src"
        (dst / "memory" / ".git").mkdir(parents=True)
        (dst / "memory" / ".git" / "HEAD").write_text("ref", encoding="utf-8")
        (src / "core").mkdir(parents=True)

        updater._prune_stale_files(str(dst), str(src), updater._EXCLUDE_DIRS)

        assert (dst / "memory" / ".git" / "HEAD").exists()

    def test_apply_zip_rolls_back_when_files_missing(self, tmp_path, monkeypatch):
        """覆盖后有包内文件未落盘时回滚，不留下不完整的代码树"""
        project_root = _make_project(tmp_path, monkeypatch)
        (project_root / "keep.py").write_text("keep", encoding="utf-8")
        zip_path = _make_remote_zip(tmp_path, "v20260912", extra={"core/x.py": "new"})
        # 模拟复制静默跳过：校验阶段应发现缺失并回滚
        monkeypatch.setattr(updater, "_missing_files",
                            lambda src, dst, exclude_dirs: ["core/x.py"])

        result = updater.apply_zip(str(zip_path))
        assert result["success"] is False
        assert "回滚" in result["error"]
        assert (project_root / "keep.py").read_text(encoding="utf-8") == "keep"

    def test_apply_zip_survives_cleanup_failure(self, tmp_path, monkeypatch):
        """升级后的 memory git 清理失败不中断升级结果（它 import core.ws，

        代码树已损坏时正是 import 失败场景；抛在 finally 里会让升级包删不掉、
        启动循环每次重试都崩在同一处）。
        """
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        zip_path = _make_remote_zip(tmp_path, "v20260912", "new main")

        def broken_cleanup():
            raise ModuleNotFoundError("No module named 'core.ws'")

        monkeypatch.setattr(updater, "_cleanup_memory_git_dirs", broken_cleanup)

        result = updater.apply_zip(str(zip_path))
        assert result["success"] is True
        assert (project_root / "main.py").read_text(encoding="utf-8") == "new main"

    def test_safe_extract(self, tmp_path):
        """正常 zip 解压后返回仓库根目录"""
        zip_path = tmp_path / "pkg.zip"
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (src_dir / "main.py").write_text("code", encoding="utf-8")
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.write(str(src_dir / "main.py"), "cili-main/main.py")

        dest = tmp_path / "extract"
        root = updater._safe_extract(str(zip_path), str(dest))
        assert root is not None
        assert os.path.exists(os.path.join(root, "main.py"))

    def test_safe_extract_rejects_zip_slip(self, tmp_path):
        """拒绝 ../ 穿越路径的 zip 条目"""
        zip_path = tmp_path / "evil.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("cili-main/../../evil.txt", "evil")

        dest = tmp_path / "extract"
        assert updater._safe_extract(str(zip_path), str(dest)) is None

    def test_copy_tree_skips_identical_files(self, tmp_path, monkeypatch):
        """内容未变的文件跳过写入，仅复制新增/变更文件（与 upgrade.ps1 的检查逻辑一致）"""
        import shutil as shutil_mod

        src = tmp_path / "src"
        dst = tmp_path / "dst"
        (src / "core").mkdir(parents=True)
        (dst / "core").mkdir(parents=True)
        (src / "same.py").write_text("same", encoding="utf-8")
        (dst / "same.py").write_text("same", encoding="utf-8")
        (src / "core" / "changed.py").write_text("new", encoding="utf-8")
        (dst / "core" / "changed.py").write_text("old", encoding="utf-8")
        (src / "core" / "added.py").write_text("add", encoding="utf-8")

        copied = []
        real_copy2 = shutil_mod.copy2

        def counting_copy2(s, d, **kwargs):
            copied.append(os.path.basename(d))
            return real_copy2(s, d, **kwargs)

        monkeypatch.setattr(shutil_mod, "copy2", counting_copy2)
        updater._copy_tree(str(src), str(dst), updater._EXCLUDE_DIRS)

        assert sorted(copied) == ["added.py", "changed.py"]
        assert (dst / "same.py").read_text(encoding="utf-8") == "same"
        assert (dst / "core" / "changed.py").read_text(encoding="utf-8") == "new"
        assert (dst / "core" / "added.py").read_text(encoding="utf-8") == "add"

    def test_apply_zip(self, tmp_path, monkeypatch):
        """解压覆盖：代码文件更新、版本号随包更新，用户数据目录排除"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        (project_root / "data").mkdir()
        (project_root / "data" / "user.json").write_text('{"keep": 1}', encoding="utf-8")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)

        zip_path = _make_remote_zip(tmp_path, "v20260912", "new main",
                                    extra={"data/x.txt": "x"})

        result = updater.apply_zip(str(zip_path))
        assert result["success"] is True
        assert "v20260911 → v20260912" in result["message"]
        assert "更新 2 个" in result["message"]
        # 变更清单：实际写入的文件（内容未变的不列入，排除目录不出现）
        assert result["changes"]["updated"] == ["main.py", "web/static/version.json"]
        assert result["changes"]["added"] == []
        assert result["changes"]["deleted"] == []
        assert (project_root / "main.py").read_text(encoding="utf-8") == "new main"
        # 版本文件随升级更新为包内版本
        new_version = json.loads(
            (project_root / "web" / "static" / "version.json").read_text(encoding="utf-8"))
        assert new_version["version"] == "v20260912"
        # 用户数据目录保留，包内 data/ 内容不覆盖
        assert (project_root / "data" / "user.json").read_text(encoding="utf-8") == '{"keep": 1}'
        assert not (project_root / "data" / "x.txt").exists()

    def test_apply_zip_locked(self, tmp_path, monkeypatch):
        """升级锁占用时返回繁忙"""
        monkeypatch.setattr(updater, "PROJECT_ROOT", tmp_path)
        updater._upgrade_lock.acquire()
        try:
            result = updater.apply_zip(str(tmp_path / "any.zip"))
            assert result["success"] is False
            assert "进行中" in result["error"]
        finally:
            updater._upgrade_lock.release()

    def test_apply_zip_removes_stale_files(self, tmp_path, monkeypatch):
        """升级后删除新版本已移除的残余文件（含 core/cron.d/ 下旧配置与 __pycache__）"""
        project_root = _make_project(tmp_path, monkeypatch)
        # 旧版本曾发布的文件：core/cron.d/ 下系统 cron 配置 + __pycache__ 生成物
        (project_root / "core" / "cron.d").mkdir(parents=True)
        (project_root / "core" / "cron.d" / "memory_consolidation.json").write_text("old", encoding="utf-8")
        (project_root / "core" / "cron.d" / "obsolete_task.json").write_text("obsolete", encoding="utf-8")
        (project_root / "core" / "cron.d" / "__pycache__").mkdir()
        (project_root / "core" / "cron.d" / "__pycache__" / "cron_tool.cpython-311.pyc").write_bytes(b"x")
        # 本地资源目录，升级不应触碰
        (project_root / ".claude").mkdir()
        (project_root / ".claude" / "settings.local.json").write_text("local", encoding="utf-8")
        (project_root / "pytest.ini").write_text("[pytest]", encoding="utf-8")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)

        # 新版本：core/cron.d/ 只保留 memory_consolidation.json，obsolete_task.json 已移除
        zip_path = _make_remote_zip(tmp_path, "v20260912", "new main", extra={
            "core/cron.d/memory_consolidation.json": "new",
        })

        result = updater.apply_zip(str(zip_path))
        assert result["success"] is True
        # 新版本保留的文件被覆盖
        assert (project_root / "core" / "cron.d" / "memory_consolidation.json").read_text(
            encoding="utf-8") == "new"
        # 新版本已移除的残余文件与 __pycache__ 被删除
        assert not (project_root / "core" / "cron.d" / "obsolete_task.json").exists()
        assert not (project_root / "core" / "cron.d" / "__pycache__").exists()
        # 本地资源目录/文件保留
        assert (project_root / ".claude" / "settings.local.json").read_text(
            encoding="utf-8") == "local"
        assert (project_root / "pytest.ini").read_text(encoding="utf-8") == "[pytest]"
        # 变更清单：被覆盖的与被删除的残余文件；__pycache__ 清理不进报告
        assert result["changes"]["updated"] == [
            "core/cron.d/memory_consolidation.json", "main.py", "web/static/version.json"]
        assert result["changes"]["deleted"] == ["core/cron.d/obsolete_task.json"]
        assert not any("__pycache__" in p for p in result["changes"]["deleted"])

    def test_apply_zip_rollback_on_failure(self, tmp_path, monkeypatch):
        """复制中途失败时回滚到升级前版本，升级新增的文件被删除"""
        project_root = _make_project(tmp_path, monkeypatch)
        (project_root / "a.py").write_text("old-a", encoding="utf-8")
        (project_root / "b.py").write_text("old-b", encoding="utf-8")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)

        # 升级包：a.py/b.py 更新 + 新增 c.py
        zip_path = _make_remote_zip(tmp_path, "v20260912", extra={
            "a.py": "new-a", "b.py": "new-b", "c.py": "new-c",
        })

        # 复制到项目根：a/b/c 全部先复制，随后对 c.py 抛异常，模拟半成品升级
        real_copy_tree = updater._copy_tree

        def flaky_copy_tree(src_dir, dst, exclude_dirs, *args, **kwargs):
            for item in sorted(os.listdir(src_dir)):
                if item in exclude_dirs:
                    continue
                s = os.path.join(src_dir, item)
                d = os.path.join(dst, item)
                if os.path.isdir(s):
                    real_copy_tree(s, d, exclude_dirs, *args, **kwargs)
                else:
                    shutil.copy2(s, d)
                    if item == "c.py" and os.path.abspath(dst) == os.path.abspath(str(project_root)):
                        raise OSError("simulated disk full")

        monkeypatch.setattr(updater, "_copy_tree", flaky_copy_tree)

        result = updater.apply_zip(str(zip_path))
        assert result["success"] is False
        assert "回滚" in result["error"]
        assert "changes" not in result
        # 被覆盖的文件恢复，升级新增的文件被删除
        assert (project_root / "a.py").read_text(encoding="utf-8") == "old-a"
        assert (project_root / "b.py").read_text(encoding="utf-8") == "old-b"
        assert not (project_root / "c.py").exists()


class TestApplyPendingUpgrade:
    """启动时应用脚本目录下的升级包"""

    def test_no_zip_returns_none(self, tmp_path, monkeypatch):
        """脚本目录没有升级包时返回 None"""
        monkeypatch.setattr(updater, "PROJECT_ROOT", tmp_path)
        assert updater.apply_pending_upgrade() is None

    def test_cleans_stale_downloading_temp(self, tmp_path, monkeypatch):
        """启动时清理上次下载中断残留的临时文件"""
        project_root = _make_project(tmp_path, monkeypatch)
        stale = project_root / (updater.UPGRADE_ZIP_NAME + ".downloading")
        stale.write_bytes(b"partial download")

        assert updater.apply_pending_upgrade() is None  # 无升级包
        assert not stale.exists()

    def test_applies_newer_zip_and_deletes_it(self, tmp_path, monkeypatch):
        """包版本更高：解压覆盖后删除升级包"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)

        zip_path = _make_remote_zip(tmp_path, "v20260912", "new main")
        dest = project_root / updater.UPGRADE_ZIP_NAME
        shutil.copy(zip_path, dest)

        result = updater.apply_pending_upgrade()
        assert result is not None and result["success"] is True
        assert (project_root / "main.py").read_text(encoding="utf-8") == "new main"
        # 应用成功后升级包被删除
        assert not dest.exists()

    def test_applies_equal_version_zip(self, tmp_path, monkeypatch):
        """包版本与本地一致：也解压覆盖（修复本地文件损坏场景），删除升级包"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)

        zip_path = _make_remote_zip(tmp_path, "v20260911", "new main")
        dest = project_root / updater.UPGRADE_ZIP_NAME
        shutil.copy(zip_path, dest)

        result = updater.apply_pending_upgrade()
        assert result is not None and result["success"] is True
        # 版本一致也覆盖，代码被替换
        assert (project_root / "main.py").read_text(encoding="utf-8") == "new main"
        assert "版本一致" in result["message"]
        # 升级包被清理
        assert not dest.exists()

    def test_skips_and_deletes_older_zip(self, tmp_path, monkeypatch):
        """本地版本高于升级包（防降级）：不解压覆盖，删除升级包"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260912")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)

        zip_path = _make_remote_zip(tmp_path, "v20260911", "new main")
        dest = project_root / updater.UPGRADE_ZIP_NAME
        shutil.copy(zip_path, dest)

        result = updater.apply_pending_upgrade()
        assert result is not None and result["success"] is True
        # 代码未被覆盖
        assert (project_root / "main.py").read_text(encoding="utf-8") == "old main"
        # 升级包被清理
        assert not dest.exists()

    def test_deletes_invalid_zip(self, tmp_path, monkeypatch):
        """损坏的升级包：删除后按原版本启动"""
        project_root = _make_project(tmp_path, monkeypatch)
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)

        dest = project_root / updater.UPGRADE_ZIP_NAME
        dest.write_bytes(b"garbage not a zip")

        result = updater.apply_pending_upgrade()
        assert result is not None and result["success"] is False
        assert (project_root / "main.py").read_text(encoding="utf-8") == "old main"
        assert not dest.exists()

    def test_keeps_zip_when_apply_fails(self, tmp_path, monkeypatch):
        """应用失败：保留升级包，下次启动重试"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        monkeypatch.setattr(updater, "PROJECT_ROOT", project_root)

        # 包内版本可读（web/static/version.json 在子目录里），但解压后没有
        # cili-main 根目录 → _safe_extract 返回 None → 应用失败
        zip_path = _make_remote_zip(tmp_path, "v20260912", root="pkg")
        dest = project_root / updater.UPGRADE_ZIP_NAME
        shutil.copy(zip_path, dest)

        result = updater.apply_pending_upgrade()
        assert result is not None and result["success"] is False
        assert (project_root / "main.py").read_text(encoding="utf-8") == "old main"
        # 升级包保留
        assert dest.exists()


class TestUpgradeInboxNotification:
    """升级应用成功后给用户写全局收件箱通知"""

    def test_apply_success_writes_notification(self, tmp_path, monkeypatch, inbox_store):
        """应用成功：写一条 system 通知，标题带新版本，正文不含自动重启文案"""
        # 显式模拟「非启动脚本托管」：继承自 start.ps1 的环境里
        # CILI_LAUNCHER=ps1 会让正文不含「重启服务后生效」，用例失去意义。
        monkeypatch.delenv(restart_mod.LAUNCHER_ENV, raising=False)
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        zip_path = _make_remote_zip(tmp_path, "v20260912", "new main")
        shutil.copy(zip_path, project_root / updater.UPGRADE_ZIP_NAME)

        result = updater.apply_pending_upgrade()
        assert result["success"] is True and result.get("restart") is True

        items, total = inbox_store.list(status="all")
        assert total == 1
        item = items[0]
        assert "v20260912" in item.title
        assert item.source["type"] == "system"
        assert item.level == "success"
        assert item.dedupe_key == "upgrade-applied:v20260912"
        assert "升级完成" in item.body
        assert "v20260911 → v20260912" in item.body
        # 用户要求通知里不再出现自动重启提示；非托管启动提示手动重启
        assert "自动重启" not in item.body
        assert "重启服务后生效" in item.body

    def test_same_version_applied_twice_notifies_once(self, tmp_path, monkeypatch, inbox_store):
        """同版本升级包重复应用（修复场景）只提醒一次（dedupe_key 去重）"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        shutil.copy(_make_remote_zip(tmp_path, "v20260912", "new main"),
                    project_root / updater.UPGRADE_ZIP_NAME)
        assert updater.apply_pending_upgrade()["success"] is True

        second = tmp_path / "second"
        second.mkdir()
        shutil.copy(_make_remote_zip(second, "v20260912", "new main 2"),
                    project_root / updater.UPGRADE_ZIP_NAME)
        assert updater.apply_pending_upgrade()["success"] is True

        items, total = inbox_store.list(status="all")
        assert total == 1

    def test_notify_failure_does_not_block_upgrade(self, tmp_path, monkeypatch):
        """通知写入失败只记日志：升级与 restart 标记不受影响"""
        from core import inbox as inbox_mod

        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        shutil.copy(_make_remote_zip(tmp_path, "v20260912", "new main"),
                    project_root / updater.UPGRADE_ZIP_NAME)

        def _raise(*args, **kwargs):
            raise RuntimeError("收件箱不可用")

        monkeypatch.setattr(inbox_mod, "get_inbox_store", _raise)
        result = updater.apply_pending_upgrade()
        assert result["success"] is True
        assert result.get("restart") is True
        assert (project_root / "main.py").read_text(encoding="utf-8") == "new main"


class TestCommitHighlights:
    """升级通知的提交要点提取（纯函数）"""

    def test_parse_commit_subject_whitelist(self):
        """白名单类型解析出 (type, 描述)，支持 scope 与 !"""
        assert updater.parse_commit_subject("feat(memory): 摘要按时间倒序") == (
            "feat", "摘要按时间倒序")
        assert updater.parse_commit_subject("fix: 修复 X") == ("fix", "修复 X")
        assert updater.parse_commit_subject("perf!: 更快") == ("perf", "更快")

    def test_parse_commit_subject_drops_noise(self):
        """测试/构建/杂项/merge/无类型标题都丢弃"""
        for subject in ("test: 加测试", "ci: 构建", "chore(deps): bump",
                        "style: 格式", "build: 打包", "Merge branch 'main'", "随便写写"):
            assert updater.parse_commit_subject(subject) is None

    def test_parse_commit_subject_revert(self):
        """GitHub 默认回滚标题归为 revert"""
        assert updater.parse_commit_subject('Revert "feat: X"') == ("revert", 'Revert "feat: X"')

    def test_extract_filters_merges_and_noise(self):
        """过滤 merge 与非白名单类型，保留 feat/fix"""
        commits = [
            _make_commit("feat: 功能 A"),
            _make_commit("test: 测试"),
            _make_commit("Merge pull request #1", parents=2),
            _make_commit("fix: 修复 B"),
        ]
        items, omitted = updater.extract_commit_highlights(commits)
        assert items == ["新增：功能 A", "修复：修复 B"]
        assert omitted == 0

    def test_extract_dedupes_and_truncates(self):
        """重复描述去重，超长描述截断到 60 字"""
        long_desc = "很长的描述" * 20
        commits = [
            _make_commit("feat: 重复描述"),
            _make_commit("feat: 重复描述"),
            _make_commit("fix: " + long_desc),
        ]
        items, _ = updater.extract_commit_highlights(commits)
        assert items[0] == "新增：重复描述"
        assert len(items) == 2
        assert items[1].endswith("…")
        assert len(items[1]) <= len("修复：") + updater.HIGHLIGHT_MAX_CHARS

    def test_extract_limit_and_omitted(self):
        """超过上限的条目计入省略数"""
        commits = [_make_commit(f"feat: 功能 {i}") for i in range(8)]
        items, omitted = updater.extract_commit_highlights(commits)
        assert len(items) == updater.MAX_UPGRADE_HIGHLIGHTS
        assert omitted == 3

    def test_trim_commits_after_snapshot(self):
        """快照 SHA 之前的提交被丢弃；SHA 缺失时原样返回"""
        commits = [_make_commit("feat: c3", sha="c3"),
                   _make_commit("feat: c2", sha="c2"),
                   _make_commit("feat: c1", sha="c1")]
        assert [c["sha"] for c in updater._trim_commits_after_snapshot(commits, "c2")] == ["c2", "c1"]
        assert updater._trim_commits_after_snapshot(commits, "") == commits
        assert updater._trim_commits_after_snapshot(commits, "missing") == commits


class TestUpgradeSnapshotState:
    """升级快照状态与提交区间解析"""

    def test_state_roundtrip(self, tmp_path, monkeypatch):
        """pending 快照写入后可读回"""
        _make_project(tmp_path, monkeypatch, "v20260911")
        updater._write_pending_snapshot("v20260912", "2026-09-12T00:00:00Z", sha="abc")
        state = updater._load_upgrade_state()
        assert state["pending"] == {"version": "v20260912", "sha": "abc",
                                    "downloaded_at": "2026-09-12T00:00:00Z"}

    def test_corrupt_state_is_treated_as_empty(self, tmp_path, monkeypatch):
        """状态文件损坏按缺失处理"""
        _make_project(tmp_path, monkeypatch, "v20260911")
        path = updater._upgrade_state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        assert updater._load_upgrade_state() == {}

    def test_mark_snapshot_applied_promotes_pending(self, tmp_path, monkeypatch):
        """应用成功：pending 提升为 applied 并清空 pending"""
        _make_project(tmp_path, monkeypatch, "v20260911")
        updater._write_pending_snapshot("v20260912", "2026-09-12T00:00:00Z", sha="abc")
        zip_path = _make_remote_zip(tmp_path, "v20260912")
        updater._mark_snapshot_applied("v20260912", str(zip_path))
        state = updater._load_upgrade_state()
        assert "pending" not in state
        assert state["applied"] == {"version": "v20260912", "sha": "abc",
                                    "downloaded_at": "2026-09-12T00:00:00Z"}

    def test_resolve_uses_snapshot_times(self, tmp_path, monkeypatch):
        """版本匹配时区间取 applied/pending 的下载时刻与 SHA"""
        _make_project(tmp_path, monkeypatch, "v20260911")
        updater._save_upgrade_state({
            "applied": {"version": "v20260911", "sha": "a",
                        "downloaded_at": "2026-09-11T00:00:00Z"},
            "pending": {"version": "v20260912", "sha": "b",
                        "downloaded_at": "2026-09-12T00:00:00Z"},
        })
        zip_path = _make_remote_zip(tmp_path, "v20260912")
        assert updater._resolve_commit_range("v20260911", "v20260912", str(zip_path)) == (
            "2026-09-11T00:00:00Z", "2026-09-12T00:00:00Z", "b")

    def test_resolve_falls_back_to_version_anchor_and_zip_mtime(self, tmp_path, monkeypatch):
        """无状态：起点用版本号日期，终点用 zip mtime"""
        _make_project(tmp_path, monkeypatch, "v20260911")
        zip_path = _make_remote_zip(tmp_path, "v20260912")
        resolved = updater._resolve_commit_range("v20260911", "v20260912", str(zip_path))
        assert resolved is not None
        assert resolved[0] == updater._version_bump_anchor("v20260911")
        assert resolved[1] == updater._file_mtime_utc(str(zip_path))
        assert resolved[2] == ""

    def test_version_bump_anchor_parses_date(self):
        """vYYYYMMDD 解析为当天本地零点（转 UTC）"""
        expected = datetime(2026, 9, 11).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert updater._version_bump_anchor("v20260911") == expected
        assert updater._version_bump_anchor("0.0.0") is None
        assert updater._version_bump_anchor("") is None

    def test_resolve_returns_none_for_empty_range(self, tmp_path, monkeypatch):
        """起止相同（同版本修复重放）时不拉取"""
        _make_project(tmp_path, monkeypatch, "v20260911")
        updater._save_upgrade_state({
            "applied": {"version": "v20260911", "downloaded_at": "2026-09-12T00:00:00Z"},
            "pending": {"version": "v20260912", "downloaded_at": "2026-09-12T00:00:00Z"},
        })
        zip_path = _make_remote_zip(tmp_path, "v20260912")
        assert updater._resolve_commit_range("v20260911", "v20260912", str(zip_path)) is None


class TestUpgradeNotificationHighlights:
    """升级通知正文包含提交要点"""

    def test_apply_notification_contains_highlights(self, tmp_path, monkeypatch, inbox_store):
        """有快照状态时正文含「本次更新」与过滤后的要点"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        shutil.copy(_make_remote_zip(tmp_path, "v20260912", "new main"),
                    project_root / updater.UPGRADE_ZIP_NAME)
        updater._save_upgrade_state({
            "applied": {"version": "v20260911", "sha": "old",
                        "downloaded_at": "2026-09-11T00:00:00Z"},
            "pending": {"version": "v20260912", "sha": "new",
                        "downloaded_at": "2026-09-12T00:00:00Z"},
        })
        commits = [
            _make_commit("feat: 功能 A", sha="new", date="2026-09-11T12:00:00Z"),
            _make_commit("fix: 修复 B", sha="b", date="2026-09-11T08:00:00Z"),
            _make_commit("test: 测试", sha="c", date="2026-09-11T07:00:00Z"),
        ]
        monkeypatch.setattr(updater, "_download_text",
                            lambda *args, **kwargs: json.dumps(commits))

        result = updater.apply_pending_upgrade()
        assert result["success"] is True

        items, _ = inbox_store.list(status="all")
        body = items[0].body
        assert "本次更新：" in body
        assert "- 新增：功能 A" in body
        assert "- 修复：修复 B" in body
        assert "测试" not in body
        assert "自动重启" not in body

        state = updater._load_upgrade_state()
        assert state["applied"]["version"] == "v20260912"
        assert "pending" not in state

    def test_apply_network_failure_keeps_plain_body(self, tmp_path, monkeypatch, inbox_store):
        """拉取失败时正文退回文件计数（autouse 桩令 _download_text 返回 None）"""
        project_root = _make_project(tmp_path, monkeypatch, "v20260911")
        shutil.copy(_make_remote_zip(tmp_path, "v20260912", "new main"),
                    project_root / updater.UPGRADE_ZIP_NAME)
        updater._save_upgrade_state({
            "applied": {"version": "v20260911", "downloaded_at": "2026-09-11T00:00:00Z"},
            "pending": {"version": "v20260912", "downloaded_at": "2026-09-12T00:00:00Z"},
        })

        result = updater.apply_pending_upgrade()
        assert result["success"] is True
        items, _ = inbox_store.list(status="all")
        assert "本次更新" not in items[0].body
        assert "升级完成" in items[0].body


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
