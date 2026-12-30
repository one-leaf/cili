# -*- coding: utf-8 -*-
"""Windows 路径异常检测：字符串级规则被 NTFS 解析差异绕过的写法。"""

from __future__ import annotations

import pytest

from core.security.path_policy import PathPolicy
from core.security.path_target import OP_READ, OP_WRITE, PathTarget
from core.security.path_targets_win import is_suspicious_path, suspicious_path_reason
from core.tools.permission import PermissionStore


class TestDetection:
    @pytest.mark.parametrize("path", [
        "C:/ws/report.txt",
        "C:\\Users\\wangp\\work\\a.py",
        "/e/AI/cili/src/main.py",
        "./src/main.py",
        "src/a.py",
        "../outside.txt",
    ])
    def test_normal_paths_pass(self, path):
        assert suspicious_path_reason(path) is None

    @pytest.mark.parametrize("path,fragment", [
        ("C:/ws/file.txt:stream", "备用数据流"),
        ("C:/ws/evil::$DATA", "备用数据流"),
        ("C:relative", "备用数据流"),
        ("C:/ws/report.txt.", "尾随点"),
        ("C:/ws/report.txt ", "尾随点"),
        ("C:/ws/con", "DOS 设备名"),
        ("C:/ws/NUL.txt", "DOS 设备名"),
        ("C:/ws/COM1.log", "DOS 设备名"),
        ("C:/ws/a...b", "连续三个"),
        ("\\\\?\\C:\\ws\\a.txt", "长路径"),
        ("\\\\server\\share\\a.txt", "UNC"),
        ("//server/share/a.txt", "UNC"),
    ])
    def test_suspicious_paths_hit(self, path, fragment):
        reason = suspicious_path_reason(path)
        assert reason is not None, path
        assert fragment in reason

    def test_quoted_path_unwrapped(self):
        assert suspicious_path_reason('"C:/ws/report.txt"') is None
        assert suspicious_path_reason("'C:/ws/report.txt.'") is not None

    def test_empty_is_clean(self):
        assert not is_suspicious_path("")
        assert not is_suspicious_path("   ")


class TestPolicyIntegration:
    def _policy(self, tmp_path, store=None):
        return PathPolicy(workspace_root=str(tmp_path), permission_store=store)

    def test_ads_write_inside_workspace_still_asks(self, tmp_path):
        """工作区内的 ADS 写法不因安全区直接放行——内核会解析到同一文件。"""
        store = PermissionStore()
        policy = self._policy(tmp_path, store)
        target = PathTarget(OP_WRITE, str(tmp_path / "a.txt:hidden"), "write",
                            resolved=str(tmp_path / "a.txt"))
        assert policy.status(target) == "needs_approval"

    def test_ads_read_asks(self, tmp_path):
        store = PermissionStore()
        policy = self._policy(tmp_path, store)
        resolved = str(tmp_path / "a.txt")
        assert policy.read_status(resolved, raw=str(tmp_path / "a.txt:hidden")) == "needs_approval"

    def test_unc_read_approved_after_session_approval(self, tmp_path):
        """UNC 路径会话批准后读门放行（与写门口径一致，不再重复询问）。"""
        store = PermissionStore()
        policy = self._policy(tmp_path, store)
        resolved = r"\\server\share\a.txt"
        assert policy.read_status(resolved, raw=resolved) == "needs_approval"
        target = PathTarget(OP_READ, resolved, "read", resolved=resolved)
        store.approve(policy.decision_id(target), resolved, kind="path:read")
        assert policy.read_status(resolved, raw=resolved) == "approved"

    def test_unc_permission_meta_asks_human(self, tmp_path):
        """异常路径的审批载荷直接带 ask（人工确认卡），不走判定器。"""
        store = PermissionStore()
        policy = self._policy(tmp_path, store)
        resolved = r"\\server\share\a.txt"
        target = PathTarget(OP_READ, resolved, "read", resolved=resolved)
        meta = policy.permission_meta(target)
        assert meta["verdict"] == "ask"
        assert meta["mode"] == "ask"
        assert "UNC" in meta["reason"]

    def test_normal_write_unaffected(self, tmp_path):
        store = PermissionStore()
        policy = self._policy(tmp_path, store)
        target = PathTarget(OP_WRITE, str(tmp_path / "a.txt"), "write",
                            resolved=str(tmp_path / "a.txt"))
        assert policy.status(target) == "allow"

    def test_disabled_permission_system_allows_ads(self, tmp_path):
        """权限系统关闭时异常路径不再前置询问（与 path_verdict 的关闭语义一致）。"""
        from core.approval.permission_settings import PermissionConfig
        from core.security.permission_policy import PermissionResolver

        store = PermissionStore()
        resolver = PermissionResolver(
            PermissionConfig(enabled=False), None, store,
            workspace_root=str(tmp_path), cwd=str(tmp_path),
        )
        policy = PathPolicy(
            workspace_root=str(tmp_path), permission_policy=resolver,
            permission_store=store,
        )
        target = PathTarget(OP_WRITE, str(tmp_path / "a.txt:hidden"), "write",
                            resolved=str(tmp_path / "a.txt"))
        assert policy.status(target) == "allow"

    def test_no_channel_fails_closed(self, tmp_path):
        policy = self._policy(tmp_path, store=None)
        target = PathTarget(OP_WRITE, str(tmp_path / "a.txt:hidden"), "write",
                            resolved=str(tmp_path / "a.txt"))
        assert policy.status(target) == "deny"

    def test_dynamic_raw_uses_resolved_path(self, tmp_path):
        """原文含 shell 变量时按解析路径判定，$env:TEMP 的冒号不算 ADS。"""
        store = PermissionStore()
        policy = self._policy(tmp_path, store)
        resolved = str(tmp_path / "foo.txt")
        target = PathTarget(OP_WRITE, "$env:TEMP\\foo.txt", "write", resolved=resolved)
        assert policy.status(target) == "allow"
