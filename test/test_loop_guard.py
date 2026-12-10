"""loop_guard 提供者：循环重复检测的阈值、豁免与警告文案。

原实现是 ``Loop._check_loop_repetition``，P1 第 1 步搬进提供者。
行为必须与搬家前逐项一致（等价搬迁）。
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.kernel import HookBus
from core.runtime.providers import loop_guard
from core.session_runner_runtime.loop import LoopTurnState


def _runner():
    return SimpleNamespace(role="master", _exec_id="exec-1")


def _state(sig, repeats=3, warned_at=0):
    return LoopTurnState(
        loop_history=[("", sig)] * repeats,
        loop_warned_at=warned_at,
    )


def _capture(sig, repeats=3, warned_at=0):
    """跑一次 check，返回注入的系统事件文本。"""
    seen = []
    with patch("core.session_runner_runtime.events.add_system_event",
               side_effect=lambda r, text, meta: seen.append(text)):
        state = _state(sig, repeats, warned_at)
        loop_guard.check(_runner(), state)
    return seen, state


# ─── 豁免 ───────────────────────────────────────────────────────────


def test_clock_sleep_exempt():
    seen, _ = _capture((("clock", '{"action": "sleep", "seconds": 1}'),))
    assert seen == []


@pytest.mark.parametrize("name,args", [
    ("agent", '{"action": "status", "agent_id": "a"}'),
    ("agent", '{"action": "list"}'),
    ("message_bus", '{"action": "check"}'),
    ("message_bus", '{"action": "receive"}'),
    ("workflow", '{"action": "status"}'),
    ("cron", '{"action": "history", "job_id": "j"}'),
    ("browser_wait_for", '{"selector": "#x"}'),
    ("bash", '{"command": "sleep 5"}'),
    ("bash", '{"command": "sleep 0.5"}'),
])
def test_wait_calls_are_exempt(name, args):
    seen, _ = _capture(((name, args),))
    assert seen == []


def test_clock_now_warns():
    """clock now 秒回，不构成「等待」，应照常警告。"""
    seen, _ = _capture((("clock", '{"action": "now"}'),))
    assert seen and "操作重复警告" in seen[0]


def test_non_sleep_bash_warns():
    seen, _ = _capture((("bash", '{"command": "ls -la"}'),))
    assert seen and "操作重复警告" in seen[0]


# ─── 阈值 ───────────────────────────────────────────────────────────


def test_below_three_no_warning():
    seen, _ = _capture((("bash", '{"command": "ls"}'),), repeats=2)
    assert seen == []


def test_three_triggers_first_warning():
    seen, state = _capture((("bash", '{"command": "ls"}'),), repeats=3)
    assert len(seen) == 1
    assert "操作重复警告" in seen[0]
    assert state.loop_warned_at == 3


def test_six_triggers_second_warning():
    """已有 3 的警告记录，连续 6 次时再警告一次。"""
    seen, state = _capture((("bash", '{"command": "ls"}'),), repeats=6, warned_at=3)
    assert len(seen) == 1
    assert state.loop_warned_at == 6


def test_ten_triggers_strong_warning():
    seen, state = _capture((("bash", '{"command": "ls"}'),), repeats=10, warned_at=6)
    assert len(seen) == 1
    assert "严重重复警告" in seen[0]
    assert state.loop_warned_at == 10


def test_no_repeat_warning_after_last_threshold():
    """已达 10 次阈值后不再重复注入。"""
    seen, _ = _capture((("bash", '{"command": "ls"}'),), repeats=15, warned_at=10)
    assert seen == []


def test_interrupted_sequence_resets_count():
    """末尾连续计数：中途夹了其他签名即中断。"""
    different = (("grep", '{"pattern": "x"}'),)
    sig = (("bash", '{"command": "ls"}'),)
    state = LoopTurnState(loop_history=[("", sig), ("", sig), ("", different)])
    seen = []
    with patch("core.session_runner_runtime.events.add_system_event",
               side_effect=lambda r, text, meta: seen.append(text)):
        loop_guard.check(_runner(), state)
    assert seen == []


# ─── 描述格式 ───────────────────────────────────────────────────────


def test_format_tool_sig_truncates_long_values():
    sig = (("grep", '{"pattern": "' + "x" * 100 + '"}'),)
    text = loop_guard.format_tool_sig(sig)
    assert "..." in text
    assert len(text) < 120


def test_format_tool_sig_no_args():
    assert loop_guard.format_tool_sig((("todo", "{}"),)) == "`todo`"


# ─── 注册 ───────────────────────────────────────────────────────────


def test_register_hooks_pre_step():
    bus = HookBus()
    loop_guard.register(bus)
    bus.freeze()
    assert bus.has("agent/pre-step")


def test_pre_step_listener_runs_check():
    """通过总线触发时也加载荷里的 loop_state 执行检查。"""
    bus = HookBus()
    loop_guard.register(bus)
    bus.freeze()
    runner = _runner()
    state = _state((("bash", '{"command": "ls"}'),))
    seen = []
    with patch("core.session_runner_runtime.events.add_system_event",
               side_effect=lambda r, text, meta: seen.append(text)):
        bus.waterfall("agent/pre-step", state=runner, pending=[], loop_state=state)
    assert seen and "操作重复警告" in seen[0]
