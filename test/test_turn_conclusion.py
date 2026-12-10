# -*- coding: utf-8 -*-
"""回合结论显式化：Conclude / Await 取代从 completed 布尔值推断控制流。

P3.5 后半。要点：

- `ToolResult.conclusion` 是唯一的控制流信号；旧布尔参数 `completed` 已删除；
- `ask_user` 给 `Await(kind="ask_user")`，权限门给 `Await(kind="approval")`
  （两者都挂起回合，但恢复方式不同）；
- 结论经 `_meta.conclusion` 出派发层，且**永不落盘**（不是 JSON 原生类型）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.session import _MEMORY_ONLY_META, _extract_block_meta
from core.tools.result import Await, Conclude, ToolResult

# ─── 结论类型 ───────────────────────────────────────────────────────


def test_default_result_has_no_conclusion():
    assert ToolResult("ok").conclusion is None


def test_no_completed_parameter():
    """``completed`` 已彻底删除；带它构造必须报错，不能悄悄退回兼容层。"""
    import pytest

    with pytest.raises(TypeError):
        ToolResult("x", completed=False)


def test_conclude_is_distinct_from_await():
    assert isinstance(Conclude("done"), Conclude)
    assert not isinstance(Conclude("done"), Await)
    assert Conclude("a") != Conclude("b")


# ─── 工具层产生正确 kinds ──────────────────────────────────────────


def test_ask_user_produces_ask_user_kind():
    from core.tools.ask_user import AskUserTool

    result = AskUserTool().execute(questions=[{
        "question": "继续吗", "header": "确认",
        "options": [{"label": "是", "description": ""}],
    }])
    assert result.conclusion == Await(kind="ask_user")


def test_permission_gate_produces_approval_kind(tmp_path):
    import os
    import tempfile
    from pathlib import Path

    iso = Path(tempfile.mkdtemp())
    old = {k: os.environ.get(k) for k in ("TMP", "TEMP")}
    os.environ["TMP"] = os.environ["TEMP"] = str(iso)
    try:
        from core.permission_settings import PermissionConfig
        from core.security.permission_policy import PermissionResolver
        from core.tools.permission import PermissionStore
        from core.tools.write import WriteTool

        outside = tmp_path.parent / f"out-{tmp_path.name}" / "x.txt"
        store = PermissionStore()
        policy = PermissionResolver(
            PermissionConfig(), None, store,
            workspace_root=str(tmp_path), cwd=str(tmp_path),
        )
        result = WriteTool(
            cwd=str(tmp_path), permission_policy=policy, permission_store=store,
        ).execute(file_path=str(outside), content="x")
        assert result.conclusion == Await(kind="approval")
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ─── 落盘隔离 ──────────────────────────────────────────────────────


def test_conclusion_is_memory_only():
    assert "conclusion" in _MEMORY_ONLY_META


def test_extract_block_meta_drops_conclusion():
    """commits 的 block _meta 不能带 dataclass 实例（json.dumps 会炸）。"""
    content = [{
        "type": "tool_result",
        "tool_use_id": "tu-1",
        "content": "waiting",
        "_meta": {"ask_user_completed": False, "conclusion": Await(kind="approval")},
    }]
    blocks = _extract_block_meta(content)
    assert blocks["tu-1"] == {"ask_user_completed": False}


def test_extract_block_meta_keeps_other_keys():
    content = [{
        "type": "tool_result",
        "tool_use_id": "tu-2",
        "content": "x",
        "_meta": {"tool_name": "bash", "duration_ms": 12},
    }]
    assert _extract_block_meta(content)["tu-2"] == {
        "tool_name": "bash", "duration_ms": 12,
    }


# ─── 批后 turn/stopping ────────────────────────────────────────────


class _Recorder:
    """记录 turn/stopping 是否被触发、载荷里有没有结论。"""

    def __init__(self):
        self.calls = []

    def __call__(self, **payload):
        self.calls.append(payload)


def test_batch_emits_turn_stopping_with_conclusions():
    from core.kernel import HookBus
    from core.session_runner_runtime.loop import Loop, LoopPolicy

    recorder = _Recorder()
    bus = HookBus()
    bus.on("turn/stopping", recorder)
    bus.freeze()

    runner = SimpleNamespace(
        _hook_bus=bus,
        role="master",
        _turn_iterations=3,
        config=SimpleNamespace(system=SimpleNamespace(parallel_tools=False)),
        role_cfg=SimpleNamespace(approval=False),
        _save_progress=lambda *a, **kw: None,
        _stopped=False,
        messages=[],
        session=SimpleNamespace(flush=lambda: None),
        add_message=lambda *a, **kw: None,
        _sync_to_session=lambda: None,
    )
    loop = Loop(runner, LoopPolicy(runner))

    # 直接构造批结果（跳过真实工具执行）：一条 Await + 一条普通结果
    results = [
        {"type": "tool_result", "tool_use_id": "a", "is_error": False,
         "_meta": {"conclusion": Await(kind="ask_user")}},
        {"type": "tool_result", "tool_use_id": "b", "is_error": False, "_meta": {}},
    ]

    import core.session_runner_runtime.loop as loop_mod

    original = loop_mod.execute_tool_calls
    loop_mod.execute_tool_calls = lambda *a, **kw: results
    try:
        loop._resolve_permission_results = lambda *a, **kw: None
        loop._emit_resolved_permission_result = lambda *a, **kw: None
        waiting = loop._interactive_tool_batch([], _state())
    finally:
        loop_mod.execute_tool_calls = original

    assert waiting is True
    assert len(recorder.calls) == 1
    assert recorder.calls[0]["conclusions"] == [Await(kind="ask_user")]


def test_batch_without_conclusions_does_not_emit():
    """普通工具批不结束回合，不发 turn/stopping（否则同一回合触发两次）。"""
    from core.kernel import HookBus
    from core.session_runner_runtime.loop import Loop, LoopPolicy

    recorder = _Recorder()
    bus = HookBus()
    bus.on("turn/stopping", recorder)
    bus.freeze()

    runner = SimpleNamespace(
        _hook_bus=bus, role="master", _turn_iterations=1,
        config=SimpleNamespace(system=SimpleNamespace(parallel_tools=False)),
        role_cfg=SimpleNamespace(approval=False),
        _save_progress=lambda *a, **kw: None,
        _stopped=False, messages=[], session=SimpleNamespace(flush=lambda: None),
        add_message=lambda *a, **kw: None, _sync_to_session=lambda: None,
    )
    loop = Loop(runner, LoopPolicy(runner))

    import core.session_runner_runtime.loop as loop_mod

    original = loop_mod.execute_tool_calls
    loop_mod.execute_tool_calls = lambda *a, **kw: [
        {"type": "tool_result", "tool_use_id": "a", "is_error": False, "_meta": {}},
    ]
    try:
        loop._resolve_permission_results = lambda *a, **kw: None
        loop._emit_resolved_permission_result = lambda *a, **kw: None
        waiting = loop._interactive_tool_batch([], _state())
    finally:
        loop_mod.execute_tool_calls = original

    assert waiting is False
    assert recorder.calls == [], "普通工具批不应发 turn/stopping"


def _state():
    from core.session_runner_runtime.loop import LoopTurnState

    return LoopTurnState()


def test_permission_placeholder_does_not_suppress_card_synthesis():
    """回归：审批占位带的 Await(approval) 必须在解析时被消费掉。

    否则批循环把它当「模型自发占位」置 external_already，合成审批卡被短路，
    verdict=ask 的越界操作永远不会弹卡（回合静默结束）。
    """
    from core.session_runner_runtime.loop import Loop, LoopPolicy
    from core.tools.permission import META_KEY

    synthesized = []
    runner = SimpleNamespace(
        _hook_bus=None,
        role="master",
        _turn_iterations=1,
        config=SimpleNamespace(system=SimpleNamespace(parallel_tools=False)),
        # has_channel=True：verdict=ask 且有通道时必须能合成卡
        role_cfg=SimpleNamespace(approval=True),
        _save_progress=lambda *a, **kw: None,
        _stopped=False,
        messages=[],
        session=SimpleNamespace(flush=lambda: None),
        add_message=lambda *a, **kw: None,
        _sync_to_session=lambda: None,
        _handle_permission_required=lambda p: synthesized.append(p),
    )
    loop = Loop(runner, LoopPolicy(runner))

    permission = {
        "decision_id": "d1", "tool": "write", "kind": "path:write",
        "command": "C:/outside/a.txt", "verdict": "ask", "reason": "越界写入",
    }
    results = [{
        "type": "tool_result", "tool_use_id": "tu-1", "is_error": False,
        "content": "placeholder",
        "_meta": {META_KEY: dict(permission), "ask_user_completed": False,
                  "conclusion": Await(kind="approval")},
    }]

    import core.session_runner_runtime.loop as loop_mod

    original = loop_mod.execute_tool_calls
    loop_mod.execute_tool_calls = lambda *a, **kw: results
    try:
        loop._emit_resolved_permission_result = lambda *a, **kw: None
        state = _state()
        waiting = loop._interactive_tool_batch([], state)
    finally:
        loop_mod.execute_tool_calls = original

    assert synthesized, "verdict=ask 的权限占位必须合成审批卡"
    assert waiting is True
    assert "conclusion" not in results[0]["_meta"], "审批占位的 conclusion 应已消费"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
