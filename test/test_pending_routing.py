"""新流程 pending 路由 / 协调器 + 执行器集成 / IM 文本答案映射测试。"""

from __future__ import annotations

import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from core.config import AgentConfig, Config, ModelSpec, ProviderConfig, SystemConfig
from core.llm.types import ToolCallBlock
from core.pending import PendingHub
from core.session.session_runner import SessionRunner
from core.turn.pending_dispatch import PendingRequestError, build_pending_resolution
from core.pending.model import KIND_APPROVAL, KIND_QUESTION


QUESTIONS = [{
    "question": "选择方式？",
    "header": "方式",
    "options": [
        {"label": "A", "description": "方式 A"},
        {"label": "B", "description": "方式 B"},
    ],
}]


def _offline_config():
    return Config(
        providers={"test": ProviderConfig(
            protocol="anthropic",
            api_key="test-key",
            base_url="http://localhost:9999",
            models={"test": ModelSpec(name="test-model", max_output_tokens=4096, max_context_tokens=256000)},
        )},
        agents={"master": AgentConfig(model="test/test")},
        system=SystemConfig(),
    )


@pytest.fixture
def runner(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    r = SessionRunner(_offline_config(), role="master", cwd=str(ws), workspace_uuid="ws-pending")
    r._turn_interface = "web"
    r.current_turn_id = "turn1"
    r._running = True
    yield r
    try:
        r.cleanup()
    finally:
        shutil.rmtree(Path(ws) / ".cili", ignore_errors=True)


def _tc(name, tid, args):
    return ToolCallBlock(id=tid, name=name, arguments=json.dumps(args, ensure_ascii=False))


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_coordinator_executor_ask_user_suspends_and_resumes(runner):
    from core.session_runner_runtime.tool_coordinator import TurnInteractionCoordinator
    from core.turn.pending_dispatch import resolve_request_via_hub

    hub = runner.pending_hub
    calls = [_tc("ask_user", "tu1", {"questions": QUESTIONS})]
    coord = TurnInteractionCoordinator(runner, calls, hub=hub)
    runner._active_tool_coordinator = coord
    out = {}

    def _run():
        out["results"] = coord.execute_batch()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait(lambda: hub.has_pending())
    rid = hub.head_request_id()
    # 批前输出文件不应提前创建（ask_user placeholder_output，也不写外部结果）
    assert not (Path(runner.session_dir) / "tool-results" / "tu1.txt").exists()
    resolve_request_via_hub(hub, rid, text="B")
    th.join(timeout=5)
    assert not th.is_alive()
    res = out["results"][0]
    assert res["tool_use_id"] == "tu1"
    assert res["is_error"] is False
    assert "B" in res["content"]
    assert "选择方式？" in res["content"]
    assert res["meta"].get("outcome") == "answered"
    assert res["meta"].get("ask_user_completed") is None
    assert "conclusion" not in res["meta"]


def test_two_questions_fifo_and_resolution_order(runner):
    from core.session_runner_runtime.tool_coordinator import TurnInteractionCoordinator
    from core.turn.pending_dispatch import resolve_request_via_hub

    hub = runner.pending_hub
    calls = [
        _tc("ask_user", "tu1", {"questions": QUESTIONS}),
        _tc("ask_user", "tu2", {"questions": QUESTIONS}),
    ]
    coord = TurnInteractionCoordinator(runner, calls, hub=hub)
    runner._active_tool_coordinator = coord
    out = {}

    def _run():
        out["results"] = coord.execute_batch()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait(lambda: hub.snapshot()["total"] == 2)
    snap = hub.snapshot()
    assert snap["total"] == 2
    # 严格 FIFO：队首按 call_index 排序，与线程调度顺序无关
    head = snap["pending"][0]
    assert head["tool_use_id"] == "tu1"
    assert snap["head_request_id"] == head["request_id"]

    resolve_request_via_hub(hub, head["request_id"], text="A")
    assert _wait(lambda: hub.snapshot()["total"] == 1)
    snap2 = hub.snapshot()
    assert snap2["pending"][0]["tool_use_id"] == "tu2"
    resolve_request_via_hub(hub, snap2["head_request_id"], answers=[{"id": 0, "selected": ["B"]}])
    th.join(timeout=5)
    assert not th.is_alive()
    assert "A" in out["results"][0]["content"]
    assert "B" in out["results"][1]["content"]
    assert hub.has_pending() is False


def test_stop_wakes_suspended_ask_user(runner):
    from core.session_runner_runtime.tool_coordinator import TurnInteractionCoordinator

    hub = runner.pending_hub
    coord = TurnInteractionCoordinator(
        runner, [_tc("ask_user", "tu1", {"questions": QUESTIONS})], hub=hub,
    )
    runner._active_tool_coordinator = coord
    out = {}

    def _run():
        out["results"] = coord.execute_batch()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait(lambda: hub.has_pending())
    runner.stop()
    th.join(timeout=5)
    assert not th.is_alive()
    res = out["results"][0]
    assert res["is_error"] is True
    assert hub.has_pending() is False


def test_pending_dispatch_validation():
    res = build_pending_resolution(KIND_QUESTION, text="hello")
    assert res.outcome == "answered" and res.text == "hello"
    with pytest.raises(PendingRequestError):
        build_pending_resolution(KIND_QUESTION, answers=[], decision="approve")
    with pytest.raises(PendingRequestError):
        build_pending_resolution(KIND_QUESTION)
    appr = build_pending_resolution(KIND_APPROVAL, decision="remember")
    assert appr.outcome == "remembered"
    with pytest.raises(PendingRequestError):
        build_pending_resolution(KIND_APPROVAL, decision="nope")


def test_im_live_pending_answer_maps_choice_and_wakes_tool(runner):
    from core.interfaces.common.ask_user import try_resolve_live_pending
    from core.tools.call_context import (
        ToolCallContext, reset_current_tool_call, set_current_tool_call,
    )
    from core.tools import get_tool_by_name

    hub = runner.pending_hub
    tool = get_tool_by_name(runner.tools, "ask_user")
    ctx = ToolCallContext(
        session_key=hub.session_key, turn_id="turn1", call_index=0,
        tool_use_id="tu-im", tool_name="ask_user", interface="qq",
        pending_hub=hub,
    )
    out = {}

    def _run():
        token = set_current_tool_call(ctx)
        try:
            out["res"] = tool.execute(questions=QUESTIONS)
        finally:
            reset_current_tool_call(token)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait(hub.has_pending)
    consumed = try_resolve_live_pending(runner, "1")
    assert consumed is True
    th.join(timeout=3)
    assert not th.is_alive()
    assert "A" in out["res"].output
    # 没有 live pending 时返回 False
    assert try_resolve_live_pending(runner, "1") is False
