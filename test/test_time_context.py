"""time_context 提供者：时间读数注入、间隔门控、回合/步号与过滤。

读数是一条 user 角色的 ``<system-reminder>`` 消息（英文、中性），带
``_meta.time_context``；按会话最小间隔注入，状态存 ``session.metadata``。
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


def _session(tmp_path, *messages):
    session = SessionStore.create_new_session(tmp_path / "sessions", "Time Context")
    for role, content, meta in messages:
        session.add_message(role, content, meta=meta)
    return session


def _runner(session, *, interval=600, turn_id="t1"):
    return SimpleNamespace(
        session=session,
        messages=session.messages,
        current_turn_id=turn_id,
        config=SimpleNamespace(
            system=SimpleNamespace(time_context_interval_seconds=interval),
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


# ─── 注册与优先级 ───────────────────────────────────────────────────


def test_priority_order_and_registration():
    assert (PRE_STEP_BUDGET < PRE_STEP_NOTIFICATIONS < PRE_STEP_USER_QUEUE
            < PRE_STEP_TIME_CONTEXT < PRE_STEP_DEFAULT)
    bus = HookBus()
    tc.register(bus)
    bus.freeze()
    assert bus.has("agent/pre-step")


# ─── 首次注入与间隔门控 ─────────────────────────────────────────────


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
    assert msg["_meta"]["time_context"] is True

    state = session.metadata["time_context"]
    assert state["turn"] == 1
    assert state["step"] == 1
    assert state["last_injection_at"] == BASE
    assert state["last_turn_injection_at"] == BASE


def test_interval_gate_and_step_context_elapsed(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
    clock = {"now": BASE}
    monkeypatch.setattr(tc, "_now", lambda: clock["now"])

    tc.inject(runner)
    assert len(_time_messages(session)) == 1

    # 599 秒内跳过，但步号照常递增
    clock["now"] = BASE + 599
    tc.inject(runner)
    assert len(_time_messages(session)) == 1
    state = session.metadata["time_context"]
    assert state["step"] == 2
    assert state["last_injection_at"] == BASE

    # 满 600 秒注入，基线 = 本回合上次读数
    clock["now"] = BASE + 600
    tc.inject(runner)
    messages = _time_messages(session)
    assert len(messages) == 2
    text = _text(messages[-1])
    assert "Time sampled while preparing turn 1, step 3:" in text
    assert "Elapsed since the preceding step context: 10m 0s." in text
    assert session.metadata["time_context"]["last_turn_injection_at"] == BASE + 600


def test_interval_zero_injects_every_step(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session, interval=0)
    monkeypatch.setattr(tc, "_now", lambda: BASE)

    tc.inject(runner)
    tc.inject(runner)

    messages = _time_messages(session)
    assert len(messages) == 2
    assert "step 1:" in _text(messages[0])
    assert "step 2:" in _text(messages[1])
    assert "Elapsed since the preceding step context: 0s." in _text(messages[1])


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


def test_new_turn_still_gated_by_session_interval(tmp_path, monkeypatch):
    session = _session(
        tmp_path,
        ("user", "q1", None),
        ("assistant", "a1", None),
        ("user", "q2", None),
    )
    session.metadata["time_context"] = {
        "turn_id": "t1",
        "turn": 1,
        "step": 2,
        "last_injection_at": BASE + 900,
        "last_turn_injection_at": BASE + 900,
    }
    runner = _runner(session, turn_id="t2")
    monkeypatch.setattr(tc, "_now", lambda: BASE + 1000)  # 100s < 600s

    tc.inject(runner)

    assert _time_messages(session) == []
    state = session.metadata["time_context"]
    assert state["turn"] == 2 and state["step"] == 1
    assert state["last_turn_injection_at"] is None
    assert state["last_injection_at"] == BASE + 900


def test_autonomous_pinned_task_is_turn_boundary(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "do task", {"pinned": True}))
    session.messages[0]["_meta"]["created_at"] = _ts(BASE)
    runner = _runner(session, turn_id="exec1")
    monkeypatch.setattr(tc, "_now", lambda: BASE + 50)

    tc.inject(runner)

    text = _text(_time_messages(session)[0])
    # pinned 任务是本回合边界本身，不当作「之前的模型可见消息」
    assert "Elapsed since the preceding model-visible message: unavailable." in text


def test_clock_backward_is_not_suppressed_and_clamps_elapsed(tmp_path, monkeypatch):
    session = _session(tmp_path, ("user", "hi", None))
    runner = _runner(session)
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


def test_system_config_time_context_interval():
    from core.config import SystemConfig

    assert SystemConfig().time_context_interval_seconds == 600
    assert SystemConfig.from_dict({}).time_context_interval_seconds == 600
    assert SystemConfig.from_dict(
        {"time_context_interval_seconds": 0}
    ).time_context_interval_seconds == 0
    assert SystemConfig.from_dict(
        {"time_context_interval_seconds": -5}
    ).time_context_interval_seconds == 0
    assert SystemConfig.from_dict(
        {"time_context_interval_seconds": "abc"}
    ).time_context_interval_seconds == 600
    cfg = SystemConfig.from_dict({"time_context_interval_seconds": 120})
    assert cfg.to_dict()["time_context_interval_seconds"] == 120
    assert SystemConfig.from_dict(cfg.to_dict()).time_context_interval_seconds == 120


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