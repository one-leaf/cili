# -*- coding: utf-8 -*-
"""路径 glob 规则（``match.type = "glob"``）与附加授权目录。"""

from __future__ import annotations

import json

import pytest

from core.permission_settings import PermissionConfig
from core.security.path_policy import PathPolicy
from core.security.permission_policy import PermissionResolver
from core.security.permission_rules import PermissionRules, _path_glob_covers
from core.tools.permission import PermissionStore


def _rules(tmp_path, rules):
    path = tmp_path / "permission_rules.json"
    path.write_text(
        json.dumps({"version": 1, "rules": rules, "constraints": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    return PermissionRules(path, workspace_root=str(tmp_path))


def _glob_rule(value, kind="path:write", decision="allow"):
    return {
        "id": f"r-{decision}-{kind}-{value}", "enabled": True, "decision": decision,
        "source": "user", "tool": "*", "kind": kind,
        "match": {"type": "glob", "value": value},
    }


class TestGlobMatching:
    @pytest.mark.parametrize("pattern,path,expected", [
        ("E:/ws/out/*.png", "E:/ws/out/a.png", True),
        ("E:/ws/out/*.png", "E:/ws/out/sub/a.png", False),
        ("E:/ws/out/**", "E:/ws/out/sub/deep/a.png", True),
        ("E:/ws/out/**", "E:/ws/outx/a.png", False),
        ("E:/ws/**/test_*.py", "E:/ws/core/x/test_a.py", True),
        ("E:/ws/**/test_*.py", "E:/ws/test_b.py", True),
        ("E:/ws/**/test_*.py", "E:/ws/core/x/a.py", False),
    ])
    def test_glob_covers(self, pattern, path, expected):
        assert _path_glob_covers(pattern, path) is expected

    def test_glob_requires_absolute_pattern(self):
        assert not _path_glob_covers("out/*.png", "E:/ws/out/a.png")


class TestGlobRuleValidation:
    def test_glob_rule_loads_and_matches(self, tmp_path):
        rules = _rules(tmp_path, [_glob_rule("E:/ws/out/*.png")])
        assert rules.evaluate_path("path:write", "E:/ws/out/a.png")[0] == "allow"
        assert rules.evaluate_path("path:write", "E:/ws/out/a.jpg")[0] is None

    def test_glob_rule_rejected_for_command_kind(self, tmp_path):
        rule = _glob_rule("E:/ws/out/*.png", kind="command")
        rules = _rules(tmp_path, [rule])
        assert rules.all_rules("workspace") == []

    def test_glob_rule_rejected_when_relative(self, tmp_path):
        rules = _rules(tmp_path, [_glob_rule("out/*.png")])
        assert rules.all_rules("workspace") == []

    def test_deny_glob_beats_allow_prefix(self, tmp_path):
        allow_prefix = {
            "id": "r-allow-out", "enabled": True, "decision": "allow",
            "source": "user", "tool": "*", "kind": "path:write",
            "match": {"type": "prefix", "value": "E:/ws/out"},
        }
        rules = _rules(tmp_path, [
            _glob_rule("E:/ws/out/secret.*", decision="deny"),
            allow_prefix,
        ])
        assert rules.evaluate_path("path:write", "E:/ws/out/secret.txt")[0] == "deny"
        assert rules.evaluate_path("path:write", "E:/ws/out/ok.txt")[0] == "allow"


class TestAdditionalDirectories:
    def _policy(self, tmp_path, extra, store, outside_read="ask"):
        cfg = PermissionConfig.from_dict({
            "additional_directories": [str(extra)],
            "outside": {"read": outside_read},
        })
        resolver = PermissionResolver(
            cfg, None, store, workspace_root=str(tmp_path), cwd=str(tmp_path),
        )
        return PathPolicy(
            str(tmp_path), permission_policy=resolver,
            permission_store=store,
        )

    def test_extra_dir_is_safe_zone(self, tmp_path):
        extra = tmp_path / "shared"
        extra.mkdir()
        policy = self._policy(tmp_path, extra, PermissionStore())
        assert policy.is_inside(str(extra / "a.txt"))
        assert policy.read_status(str(extra / "a.txt")) == "allow"

    def test_outside_still_asks(self, tmp_path, monkeypatch):
        extra = tmp_path / "shared"
        extra.mkdir()
        # 临时目录本身是安全区（autouse fixture 已把 TMP 重定向到 pytest 隔离目录），
        # 这里显式把一个非临时、非额外目录的位置指出去。
        other = tmp_path.parent / f"other-{tmp_path.name}"
        other.mkdir(exist_ok=True)
        monkeypatch.setenv("TMP", str(tmp_path / "tmp"))
        monkeypatch.setenv("TEMP", str(tmp_path / "tmp"))
        policy = self._policy(tmp_path, extra, PermissionStore())
        assert policy.read_status(str(other / "a.txt")) == "needs_approval"

    def test_config_roundtrip(self):
        cfg = PermissionConfig.from_dict({"additional_directories": ["D:/shared", " D:/x "]})
        assert cfg.additional_directories == ["D:/shared", "D:/x"]
        assert cfg.to_dict()["additional_directories"] == ["D:/shared", "D:/x"]

    def test_config_accepts_single_string(self):
        cfg = PermissionConfig.from_dict({"additional_directories": "D:/shared"})
        assert cfg.additional_directories == ["D:/shared"]
