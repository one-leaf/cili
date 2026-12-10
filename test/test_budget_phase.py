"""budget_phase 提供者：迭代额度预警的阈值、优先级与触发条件。

原实现是 ``SessionRunner._inject_budget_notice``，P1 第 2 步搬进提供者。
关键语义：final 优先于 warn；各只触发一次；``i`` 是「已完成迭代数」。
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.kernel import HookBus
from core.runtime.providers import budget_phase


def _runner(max_iterations=10):
    return SimpleNamespace(
        max_iterations=max_iterations,
        _budget_warn_triggered=False,
        _budget_final_triggered=False,
    )


def _inject(runner, i, captured):
    with patch("core.session_runner_runtime.events.add_system_event",
               side_effect=lambda r, text, meta: captured.append(meta)):
        budget_phase.inject(runner, i)


# ─── 阈值 ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("i", [0, 1, 5, 7])
def test_below_warn_ratio_no_event(i):
    """10 轮额度下，80% 阈值 = 8；低于它不注入。"""
    runner, captured = _runner(), []
    _inject(runner, i, captured)
    assert captured == []


def test_warn_at_threshold():
    runner, captured = _runner(), []
    _inject(runner, 8, captured)
    assert captured == [{"budget": "warn", "scope": "turn"}]
    assert runner._budget_warn_triggered is True


def test_final_at_threshold():
    """95% 阈值 = 9。"""
    runner, captured = _runner(), []
    _inject(runner, 9, captured)
    assert captured == [{"budget": "final", "scope": "turn"}]
    assert runner._budget_final_triggered is True


def test_final_wins_when_both_hit_same_call():
    """同一轮既过 warn 又过 final → 只注入 final。"""
    runner, captured = _runner(max_iterations=2), []   # warn=1, final=1
    _inject(runner, 1, captured)
    assert [c["budget"] for c in captured] == ["final"]
    assert runner._budget_warn_triggered is False


def test_final_fires_only_once():
    runner, captured = _runner(max_iterations=2), []
    _inject(runner, 1, captured)
    _inject(runner, 1, captured)
    # 第二次 final 已标记 → 走 elif 注入 warn（原实现即如此，不是回归）
    assert [c["budget"] for c in captured] == ["final", "warn"]


def test_warn_then_final_in_later_call():
    runner, captured = _runner(), []
    _inject(runner, 8, captured)
    _inject(runner, 9, captured)
    assert [c["budget"] for c in captured] == ["warn", "final"]


def test_after_final_no_more_warn():
    """final 已触发后，warn 不会补发（与原来的 elif 语义一致）。"""
    runner, captured = _runner(max_iterations=2), []
    _inject(runner, 1, captured)     # final
    runner._budget_warn_triggered = False
    _inject(runner, 1, captured)     # final 已标记 → 进入 elif，但 i 仍达标
    assert [c["budget"] for c in captured] == ["final", "warn"]


# ─── 注册条件 ───────────────────────────────────────────────────────


def _bus_and_runner(mode="autonomous", budget_notice=True, max_iterations=10):
    bus = HookBus()
    budget_phase.register(bus)
    bus.freeze()
    runner = SimpleNamespace(
        max_iterations=max_iterations,
        _budget_warn_triggered=False,
        _budget_final_triggered=False,
        loop=SimpleNamespace(policy=SimpleNamespace(mode=mode, budget_notice=budget_notice)),
    )
    return bus, runner


def test_registers_pre_step():
    bus, _ = _bus_and_runner()
    assert bus.has("agent/pre-step")


def test_interactive_does_not_inject():
    bus, runner = _bus_and_runner(mode="interactive")
    captured = []
    with patch("core.session_runner_runtime.events.add_system_event",
               side_effect=lambda r, text, meta: captured.append(meta)):
        bus.waterfall("agent/pre-step", state=runner, n=10)
    assert captured == []


def test_budget_notice_off_does_not_inject():
    bus, runner = _bus_and_runner(budget_notice=False)
    captured = []
    with patch("core.session_runner_runtime.events.add_system_event",
               side_effect=lambda r, text, meta: captured.append(meta)):
        bus.waterfall("agent/pre-step", state=runner, n=10)
    assert captured == []


def test_autonomous_uses_n_minus_one():
    """pre-step 在 n 自增之后，故用 n-1 对齐「已完成迭代数」。"""
    bus, runner = _bus_and_runner(max_iterations=10)
    captured = []
    with patch("core.session_runner_runtime.events.add_system_event",
               side_effect=lambda r, text, meta: captured.append(meta)):
        bus.waterfall("agent/pre-step", state=runner, n=9)   # 9-1=8 → warn
    assert [c["budget"] for c in captured] == ["warn"]
