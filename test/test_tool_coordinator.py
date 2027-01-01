"""TurnInteractionCoordinator：两阶段调度 / 组屏障 / finish_call / 取消 / 诊断。"""

from __future__ import annotations

import threading
import time

from core.llm.types import ToolCallBlock
from core.session_runner_runtime.tool_coordinator import TurnInteractionCoordinator
from core.tools.call_context import current_tool_call


class _Tool:
    def __init__(self, name, *, concurrency_safe=False, permission_gated=False,
                 suspends_before_execution=False):
        self.name = name
        self.concurrency_safe = concurrency_safe
        self.permission_gated = permission_gated
        self.suspends_before_execution = suspends_before_execution
        self.approval_runtime = None
        self.interaction_runtime = None


def _tc(name, tid):
    return ToolCallBlock(id=tid, name=name, arguments="{}")


def _runner(tools):
    return type("R", (), {"tools": tools, "_stopped": False})()


def _result(name, tid, content="ok", error=False):
    return {
        "type": "tool_result",
        "tool_use_id": tid,
        "content": content,
        "is_error": error,
        "meta": {"tool_name": name},
    }


def test_safe_group_runs_in_parallel_and_later_groups_wait():
    tools = [_Tool("a", concurrency_safe=True), _Tool("b", concurrency_safe=True), _Tool("c")]
    entered = []
    lock = threading.Lock()
    both_started = threading.Barrier(2, timeout=3)
    events = []

    def execute(name, args, tid):
        ctx = current_tool_call()
        assert ctx is not None
        if not ctx.enter_group():
            return _result(name, tid, "cancelled", True)
        with lock:
            events.append(("start", name))
        if name in ("a", "b"):
            both_started.wait()  # 证明同组并行
            if name == "a":
                time.sleep(0.05)
        with lock:
            events.append(("end", name))
        return _result(name, tid)

    coord = TurnInteractionCoordinator(
        _runner(tools), [_tc("a", "t1"), _tc("b", "t2"), _tc("c", "t3")], execute_fn=execute
    )
    results = coord.execute_batch()
    assert [r["tool_use_id"] for r in results] == ["t1", "t2", "t3"]
    c_start = events.index(("start", "c"))
    assert events.index(("end", "a")) < c_start
    assert events.index(("end", "b")) < c_start


def test_denied_or_raising_call_still_advances_next_group():
    tools = [_Tool("a"), _Tool("b")]

    def execute(name, args, tid):
        ctx = current_tool_call()
        ctx.enter_group()
        if name == "a":
            return _result(name, tid, "denied", True)
        if name == "b":
            # 第二组也能执行（第一组拒绝 / 异常不能卡死）
            return _result(name, tid, "ok")
        return _result(name, tid)

    coord = TurnInteractionCoordinator(
        _runner(tools), [_tc("a", "t1"), _tc("b", "t2")], execute_fn=execute
    )
    results = coord.execute_batch()
    assert results[0]["is_error"] is True
    assert results[1]["content"] == "ok"

    # 工具抛异常时也必须 finish_call 推进后组
    tools2 = [_Tool("a"), _Tool("b")]

    def execute2(name, args, tid):
        if name == "a":
            raise RuntimeError("boom")
        current_tool_call().enter_group()
        return _result(name, tid, "ok2")

    coord2 = TurnInteractionCoordinator(
        _runner(tools2), [_tc("a", "t1"), _tc("b", "t2")], execute_fn=execute2
    )
    results2 = coord2.execute_batch()
    assert results2[0]["is_error"] is True
    assert results2[1]["content"] == "ok2"


def test_suspends_tool_does_not_need_admission_and_later_group_waits_for_return():
    tools = [_Tool("ask_user", suspends_before_execution=True), _Tool("b")]
    answer = threading.Event()
    events = []

    def execute(name, args, tid):
        ctx = current_tool_call()
        if name == "ask_user":
            # 不调用 enter_group（suspends 无准入）
            time.sleep(0.05)
            answer.set()
            return _result(name, tid, "answered")
        ctx.enter_group()
        assert answer.is_set()
        events.append("b-ran")
        return _result(name, tid, "ok")

    coord = TurnInteractionCoordinator(
        _runner(tools), [_tc("ask_user", "t1"), _tc("b", "t2")], execute_fn=execute
    )
    results = coord.execute_batch()
    assert results[0]["content"] == "answered"
    assert events == ["b-ran"]


def test_stop_before_admission_skips_tool_and_reports_diagnostics():
    tools = [_Tool("a"), _Tool("b")]
    started = threading.Event()
    release = threading.Event()
    calls = []

    def execute(name, args, tid):
        calls.append(name)
        ctx = current_tool_call()
        if name == "a":
            ctx.enter_group()
            started.set()
            release.wait(2)
            return _result(name, tid, "done-a")
        return _result(name, tid, "done-b")

    coord = TurnInteractionCoordinator(
        _runner(tools), [_tc("a", "t1"), _tc("b", "t2")], execute_fn=execute
    )
    out = {}

    def run():
        out["results"] = coord.execute_batch()

    th = threading.Thread(target=run, daemon=True)
    th.start()
    assert started.wait(2)
    # 诊断能看到 a 在等 / 运行、b 等待准入（或尚未进入）
    diag = coord.diagnostics()
    assert diag["session_key"] == ""
    assert len(diag["calls"]) == 2
    coord.request_stop()
    release.set()
    th.join(timeout=3)
    assert not th.is_alive()
    # b 在停止后不会真正执行（worker 入口 cancelled 检查 / enter_group false）
    assert calls.count("b") <= 1
    assert out["results"][0]["is_error"] is False


