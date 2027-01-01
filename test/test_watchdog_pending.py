"""看门狗处理 hub 待审批：可推送唤醒继续，不可推送 / 不恢复设 end_after_batch。"""

from __future__ import annotations

import time
from types import SimpleNamespace

from core.approval import approval_watchdog as watchdog_module
from core.approval.approval_watchdog import ApprovalWatchdog
from core.interface_profile import InterfaceProfile, register_profile
from core.pending import PendingHub, PendingInteraction
from core.pending.lookup import register_hub, unregister_hub

_PUSH_PROFILE = InterfaceProfile(
    name="test_push_profile", label="test push", pending_push=True,
)
register_profile(_PUSH_PROFILE)


class _FakeRegistry:
    def __init__(self, runners):
        self._runners = runners
        self.claimed: list[str] = []

    def items(self):
        return []

    def get(self, key):
        return self._runners.get(key)

    def claim(self, key):
        self.claimed.append(key)
        return True

    def release(self, key):
        pass


class _Coord:
    def __init__(self):
        self.calls = 0

    def set_end_after_batch(self):
        self.calls += 1


def _approval_item(rid, *, key, interface, deadline, auto_resume="all"):
    payload = {
        "decision_id": f"d-{rid}",
        "command": f"cmd-{rid}",
        "tool": "bash",
        "kind": "command",
        "verdict": "ask",
        "mode": "ask",
        "timeout_seconds": 300,
        "deadline_ts": deadline,
        "auto_resume": auto_resume,
        "interface": interface,
    }
    return PendingInteraction(
        request_id=rid,
        session_key=key,
        turn_id="t1",
        tool_use_id=f"tu-{rid}",
        tool_name="bash",
        call_index=0,
        kind="approval",
        interface=interface,
        deadline_ts=deadline,
        timeout_seconds=300,
        card={"questions": []},
        payload=payload,
    )


def test_push_interface_expires_and_lets_batch_continue(tmp_path, monkeypatch):
    key = "ws:push"
    hub = PendingHub(key)
    seen: list[tuple] = []
    due = time.time() + 1000
    item = _approval_item(
        "a_push", key=key, interface="test_push_profile", deadline=due,
    )
    hub.register(item, lambda it, res: seen.append((it.request_id, res.outcome, res.source)))
    register_hub(key, hub)
    runner = SimpleNamespace(_end_after_batch=False, _active_tool_coordinator=None)
    registry = _FakeRegistry({key: runner})
    try:
        count = ApprovalWatchdog().sweep_once(now=due + 1, registry_obj=registry)
    finally:
        unregister_hub(key, hub)
    assert count == 1
    assert seen == [("a_push", "expired", "timeout")]
    assert not hub.has_pending()
    assert runner._end_after_batch is False
    assert registry.claimed == []


def test_non_push_interface_expires_due_and_cancels_rest(tmp_path):
    key = "ws:serial"
    hub = PendingHub(key)
    seen: list[tuple] = []
    due = time.time() + 1000
    hub.register(
        _approval_item("a1", key=key, interface="qq", deadline=due),
        lambda it, res: seen.append((it.request_id, res.outcome, res.source)),
    )
    hub.register(
        _approval_item("a2", key=key, interface="qq", deadline=due + 5000),
        lambda it, res: seen.append((it.request_id, res.outcome, res.source)),
    )
    register_hub(key, hub)
    coord = _Coord()
    runner = SimpleNamespace(_end_after_batch=False, _active_tool_coordinator=coord)
    registry = _FakeRegistry({key: runner})
    try:
        count = ApprovalWatchdog().sweep_once(now=due + 1, registry_obj=registry)
    finally:
        unregister_hub(key, hub)
    assert count == 1
    outcomes = {rid: (outcome, source) for rid, outcome, source in seen}
    assert outcomes["a1"] == ("expired", "timeout")
    assert outcomes["a2"] == ("cancelled", "timeout")
    assert not hub.has_pending()
    assert coord.calls == 1


def test_non_push_marks_end_before_waking_waiters(tmp_path):
    """止批标记必须先于超时结算生效，避免工具线程先返回导致 loop 漏掉标记。"""
    key = "ws:order"
    hub = PendingHub(key)
    due = time.time() + 1000
    seen: list[tuple] = []

    class _MarkedCoord:
        marked = False

        def mark_end_after_batch(self):
            self.marked = True

    coord = _MarkedCoord()
    runner = SimpleNamespace(_end_after_batch=False, _active_tool_coordinator=coord)

    def handler(it, res):
        seen.append((it.request_id, res.outcome, coord.marked, runner._end_after_batch))

    hub.register(
        _approval_item("a_order", key=key, interface="qq", deadline=due), handler,
    )
    hub.register(
        _approval_item("a_rest", key=key, interface="qq", deadline=due + 5000), handler,
    )
    register_hub(key, hub)
    registry = _FakeRegistry({key: runner})
    try:
        count = ApprovalWatchdog().sweep_once(now=due + 1, registry_obj=registry)
    finally:
        unregister_hub(key, hub)
    assert count == 1
    assert coord.marked is True
    assert runner._end_after_batch is True
    outcomes = {rid: (outcome, marked, end) for rid, outcome, marked, end in seen}
    assert outcomes["a_order"] == ("expired", True, True)
    assert outcomes["a_rest"] == ("cancelled", True, True)
    assert not hub.has_pending()


def test_auto_resume_none_stops_after_batch_even_on_push_interface(tmp_path):
    key = "ws:none"
    hub = PendingHub(key)
    due = time.time() + 1000
    hub.register(_approval_item(
        "a_none", key=key, interface="test_push_profile",
        deadline=due, auto_resume="none",
    ))
    register_hub(key, hub)
    coord = _Coord()
    runner = SimpleNamespace(_end_after_batch=False, _active_tool_coordinator=coord)
    registry = _FakeRegistry({key: runner})
    try:
        ApprovalWatchdog().sweep_once(now=due + 1, registry_obj=registry)
    finally:
        unregister_hub(key, hub)
    assert coord.calls == 1
    assert not hub.has_pending()


def test_stale_deadline_and_settle_only_do_not_continue(tmp_path):
    # 期限早于进程启动：历史遗留，只结算不继续
    key = "ws:stale"
    hub = PendingHub(key)
    stale_due = watchdog_module._PROCESS_STARTED_AT - 10
    hub.register(_approval_item(
        "a_stale", key=key, interface="test_push_profile",
        deadline=stale_due, auto_resume="all",
    ))
    register_hub(key, hub)
    coord = _Coord()
    runner = SimpleNamespace(_end_after_batch=False, _active_tool_coordinator=coord)
    registry = _FakeRegistry({key: runner})
    try:
        ApprovalWatchdog().sweep_once(now=time.time(), registry_obj=registry)
    finally:
        unregister_hub(key, hub)
    assert coord.calls == 1
    assert not hub.has_pending()

    # settle_only（启动首扫）：只结算不继续
    key2 = "ws:settle"
    hub2 = PendingHub(key2)
    due = time.time() + 1000
    hub2.register(_approval_item(
        "a_settle", key=key2, interface="test_push_profile",
        deadline=due, auto_resume="all",
    ))
    register_hub(key2, hub2)
    coord2 = _Coord()
    runner2 = SimpleNamespace(_end_after_batch=False, _active_tool_coordinator=coord2)
    registry2 = _FakeRegistry({key2: runner2})
    try:
        ApprovalWatchdog().sweep_once(
            now=due + 1, settle_only=True, registry_obj=registry2,
        )
    finally:
        unregister_hub(key2, hub2)
    assert coord2.calls == 1
    assert not hub2.has_pending()
