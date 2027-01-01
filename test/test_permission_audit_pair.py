"""审计成对：卡片级 asked/decided（level=card + request_id）与判定器级（level=judge）区分。"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

from core.approval.approval_runtime import PermissionRuntime
from core.approval.permission_settings import PermissionConfig
from core.pending import PendingHub, PendingResolution
from core.security.permission_judge import JudgeDecision, PermissionJudge
from core.security.permission_state import PermissionStore, append_permission_audit
from core.tools.call_context import ToolCallContext


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _records(tmp_path):
    path = tmp_path / "approval_audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]


def test_append_permission_audit_returns_write_status(tmp_path):
    assert append_permission_audit(tmp_path, "asked", {"decision_id": "d1"}) is True
    assert (tmp_path / "approval_audit.jsonl").exists()
    assert append_permission_audit(None, "asked", {}) is False
    file_as_dir = tmp_path / "not_a_dir"
    file_as_dir.write_text("x", encoding="utf-8")
    assert append_permission_audit(file_as_dir, "asked", {}) is False


def test_judge_audit_is_tagged_judge_level(tmp_path):
    judge = PermissionJudge(
        SimpleNamespace(), None, session_dir=tmp_path,
    )
    judge._audit("asked", {"decision_id": "d1", "tool": "bash", "command": "ls"}, {"source": "judge"})
    judge._audit("decided", {"decision_id": "d1", "tool": "bash", "command": "ls"},
                 {"source": "judge", "decision": "allow"})
    recs = _records(tmp_path)
    assert [r["event"] for r in recs] == ["asked", "decided"]
    assert all(r["level"] == "judge" for r in recs)
    assert all("request_id" not in r for r in recs)


class _JudgePair:
    """模拟判定器自己写 asked/decided（level=judge），再返回 ask 走人工卡。"""

    def __init__(self, session_dir):
        self.session_dir = session_dir
        self.fake = SimpleNamespace(session_dir=session_dir)

    def decide(self, permission, ctx=None):
        PermissionJudge._audit(self.fake, "asked", permission, {"source": "judge"})
        PermissionJudge._audit(self.fake, "decided", permission, {
            "source": "judge", "decision": "ask",
        })
        return JudgeDecision(
            decision="ask", risk="medium", summary="s", reason="r", source="judge",
        )


def test_card_and_judge_audits_are_distinguishable_and_paired(tmp_path):
    hub = PendingHub("ws:s")
    store = PermissionStore()
    runtime = PermissionRuntime(
        store=store, rules=None, judge=_JudgePair(tmp_path),
        permission_cfg=PermissionConfig(), session_dir=tmp_path, interface="web",
    )
    enters: list[bool] = []
    ctx = ToolCallContext(
        session_key="ws:s", turn_id="t1", tool_use_id="tu1", tool_name="bash",
        interface="web", pending_hub=hub, _enter_group=lambda: (enters.append(True), True)[1],
    )
    payload = {
        "decision_id": "d1", "command": "echo hi", "tool": "bash",
        "kind": "command", "verdict": "ai", "mode": "ai",
    }
    out: dict = {}
    th = threading.Thread(
        target=lambda: out.setdefault("result", runtime.authorize_after_gate(payload, ctx)),
        daemon=True,
    )
    th.start()
    assert _wait_for(hub.has_pending)
    item = hub.list_items()[0]
    hub.resolve(
        item.request_id,
        PendingResolution(outcome="approved", decision="approve", source="user"),
    )
    th.join(timeout=3)
    assert out["result"] is None

    recs = _records(tmp_path)
    judge_ev = [r for r in recs if r.get("level") == "judge"]
    card_ev = [r for r in recs if r.get("level") == "card"]
    assert [r["event"] for r in judge_ev] == ["asked", "decided"]
    assert [r["event"] for r in card_ev] == ["asked", "decided"]
    assert all("request_id" not in r for r in judge_ev)
    assert {r["request_id"] for r in card_ev} == {item.request_id}
    assert card_ev[1]["outcome"] == "approved"
    assert card_ev[1]["source"] == "user"
    # 恢复扫描只配卡片级：恰好一条 asked → 一条 decided
    card_asked = [r for r in card_ev if r["event"] == "asked"]
    card_decided = [r for r in card_ev if r["event"] == "decided"]
    assert len(card_asked) == len(card_decided) == 1


def test_decided_audit_failure_marks_resolved_record_for_recovery(tmp_path):
    from core.pending.store import pending_path

    hub = PendingHub("ws:s", store_path=pending_path(tmp_path))
    store = PermissionStore()
    runtime = PermissionRuntime(
        store=store, rules=None, judge=None,
        permission_cfg=PermissionConfig(), session_dir=tmp_path, interface="web",
    )
    runtime._append_audit = lambda event, data: event == "asked"
    ctx = ToolCallContext(
        session_key="ws:s", turn_id="t1", tool_use_id="tu1", tool_name="bash",
        interface="web", pending_hub=hub,
        _enter_group=lambda: (True, True)[1],
    )
    payload = {
        "decision_id": "d1", "command": "echo hi", "tool": "bash",
        "kind": "command", "verdict": "ask", "mode": "ask",
    }
    out: dict = {}
    th = threading.Thread(
        target=lambda: out.setdefault("result", runtime.authorize_after_gate(payload, ctx)),
        daemon=True,
    )
    th.start()
    assert _wait_for(hub.has_pending)
    item = hub.list_items()[0]
    hub.resolve(
        item.request_id,
        PendingResolution(outcome="approved", decision="approve", source="user"),
    )
    th.join(timeout=3)
    assert out["result"] is None
    records = hub.load_records()
    assert len(records) == 1
    rec = records[0]
    assert rec.state == "resolved"
    assert rec.payload.get("audit_unpaired") is True
