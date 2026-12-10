# -*- coding: utf-8 -*-
"""ToolGate 意图构造器：read_intent / write_intent。

P3 第 3 步把各工具手工拼的 ``PathTarget(OP_WRITE, ...)`` 与「越界检查 + 解析 +
门禁」散调用收成两个意图构造器。位置不动（各工具仍在原处调用），只统一词汇。
这里单测构造器本身的语义，工具级行为由 test_permission_matrix 覆盖。
"""

from __future__ import annotations

from core.permission_settings import PermissionConfig
from core.security.permission_policy import PermissionResolver
from core.security.tool_gate import ToolGate
from core.tools.permission import META_KEY, PermissionStore


def _gate(tmp_path, *, cfg=None, store=None):
    policy = PermissionResolver(
        PermissionConfig.from_dict(cfg or {}), None, store,
        workspace_root=str(tmp_path), cwd=str(tmp_path),
    )
    return ToolGate(
        tool="read", cwd=str(tmp_path), store=store, rules=None, resolver=policy,
    )


def _kind(result) -> str:
    if result is None:
        return "allow"
    if result.conclusion is not None:
        return "ask"
    return "deny"


# ─── write_intent ───────────────────────────────────────────────────


def test_write_intent_inside_allows(tmp_path):
    gate = _gate(tmp_path)
    resolved, result = gate.write_intent("a.txt", "write")
    assert _kind(result) == "allow"
    assert resolved.endswith("a.txt")


def test_write_intent_outside_without_channel_fails_closed(tmp_path):
    outside = tmp_path.parent / f"outside-{tmp_path.name}" / "x.txt"
    gate = _gate(tmp_path)
    resolved, result = gate.write_intent(str(outside), "write")
    assert _kind(result) == "deny"
    assert resolved == ""


def test_write_intent_outside_with_channel_asks(tmp_path):
    outside = tmp_path.parent / f"outside-{tmp_path.name}" / "x.txt"
    store = PermissionStore()
    gate = _gate(tmp_path, store=store)
    _, result = gate.write_intent(str(outside), "write")
    assert _kind(result) == "ask"
    assert result.meta[META_KEY]["kind"] == "path:write"


def test_write_intent_relative_escape_rejected(tmp_path):
    gate = _gate(tmp_path)
    _, result = gate.write_intent("../escape.txt", "write")
    assert _kind(result) == "deny"


def test_write_intent_precomputed_resolved_is_honored(tmp_path):
    """调用方预先解析时不再二次解析（latex/office2pdf 的解析口径）。"""
    gate = _gate(tmp_path)
    pre = str(tmp_path / "pre.txt")
    resolved, result = gate.write_intent("ignored.txt", "output", resolved=pre)
    assert resolved == pre
    assert _kind(result) == "allow"


def test_write_target_delegates_to_intent(tmp_path):
    """write_target 与 write_intent 共用实现，返回形态不同。"""
    gate = _gate(tmp_path)
    path, blocked = gate.write_target("b.txt", "write")
    assert blocked is None
    assert path.endswith("b.txt")


# ─── read_intent ────────────────────────────────────────────────────


def test_read_intent_inside_allows(tmp_path):
    gate = _gate(tmp_path)
    (tmp_path / "r.txt").write_text("x", encoding="utf-8")
    resolved, result = gate.read_intent("r.txt")
    assert _kind(result) == "allow"
    assert resolved.endswith("r.txt")


def test_read_intent_relative_escape_rejected(tmp_path):
    gate = _gate(tmp_path)
    resolved, result = gate.read_intent("../outside.txt")
    assert _kind(result) == "deny"
    assert resolved == ""


def test_read_intent_outside_ask(tmp_path):
    outside = tmp_path.parent / f"outside-{tmp_path.name}" / "s.txt"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("x", encoding="utf-8")
    store = PermissionStore()
    gate = _gate(tmp_path, cfg={"outside": {"read": "ask"}}, store=store)
    _, result = gate.read_intent(str(outside))
    assert _kind(result) == "ask"
    assert result.meta[META_KEY]["kind"] == "path:read"


def test_read_intent_escape_wins_over_read_policy(tmp_path):
    """相对越界先于读侧策略：即使 outside.read=ask 也直接拒绝。"""
    store = PermissionStore()
    gate = _gate(tmp_path, cfg={"outside": {"read": "ask"}}, store=store)
    _, result = gate.read_intent("../outside.txt")
    assert _kind(result) == "deny"


def test_read_intent_does_not_expand_tilde(tmp_path):
    """``~`` 不展开成家目录：保持读工具历史口径，避免静默读工作区外文件。

    回归：read_intent 曾走 PathPolicy.resolve（含 expanduser），``read("~/x")``
    在 outside.read=allow 时会读到用户家目录，而不是报「文件不存在」。
    """
    gate = _gate(tmp_path)
    resolved, result = gate.read_intent("~/notes.txt")
    assert _kind(result) == "allow"
    assert resolved.startswith(str(tmp_path))
    assert "~" in resolved
