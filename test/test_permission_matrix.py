# -*- coding: utf-8 -*-
"""权限裁决对照表：同一组输入，权限下沉前后必须得到同一个裁决。

各工具原先自行调用 `_path_gate` / `_read_gate` / `_write_gate`；M5 把判定收进
``ToolGate`` 的三态入口（``PathFence`` / ``*_intent``），工具只拿结论。改造前把
「输入 → 期望裁决」固化下来，改造后原样跑这张表。

覆盖维度（设计文档 P3 的「额外要求」）：

| 维度 | 用例 |
|---|---|
| 工作区内读 / 写 | allow |
| 工作区外读 | 默认 allow；配成 ask → 占位；配成 deny → 拒绝 |
| 工作区外写 | 无 store → fail-closed 拒绝；有 store → 占位 |
| 相对路径用 .. 越界 | 拒绝（提示用绝对路径走审批） |
| 青少年模式读工作区外 | 拒绝 |
| 白名单规则 | allow 直接执行；deny 优先于 allow |
| 无审批通道 | 一律拒绝，不给占位 |

裁决只有四种结果：`allow` / `ask`（占位，`completed is False`）/ `deny`（error）/
`error`（其它硬拒绝）。这里只断言结果类别与关键文案，不锁死措辞。
"""

from __future__ import annotations

import json

import pytest

from core.approval.permission_settings import PermissionConfig
from core.security.permission_policy import PermissionResolver
from core.security.permission_rules import PermissionRules
from core.tools.permission import META_KEY, PermissionStore
from core.tools.read import ReadTool
from core.tools.write import WriteTool


def _rules(tmp_path, rules):
    path = tmp_path / "permission_rules.json"
    path.write_text(
        json.dumps({"version": 1, "rules": rules, "constraints": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    return PermissionRules(path, workspace_root=str(tmp_path))


def _rule(decision="allow", value="", *, tool="*", kind="path:write", match_type="prefix"):
    return {
        "id": f"r-{decision}-{kind}-{value}",
        "enabled": True,
        "decision": decision,
        "source": "user",
        "tool": tool,
        "kind": kind,
        "match": {"type": match_type, "value": value},
    }


def _policy(tmp_path, cfg=None, rules=None, store=None):
    return PermissionResolver(
        PermissionConfig.from_dict(cfg or {}), rules, store,
        workspace_root=str(tmp_path), cwd=str(tmp_path),
    )


def verdict(result) -> str:
    """把工具结果归到四种裁决之一。"""
    if result.conclusion is not None:
        return "ask"
    if result.error:
        return "deny"
    return "allow"


@pytest.fixture()
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "inside.txt").write_text("hello", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    return ws, outside


# ─── 读侧 ────────────────────────────────────────────────────────────


class TestReadVerdicts:
    def test_inside_is_allowed(self, workspace):
        ws, _ = workspace
        assert verdict(ReadTool(cwd=str(ws)).execute(file_path="inside.txt")) == "allow"

    def test_outside_default_allowed(self, workspace):
        ws, outside = workspace
        result = ReadTool(cwd=str(ws)).execute(file_path=str(outside / "secret.txt"))
        assert verdict(result) == "allow"

    def test_outside_configured_ask_yields_placeholder(self, workspace):
        ws, outside = workspace
        store = PermissionStore()
        policy = _policy(ws, {"outside": {"read": "ask"}}, store=store)
        tool = ReadTool(cwd=str(ws), permission_policy=policy, permission_store=store)
        result = tool.execute(file_path=str(outside / "secret.txt"))
        assert verdict(result) == "ask"
        assert result.meta[META_KEY]["kind"] == "path:read"

    def test_outside_configured_deny_is_rejected(self, workspace):
        ws, outside = workspace
        store = PermissionStore()
        policy = _policy(ws, {"outside": {"read": "deny"}}, store=store)
        tool = ReadTool(cwd=str(ws), permission_policy=policy, permission_store=store)
        result = tool.execute(file_path=str(outside / "secret.txt"))
        assert verdict(result) == "deny"
        assert isinstance(result.output, str) and result.output

    def test_relative_escape_is_rejected(self, workspace):
        ws, _ = workspace
        result = ReadTool(cwd=str(ws)).execute(file_path="../outside/secret.txt")
        assert verdict(result) == "deny"

    def test_teen_mode_blocks_outside_read(self, workspace, isolated_teen):
        ws, outside = workspace
        isolated_teen.enable("secret123")
        tool = ReadTool(cwd=str(ws))
        result = tool.execute(file_path=str(outside / "secret.txt"))
        assert verdict(result) == "deny"
        assert "青少年" in result.output


# ─── 写侧 ────────────────────────────────────────────────────────────


class TestWriteVerdicts:
    def test_inside_is_allowed(self, workspace):
        ws, _ = workspace
        result = WriteTool(cwd=str(ws)).execute(file_path="new.txt", content="x")
        assert verdict(result) == "allow"
        assert (ws / "new.txt").read_text(encoding="utf-8") == "x"

    def test_outside_without_channel_is_fail_closed(self, workspace):
        ws, outside = workspace
        result = WriteTool(cwd=str(ws)).execute(
            file_path=str(outside / "new.txt"), content="x",
        )
        assert verdict(result) == "deny"
        assert not (outside / "new.txt").exists()

    def test_outside_with_channel_yields_placeholder(self, workspace):
        ws, outside = workspace
        store = PermissionStore()
        policy = _policy(ws, store=store)
        tool = WriteTool(cwd=str(ws), permission_policy=policy, permission_store=store)
        result = tool.execute(file_path=str(outside / "new.txt"), content="x")
        assert verdict(result) == "ask"
        assert not (outside / "new.txt").exists()

    def test_relative_escape_is_rejected(self, workspace):
        ws, _ = workspace
        result = WriteTool(cwd=str(ws)).execute(
            file_path="../outside/escaped.txt", content="x",
        )
        assert verdict(result) == "deny"


# ─── 规则优先级 ──────────────────────────────────────────────────────


class TestRulePrecedence:
    def test_allow_rule_lets_outside_write_run(self, workspace):
        ws, outside = workspace
        rules = _rules(ws, [_rule("allow", str(outside), kind="path:write")])
        store = PermissionStore()
        policy = _policy(ws, rules=rules, store=store)
        tool = WriteTool(cwd=str(ws), permission_policy=policy,
                         permission_store=store, permission_rules=rules)
        result = tool.execute(file_path=str(outside / "ok.txt"), content="x")
        assert verdict(result) == "allow"
        assert (outside / "ok.txt").exists()

    def test_deny_beats_allow(self, workspace):
        ws, outside = workspace
        rules = _rules(ws, [
            _rule("allow", str(outside), kind="path:write"),
            _rule("deny", str(outside), kind="path:write"),
        ])
        store = PermissionStore()
        policy = _policy(ws, rules=rules, store=store)
        tool = WriteTool(cwd=str(ws), permission_policy=policy,
                         permission_store=store, permission_rules=rules)
        result = tool.execute(file_path=str(outside / "blocked.txt"), content="x")
        assert verdict(result) == "deny"
        assert not (outside / "blocked.txt").exists()
