# -*- coding: utf-8 -*-
"""回合结论显式化：Conclude / Await 取代从 completed 布尔值推断控制流。

P3.5 后半。要点：

- `ToolResult.conclusion` 是控制流信号，`completed` 只作兼容输入；
- `completed=False` 映射成 `Await(kind="approval")`，`ask_user` 显式给
  `Await(kind="ask_user")`（两者都挂起回合，但恢复方式不同）；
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


def test_completed_false_maps_to_await_approval():
    result = ToolResult("placeholder", completed=False)
    assert result.conclusion == Await(kind="approval")
    assert result.completed is False   # 兼容字段保留


def test_completed_true_does_not_produce_conclusion():
    assert ToolResult("done", completed=True).conclusion is None


def test_explicit_conclusion_wins_over_completed():
    result = ToolResult("x", completed=False, conclusion=Await(kind="ask_user"))
    assert result.conclusion.kind == "ask_user"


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
    assert result.completed is False   # 兼容字段仍在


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


def test_batch_without_conclusions_still_emits():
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
    assert recorder.calls[0]["conclusions"] == []


def _state():
    from core.session_runner_runtime.loop import LoopTurnState

    return LoopTurnState()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
