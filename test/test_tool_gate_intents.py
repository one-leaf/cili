# -*- coding: utf-8 -*-
"""ToolGate 三态入口：路径 / 命令 / 脚本 / URL / 审批卡。

工具不再各自拼 ``PathTarget``、不再调 ``command_verdict`` 与卡片合成——
所有判定收在 ``ToolGate`` 的同名 ``*_intent`` 方法里，返回「放行 ``None`` /
拒绝或占位 ``ToolResult``」。这里单测入口语义，工具级行为由
``test_permission_matrix`` 覆盖。
"""

from __future__ import annotations

from core.approval.permission_settings import PermissionConfig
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


# ─── command_intent / script_intent / url_intent / approval_intent ───


class _FakeStore:
    """最小审批通道：只需 has_channel 的 is_approved。"""

    def __init__(self, approved=()):
        self._approved = set(approved)

    def is_approved(self, decision_id: str) -> bool:
        return decision_id in self._approved


def test_command_intent_allow_returns_none(tmp_path):
    from core.tools.base import Tool
    class _T(Tool):
        name = "bash"
    gate = _T(cwd=str(tmp_path))._gate()
    assert gate.command_intent(
        "bash", "ls", targets=[], findings=[], decision_id="d1",
    ) is None


def test_command_intent_deny_without_channel(tmp_path):
    from core.tools.base import Tool
    class _T(Tool):
        name = "bash"
    result = _T(cwd=str(tmp_path))._gate().command_intent(
        "bash", "rm -rf /", targets=[], findings=[], decision_id="d1",
    )
    assert result is not None and result.error


def test_script_analysis_pure_allows_without_ask_in_ai(tmp_path):
    """纯 Python 调用、无证据/无目标：ai 模式直接放行（不白等判定）。"""
    from core.security.shell_python import ShellPythonAnalysis
    from core.tools.base import Tool

    class _T(Tool):
        name = "bash"

    gate = _T(cwd=str(tmp_path), permission_store=PermissionStore())._gate()
    pure = ShellPythonAnalysis(pure=True, gated=True)
    assert gate.command_intent(
        "bash", "python -c \"print(1)\"", targets=[], findings=[], decision_id="d1",
        script_analysis=pure,
    ) is None


def test_script_analysis_findings_still_goes_approval(tmp_path):
    from core.security.shell_python import ShellPythonAnalysis
    from core.tools.base import Tool

    class _T(Tool):
        name = "bash"

    gate = _T(cwd=str(tmp_path), permission_store=PermissionStore())._gate()
    py = ShellPythonAnalysis(
        pure=True, gated=True,
        findings=[{"id": "python-dynamic-exec", "evidence": "eval"}],
        code_display="eval('1+1')",
    )
    result = gate.command_intent(
        "bash", "python -c \"eval('1+1')\"", targets=[], findings=py.findings,
        decision_id="d1", script_analysis=py,
    )
    assert result is not None
    assert result.meta[META_KEY]["script_code"] == "eval('1+1')"


def test_script_analysis_disabled_skips_ask_default_mode(tmp_path):
    """权限系统关闭时，即使默认策略是 ask 也不出卡。"""
    from core.security.shell_python import ShellPythonAnalysis
    from core.tools.base import Tool

    class _T(Tool):
        name = "bash"

    gate = _gate(tmp_path, cfg={"enabled": False, "default_mode": "ask"},
                 store=_FakeStore())
    assert gate.command_intent(
        "bash", "python -c \"x = 1\"", targets=[], findings=[], decision_id="d1",
        script_analysis=ShellPythonAnalysis(pure=True, gated=True),
    ) is None


def test_url_intent_public_allows(tmp_path):
    from core.tools.base import Tool
    class _T(Tool):
        name = "browser"
    approved, gate = _T(cwd=str(tmp_path))._gate().url_intent("https://example.com")
    assert gate is None and approved is False


def test_url_intent_private_needs_approval(tmp_path):
    from core.tools.base import Tool
    class _T(Tool):
        name = "browser"
    approved, gate = _T(cwd=str(tmp_path), permission_store=PermissionStore())._gate().url_intent(
        "http://127.0.0.1:8885/",
    )
    assert approved is False
    assert gate is not None and gate.conclusion is not None


def test_url_intent_session_approval_sets_flag(tmp_path):
    from core.security.tool_gate import permission_decision_id
    from core.tools.base import Tool
    url = "http://127.0.0.1:8885/"
    store = PermissionStore()
    store.approve(permission_decision_id(url), url, kind="browser:navigate")
    class _T(Tool):
        name = "browser"
    approved, gate = _T(cwd=str(tmp_path), permission_store=store)._gate().url_intent(url)
    assert gate is None and approved is True


def test_url_intent_hard_deny_has_no_channel(tmp_path):
    from core.tools.base import Tool
    class _T(Tool):
        name = "browser"
    approved, gate = _T(cwd=str(tmp_path), permission_store=PermissionStore())._gate().url_intent(
        "file:///etc/passwd",
    )
    assert approved is False
    assert gate is not None and gate.error


def test_approval_intent_no_channel(tmp_path):
    from core.tools.base import Tool
    class _T(Tool):
        name = "mail"
    result = _T(cwd=str(tmp_path))._gate().approval_intent(
        command="x", decision_id="d1", kind="command", reason="r",
        no_channel_text="Error: 无通道",
    )
    assert result is not None and result.error and result.output == "Error: 无通道"


def test_approval_intent_session_approved(tmp_path):
    from core.tools.base import Tool
    class _T(Tool):
        name = "mail"
    gate = _T(cwd=str(tmp_path), permission_store=_FakeStore({"d1"}))._gate()
    assert gate.approval_intent(
        command="x", decision_id="d1", kind="command", reason="r",
    ) is None


def test_approval_intent_disabled_allows(tmp_path):
    """权限系统关闭时，邮件/MCP 这类独立审批也不出卡。"""
    gate = _gate(tmp_path, cfg={"enabled": False}, store=_FakeStore())
    assert gate.approval_intent(
        command="x", decision_id="d1", kind="command", reason="r",
    ) is None


def test_approval_intent_placeholder_with_metadata(tmp_path):
    from core.tools.base import Tool
    class _T(Tool):
        name = "mail"
    gate = _T(cwd=str(tmp_path), permission_store=_FakeStore())._gate()
    result = gate.approval_intent(
        command="x", decision_id="d1", kind="command", reason="r",
        summary="确认卡片", dynamic_kind="opaque",
    )
    assert result is not None and result.conclusion is not None
    meta = result.meta[META_KEY]
    assert meta["summary"] == "确认卡片" and meta["dynamic_kind"] == "opaque"
