"""time_context 提供者：时间锚、按步数检查点、回合/步号与过滤。

第 1 次 pre-step 注入仅时间读数；之后每 N 次（默认 50）注入时间读数 +
精简 todo 清单 + 条件式建议。只对交互式 master、非 cron 会话生效。
消息是 user 角色的 ``<system-reminder>``，带 ``_meta.time_context``；
状态存 ``session.metadata["time_context"]``。
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from core.kernel import HookBus
from core.kernel.contracts import (
    PRE_STEP_BUDGET,
    PRE_STEP_DEFAULT,
    PRE_STEP_NOTIFICATIONS,
    PRE_STEP_TIME_CONTEXT,
    PRE_STEP_USER_QUEUE,
)
from core.runtime.providers import time_context as tc
from core.session.session import (
    SessionStore,
    is_real_user_input,
    is_ui_history_message,
    load_history_messages,
    preview_from_messages,
)
from core.session.session_format import jsonl_line, message_from_line
from core.session.session_timeline import build_timeline
from core.session_runner_runtime.conversation import ConversationStore

BASE = datetime(2026, 12, 22, 9, 0, 0).timestamp()


def _ts(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d %H:%M:%S")


def _session(tmp_path, *messages, metadata=None):
    session = SessionStore.create_new_session(
        tmp_path / "sessions", "Time Context", metadata=metadata
    )
    for role, content, meta in messages:
        session.add_message(role, content, meta=meta)
    return session


def _runner(session, *, every=50, turn_id="t1", role="master", mode="interactive"):
    return SimpleNamespace(
        role=role,
        _mode=mode,
        session=session,
        session_id=session.session_id,
        workspace_uuid="",
        messages=session.messages,
        current_turn_id=turn_id,
        config=SimpleNamespace(
            system=SimpleNamespace(turn_checkpoint_every_steps=every),
        ),
        add_message=lambda role, content, meta=None: session.add_message(
            role, content, meta=meta
        ),
    )


def _time_messages(session):
    return [m for m in session.messages
            if (m.get("_meta") or {}).get("time_context")]


def _text(msg) -> str:
    content = msg.get("content")
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
    return str(content)


def _inject_n(runner, n):
    for _ in range(n):
        tc.inject(runner)


# ─── 注册与优先级 ───────────────────────────────────────────────────


def test_priority_order_and_registration():
    assert (PRE_STEP_BUDGET < PRE_STEP_NOTIFICATIONS < PRE_STEP_USER_QUEUE
            < PRE_STEP_TIME_CONTEXT < PRE_STEP_DEFAULT)
    bus = HookBus()
    tc.register(bus)
    bus.freeze()
    assert bus.has("agent/pre-step")


# ─── 时间锚与步数门控 ────────────────────────────────────────────────


def test_first_injection_has_time_turn_step_and_unavailable_elapsed(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "你好", None))
    session.messages[0]["_meta"]["created_at"] = _ts(BASE - 30)
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    tc.inject(runner)

    messages = _time_messages(session)
    assert len(messages) == 1
    msg = messages[0]
    assert msg["role"] == "user"
    text = _text(msg)
    assert "<system-reminder>" in text and "</system-reminder>" in text
    assert "Time sampled while preparing turn 1, step 1:" in text
    assert "Elapsed since the preceding model-visible message: unavailable." in text
    assert "Checkpoint" not in text
    assert msg["_meta"]["time_context"] is True

    state = session.metadata["time_context"]
    assert state["turn"] == 1
    assert state["step"] == 1
    assert state["last_injection_at"] == BASE
    assert state["last_turn_injection_at"] == BASE
    assert state["checkpoint"]["last_step"] == 0


def test_step_gate_skips_until_50_then_injects_checkpoint(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    clock = {"now": BASE}
    monkeypatch.setattr(tc, "_now", lambda: clock["now"])

    _inject_n(runner, 1)
    assert len(_time_messages(session)) == 1

    clock["now"] = BASE + 60
    _inject_n(runner, 48)  # step 2..49
    assert len(_time_messages(session)) == 1
    state = session.metadata["time_context"]
    assert state["step"] == 49
    assert state["last_injection_at"] == BASE

    clock["now"] = BASE + 70
    tc.inject(runner)  # step 50

    messages = _time_messages(session)
    assert len(messages) == 2
    text = _text(messages[-1])
    assert "Time sampled while preparing turn 1, step 50:" in text
    assert "Elapsed since the preceding step context: 1m 10s." in text
    assert "Checkpoint - 50 API calls in this turn." in text
    state = session.metadata["time_context"]
    assert state["checkpoint"]["last_step"] == 50
    assert state["last_turn_injection_at"] == BASE + 70


def test_every_zero_only_time_anchor(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session, every=0)
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    _inject_n(runner, 60)

    messages = _time_messages(session)
    assert len(messages) == 1
    assert "step 1:" in _text(messages[0])
    assert session.metadata["time_context"]["step"] == 60


# ─── 新回合、基线、时钟回拨 ─────────────────────────────────────────────


def test_new_turn_resets_step_and_uses_preceding_visible_message(tmp_path, monkeypatch):
    session = _session(
        tmp_path,
        ("user", "q1", None),
        ("assistant", "a1", None),
        ("user", "q2", None),
    )
    session.messages[0]["_meta"]["created_at"] = _ts(BASE)
    session.messages[1]["_meta"]["created_at"] = _ts(BASE + 100)
    session.messages[2]["_meta"]["created_at"] = _ts(BASE + 200)
    session.metadata["time_context"] = {
        "turn_id": "t1",
        "turn": 1,
        "step": 5,
        "last_injection_at": BASE + 100,
        "last_turn_injection_at": BASE + 100,
        "checkpoint": {
            "turn_id": "t1", "last_step": 50,
            "last_todo_sig": "in_progress:x", "stagnant_count": 2,
        },
    }
    runner = _runner(session, turn_id="t2")
    monkeypatch.setattr(tc, "_now", lambda: BASE + 1000)

    tc.inject(runner)

    messages = _time_messages(session)
    assert len(messages) == 1
    text = _text(messages[0])
    assert "Time sampled while preparing turn 2, step 1:" in text
    # 边界是 q2；其之前最后一条模型可见消息是 a1（BASE+100），间隔 900s
    assert "Elapsed since the preceding model-visible message: 15m 0s." in text
    state = session.metadata["time_context"]
    assert state["turn"] == 2 and state["step"] == 1
    assert state["checkpoint"] == {
        "turn_id": "t2", "last_step": 0,
        "last_todo_sig": None, "stagnant_count": 0,
    }


def test_new_turn_always_injects_time_anchor(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "q1", None), ("user", "q2", None))
    session.metadata["time_context"] = {
        "turn_id": "t1",
        "turn": 1,
        "step": 2,
        "last_injection_at": BASE,
        "last_turn_injection_at": BASE,
    }
    runner = _runner(session, turn_id="t2")
    monkeypatch.setattr(tc, "_now", lambda: BASE)  # 同秒也注入

    tc.inject(runner)

    messages = _time_messages(session)
    assert len(messages) == 1
    assert "step 1:" in _text(messages[0])
    state = session.metadata["time_context"]
    assert state["turn"] == 2 and state["step"] == 1
    assert state["last_turn_injection_at"] == BASE


def test_autonomous_pinned_task_is_turn_boundary(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "do task", {"pinned": True}))
    session.messages[0]["_meta"]["created_at"] = _ts(BASE)
    runner = _runner(session, turn_id="exec1")
    monkeypatch.setattr(tc, "_now", lambda: BASE + 50)

    tc.inject(runner)

    text = _text(_time_messages(session)[0])
    # pinned 任务是本回合边界本身，不当作「之前的模型可见消息」
    assert "Elapsed since the preceding model-visible message: unavailable." in text


def test_clock_backward_clamps_elapsed(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session, every=2)
    clock = {"now": BASE}
    monkeypatch.setattr(tc, "_now", lambda: clock["now"])

    tc.inject(runner)
    clock["now"] = BASE - 50
    tc.inject(runner)

    messages = _time_messages(session)
    assert len(messages) == 2
    assert "Elapsed since the preceding step context: 0s." in _text(messages[-1])
    assert session.metadata["time_context"]["last_injection_at"] == BASE - 50


def test_missing_session_or_messages_does_not_crash(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "_now", lambda: BASE)
    tc.inject(SimpleNamespace(session=None))

    session = _session(tmp_path)
    runner = _runner(session)
    tc.inject(runner)
    messages = _time_messages(session)
    assert len(messages) == 1
    assert "unavailable" in _text(messages[0])


def test_missing_created_at_yields_unavailable(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    session.messages[0]["_meta"].pop("created_at", None)
    session.messages[0]["_meta"]["created_at"] = ""
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    tc.inject(runner)
    assert "unavailable" in _text(_time_messages(session)[0])


# ─── 检查点内容与条件规则 ─────────────────────────────────────────────


def _todo(content, status):
    return {"content": content, "status": status}


def test_checkpoint_lists_todo_summary(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)
    monkeypatch.setattr(tc, "read_todos", lambda sid, ws="": [
        _todo("A", "completed"), _todo("B", "in_progress"), _todo("C", "pending"),
    ])

    _inject_n(runner, 50)

    text = _text(_time_messages(session)[-1])
    assert "Checkpoint - 50 API calls in this turn. Todo: 1/3 completed; current: B (#2); next: C (#3)." in text
    assert "reassess the approach." in text
    assert "mark it completed with todo_write" in text


def test_checkpoint_current_last_item_has_no_next(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)
    monkeypatch.setattr(tc, "read_todos", lambda sid, ws="": [
        _todo("A", "completed"), _todo("B", "in_progress"),
    ])

    _inject_n(runner, 50)

    text = _text(_time_messages(session)[-1])
    assert "Todo: 1/2 completed; current: B (#2)." in text
    assert "next:" not in text


def test_checkpoint_no_todo_list_line(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)
    monkeypatch.setattr(tc, "read_todos", lambda sid, ws="": [])

    _inject_n(runner, 50)

    text = _text(_time_messages(session)[-1])
    assert "Checkpoint - 50 API calls in this turn." in text
    assert tc.NO_TODO_LINE in text
    assert "Todo:" not in text
    assert "reassess the approach" not in text


def test_checkpoint_read_todos_failure_keeps_checkpoint_line(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    def boom(sid, ws=""):
        raise OSError("disk")

    monkeypatch.setattr(tc, "read_todos", boom)

    _inject_n(runner, 50)

    text = _text(_time_messages(session)[-1])
    assert "Checkpoint - 50 API calls in this turn." in text
    assert "Todo:" not in text
    assert tc.NO_TODO_LINE not in text
    assert tc.ADVICE_LINES[0] in text


def test_checkpoint_strong_hint_after_two_stagnant_checkpoints(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)
    monkeypatch.setattr(tc, "read_todos", lambda sid, ws="": [
        _todo("A", "in_progress"), _todo("B", "pending"),
    ])

    _inject_n(runner, 50)
    assert tc.STAGNANT_LINE not in _text(_time_messages(session)[-1])
    assert session.metadata["time_context"]["checkpoint"]["stagnant_count"] == 0

    _inject_n(runner, 50)  # step 100
    assert tc.STAGNANT_LINE not in _text(_time_messages(session)[-1])
    assert session.metadata["time_context"]["checkpoint"]["stagnant_count"] == 1

    _inject_n(runner, 50)  # step 150
    text = _text(_time_messages(session)[-1])
    assert tc.STAGNANT_LINE in text
    assert text.index(tc.STAGNANT_LINE) < text.index(tc.ADVICE_LINES[0])
    assert session.metadata["time_context"]["checkpoint"]["stagnant_count"] == 2


def test_checkpoint_sig_change_resets_stagnant_count(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)
    todos = {"items": [_todo("A", "in_progress")]}
    monkeypatch.setattr(tc, "read_todos", lambda sid, ws="": list(todos["items"]))

    _inject_n(runner, 100)  # step 50、100：未变 → stagnant=1
    assert session.metadata["time_context"]["checkpoint"]["stagnant_count"] == 1

    todos["items"] = [_todo("A", "completed"), _todo("B", "in_progress")]
    _inject_n(runner, 50)  # step 150：变了 → 清零
    text = _text(_time_messages(session)[-1])
    assert tc.STAGNANT_LINE not in text
    assert "current: B (#2)" in text
    assert session.metadata["time_context"]["checkpoint"]["stagnant_count"] == 0


# ─── 作用域门控 ──────────────────────────────────────────────────────


def test_time_anchor_does_not_advance_last_step(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    tc.inject(runner)  # step 1
    assert session.metadata["time_context"]["checkpoint"]["last_step"] == 0

    clock = {"n": 48}
    def _now():
        clock["n"] += 1
        return BASE + clock["n"]
    monkeypatch.setattr(tc, "_now", _now)
    _inject_n(runner, 49)  # step 2..50

    assert len(_time_messages(session)) == 2
    assert "Checkpoint - 50 API calls in this turn." in _text(_time_messages(session)[-1])


def test_worker_autonomous_not_injected(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "do task", {"pinned": True}))
    runner = _runner(session, role="worker", mode="autonomous", turn_id="exec1")
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    _inject_n(runner, 60)

    assert _time_messages(session) == []
    assert "time_context" not in session.metadata


def test_non_master_interactive_not_injected(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session, role="lite", mode="interactive")
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    _inject_n(runner, 60)

    assert _time_messages(session) == []
    assert "time_context" not in session.metadata


def test_cron_channel_not_injected(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None), metadata={"channel": "cron"})
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    _inject_n(runner, 60)

    assert _time_messages(session) == []
    assert "time_context" not in session.metadata


def test_cron_run_active_contextvar_not_injected(tmp_path, monkeypatch):
    from core.cron.runtime import cron_run_active

    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session, role="master", mode="interactive")
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    token = cron_run_active.set(True)
    try:
        _inject_n(runner, 50)
    finally:
        cron_run_active.reset(token)

    assert _time_messages(session) == []
    assert "time_context" not in session.metadata


# ─── 格式 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("seconds,expected", [
    (0, "0s"),
    (-5, "0s"),
    (45, "45s"),
    (60, "1m 0s"),
    (600, "10m 0s"),
    (3600, "1h 0s"),
    (3661, "1h 1m 1s"),
    (90061, "1d 1h 1m 1s"),
])
def test_format_duration(seconds, expected):
    assert tc.format_duration(seconds) == expected


def test_format_timestamp_is_iso_with_numeric_offset():
    import re

    text = tc.format_timestamp(BASE)
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}$", text)


# ─── 配置 ────────────────────────────────────────────────────────────


def test_system_config_turn_checkpoint_every_steps():
    from core.config import SystemConfig

    assert SystemConfig().turn_checkpoint_every_steps == 50
    assert SystemConfig.from_dict({}).turn_checkpoint_every_steps == 50
    assert SystemConfig.from_dict(
        {"turn_checkpoint_every_steps": 0}
    ).turn_checkpoint_every_steps == 0
    assert SystemConfig.from_dict(
        {"turn_checkpoint_every_steps": -5}
    ).turn_checkpoint_every_steps == 0
    assert SystemConfig.from_dict(
        {"turn_checkpoint_every_steps": "abc"}
    ).turn_checkpoint_every_steps == 50
    cfg = SystemConfig.from_dict({"turn_checkpoint_every_steps": 120})
    assert cfg.to_dict()["turn_checkpoint_every_steps"] == 120
    assert SystemConfig.from_dict(cfg.to_dict()).turn_checkpoint_every_steps == 120
    # 旧字段被忽略
    legacy = SystemConfig.from_dict({"time_context_interval_seconds": 120})
    assert legacy.turn_checkpoint_every_steps == 50
    assert "time_context_interval_seconds" not in legacy.to_dict()


# ─── 过滤、持久化与投影 ──────────────────────────────────────────────────


def test_time_message_filters_and_persistence(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "real question", None))
    runner = _runner(session)
    monkeypatch.setattr(tc, "_now", lambda: BASE)
    tc.inject(runner)

    msg = _time_messages(session)[0]
    assert is_real_user_input(msg) is False
    assert preview_from_messages(session.messages) == "real question"
    assert is_ui_history_message(msg) is False

    line = jsonl_line(msg, 2)
    assert line["meta"]["time_context"] is True
    restored = message_from_line(line, None, 2)
    assert restored["_meta"]["time_context"] is True

    # 持久化后 UI 历史与时间线都不显示读数
    session.save(force=True)
    assert [m["content"] for m in load_history_messages(session.session_dir)] == [
        "real question"
    ]
    events = build_timeline(session.session_dir)["events"]
    assert [e["snippet"] for e in events if e["type"] == "user"] == ["real question"]


def test_time_message_survives_turn_projection_and_skips_compaction_split():
    messages = [
        {"role": "user", "content": "q1", "_meta": {}},
        {"role": "user", "content": [{"type": "text", "text": "reading"}],
         "_meta": {"time_context": True}},
        {"role": "assistant", "content": "a1", "_meta": {}},
        {"role": "user", "content": "q2", "_meta": {}},
    ]
    store = ConversationStore(messages=messages)
    view = store.get_messages_with_header()
    assert any((m.get("_meta") or {}).get("time_context") for m in view)

    split_messages = [
        {"role": "user", "content": [{"type": "text", "text": "real 1"}], "_meta": {}},
        {"role": "user", "content": [{"type": "text", "text": "reading"}],
         "_meta": {"time_context": True}},
        {"role": "user", "content": [{"type": "text", "text": "real 2"}], "_meta": {}},
    ]
    # 读数不占 KEEP_USER_MESSAGES 名额：只有 2 条真实 user 消息，keep=2 无需切分
    assert ConversationStore.find_split_by_user_messages(split_messages, 2) == 0


def test_registered_hook_injects_end_to_end(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    bus = HookBus()
    tc.register(bus)
    bus.freeze()
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    bus.waterfall("agent/pre-step", state=runner, n=1)

    messages = _time_messages(session)
    assert len(messages) == 1
    assert "Time sampled while preparing turn 1, step 1:" in _text(messages[0])


def test_workflow_step_execution_view_hides_time_context(tmp_path):
    from web.session_history import _step_session_execution

    sessions_dir = tmp_path / "sessions"
    session = SessionStore.create_new_session(
        sessions_dir, "[工作流] 步骤",
        metadata={"hidden": True, "workflow": {"workflow_id": "w1", "step_id": "s1"}},
    )
    session.add_message("user", "# 工作流「示例」· 第 1/1 步：做事\n\n## 本步要求\n做事")
    session.add_message(
        "user",
        [{"type": "text", "text": "<system-reminder>\ntime</system-reminder>"}],
        meta={"time_context": True},
    )
    session.add_message("assistant", "完成")
    session.save(force=True)

    payload = _step_session_execution(session.session_id, sessions_dir)
    assert payload is not None
    assert len(payload["messages"]) == 2
    assert all(
        not (m.get("_meta") or {}).get("time_context")
        for m in payload["messages"]
    )
