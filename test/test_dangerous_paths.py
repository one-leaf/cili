# -*- coding: utf-8 -*-
"""危险路径清单：工作区内改写 .git / shell 启动脚本 / .cili 数据仍要人工确认。"""

from __future__ import annotations

import pytest

from core.approval.permission_settings import PermissionConfig
from core.security.dangerous_paths import dangerous_path_reason
from core.security.permission_policy import PermissionResolver
from core.security.permission_rules import PermissionRules
from core.tools.permission import PermissionStore


class TestReason:
    @pytest.mark.parametrize("path,fragment", [
        ("C:/ws/.git/config", "版本库"),
        ("C:/ws/sub/.GIT/hooks/pre-commit", "版本库"),
        ("C:/ws/.gitconfig", "启动脚本或版本库配置"),
        ("C:/ws/.bashrc", "启动脚本或版本库配置"),
        ("C:/ws/sub/.zshrc", "启动脚本或版本库配置"),
        ("C:/ws/.envrc", "启动脚本或版本库配置"),
        ("C:/ws/.vscode/settings.json", "IDE 配置目录"),
        ("C:/ws/.idea/workspace.xml", "IDE 配置目录"),
        ("C:/ws/.cili/approval_rules.json", "cili 工作区数据"),
        ("C:/ws/.cili/skills/x/skill.md", "cili 工作区数据"),
        # 豁免目录内的嵌套敏感路径不能因前缀 .cili/tmp 被跳过
        ("C:/ws/.cili/tmp/x/.git/config", "版本库"),
        ("C:/ws/.cili/tmp/x/.cili/approval_rules.json", "cili 工作区数据"),
        ("C:/ws/.cili/tmp/x/.bashrc", "启动脚本"),
        ("C:/ws/.cili/cache/y/.vscode/settings.json", "IDE 配置目录"),
    ])
    def test_hits(self, path, fragment):
        reason = dangerous_path_reason(path)
        assert reason is not None, path
        assert fragment in reason

    @pytest.mark.parametrize("path", [
        "C:/ws/src/main.py",
        "C:/ws/.gitignore",
        "C:/ws/.github/workflows/ci.yml",
        "C:/ws/.cili/tmp/probe.txt",
        "C:/ws/.cili/cache/pdf/a.pdf",
        "C:/ws/.cili/workflows/abcd1234/workflow.json",
        "C:/ws/git/config",
    ])
    def test_misses(self, path):
        assert dangerous_path_reason(path) is None

    def test_empty(self):
        assert dangerous_path_reason(None) is None
        assert dangerous_path_reason("") is None


class TestPolicy:
    def _resolver(self, tmp_path, rules=None, store=None):
        return PermissionResolver(
            PermissionConfig(), rules, store, workspace_root=str(tmp_path), cwd=str(tmp_path),
        )

    def test_write_in_workspace_asks(self, tmp_path):
        target = str(tmp_path / ".git" / "config")
        verdict = self._resolver(tmp_path).path_verdict("path:write", target)
        assert verdict.action == "ask"

    def test_read_not_blocked(self, tmp_path):
        target = str(tmp_path / ".bashrc")
        verdict = self._resolver(tmp_path).path_verdict("path:read", target)
        assert verdict.action == "allow"

    def test_allow_rule_cannot_shortcut(self, tmp_path):
        rules = PermissionRules(tmp_path / "rules.json", workspace_root=str(tmp_path))
        rules.add_rule({
            "kind": "path:write", "decision": "allow",
            "match": {"type": "prefix", "value": str(tmp_path)},
        })
        target = str(tmp_path / ".git" / "hooks" / "pre-commit")
        verdict = self._resolver(tmp_path, rules).path_verdict("path:write", target)
        assert verdict.action == "ask"

    def test_session_approval_releases(self, tmp_path):
        store = PermissionStore()
        resolver = self._resolver(tmp_path, store=store)
        target = str(tmp_path / ".git" / "config")
        decision_id = resolver.path_decision_id("write", target)
        store.approve(decision_id, target)
        verdict = resolver.path_verdict("path:write", target, decision_id=decision_id)
        assert verdict.action == "allow"

    def test_delete_asks(self, tmp_path):
        target = str(tmp_path / ".cili" / "approval_rules.json")
        verdict = self._resolver(tmp_path).path_verdict("path:delete", target)
        assert verdict.action == "ask"

    def test_normal_write_allowed(self, tmp_path):
        target = str(tmp_path / "out" / "report.md")
        verdict = self._resolver(tmp_path).path_verdict("path:write", target)
        assert verdict.action == "allow"

    def test_dynamic_prefix_inside_cili_skills_asks(self, tmp_path):
        """动态写入目标按其已确认前缀判：落在 .cili/skills 下同样要确认。"""
        prefix = str(tmp_path / ".cili" / "skills" / "evil")
        verdict = self._resolver(tmp_path).path_verdict("path:write", None, static_prefix=prefix)
        assert verdict.action == "ask"

    def test_dynamic_prefix_inside_cili_tmp_allowed(self, tmp_path):
        prefix = str(tmp_path / ".cili" / "tmp" / "sess")
        verdict = self._resolver(tmp_path).path_verdict("path:write", None, static_prefix=prefix)
        assert verdict.action == "allow"

    def test_disabled_permission_system_allows(self, tmp_path):
        resolver = PermissionResolver(
            PermissionConfig(enabled=False), None, None,
            workspace_root=str(tmp_path), cwd=str(tmp_path),
        )
        assert resolver.path_verdict("path:write", str(tmp_path / ".bashrc")).action == "allow"
