"""内核钩子契约测试（P0）。

验证 §4.1 的四种调度语义与 §4.2 的钩子点声明。真实回合的钩子序列断言
在 P1 接入 loop 后再加（届时才会有监听器）。
"""

from unittest.mock import MagicMock, patch

import pytest

from core.kernel.contracts import (
    HOOK_POINTS,
    WIRED_HOOK_POINTS,
    HookSemantics,
)
from core.kernel.hooks import HookBus, HookRegistrationError


@pytest.fixture
def bus():
    b = HookBus()
    yield b
    b.freeze()


# ─── 钩子点声明 ─────────────────────────────────────────────────────


def test_hook_points_match_design():
    """钩子点全集 = 已接线集合（未接线的点不声明）。"""
    assert HOOK_POINTS == WIRED_HOOK_POINTS
    assert len(HOOK_POINTS) == 11
    assert HOOK_POINTS["turn/stopping"] is HookSemantics.SERIAL
    assert HOOK_POINTS["turn/start"] is HookSemantics.WATERFALL
    for hook in ("session/start", "session/end", "subagent/start", "subagent/end"):
        assert HOOK_POINTS[hook] is HookSemantics.EMIT


def test_every_wired_hook_has_a_dispatch_site():
    """WIRED 集合里的每个点都能在 core/ 里找到分发调用。

    防止「声明已接线但忘了插分发」——reserved 点不在此列（它们故意没有落点）。
    """
    import pathlib
    import re

    core_dir = pathlib.Path(__file__).resolve().parent.parent / "core"
    source = "\n".join(
        p.read_text(encoding="utf-8") for p in core_dir.rglob("*.py")
    )
    for hook in WIRED_HOOK_POINTS:
        # 分发调用把钩子名作为实参：hooks_bridge.emit(runner, "<hook>")、bus.emit("<hook>")，
        # 或经本地 helper（如 _emit_session_lifecycle(runner, "<hook>")）。跨行匹配，
        # 允许一个调用内的其它实参（不含右括号的短片段）。
        pattern = re.compile(
            r'[\w.]+\s*\([^)]{0,300}?"' + re.escape(hook) + r'"', re.S
        )
        assert pattern.search(source), f"WIRED 钩子 {hook} 找不到分发调用"


def test_semantics_mismatch_rejected(bus):
    """用与声明不符的语义分发，必须报错（§十三 #7）。"""
    bus.on("turn/stopping", lambda **kw: None)      # 声明 serial
    bus.freeze()
    with pytest.raises(RuntimeError, match="语义"):
        bus.emit("turn/stopping")


def test_emit_hook_rejects_waterfall(bus):
    bus.on("turn/end", lambda **kw: None)            # 声明 emit
    bus.freeze()
    with pytest.raises(RuntimeError, match="语义"):
        bus.waterfall("turn/end")


def test_unwired_hook_point_is_rejected(bus):
    """未接线的钩子点不在契约里，注册直接报错而不是静默接受。"""
    with pytest.raises(HookRegistrationError, match="未声明"):
        bus.on("tools/pre-execute", lambda **kw: None)


def test_unknown_hook_rejected(bus):
    with pytest.raises(HookRegistrationError, match="未声明"):
        bus.on("turn/nonexistent", lambda **kw: None)


def test_registration_after_freeze_rejected(bus):
    bus.freeze()
    with pytest.raises(HookRegistrationError, match="已冻结"):
        bus.on("turn/start", lambda **kw: None)


def test_dispatch_before_freeze_rejected():
    bus = HookBus()
    bus.on("turn/start", lambda **kw: None)
    with pytest.raises(RuntimeError, match="未冻结"):
        bus.emit("turn/start")


# ─── emit ───────────────────────────────────────────────────────────


def test_emit_calls_all_in_priority_order(bus):
    seen = []
    bus.on("turn/end", lambda **kw: seen.append("late"), priority=90)
    bus.on("turn/end", lambda **kw: seen.append("early"), priority=10)
    bus.freeze()
    bus.emit("turn/end")
    assert seen == ["early", "late"]


def test_emit_ignores_return_values(bus):
    bus.on("turn/end", lambda **kw: "重写")
    bus.freeze()
    assert bus.emit("turn/end") is None


def test_emit_swallows_exceptions(bus):
    seen = []

    def boom(**kw):
        raise RuntimeError("观察者炸了")

    bus.on("turn/end", boom, priority=10)
    bus.on("turn/end", lambda **kw: seen.append("after"), priority=20)
    bus.freeze()
    bus.emit("turn/end")          # 不应抛出
    assert seen == ["after"]      # 后续监听器照常执行


# ─── waterfall ──────────────────────────────────────────────────────


def test_waterfall_short_circuits_on_non_none(bus):
    seen = []
    bus.on("turn/start", lambda **kw: "第一个结果", priority=10)
    bus.on("turn/start", lambda **kw: seen.append("不该执行"), priority=20)
    bus.freeze()
    assert bus.waterfall("turn/start") == "第一个结果"
    assert seen == []


def test_waterfall_passes_through_on_none(bus):
    """返回 None = 交棒给下一个监听器。"""
    bus.on("turn/start", lambda **kw: None, priority=10)
    bus.on("turn/start", lambda **kw: "第二个结果", priority=20)
    bus.freeze()
    assert bus.waterfall("turn/start") == "第二个结果"


