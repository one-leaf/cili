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


from test.support import make_text_response as _text_response
from test.support import make_llm_response as _real_text_response

# ─── 循环插桩：钩子触发序列 ─────────────────────────────────────────
#
# P0 只在 loop 里插空转调用；这里用真实 SessionRunner（conftest 的 runner fixture）
# + 假 LLM 断言序列，保证「插桩顺序 == §4.5 固定表」这一契约不被悄悄改掉。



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
        """交互回合：turn/start → pre-step → llm/pre-call → … → turn/stopping → turn/end。

        ``llm/pre-call`` 在 run_round 内分发（压缩之后），所以这里替换的是客户端
        调用而不是整个回合入口——否则钩子不会触发。
        """
        bus, seen = _recording_bus()
        bus.freeze()
        runner._hook_bus = bus
        with patch.object(runner.client, "chat",
                          return_value=_real_text_response()), \
             patch.object(runner.client, "chat_stream",
                          return_value=_real_text_response()), \
             patch.object(runner.turn_context, "check_and_compress"):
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
        with patch.object(runner.turn_context, "call_llm", side_effect=seq), \
             patch("core.session_runner_runtime.tool_batch.execute_tool_calls",
                   return_value=[{"type": "tool_result", "tool_use_id": "toolu_1",
                                  "content": "ok", "_meta": {}}]):
            runner.run("执行")
        assert "step/end" in seen
        # 普通工具批不结束回合；只有第二轮无工具调用的收口发一次
        assert seen.count("turn/stopping") == 1

    def test_step_end_fires_for_text_only_step(self, runner):
        """§十三 #15：纯文本（无工具）的一步也要发 step/end，had_tools=False。"""
        seen = []

        def rec(state, n, had_tools):
            seen.append(had_tools)

        from core.kernel import HookBus
        bus = HookBus()
        bus.on("step/end", rec)
        bus.freeze()
        runner._hook_bus = bus
        with patch.object(runner.turn_context, "call_llm", return_value=_text_response()):
            runner.run("你好")
        assert seen == [False]

    def test_user_stop_does_not_fire_turn_stopping(self, runner):
        """用户停止不是「模型不再欠响应」：只发 step/end，不发 turn/stopping。

        turn/stopping 的语义是「模型决定收口」；停止、LLM 错误、额度耗尽都
        不由模型决定，不应给监听器假信号（§4.2 #12）。
        """
        stopping, steps = [], []
        bus = HookBus()
        bus.on("turn/stopping", lambda **kw: stopping.append(kw.get("n")))
        bus.on("step/end", lambda **kw: steps.append(kw.get("n")))
        bus.freeze()
        runner._hook_bus = bus

        def fake_llm(*args, **kw):
            runner._stopped = True
            return _text_response()

        with patch.object(runner.turn_context, "call_llm", side_effect=fake_llm):
            runner.run("停")
        assert stopping == []
        assert steps, "停止出口仍应有 step/end"

    def test_stop_mid_batch_does_not_fire_turn_stopping(self, runner):
        """工具批中停止：同样只发 step/end。"""
        stopping, steps = [], []
        bus = HookBus()
        bus.on("turn/stopping", lambda **kw: stopping.append(kw.get("n")))
        bus.on("step/end", lambda **kw: steps.append(kw.get("n")))
        bus.freeze()
        runner._hook_bus = bus

        def fake_batch(self, tool_calls, state):
            self.runner._stopped = True
            return False

        with patch.object(runner.turn_context, "call_llm", return_value=_tool_response()), \
             patch.object(type(runner.loop), "_interactive_tool_batch", fake_batch):
            runner.run("停")
        assert stopping == []
        assert steps == [1]

    def test_runner_always_has_frozen_bus(self, runner):
        """每个 runner 装配后都带冻结的总线（P1 起提供者从这里接入）。"""
        bus = getattr(runner, "_hook_bus", None)
        assert bus is not None
        assert bus.has("agent/pre-step")   # loop_guard 已注册

    def test_bus_can_be_removed_without_breaking_turn(self, runner):
        """总线缺失时循环照常运行（bridge 必须容忍 None）。"""
        runner._hook_bus = None
        with patch.object(runner.turn_context, "call_llm", return_value=_text_response()):
            runner.run("你好")

    def test_hook_exception_in_emit_does_not_break_turn(self, runner):
        """观察者抛异常不得打断回合。"""
        bus = HookBus()
        bus.on("turn/start", lambda **kw: (_ for _ in ()).throw(RuntimeError("炸")))
        bus.freeze()
        runner._hook_bus = bus
        with patch.object(runner.turn_context, "call_llm", return_value=_text_response()):
            runner.run("你好")


def test_turn_start_reason_marks_new_and_resume(runner):
    """turn/start 的 reason 区分新回合与恢复回合（§十三 #11）。

    载荷含 ``interface`` / ``user_input``（T4.3 准入），监听器须用 ``**kw`` 接；
    严格签名会在分发时抛 TypeError 并被静默跳过。
    """
    seen = []
    payloads = []

    def rec(state, reason, **kw):
        seen.append(reason)
        payloads.append(kw)

    from core.kernel import HookBus
    bus = HookBus()
    bus.on("turn/start", rec)
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.turn_context, "call_llm", return_value=_text_response()):
        runner.run("你好")
        runner.resume_after_ask_user()

    assert seen == ["new", "resume"]
    assert payloads[0]["user_input"] == "你好"      # 新回合带用户输入
    assert payloads[1]["user_input"] is None        # 恢复回合没有新输入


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

    with patch.object(runner.turn_context, "call_llm", return_value=_text_response()):
        runner.resume_after_ask_user()

    assert seen == ["ask_user"]


