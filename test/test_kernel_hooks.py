"""内核钩子契约测试（P0）。

验证 §4.1 的四种调度语义与 §4.2 的钩子点声明。真实回合的钩子序列断言
在 P1 接入 loop 后再加（届时才会有监听器）。
"""

from unittest.mock import MagicMock, patch

import pytest

from core.kernel.contracts import (
    HOOK_POINTS,
    RESERVED_HOOK_POINTS,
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
    """14 个钩子点与设计文档 §4.2 逐项一致。"""
    assert len(HOOK_POINTS) == 14
    assert HOOK_POINTS["tools/pre-execute"] is HookSemantics.SERIAL
    assert HOOK_POINTS["tools/execute"] is HookSemantics.AROUND
    assert HOOK_POINTS["turn/stopping"] is HookSemantics.SERIAL
    assert HOOK_POINTS["llm/stream"] is HookSemantics.EMIT
    assert HOOK_POINTS["turn/start"] is HookSemantics.WATERFALL


def test_hook_points_split_wired_and_reserved():
    """全集 = 已接线 ∪ 预留，两者不相交；预留集合是有意未接的点。"""
    assert set(HOOK_POINTS) == set(WIRED_HOOK_POINTS) | set(RESERVED_HOOK_POINTS)
    assert not (set(WIRED_HOOK_POINTS) & set(RESERVED_HOOK_POINTS))
    # 语义以全集为准，拆出的子集不得改写语义
    for name, sem in WIRED_HOOK_POINTS.items():
        assert HOOK_POINTS[name] is sem
    for name, sem in RESERVED_HOOK_POINTS.items():
        assert HOOK_POINTS[name] is sem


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
        # 分发调用形如 hooks_bridge.<sem>(..., "<hook>" ...)，跨行也要匹配
        pattern = re.compile(r'hooks_bridge\.\w+\([^)]*"' + re.escape(hook) + r'"', re.S)
        assert pattern.search(source), f"WIRED 钩子 {hook} 找不到分发调用"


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

    bus.on("tools/pre-execute", boom)
    bus.freeze()
    with pytest.raises(RuntimeError, match="安全钩子坏了"):
        bus.waterfall("tools/pre-execute", fail_closed=True)


def test_waterfall_passes_payload(bus):
    got = {}

    def capture(**kw):
        got.update(kw)
        return "ok"

    bus.on("turn/start", capture)
    bus.freeze()
    bus.waterfall("turn/start", state="S", interface="web")
    assert got == {"state": "S", "interface": "web"}


# ─── around ─────────────────────────────────────────────────────────


def test_around_wraps_call_in_order(bus):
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

    bus.on("tools/execute", outer, priority=10)
    bus.on("tools/execute", inner, priority=20)
    bus.freeze()

    result = bus.around("tools/execute", lambda: order.append("execute") or "done")
    assert result == "done"
    assert order == ["outer-in", "inner-in", "execute", "inner-out", "outer-out"]


def test_around_without_listeners_calls_directly(bus):
    bus.freeze()
    assert bus.around("tools/execute", lambda: "直接结果") == "直接结果"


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


@pytest.mark.parametrize("method", ["emit", "serial"])
def test_empty_bus_is_noop(bus, method):
    bus.freeze()
    getattr(bus, method)("turn/end")


def test_empty_waterfall_returns_default(bus):
    bus.freeze()
    assert bus.waterfall("turn/start") is None


# ─── 循环插桩：钩子触发序列 ─────────────────────────────────────────
#
# P0 只在 loop 里插空转调用；这里用真实 SessionRunner（conftest 的 runner fixture）
# + 假 LLM 断言序列，保证「插桩顺序 == §4.5 固定表」这一契约不被悄悄改掉。

def _text_response(text="完成"):
    resp = MagicMock()
    resp.get_tool_calls.return_value = []
    resp.get_text.return_value = text
    resp.content_as_dicts.return_value = [{"type": "text", "text": text}]
    resp.model = "mock-model"
    return resp


def _tool_response():
    tc = MagicMock()
    tc.name = "bash"
    tc.id = "toolu_1"
    tc.parse_arguments.return_value = {}
    resp = MagicMock()
    resp.get_tool_calls.return_value = [tc]
    resp.content_as_dicts.return_value = [
        {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {}}
    ]
    resp.get_text.return_value = "调用工具"
    resp.model = "mock-model"
    return resp


def _recording_bus():
    """记录被触发的钩子点名。

    ``around`` 钩子必须调用 ``call_next()``，否则中间件会吞掉真实调用——
    这本身就是 around 的契约，记录器必须遵守。
    """
    bus = HookBus()
    seen = []
    for hook, sem in HOOK_POINTS.items():
        if sem is HookSemantics.AROUND:
            def around(call_next, _h=hook, **kw):
                seen.append(_h)
                return call_next()
            bus.on(hook, around, priority=50)
        else:
            bus.on(hook, lambda _h=hook, **kw: seen.append(_h), priority=50)
    return bus, seen


class TestLoopHookSequence:
    def test_interactive_turn_sequence(self, runner):
        """交互回合：turn/start → pre-step → … → turn/stopping → turn/end。"""
        bus, seen = _recording_bus()
        bus.freeze()
        runner._hook_bus = bus
        with patch.object(runner, "_call_llm", return_value=_text_response()):
            runner.run("你好")
        assert seen[0] == "turn/start"
        assert seen[-1] == "turn/end"
        assert "agent/pre-step" in seen
        assert "turn/stopping" in seen
        assert "llm/pre-call" in seen

    def test_turn_stopping_fires_once_per_turn_with_tools(self, runner):
        """一批普通工具之后回合继续，turn/stopping 仍只在回合真正收口时发一次。

        回归：P3.5 曾在工具批之后无条件发 turn/stopping，导致「工具批 + 末尾
        纯文本收尾」的回合收到两次——一次在批后、一次在无工具调用分支。
        """
        bus, seen = _recording_bus()
        bus.freeze()
        runner._hook_bus = bus
        seq = [_tool_response(), _text_response()]
        with patch.object(runner, "_call_llm", side_effect=seq), \
             patch("core.session_runner_runtime.tool_batch.execute_tool_calls",
                   return_value=[{"type": "tool_result", "tool_use_id": "toolu_1",
                                  "content": "ok", "_meta": {}}]):
            runner.run("执行")
        assert "step/end" in seen
        # 普通工具批不结束回合；只有第二轮无工具调用的收口发一次
        assert seen.count("turn/stopping") == 1

    def test_runner_always_has_frozen_bus(self, runner):
        """每个 runner 装配后都带冻结的总线（P1 起提供者从这里接入）。"""
        bus = getattr(runner, "_hook_bus", None)
        assert bus is not None
        assert bus.has("agent/pre-step")   # loop_guard 已注册

    def test_bus_can_be_removed_without_breaking_turn(self, runner):
        """总线缺失时循环照常运行（bridge 必须容忍 None）。"""
        runner._hook_bus = None
        with patch.object(runner, "_call_llm", return_value=_text_response()):
            runner.run("你好")

    def test_hook_exception_in_emit_does_not_break_turn(self, runner):
        """观察者抛异常不得打断回合。"""
        bus = HookBus()
        bus.on("turn/start", lambda **kw: (_ for _ in ()).throw(RuntimeError("炸")))
        bus.freeze()
        runner._hook_bus = bus
        with patch.object(runner, "_call_llm", return_value=_text_response()):
            runner.run("你好")


def test_turn_resume_fires_on_resume_path(runner):
    """turn/resume 在恢复路径分发：三条恢复路径都汇到 _resume_loop。"""
    from unittest.mock import patch

    seen = []

    class _Recorder:
        def __call__(self, **kw):
            seen.append(kw.get("reason"))
            return None

    bus, _ = _recording_bus()
    bus.on("turn/resume", _Recorder(), priority=10)
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner, "_call_llm", return_value=_text_response()):
        runner.resume_after_ask_user()

    assert seen == ["ask_user"]
