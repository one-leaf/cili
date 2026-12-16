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
from unittest.mock import MagicMock

import pytest

from core.session.session_format import MEMORY_ONLY_META as _MEMORY_ONLY_META
from core.session.session_format import extract_block_meta as _extract_block_meta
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
        from core.approval.permission_settings import PermissionConfig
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


def test_batch_only_adjudicates_and_does_not_emit():
    """批内只裁决；turn/stopping 由 loop 层在 step/end 之后统一发（§十三 #2）。"""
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
    # 批内只裁决、不发钩子；turn/stopping 由 loop 层在 step/end 之后统一发（§十三 #2）
    assert recorder.calls == []


def test_close_step_fires_stopping_with_batch_conclusions(runner):
    """回合关闭时 loop 层的 _close_step 用批结论发 turn/stopping。"""
    from core.kernel import HookBus
    from core.session_runner_runtime.loop import Loop, LoopPolicy

    recorder = _Recorder()
    bus = HookBus()
    bus.on("turn/stopping", recorder)
    bus.freeze()
    runner._hook_bus = bus
    loop = Loop(runner, LoopPolicy(runner))
    state = _state()
    state.batch_conclusions = [Await(kind="ask_user")]
    loop._close_step(3, state, had_tools=True)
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


# ─── §十三 #1：Conclude 真的结束回合 ───────────────────────────────


def _batch_loop(results):
    from core.kernel import HookBus
    from core.session_runner_runtime.loop import Loop, LoopPolicy

    bus = HookBus()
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
    loop_mod.execute_tool_calls = lambda *a, **kw: results
    loop._resolve_permission_results = lambda *a, **kw: None
    loop._emit_resolved_permission_result = lambda *a, **kw: None
    return loop, original, loop_mod


def test_conclude_ends_turn():
    """§十三 #1：工具批带 Conclude 时，回复合不再请求模型。"""
    from core.tools.result import Conclude

    results = [{"type": "tool_result", "tool_use_id": "a", "is_error": False,
                "_meta": {"conclusion": Conclude("done")}}]
    loop, original, loop_mod = _batch_loop(results)
    state = _state()
    try:
        waiting = loop._interactive_tool_batch([], state)
    finally:
        loop_mod.execute_tool_calls = original
    assert waiting is False
    assert state.conclude_turn is True


def test_conclude_ignored_on_tool_failure():
    """有工具失败时忽略 Conclude（对齐 deepseek「失败不能结束」）。"""
    from core.tools.result import Conclude

    results = [{"type": "tool_result", "tool_use_id": "a", "is_error": True,
                "_meta": {"conclusion": Conclude("done")}}]
    loop, original, loop_mod = _batch_loop(results)
    state = _state()
    try:
        loop._interactive_tool_batch([], state)
    finally:
        loop_mod.execute_tool_calls = original
    assert state.conclude_turn is False


def test_await_beats_conclude():
    """同批既有 Await 又有 Conclude：Await 优先（结束并等待）。"""
    from core.tools.result import Await, Conclude

    results = [
        {"type": "tool_result", "tool_use_id": "a", "is_error": False,
         "_meta": {"conclusion": Conclude("done")}},
        {"type": "tool_result", "tool_use_id": "b", "is_error": False,
         "_meta": {"conclusion": Await("ask_user")}},
    ]
    loop, original, loop_mod = _batch_loop(results)
    state = _state()
    try:
        waiting = loop._interactive_tool_batch([], state)
    finally:
        loop_mod.execute_tool_calls = original
    assert waiting is True
    assert state.wait_for_external is True
    assert state.conclude_turn is False
    # 载荷只留裁决生效的那一类：Await 优先时不携带同批 Conclude
    assert state.batch_conclusions == [Await("ask_user")]


def test_await_survives_sibling_tool_failure():
    """「有失败忽略结论」只针对 Conclude：等用户回答不因旁边的工具报错失效。"""
    from core.tools.result import Await, Conclude

    results = [
        {"type": "tool_result", "tool_use_id": "a", "is_error": True,
         "_meta": {"conclusion": Conclude("done")}},
        {"type": "tool_result", "tool_use_id": "b", "is_error": False,
         "_meta": {"conclusion": Await("approval")}},
    ]
    loop, original, loop_mod = _batch_loop(results)
    state = _state()
    try:
        waiting = loop._interactive_tool_batch([], state)
    finally:
        loop_mod.execute_tool_calls = original
    assert waiting is True
    assert state.conclude_turn is False
    assert state.batch_conclusions == [Await("approval")]


