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
