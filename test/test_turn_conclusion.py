# -*- coding: utf-8 -*-
"""回合结论显式化：Conclude / Await 取代从 completed 布尔值推断控制流。

P3.5 后半。要点：

- `ToolResult.conclusion` 是唯一的控制流信号；旧布尔参数 `completed` 已删除；
- `workflow_inputs` 与 autonomous 权限门仍用 `Await` 占位关闭本批；
  交互式 ask_user / 审批由协调器原地挂起，不再产生 Await；
- 结论经 `meta.conclusion` 出派发层，且**永不落盘**（不是 JSON 原生类型）。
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
    """commits 的 block meta 不能带 dataclass 实例（json.dumps 会炸）。"""
    content = [{
        "type": "tool_result",
        "tool_use_id": "tu-1",
        "content": "waiting",
        "meta": {"ask_user_completed": False, "conclusion": Await(kind="approval")},
    }]
    blocks = _extract_block_meta(content)
    assert blocks["tu-1"] == {"ask_user_completed": False}


def test_extract_block_meta_keeps_other_keys():
    content = [{
        "type": "tool_result",
        "tool_use_id": "tu-2",
        "content": "x",
        "meta": {"tool_name": "bash", "duration_ms": 12},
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


from contextlib import contextmanager
from unittest.mock import patch


@contextmanager
def _fake_coordinator(results):
    """替换回合协调器，直接返回构造好的批结果。"""
    import core.session_runner_runtime.tool_coordinator as coord_mod

    class _FakeCoordinator:
        def __init__(self, runner, tool_calls, hub=None, parallel=True):
            self.end_after_batch = False

        def execute_batch(self):
            return results

    with patch.object(coord_mod, "TurnInteractionCoordinator", _FakeCoordinator):
        yield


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
         "meta": {"conclusion": Await(kind="workflow_inputs")}},
        {"type": "tool_result", "tool_use_id": "b", "is_error": False, "meta": {}},
    ]

    with _fake_coordinator(results):
        waiting = loop._interactive_tool_batch([], _state())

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

    with _fake_coordinator([
        {"type": "tool_result", "tool_use_id": "a", "is_error": False, "meta": {}},
    ]):
        waiting = loop._interactive_tool_batch([], _state())

    assert waiting is False
    assert recorder.calls == [], "普通工具批不应发 turn/stopping"


def _state():
    from core.session_runner_runtime.loop import LoopTurnState

    return LoopTurnState()


# ─── §十三 #1：Conclude 真的结束回合 ───────────────────────────────


def _batch_loop():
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
    return Loop(runner, LoopPolicy(runner))


def test_conclude_ends_turn():
    """§十三 #1：工具批带 Conclude 时，回复合不再请求模型。"""
    from core.tools.result import Conclude

    results = [{"type": "tool_result", "tool_use_id": "a", "is_error": False,
                "meta": {"conclusion": Conclude("done")}}]
    loop = _batch_loop()
    state = _state()
    with _fake_coordinator(results):
        waiting = loop._interactive_tool_batch([], state)
    assert waiting is False
    assert state.conclude_turn is True


def test_conclude_ignored_on_tool_failure():
    """有工具失败时忽略 Conclude（对齐 deepseek「失败不能结束」）。"""
    from core.tools.result import Conclude

    results = [{"type": "tool_result", "tool_use_id": "a", "is_error": True,
                "meta": {"conclusion": Conclude("done")}}]
    loop = _batch_loop()
    state = _state()
    with _fake_coordinator(results):
        loop._interactive_tool_batch([], state)
    assert state.conclude_turn is False


def test_await_beats_conclude():
    """同批既有 Await 又有 Conclude：Await 优先（结束并等待）。"""
    from core.tools.result import Await, Conclude

    results = [
        {"type": "tool_result", "tool_use_id": "a", "is_error": False,
         "meta": {"conclusion": Conclude("done")}},
        {"type": "tool_result", "tool_use_id": "b", "is_error": False,
         "meta": {"conclusion": Await("workflow_inputs")}},
    ]
    loop = _batch_loop()
    state = _state()
    with _fake_coordinator(results):
        waiting = loop._interactive_tool_batch([], state)
    assert waiting is True
    assert state.wait_for_external is True
    assert state.conclude_turn is False
    # 载荷只留裁决生效的那一类：Await 优先时不携带同批 Conclude
    assert state.batch_conclusions == [Await("workflow_inputs")]


def test_await_survives_sibling_tool_failure():
    """「有失败忽略结论」只针对 Conclude：等用户回答不因旁边的工具报错失效。"""
    from core.tools.result import Await, Conclude

    results = [
        {"type": "tool_result", "tool_use_id": "a", "is_error": True,
         "meta": {"conclusion": Conclude("done")}},
        {"type": "tool_result", "tool_use_id": "b", "is_error": False,
         "meta": {"conclusion": Await("workflow_inputs")}},
    ]
    loop = _batch_loop()
    state = _state()
    with _fake_coordinator(results):
        waiting = loop._interactive_tool_batch([], state)
    assert waiting is True
    assert state.conclude_turn is False
    assert state.batch_conclusions == [Await("workflow_inputs")]


def test_conclude_with_sibling_failure_leaves_empty_payload():
    """有失败时 Conclude 被忽略：turn/stopping 载荷为空，不留过期结论。"""
    from core.tools.result import Conclude

    results = [
        {"type": "tool_result", "tool_use_id": "a", "is_error": True, "meta": {}},
        {"type": "tool_result", "tool_use_id": "b", "is_error": False,
         "meta": {"conclusion": Conclude("done")}},
    ]
    loop = _batch_loop()
    state = _state()
    with _fake_coordinator(results):
        loop._interactive_tool_batch([], state)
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
    """等待工作流表单等 legacy Await 占位时 outcome 是 awaiting。"""
    from unittest.mock import patch

    from core.kernel import HookBus
    from core.tools.result import Await

    seen = []
    bus = HookBus()
    bus.on("turn/end", lambda **kw: seen.append((kw.get("status"), kw.get("outcome"))))
    bus.freeze()
    runner._hook_bus = bus
    tc = MagicMock()
    tc.name = "workflow"
    tc.id = "tu1"
    tc.parse_arguments.return_value = {}
    resp = MagicMock()
    resp.get_tool_calls.return_value = [tc]
    resp.get_text.return_value = ""
    resp.content_as_dicts.return_value = [
        {"type": "tool_use", "id": "tu1", "name": "workflow", "input": {}}]
    resp.model = "m"
    with patch.object(runner.turn_context, "call_llm", return_value=resp), \
         _fake_coordinator([
             {"type": "tool_result", "tool_use_id": "tu1", "is_error": False,
              "content": "waiting",
              "meta": {"conclusion": Await("workflow_inputs"),
                        "ask_user_completed": False}}]):
        runner.run("跑个工作流")
    assert seen == [("completed", "awaiting")]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
