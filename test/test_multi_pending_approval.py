"""多待审批：同回合并发登记、FIFO 卡片、批准一次执行、拒绝只影响自身且后组继续。"""

from __future__ import annotations

import json
import threading
import time

from core.approval.approval_cards import DENY_TEXT
from core.approval.approval_runtime import PermissionRuntime
from core.approval.permission_settings import PermissionConfig
from core.llm.types import ToolCallBlock
from core.pending import PendingHub, PendingResolution
from core.security.path_target import OP_WRITE, PathTarget
from core.security.permission_policy import PermissionResolver
from core.security.permission_state import PermissionStore
from core.security.tool_gate import ToolGate
from core.session_runner_runtime.tool_coordinator import TurnInteractionCoordinator


class _GatedTool:
    def __init__(self, name, runtime):
        self.name = name
        self.concurrency_safe = False
        self.permission_gated = True
        self.suspends_before_execution = False
        self.approval_runtime = runtime
        self.interaction_runtime = None


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _setup(tmp_path, names=("write_a", "write_b")):
    ws = tmp_path / "ws"
    ws.mkdir()
    hub = PendingHub("ws:s")
    store = PermissionStore()
    cfg = PermissionConfig.from_dict({"outside": {"write": "ask"}})
    resolver = PermissionResolver(cfg, None, store, workspace_root=str(ws), cwd=str(ws))
    runtime = PermissionRuntime(
        store=store, rules=None, judge=None, resolver=resolver,
        permission_cfg=cfg, session_dir=tmp_path, session_key="ws:s",
        interface="web",
    )
    tools = [_GatedTool(name, runtime) for name in names]
    runner = type("R", (), {
        "tools": tools,
        "_stopped": False,
        "pending_session_key": "ws:s",
        "_turn_interface": "web",
        "current_turn_id": "turn1",
    })()
    gates = {
        name: ToolGate(
            tool=name, cwd=str(ws), store=store, rules=None,
            resolver=resolver, approval_runtime=runtime,
        )
        for name in names
    }
    targets = {
        name: str(tmp_path / f"{name}.txt") for name in names
    }
    executed: list[str] = []

    def execute_fn(name, args, tid):
        result = gates[name].path([
            PathTarget(OP_WRITE, targets[name], "write", resolved=targets[name])
        ])
        if result is not None:
            return {
                "type": "tool_result",
                "tool_use_id": tid,
                "content": result.output,
                "is_error": True,
                "meta": {"tool_name": name, **(result.meta or {})},
            }
        executed.append(name)
        return {
            "type": "tool_result",
            "tool_use_id": tid,
            "content": f"ok {name}",
            "is_error": False,
            "meta": {"tool_name": name},
        }

    calls = [
        ToolCallBlock(id=f"t{i}", name=name, arguments="{}")
        for i, name in enumerate(names, 1)
    ]
    coord = TurnInteractionCoordinator(
        runner, calls, hub=hub, execute_fn=execute_fn,
    )
    return hub, coord, executed


def _audit(tmp_path):
    path = tmp_path / "approval_audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]


def test_two_pending_fifo_approve_executes_each_once(tmp_path):
    hub, coord, executed = _setup(tmp_path)
    box: dict = {}
    th = threading.Thread(
        target=lambda: box.setdefault("results", coord.execute_batch()),
        daemon=True,
    )
    th.start()
    assert _wait_for(lambda: hub.snapshot()["total"] == 2)
    snap = hub.snapshot()
    assert [p["tool_use_id"] for p in snap["pending"]] == ["t1", "t2"]
    assert snap["head_request_id"] == snap["pending"][0]["request_id"]

    # 先批第一张：只有第一组进入执行；第二张仍在队列
    first_id = snap["pending"][0]["request_id"]
    hub.resolve(
        first_id,
        PendingResolution(outcome="approved", decision="approve", source="user"),
    )
    assert _wait_for(lambda: executed == ["write_a"])
    assert hub.snapshot()["total"] == 1
    assert hub.snapshot()["pending"][0]["tool_use_id"] == "t2"

    second_id = hub.snapshot()["pending"][0]["request_id"]
    hub.resolve(
        second_id,
        PendingResolution(outcome="approved", decision="approve", source="user"),
    )
    th.join(timeout=3)
    assert not th.is_alive()
    results = box["results"]
    assert [r["is_error"] for r in results] == [False, False]
    assert executed == ["write_a", "write_b"]
    assert hub.snapshot()["total"] == 0

    decided = [e for e in _audit(tmp_path) if e["event"] == "decided"]
    assert {e["request_id"] for e in decided} == {first_id, second_id}
    assert {e["outcome"] for e in decided} == {"approved"}
    assert all(e["level"] == "card" for e in decided)


def test_deny_only_blocks_itself_and_next_group_continues(tmp_path):
    hub, coord, executed = _setup(tmp_path)
    box: dict = {}
    th = threading.Thread(
        target=lambda: box.setdefault("results", coord.execute_batch()),
        daemon=True,
    )
    th.start()
    assert _wait_for(lambda: hub.snapshot()["total"] == 2)
    first_id = hub.head_request_id()
    hub.resolve(
        first_id,
        PendingResolution(outcome="denied", decision="deny", source="user"),
    )
    # 第一组被拒后队列继续到第二张审批
    assert _wait_for(lambda: hub.snapshot()["total"] == 1)
    assert executed == []
    second_id = hub.head_request_id()
    hub.resolve(
        second_id,
        PendingResolution(outcome="approved", decision="approve", source="user"),
    )
    th.join(timeout=3)
    assert not th.is_alive()
    results = box["results"]
    assert results[0]["is_error"] is True
    assert results[0]["content"] == DENY_TEXT
    assert results[1]["is_error"] is False
    assert executed == ["write_b"]
    decided = {e["request_id"]: e for e in _audit(tmp_path) if e["event"] == "decided"}
    assert decided[first_id]["outcome"] == "denied"
    assert decided[second_id]["outcome"] == "approved"