def test_executor_new_path_admission_and_finish(monkeypatch):
    from core.session_runner_runtime.executor import TurnExecutor
    from core.output_sink import OutputSink
    from core.tools.call_context import ToolCallContext, set_current_tool_call, reset_current_tool_call

    class T(_Tool):
        streams_output = False
        placeholder_output = False

    tool = T("write")
    ex = TurnExecutor.__new__(TurnExecutor)
    ex.runner = type("R", (), {"tools": [tool], "sink": OutputSink(), "_stopped": False,
                                "session_dir": None, "cwd": "."})()
    ex.ctx = type("C", (), {"is_stopped": False, "session_dir": None})()
    ex._announce_lock = threading.Lock()
    ex._announced_tool_ids = set()
    seen = []

    def fake_impl(name, t, data, tid, *, prepared=None):
        seen.append(("impl", current_tool_call()._admitted))
        return _result(name, tid, "ok")

    ex._execute_tool_impl = fake_impl

    entered = []
    finished = []
    ctx = ToolCallContext(
        tool_name="write", tool_use_id="t1", permission_gated=True,
        _enter_group=lambda: entered.append("enter") or True,
        _finish_call=lambda: finished.append("finish"),
    )
    # 无 approval_runtime 时 executor 不能因为 permission_gated 就不取准入
    token = set_current_tool_call(ctx)
    try:
        res = ex._execute_tool_new("write", tool, {}, "t1", ctx)
    finally:
        reset_current_tool_call(token)
    assert res["content"] == "ok"
    assert entered == ["enter"]
    assert finished == ["finish"]
    assert seen and seen[0][1] is True

    # 准入失败 → 不调用 impl，但仍 finish
    seen.clear()
    finished.clear()
    ctx2 = ToolCallContext(
        tool_name="write", tool_use_id="t2",
        _enter_group=lambda: False,
        _finish_call=lambda: finished.append("finish"),
    )
    token = set_current_tool_call(ctx2)
    try:
        res2 = ex._execute_tool_new("write", tool, {}, "t2", ctx2)
    finally:
        reset_current_tool_call(token)
    assert res2["is_error"] is True and "取消" in res2["content"]
    assert seen == []
    assert finished == ["finish"]


def test_stream_output_file_created_only_after_admission(tmp_path):
    from core.session_runner_runtime.executor import TurnExecutor
    from core.output_sink import OutputSink
    from core.tools.call_context import ToolCallContext, set_current_tool_call, reset_current_tool_call

    class T(_Tool):
        streams_output = True
        placeholder_output = False

    tool = T("bash")
    tool._output_file = None
    tool._on_output = None
    from core.tools.call_context import current_tool_call as _ctc
    # 模拟 Tool.output_file 属性（T 是轻量替身，不继承 Tool）
    ex = TurnExecutor.__new__(TurnExecutor)
    ex.runner = type("R", (), {"tools": [tool], "sink": OutputSink(), "_stopped": False,
                                "session_dir": tmp_path, "cwd": "."})()
    ex.ctx = type("C", (), {"is_stopped": False, "session_dir": tmp_path})()
    ex._announce_lock = threading.Lock()
    ex._announced_tool_ids = set()
    ex._execute_tool_impl = lambda *a, **k: _result("bash", "t1", "ok")

    ctx = ToolCallContext(
        tool_name="bash", tool_use_id="t1",
        _enter_group=lambda: True, _finish_call=lambda: None,
    )
    token = set_current_tool_call(ctx)
    try:
        fname, outdir = ex._prepare_call_output("bash", tool, "t1", ctx)
        # 只登记输出，不提前创建文件
        assert ctx.output_file and not (outdir / fname).exists()
        ex._execute_tool_new("bash", tool, {}, "t1", ctx)
    finally:
        reset_current_tool_call(token)
    assert (outdir / fname).exists()


def test_parallel_false_runs_concurrency_safe_tools_sequentially():
    tools = [_Tool("a", concurrency_safe=True), _Tool("b", concurrency_safe=True)]
    events = []

    def execute(name, args, tid):
        ctx = current_tool_call()
        ctx.enter_group()
        events.append(("start", name))
        time.sleep(0.05)
        events.append(("end", name))
        return _result(name, tid)

    coord = TurnInteractionCoordinator(
        _runner(tools), [_tc("a", "t1"), _tc("b", "t2")],
        parallel=False, execute_fn=execute,
    )
    coord.execute_batch()
    assert events == [
        ("start", "a"), ("end", "a"),
        ("start", "b"), ("end", "b"),
    ]


def test_has_executing_tools_reflects_running_tool_state():
    tools = [_Tool("a"), _Tool("b")]
    started = threading.Event()
    release = threading.Event()

    def execute(name, args, tid):
        ctx = current_tool_call()
        if name == "a":
            ctx.enter_group()
            started.set()
            release.wait(2)
            return _result(name, tid)
        return _result(name, tid)

    coord = TurnInteractionCoordinator(
        _runner(tools), [_tc("a", "t1"), _tc("b", "t2")], execute_fn=execute,
    )
    th = threading.Thread(target=coord.execute_batch, daemon=True)
    th.start()
    assert started.wait(2)
    assert coord.has_executing_tools() is True
    release.set()
    th.join(timeout=3)
    assert coord.has_executing_tools() is False
