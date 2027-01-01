"""core/pending 纯叶子：PendingHub 状态机 / FIFO / 并发 / 超时 / 取消 / 持久化。"""

from __future__ import annotations

import threading

import pytest

from core.pending import (
    AlreadyHandled,
    HandlerFailed,
    KIND_APPROVAL,
    KIND_QUESTION,
    PendingHub,
    PendingInteraction,
    PendingResolution,
)
from core.pending.lookup import get_hub, live_pending, register_hub, unregister_hub
from core.pending.model import PendingNotFound


def _item(rid: str, *, call_index: int = 0, kind: str = KIND_APPROVAL, tool: str = "bash"):
    return PendingInteraction(
        request_id=rid,
        session_key="ws:s1",
        turn_id="t1",
        tool_use_id=f"tu_{rid}",
        tool_name=tool,
        call_index=call_index,
        kind=kind,
        created_at=100.0 + call_index,
        card={"questions": [{"question": f"q-{rid}"}]},
        payload={"permission": {"decision_id": rid}},
    )


def test_register_snapshot_fifo_and_wait_resolve():
    hub = PendingHub("ws:s1", clock=lambda: 5.0)
    hub.register(_item("r2", call_index=2))
    hub.register(_item("r0", call_index=0))
    hub.register(_item("r1", call_index=1))
    snap = hub.snapshot()
    assert snap["total"] == 3
    assert snap["head_request_id"] == "r0"
    assert [c["request_id"] for c in snap["pending"]] == ["r0", "r1", "r2"]

    seen: list[PendingResolution] = []

    def waiter():
        seen.append(hub.wait("r0", timeout=2))

    th = threading.Thread(target=waiter, daemon=True)
    th.start()
    hub.resolve("r0", PendingResolution(outcome="approved", decision="approve"))
    th.join(timeout=3)
    assert not th.is_alive()
    assert seen and seen[0].outcome == "approved"
    assert hub.head_request_id() == "r1"
    assert hub.snapshot()["total"] == 2


def test_duplicate_request_id_and_second_resolve():
    hub = PendingHub("ws:s1")
    hub.register(_item("r1"))
    with pytest.raises(AlreadyHandled):
        hub.register(_item("r1"))
    hub.resolve("r1", PendingResolution(outcome="denied", decision="deny"))
    with pytest.raises(AlreadyHandled):
        hub.resolve("r1", PendingResolution(outcome="denied", decision="deny"))
    assert hub.snapshot()["total"] == 0


def test_concurrent_resolve_single_winner_and_handler_once():
    hub = PendingHub("ws:s1")
    hub.register(_item("r1"))
    calls: list[str] = []
    lock = threading.Lock()

    def handler(item, res):
        with lock:
            calls.append(res.outcome)

    hub._handlers["r1"] = handler
    winners: list[str] = []
    errors: list[type] = []

    def submit(i: int):
        try:
            hub.resolve(
                "r1",
                PendingResolution(outcome="denied", decision="deny"),
            )
            winners.append(str(i))
        except AlreadyHandled:
            errors.append(AlreadyHandled)

    threads = [threading.Thread(target=submit, args=(i,), daemon=True) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=3)
    assert len(winners) == 1
    assert len(errors) == 7
    assert calls == ["denied"]


def test_handler_runs_outside_lock_and_failure_restores_pending():
    hub = PendingHub("ws:s1")
    hub.register(_item("r1"))
    failed = threading.Event()
    done = threading.Event()

    def bad_handler(item, res):
        # 写快照不需要等 handler：handler 不应持有 hub 锁
        assert hub.snapshot()["total"] == 1
        failed.set()
        raise RuntimeError("boom")

    hub._handlers["r1"] = bad_handler
    with pytest.raises(HandlerFailed):
        hub.resolve("r1", PendingResolution(outcome="approved", decision="approve"))
    assert failed.is_set()
    item = hub.get("r1")
    assert item is not None and item.state == "pending"
    assert item.decision == "approve"

    def ok_handler(item, res):
        res.answer_text = "ok"
        done.set()

    hub._handlers["r1"] = ok_handler
    res = hub.resolve("r1", PendingResolution(outcome="approved", decision="approve"))
    assert done.is_set()
    assert res.answer_text == "ok"
    assert hub.snapshot()["total"] == 0


