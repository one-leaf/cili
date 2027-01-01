"""新执行模型：ToolGate 全放行路径取准入、多门延迟准入、PathFence memo/TOCTOU。"""

from __future__ import annotations

from core.approval.permission_settings import PermissionConfig
from core.security.permission_policy import PermissionResolver
from core.security.permission_state import PermissionStore
from core.security.tool_gate import FenceRejected, PathFence, ToolGate
from core.tools.call_context import (
    ToolCallContext,
    reset_current_tool_call,
    set_current_tool_call,
)
from core.tools.result import ToolResult


class _FakeRuntime:
    def __init__(self, result=None):
        self.calls: list[tuple] = []
        self.result = result

    def authorize_after_gate(self, permission, call_ctx, *, admit=True):
        self.calls.append((dict(permission), call_ctx, admit))
        if self.result is not None:
            return self.result
        if admit and not call_ctx.enter_group():
            return ToolResult("Error: 操作已取消（未执行）", error=True)
        return None


def _gate(tmp_path, *, runtime=None, store=None, cfg=None):
    policy = PermissionResolver(
        PermissionConfig.from_dict(cfg or {}), None, store,
        workspace_root=str(tmp_path), cwd=str(tmp_path),
    )
    return ToolGate(
        tool="write", cwd=str(tmp_path), store=store, rules=None,
        resolver=policy, approval_runtime=runtime,
    )


def _ctx(*, allow=True):
    enters: list[bool] = []
    ctx = ToolCallContext(
        session_key="ws:s",
        turn_id="t1",
        tool_use_id="tu1",
        tool_name="write",
        interface="web",
        _enter_group=lambda: (enters.append(True), allow)[1],
    )
    ctx._test_enters = enters  # type: ignore[attr-defined]
    return ctx


def _with_ctx(ctx, fn):
    token = set_current_tool_call(ctx)
    try:
        return fn()
    finally:
        reset_current_tool_call(token)


def test_rule_allow_path_still_takes_admission(tmp_path):
    ctx = _ctx()
    runtime = _FakeRuntime()
    gate = _gate(tmp_path, runtime=runtime)
    resolved, result = _with_ctx(
        ctx, lambda: PathFence(gate, action="write").write_intent("a.txt", "write"),
    )
    assert result is None
    assert resolved.endswith("a.txt")
    assert ctx._test_enters == [True]
    assert ctx._admitted is True
    assert runtime.calls == []  # 规则允许无需 runtime 判定


def test_admission_cancelled_blocks_allow_path(tmp_path):
    ctx = _ctx(allow=False)
    gate = _gate(tmp_path, runtime=_FakeRuntime())
    _, result = _with_ctx(
        ctx, lambda: PathFence(gate, action="write").write_intent("a.txt", "write"),
    )
    assert isinstance(result, ToolResult) and result.error
    assert "操作已取消" in result.output
    assert ctx._test_enters == [True]


def test_multi_gate_deferred_admission_is_explicit_and_idempotent(tmp_path):
    ctx = _ctx()
    gate = _gate(tmp_path, runtime=_FakeRuntime())
    fence = PathFence(gate, action="write", defer_admission=True)
    (tmp_path / "in.txt").write_text("x", encoding="utf-8")
    read_resolved, blocked = _with_ctx(ctx, lambda: fence.read_intent("in.txt"))
    assert blocked is None and read_resolved.endswith("in.txt")
    target, blocked = _with_ctx(
        ctx, lambda: fence.write_intent("out.txt", "output"),
    )
    assert blocked is None and target.endswith("out.txt")
    # 两个前置门通过前不占准入
    assert ctx._test_enters == []
    assert ctx._admitted is False
    assert _with_ctx(ctx, fence.enter_admission) is None
    assert ctx._test_enters == [True]
    assert _with_ctx(ctx, fence.enter_admission) is None
    assert ctx._test_enters == [True]


def test_outside_approval_goes_through_runtime_and_memo_skips_recheck(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    ctx = _ctx()
    runtime = _FakeRuntime()
    store = PermissionStore()
    gate = _gate(ws, runtime=runtime, store=store, cfg={"outside": {"write": "ask"}})
    fence = PathFence(gate, action="write")
    resolved, result = _with_ctx(
        ctx, lambda: fence.write_intent(str(outside), "write", resolved=str(outside)),
    )
    assert result is None
    assert len(runtime.calls) == 1
    assert runtime.calls[0][2] is True  # admit 参数透传
    assert ctx._test_enters == [True]
    # fs 原语复核走 memo：不再进 runtime
    assert _with_ctx(ctx, lambda: fence(str(outside))) is None
    assert len(runtime.calls) == 1


def test_pathfence_realpath_change_triggers_toctou_recheck(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "a.txt"
    state = {"drift": False}
    drift = str(tmp_path / "drift.txt")

    def fake_realpath(p, *args, **kwargs):
        if state["drift"] and str(p) == str(target):
            return drift
        return str(p)

    monkeypatch.setattr("core.security.tool_gate.os.path.realpath", fake_realpath)
    ctx = _ctx()
    runtime = _FakeRuntime()
    gate = _gate(
        ws, runtime=runtime, store=PermissionStore(),
        cfg={"outside": {"write": "ask"}},
    )
    fence = PathFence(gate, action="write", defer_admission=True)
    resolved, result = _with_ctx(ctx, lambda: fence.write_intent("a.txt", "write"))
    assert result is None and resolved == str(target)
    assert fence.enter_admission() is None

    # 授权后真实路径漂移到工作区外 → 复核交给 runtime，被拒绝
    state["drift"] = True
    runtime.result = ToolResult("Error: 目标路径已变化，已拒绝", error=True)
    try:
        _with_ctx(ctx, lambda: fence(str(target)))
        raise AssertionError("expected FenceRejected")
    except FenceRejected as exc:
        assert "目标路径已变化" in exc.result.output
    assert len(runtime.calls) == 1
    assert runtime.calls[0][0]["command"] == drift  # 按真实路径重新判定