def test_conclude_with_sibling_failure_leaves_empty_payload():
    """有失败时 Conclude 被忽略：turn/stopping 载荷为空，不留过期结论。"""
    from core.tools.result import Conclude

    results = [
        {"type": "tool_result", "tool_use_id": "a", "is_error": True, "_meta": {}},
        {"type": "tool_result", "tool_use_id": "b", "is_error": False,
         "_meta": {"conclusion": Conclude("done")}},
    ]
    loop, original, loop_mod = _batch_loop(results)
    state = _state()
    try:
        loop._interactive_tool_batch([], state)
    finally:
        loop_mod.execute_tool_calls = original
    assert state.conclude_turn is False
    assert state.batch_conclusions == []


# ─── §十三 #2/#3：turn/stopping 时机与载荷 ─────────────────────────


def test_turn_stopping_payload_shape_is_uniform(runner):
    """两个分发点的载荷同形：严格签名 (state, n, conclusions, **kw) 都能接收。

    T4.4 起多一个 ``stop`` 数据通道（TurnStop），监听器一律用 ``**kw`` 接，
    否则新增字段会让旧签名在分发时抛 TypeError 并被静默跳过。
    """
    from unittest.mock import patch

    from core.kernel import HookBus

    seen = []

    def strict(state, n, conclusions, **kw):
        seen.append(len(conclusions))

    bus = HookBus()
    bus.on("turn/stopping", strict)
    bus.freeze()
    runner._hook_bus = bus
    resp = MagicMock()
    resp.get_tool_calls.return_value = []
    resp.get_text.return_value = "ok"
    resp.content_as_dicts.return_value = [{"type": "text", "text": "ok"}]
    resp.model = "m"
    with patch.object(runner.turn_context, "call_llm", return_value=resp):
        runner.run("hi")          # 无工具调用分支的 turn/stopping
    assert seen == [0]            # 严格签名不崩，且 conclusions 为空列表


def test_turn_stopping_not_fired_when_queue_continues(runner):
    """§十三 #2：排队消息让回合继续时，不发「即将关闭」。"""
    from unittest.mock import patch

    from core.kernel import HookBus

    seen = []
    bus = HookBus()
    bus.on("turn/stopping", lambda **kw: seen.append(1))
    bus.freeze()
    runner._hook_bus = bus
    resp = MagicMock()
    resp.get_tool_calls.return_value = []
    resp.get_text.return_value = "ok"
    resp.content_as_dicts.return_value = [{"type": "text", "text": "ok"}]
    resp.model = "m"
    # 第一次投递了排队消息（continue），第二次没有（正常结束）
    with patch.object(runner.turn_context, "call_llm", return_value=resp), \
         patch("core.runtime.providers.user_queue.drain", side_effect=[1, 0]):
        runner.run("hi")
    assert seen == [1], "只有真正关闭的那一次才发 turn/stopping"


# ─── §十三 #4/#5：turn/end 的异常路径与 outcome ────────────────────


def test_turn_end_fires_on_interactive_exception(runner):
    from unittest.mock import patch

    from core.kernel import HookBus

    seen = []
    bus = HookBus()
    bus.on("turn/end", lambda **kw: seen.append(kw.get("status")))
    bus.freeze()
    runner._hook_bus = bus
    with patch.object(runner.turn_context, "call_llm", side_effect=RuntimeError("boom")):
        with pytest.raises(Exception):
            runner.run("hi")
    assert seen == ["error"]


def test_turn_end_outcome_awaiting(runner):
    """等待 ask_user 时 outcome 是 awaiting，status 仍是落盘词表内的 completed。"""
    from unittest.mock import patch

    from core.kernel import HookBus
    from core.tools.result import Await

    seen = []
    bus = HookBus()
    bus.on("turn/end", lambda **kw: seen.append((kw.get("status"), kw.get("outcome"))))
    bus.freeze()
    runner._hook_bus = bus
    tc = MagicMock()
    tc.name = "ask_user"
    tc.id = "tu1"
    tc.parse_arguments.return_value = {}
    resp = MagicMock()
    resp.get_tool_calls.return_value = [tc]
    resp.get_text.return_value = ""
    resp.content_as_dicts.return_value = [
        {"type": "tool_use", "id": "tu1", "name": "ask_user", "input": {}}]
    resp.model = "m"
    import core.session_runner_runtime.loop as lm
    with patch.object(runner.turn_context, "call_llm", return_value=resp), \
         patch.object(lm, "execute_tool_calls", return_value=[
             {"type": "tool_result", "tool_use_id": "tu1", "is_error": False,
              "content": "waiting",
              "_meta": {"conclusion": Await("ask_user"), "ask_user_completed": False}}]):
        runner.run("问个问题")
    assert seen == [("completed", "awaiting")]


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
