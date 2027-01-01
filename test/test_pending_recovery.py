"""core/pending/recovery 纯函数恢复指令测试。"""

from __future__ import annotations

from core.pending import KIND_APPROVAL, KIND_QUESTION, PendingInteraction
from core.pending.recovery import (
    ACTION_APPEND_RESULT,
    ACTION_CLEAR_STORE,
    dangling_tool_use_directive,
    recovery_directives,
)


def _item(rid: str, state: str, *, kind: str = KIND_APPROVAL, decision=None, outcome=None):
    return PendingInteraction(
        request_id=rid,
        session_key="ws:s1",
        turn_id="t1",
        tool_use_id=f"tu_{rid}",
        tool_name="bash",
        call_index=0,
        kind=kind,
        state=state,
        decision=decision,
        outcome=outcome,
    )


def test_pending_approval_recovers_as_not_executed_with_interrupted_audit():
    out = recovery_directives([_item("r1", "pending")])
    append = [d for d in out if d["action"] == ACTION_APPEND_RESULT]
    assert len(append) == 1
    d = append[0]
    assert d["outcome"] == "interrupted"
    assert d["not_executed"] is True
    assert d["audit"]["outcome"] == "interrupted"
    assert any(x["action"] == ACTION_CLEAR_STORE for x in out)


def test_resolving_remember_marks_rule_maybe_persisted_and_keeps_decision():
    out = recovery_directives([
        _item("r1", "resolving", decision="remember", outcome="remembered"),
    ])
    d = next(x for x in out if x["action"] == ACTION_APPEND_RESULT)
    assert d["outcome"] == "interrupted"
    assert d["not_executed"] is True
    assert d["decision"] == "remember"
    assert d["audit"]["outcome"] == "interrupted"
    assert d["audit"]["rule_maybe_persisted"] is True


def test_resolving_deny_and_abort_keep_terminal_outcome():
    deny = next(
        x for x in recovery_directives([_item("r1", "resolving", decision="deny")])
        if x["action"] == ACTION_APPEND_RESULT
    )
    assert deny["outcome"] == "denied"
    abort = next(
        x for x in recovery_directives([_item("r1", "resolving", decision="abort")])
        if x["action"] == ACTION_APPEND_RESULT
    )
    assert abort["outcome"] == "aborted"


def test_question_resolving_and_resolved_directives():
    q = next(
        x for x in recovery_directives([_item("q1", "resolving", kind=KIND_QUESTION)])
        if x["action"] == ACTION_APPEND_RESULT
    )
    assert q["outcome"] == "interrupted" and q["not_executed"] is True
    r = next(
        x for x in recovery_directives([
            _item("q2", "resolved", kind=KIND_QUESTION, outcome="answered")
        ])
        if x["action"] == ACTION_APPEND_RESULT
    )
    assert r["outcome"] == "answered"


def test_live_ids_are_skipped_and_store_not_cleared_when_live():
    out = recovery_directives(
        [_item("r1", "pending"), _item("r2", "pending")],
        live_ids=["r1"],
    )
    assert all(x["request_id"] != "r1" for x in out if "request_id" in x)
    assert len([x for x in out if x["action"] == ACTION_APPEND_RESULT]) == 1
    assert not any(x["action"] == ACTION_CLEAR_STORE for x in out)


def test_dangling_is_outcome_unknown_not_not_executed():
    d = dangling_tool_use_directive("tu_x", tool_name="bash")
    assert d["unknown_outcome"] is True
    assert d["not_executed"] is False
    assert d["outcome"] == "unknown"


def test_resolved_approval_unknown_outcome_and_audit_unpaired_pairing():
    item = _item("r_ok", "resolved", decision="approve", outcome="approved")
    item.result_text = "已允许"
    item.payload = {
        "decision_id": "d1", "tool": "bash", "kind": "command",
        "command": "echo hi", "audit_unpaired": True,
    }
    d = next(
        x for x in recovery_directives([item])
        if x["action"] == ACTION_APPEND_RESULT
    )
    assert d["unknown_outcome"] is True
    assert d["not_executed"] is False
    assert d["outcome"] == "approved"
    assert d["audit_missing_decided"] is True
    assert d["audit"]["outcome"] == "approved"
    assert d["audit"]["decision"] == "approve"


def test_resolved_deny_is_not_executed_without_audit_pairing():
    item = _item("r_deny", "resolved", decision="deny", outcome="denied")
    d = next(
        x for x in recovery_directives([item])
        if x["action"] == ACTION_APPEND_RESULT
    )
    assert d["unknown_outcome"] is False
    assert d["not_executed"] is True
    assert d["outcome"] == "denied"
    assert d["audit_missing_decided"] is False