def test_waterfall_default_when_all_delegate(bus):
    bus.on("turn/start", lambda **kw: None)
    bus.freeze()
    assert bus.waterfall("turn/start", default="默认") == "默认"


def test_waterfall_skips_failing_listener_by_default(bus):
    def boom(**kw):
        raise RuntimeError("坏了")

    bus.on("turn/start", boom, priority=10)
    bus.on("turn/start", lambda **kw: "后面接管", priority=20)
    bus.freeze()
    assert bus.waterfall("turn/start") == "后面接管"


def test_waterfall_fail_closed_reraises(bus):
    def boom(**kw):
        raise RuntimeError("安全钩子坏了")

    # 用一个 waterfall 点（turn/start）验证 fail_closed 本身。
    bus.on("turn/start", boom)
    bus.freeze()
    with pytest.raises(RuntimeError, match="安全钩子坏了"):
        bus.waterfall("turn/start", fail_closed=True)


def test_waterfall_passes_payload(bus):
    got = {}

    def capture(**kw):
        got.update(kw)
        return "ok"

    bus.on("turn/start", capture)
    bus.freeze()
    bus.waterfall("turn/start", state="S", interface="web")
    assert got == {"state": "S", "interface": "web"}


# ─── waterfall 聚合策略（deny_wins）─────────────────────────────────


def _is_deny(result) -> bool:
    """示例判定：Allow 继续放行，Deny 一票否决。"""
    return result == "deny"


def test_deny_wins_stops_at_first_deny(bus):
    """deny_wins：遇到 deny 立即返回，后面的监听器不再执行。"""
    seen = []
    bus.on("turn/start", lambda **kw: seen.append("a") or "allow", priority=10)
    bus.on("turn/start", lambda **kw: seen.append("b") or "deny", priority=20)
    bus.on("turn/start", lambda **kw: seen.append("c") or "deny", priority=30)
    bus.freeze()
    assert bus.waterfall("turn/start", on_deny=_is_deny) == "deny"
    assert seen == ["a", "b"]


def test_deny_wins_passes_when_nobody_denies(bus):
    """deny_wins：没人否决时返回 default，不被中间的非 None 截断。"""
    seen = []
    bus.on("turn/start", lambda **kw: seen.append("a") or "allow", priority=10)
    bus.on("turn/start", lambda **kw: seen.append("b") or "ask", priority=20)
    bus.freeze()
    assert bus.waterfall("turn/start", on_deny=_is_deny, default="pass") == "pass"
    assert seen == ["a", "b"]


def test_first_policy_is_default_and_unchanged(bus):
    """不传 on_deny 时保持 first：首个非 None 即返回。"""
    bus.on("turn/start", lambda **kw: "allow", priority=10)
    bus.on("turn/start", lambda **kw: "deny", priority=20)
    bus.freeze()
    assert bus.waterfall("turn/start") == "allow"


def test_deny_wins_with_no_listeners_returns_default(bus):
    bus.freeze()
    assert bus.waterfall("turn/start", on_deny=_is_deny, default="pass") == "pass"


# ─── around ─────────────────────────────────────────────────────────


@pytest.fixture
def around_bus(bus, monkeypatch):
    """around 语义单测用的临时声明点（生产当前没有 around 类型的已接线钩子）。"""
    from core.kernel import hooks as hooks_mod

    monkeypatch.setitem(hooks_mod.HOOK_POINTS, "test/around", HookSemantics.AROUND)
    yield bus


def test_around_wraps_call_in_order(around_bus):
    """around 是中间件链：先注册的在外层（包装后注册的）。"""
    order = []

    def outer(**kw):
        order.append("outer-in")
        result = kw["call_next"]()
        order.append("outer-out")
        return result

    def inner(**kw):
        order.append("inner-in")
        result = kw["call_next"]()
        order.append("inner-out")
        return result

    around_bus.on("test/around", outer, priority=10)
    around_bus.on("test/around", inner, priority=20)
    around_bus.freeze()

    result = around_bus.around("test/around", lambda: order.append("execute") or "done")
    assert result == "done"
    assert order == ["outer-in", "inner-in", "execute", "inner-out", "outer-out"]


def test_around_without_listeners_calls_directly(around_bus):
    around_bus.freeze()
    assert around_bus.around("test/around", lambda: "直接结果") == "直接结果"


# ─── serial ─────────────────────────────────────────────────────────


def test_serial_propagates_exceptions(bus):
    """收口决策不允许被静默吞掉。"""

    def boom(**kw):
        raise RuntimeError("收口失败")

    bus.on("turn/stopping", boom)
    bus.freeze()
    with pytest.raises(RuntimeError, match="收口失败"):
        bus.serial("turn/stopping")


def test_serial_runs_in_order(bus):
    seen = []
    bus.on("turn/stopping", lambda **kw: seen.append(1), priority=10)
    bus.on("turn/stopping", lambda **kw: seen.append(2), priority=20)
    bus.freeze()
    bus.serial("turn/stopping")
    assert seen == [1, 2]


# ─── 空总线 ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("hook,method", [("turn/end", "emit"), ("turn/stopping", "serial")])
def test_empty_bus_is_noop(bus, hook, method):
    bus.freeze()
    assert getattr(bus, method)(hook) is None


def test_empty_waterfall_returns_default(bus):
    bus.freeze()
    assert bus.waterfall("turn/start") is None
