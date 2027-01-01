"""加载层待答恢复：未执行 / 结果未知 / resolving / resolved / 只读不触发 / 幂等。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from core.pending import KIND_APPROVAL, KIND_QUESTION, PendingInteraction
from core.pending.recovery import ACTION_APPEND_RESULT, ACTION_AUDIT_DECIDED
from core.pending.store import build_payload, pending_path, write_pending_file
from core.security.permission_state import append_permission_audit
from core.session.pending_recovery import (
    NOT_EXECUTED_APPROVAL_TEXT,
    NOT_EXECUTED_QUESTION_TEXT,
    UNKNOWN_OUTCOME_TEXT,
    recover_session_pending,
)
from core.session.session import SessionStore, load_history_meta


def _offline_config():
    from core.config import AgentConfig, Config, ModelSpec, ProviderConfig, SystemConfig

    return Config(
        providers={"test": ProviderConfig(
            protocol="anthropic",
            api_key="test-key",
            base_url="http://localhost:9999",
            models={"test": ModelSpec(
                name="test-model", max_output_tokens=4096,
                max_context_tokens=256000,
            )},
        )},
        agents={"master": AgentConfig(model="test/test")},
        system=SystemConfig(),
    )


def _new_session(tmp_path: Path, tool_use_ids=("tu1",)):
    sessions_dir = tmp_path / "sessions"
    store = SessionStore.create_new_session(sessions_dir, "恢复会话")
    store.add_message("user", "执行一下", flush=True)
    store.add_message(
        "assistant",
        [
            {"type": "tool_use", "id": tid, "name": "bash",
             "input": {"command": "echo hi"}}
            for tid in tool_use_ids
        ],
        flush=True,
    )
    store.save(force=True)
    return store


def _approval_item(request_id: str = "a_1", *, tool_use_id: str = "tu1",
                   state: str = "pending", decision: str | None = None,
                   outcome: str | None = None):
    payload = {
        "decision_id": "dec1",
        "tool": "bash",
        "kind": "command",
        "command": "echo hi",
        "dynamic_kind": "shell",
        "static_prefix": "",
        "timeout_seconds": 300,
        "deadline_ts": 0,
    }
    return PendingInteraction(
        request_id=request_id,
        session_key="ws:s1",
        turn_id="t1",
        tool_use_id=tool_use_id,
        tool_name="bash",
        call_index=0,
        kind=KIND_APPROVAL,
        state=state,
        decision=decision,
        outcome=outcome,
        payload=payload,
    )


def _write_pending(store: SessionStore, items):
    write_pending_file(
        pending_path(store.session_dir),
        build_payload(store.session_id, items),
    )


def _audit_events(session_dir: Path) -> list[dict]:
    path = session_dir / "approval_audit.jsonl"
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def _all_tool_results(messages: list[dict]) -> dict[str, dict]:
    out = {}
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                out[str(block.get("tool_use_id"))] = block
    return out


def test_read_only_load_does_not_recover_or_clear_pending(tmp_path):
    store = _new_session(tmp_path)
    _write_pending(store, [_approval_item()])
    session_dir = store.session_dir
    assert pending_path(session_dir).exists()

    loaded = SessionStore.load_session(store.session_id, store.sessions_dir)
    assert loaded is not None
    assert pending_path(session_dir).exists()
    assert _all_tool_results(loaded.messages) == {}
    load_history_meta(session_dir)
    assert pending_path(session_dir).exists()


def test_live_runner_load_recovers_pending_approval_and_audits(tmp_path):
    import core.config as config_mod
    from core.session.session_runner import SessionRunner

    store = _new_session(tmp_path)
    _write_pending(store, [_approval_item()])
    append_permission_audit(store.session_dir, "asked", {
        "source": "system", "level": "card", "request_id": "a_1",
        "decision_id": "dec1", "tool": "bash", "kind": "command",
        "action": "echo hi", "action_len": 7, "deadline_ts": 0,
    })
    ws = tmp_path / "ws"
    ws.mkdir()
    uuid = "ws-recovery-test"
    config_mod.upsert_workspace_entry({
        "uuid": uuid, "workspace_name": "rec", "directory": str(ws),
    })
    runner = None
    try:
        runner = SessionRunner(
            _offline_config(), role="master", cwd=str(ws),
            workspace_uuid=uuid, initial_session=store,
        )
        msgs = runner.session.messages
        results = _all_tool_results(msgs)
        assert "tu1" in results
        block = results["tu1"]
        assert block["content"] == NOT_EXECUTED_APPROVAL_TEXT
        assert block["is_error"] is True
        assert block["meta"]["outcome"] == "interrupted"
        assert not pending_path(runner.session_dir).exists()

        events = _audit_events(runner.session_dir)
        card_events = [e for e in events if e.get("level") == "card"]
        asked = [e for e in card_events if e["event"] == "asked"]
        decided = [e for e in card_events if e["event"] == "decided"]
        assert len(asked) == 1
        assert len(decided) == 1
        d = decided[0]
        assert d["request_id"] == "a_1"
        assert d["outcome"] == "interrupted"
        assert d["source"] == "restart"
        assert d["decision_id"] == "dec1"

        # 幂等：再次恢复不追加结果、不重复写审计
        before = len(runner.session.messages)
        stats = recover_session_pending(runner.session, runner.pending_hub)
        assert stats["appended_results"] == 0
        assert len(runner.session.messages) == before
        assert len([e for e in _audit_events(runner.session_dir)
                    if e["event"] == "decided" and e.get("level") == "card"]) == 1

        # 落盘后可重新加载，tool_result 已随会话持久化
        reloaded = SessionStore.load_session(
            runner.session.session_id, runner.session.sessions_dir)
        assert reloaded is not None
        assert "tu1" in _all_tool_results(reloaded.messages)
    finally:
        if runner is not None:
            runner.cleanup()
        config_mod.remove_workspace_entry(uuid)
        shutil.rmtree(ws / ".cili", ignore_errors=True)


def test_resolving_remember_adds_paired_audit_and_marks_rule(tmp_path):
    store = _new_session(tmp_path)
    _write_pending(store, [_approval_item(
        state="resolving", decision="remember", outcome="remembered",
    )])
    stats = recover_session_pending(store)
    assert stats["appended_results"] == 1
    assert stats["cleared"] is True
    block = _all_tool_results(store.messages)["tu1"]
    assert block["content"] == NOT_EXECUTED_APPROVAL_TEXT
    events = [e for e in _audit_events(store.session_dir)
              if e.get("level") == "card"]
    asked = [e for e in events if e["event"] == "asked"]
    decided = [e for e in events if e["event"] == "decided"]
    assert len(asked) == 1 and len(decided) == 1
    assert decided[0]["request_id"] == "a_1"
    assert decided[0]["outcome"] == "interrupted"
    assert decided[0]["decision"] == "remember"
    assert decided[0]["rule_maybe_persisted"] is True
    assert not pending_path(store.session_dir).exists()


def test_resolved_window_uses_result_text_without_replaying(tmp_path):
    store = _new_session(tmp_path)
    q = PendingInteraction(
        request_id="q_1", session_key="ws:s1", turn_id="t1",
        tool_use_id="tu1", tool_name="ask_user", call_index=0,
        kind=KIND_QUESTION, state="resolved", outcome="answered",
        result_text="选项 A",
    )
    _write_pending(store, [q])
    stats = recover_session_pending(store)
    assert stats["appended_results"] == 1
    assert stats["cleared"] is True
    block = _all_tool_results(store.messages)["tu1"]
    assert block["content"] == "选项 A"
    assert block["is_error"] is False
    assert block["meta"]["outcome"] == "answered"
    assert _audit_events(store.session_dir) == []


def test_pending_question_cancelled_recovers_as_error(tmp_path):
    store = _new_session(tmp_path)
    q = PendingInteraction(
        request_id="q_2", session_key="ws:s1", turn_id="t1",
        tool_use_id="tu1", tool_name="ask_user", call_index=0,
        kind=KIND_QUESTION, state="pending",
    )
    _write_pending(store, [q])
    stats = recover_session_pending(store)
    assert stats["appended_results"] == 1
    block = _all_tool_results(store.messages)["tu1"]
    assert block["content"] == NOT_EXECUTED_QUESTION_TEXT
    assert block["is_error"] is True
    assert block["meta"]["outcome"] == "interrupted"


def test_pending_directive_dedupes_existing_tool_result_and_clears_store(tmp_path):
    store = _new_session(tmp_path)
    store.add_message("user", [{
        "type": "tool_result", "tool_use_id": "tu1",
        "content": "已执行", "is_error": False,
    }], flush=True)
    store.save(force=True)
    before = len(store.messages)
    _write_pending(store, [_approval_item()])
    stats = recover_session_pending(store)
    assert stats["appended_results"] == 0
    assert stats["cleared"] is True
    assert len(store.messages) == before
    assert _all_tool_results(store.messages)["tu1"]["content"] == "已执行"
    assert not pending_path(store.session_dir).exists()
    decided = [e for e in _audit_events(store.session_dir)
               if e["event"] == "decided" and e.get("level") == "card"]
    assert len(decided) == 1


def test_dangling_tool_use_recovers_as_unknown_outcome(tmp_path):
    store = _new_session(tmp_path, tool_use_ids=("tu1", "tu2"))
    store.add_message("user", [{
        "type": "tool_result", "tool_use_id": "tu1",
        "content": "已执行", "is_error": False,
    }], flush=True)
    store.save(force=True)
    stats = recover_session_pending(store)
    assert stats["dangling_results"] == 1
    assert stats["appended_results"] == 0
    results = _all_tool_results(store.messages)
    assert results["tu1"]["content"] == "已执行"
    assert results["tu2"]["content"] == UNKNOWN_OUTCOME_TEXT
    assert results["tu2"]["meta"]["outcome"] == "unknown"


def test_orphan_asked_audit_is_closed_on_load(tmp_path):
    store = _new_session(tmp_path)
    append_permission_audit(store.session_dir, "asked", {
        "source": "system", "level": "card", "request_id": "a_orphan",
        "decision_id": "dec9", "tool": "bash", "kind": "command",
        "action": "rm -rf x", "action_len": 9, "deadline_ts": 0,
    })
    recover_session_pending(store)
    events = [e for e in _audit_events(store.session_dir)
              if e.get("level") == "card"]
    decided = [e for e in events if e["event"] == "decided"]
    assert len(decided) == 1
    assert decided[0]["request_id"] == "a_orphan"
    assert decided[0]["outcome"] == "interrupted"
    assert decided[0]["source"] == "restart"


def test_recovery_ignores_live_items(tmp_path):
    store = _new_session(tmp_path)
    item = _approval_item(request_id="a_live")
    from core.pending import PendingHub

    hub = PendingHub("ws:s1", store_path=pending_path(store.session_dir))
    hub.register(item)
    before = len(store.messages)
    stats = recover_session_pending(store, hub)
    assert stats["appended_results"] == 0
    assert stats["dangling_results"] == 0
    assert stats["cleared"] is False
    assert len(store.messages) == before
    assert pending_path(store.session_dir).exists()
    assert hub.has_request("a_live")


def test_pending_recovery_module_exports_directives():
    assert ACTION_APPEND_RESULT and ACTION_AUDIT_DECIDED


def test_resolved_audit_unpaired_pairs_decided_audit_and_marks_unknown(tmp_path):
    store = _new_session(tmp_path)
    item = _approval_item(
        request_id="a_unpaired", state="resolved",
        decision="approve", outcome="approved",
    )
    item.payload["audit_unpaired"] = True
    _write_pending(store, [item])
    append_permission_audit(store.session_dir, "asked", {
        "source": "system", "level": "card", "request_id": "a_unpaired",
        "decision_id": "dec1", "tool": "bash", "kind": "command",
        "action": "echo hi", "action_len": 7, "deadline_ts": 0,
    })
    stats = recover_session_pending(store)
    assert stats["appended_results"] == 1
    block = _all_tool_results(store.messages)["tu1"]
    assert block["content"] == UNKNOWN_OUTCOME_TEXT
    assert block["meta"]["outcome"] == "unknown"
    events = [e for e in _audit_events(store.session_dir)
              if e.get("level") == "card"]
    decided = [e for e in events if e["event"] == "decided"]
    assert len(decided) == 1
    assert decided[0]["request_id"] == "a_unpaired"
    assert decided[0]["outcome"] == "approved"
    assert decided[0]["decision"] == "approve"
    assert not pending_path(store.session_dir).exists()


def test_save_failure_keeps_pending_file_for_retry(tmp_path, monkeypatch):
    store = _new_session(tmp_path)
    _write_pending(store, [_approval_item()])

    def _boom(force: bool = False) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(store, "save", _boom)
    stats = recover_session_pending(store)
    assert stats["appended_results"] == 1
    assert stats["cleared"] is False
    assert pending_path(store.session_dir).exists()


def test_runner_construction_does_not_steal_or_recover_live_session_pending(tmp_path):
    """另一个 runner 构造加载「最新会话」时不得覆盖 live hub 或把 pending 当死记录。"""
    import core.config as config_mod
    from core.pending import KIND_APPROVAL, PendingInteraction
    from core.pending.lookup import get_hub
    from core.session.session_runner import SessionRunner

    ws = tmp_path / "ws"
    ws.mkdir()
    uuid = "ws-live-hub-test"
    config_mod.upsert_workspace_entry({
        "uuid": uuid, "workspace_name": "live", "directory": str(ws),
    })
    from core.ws.workspaces import get_workspace_sessions_dir

    store = SessionStore.create_new_session(get_workspace_sessions_dir(uuid), "恢复会话")
    store.add_message("user", "执行一下", flush=True)
    store.save(force=True)
    live = None
    other = None
    try:
        live = SessionRunner(
            _offline_config(), role="master", cwd=str(ws),
            workspace_uuid=uuid, initial_session=store,
        )
        item = _approval_item(request_id="a_live")
        item.state = "pending"
        live.pending_hub.register(item)
        key = live.pending_session_key
        before = len(live.session.messages)
        assert get_hub(key) is live.pending_hub
        assert pending_path(live.session_dir).exists()

        # 无 initial_session：构造期会默认加载最新会话（即上面的 live 会话）
        other = SessionRunner(
            _offline_config(), role="master", cwd=str(ws), workspace_uuid=uuid,
        )
        assert other.current_session_id == live.current_session_id
        assert other.pending_hub is not live.pending_hub
        assert get_hub(key) is live.pending_hub
        assert live.pending_hub.has_request("a_live")
        assert pending_path(live.session_dir).exists()
        assert len(live.session.messages) == before
    finally:
        if other is not None:
            other.cleanup()
        if live is not None:
            live.cleanup()
        config_mod.remove_workspace_entry(uuid)
        shutil.rmtree(ws / ".cili", ignore_errors=True)