def test_expire_due_does_not_auto_allow_and_cancel_all_wakes_waiters():
    now = [100.0]
    hub = PendingHub("ws:s1", clock=lambda: now[0])
    a = _item("a", call_index=0)
    a.deadline_ts = 120.0
    b = _item("b", call_index=1, kind=KIND_QUESTION)
    c = _item("c", call_index=2)
    hub.register(a)
    hub.register(b)
    hub.register(c)

    results: dict[str, PendingResolution | None] = {}

    def wait(rid):
        results[rid] = hub.wait(rid, timeout=2)

    threads = [threading.Thread(target=wait, args=(rid,), daemon=True) for rid in ("a", "b", "c")]
    for t in threads:
        t.start()

    now[0] = 110.0
    assert hub.expire_due() == 0
    now[0] = 121.0
    assert hub.expire_due() == 1
    assert hub.has_request("b") and hub.has_request("c")

    count = hub.cancel_all(outcome="cancelled")
    assert count == 2
    for t in threads:
        t.join(timeout=3)
        assert not t.is_alive()
    assert results["a"] is not None and results["a"].outcome == "expired"
    assert results["b"] is not None and results["b"].outcome == "cancelled"
    assert results["c"] is not None and results["c"].outcome == "cancelled"
    assert hub.snapshot()["total"] == 0


def test_persistence_roundtrip_and_notify():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "pending.json"
        events: list[dict] = []
        hub = PendingHub("ws:s1", store_path=path, session_id="s1", notify=events.append)
        hub.register(_item("r1", call_index=1))
        assert path.exists()
        assert events and events[-1]["total"] == 1
        loaded = hub.load_records()
        assert len(loaded) == 1
        assert loaded[0].request_id == "r1"
        assert loaded[0].card["questions"] == [{"question": "q-r1"}]

        hub.resolve("r1", PendingResolution(outcome="approved", decision="approve"))
        assert path.exists()
        # 已决议记录保留到批次 tool_result 落盘确认（即使消息未落盘也能按记录恢复）
        records = hub.load_records()
        assert len(records) == 1
        assert records[0].state == "resolved"
        assert records[0].outcome == "approved"
        assert hub.snapshot()["total"] == 0
        assert hub.acknowledge_tool_uses(["tu_r1"]) == 1
        assert hub.load_records() == []
        hub.clear_store()
        assert not path.exists()


def test_lookup_by_runner_and_session_key():
    class Runner:
        pending_hub = None

    hub = PendingHub("ws:s1")
    register_hub("ws:s1", hub)
    r = Runner()
    r.pending_hub = hub
    assert live_pending(r) is None
    hub.register(_item("r1"))
    assert live_pending(r) is hub
    assert get_hub("ws:s1") is hub
    unregister_hub("ws:s1", hub)
    assert get_hub("ws:s1") is None
    assert live_pending(r) is hub  # runner 直挂仍可见
    hub.resolve("r1", PendingResolution(outcome="denied", decision="deny"))
    assert live_pending(r) is None


def test_lookup_tracks_owner_without_clobbering_identity():
    from core.pending.lookup import get_hub_owner, register_hub, unregister_hub

    hub = PendingHub("ws:owner")
    owner = object()
    register_hub("ws:owner", hub, owner=owner)
    try:
        assert get_hub_owner("ws:owner") is owner
        # 非持有者按身份注销不生效，也不清 owner
        unregister_hub("ws:owner", PendingHub("ws:owner"))
        assert get_hub("ws:owner") is hub
        assert get_hub_owner("ws:owner") is owner
    finally:
        unregister_hub("ws:owner", hub)
    assert get_hub("ws:owner") is None
    assert get_hub_owner("ws:owner") is None
