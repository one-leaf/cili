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
    """18 个钩子点与设计文档 §4.2 + 生命周期 4 点逐项一致。"""
    assert len(HOOK_POINTS) == 18
    assert HOOK_POINTS["tools/pre-execute"] is HookSemantics.SERIAL
    assert HOOK_POINTS["tools/execute"] is HookSemantics.AROUND
    assert HOOK_POINTS["turn/stopping"] is HookSemantics.SERIAL
    assert HOOK_POINTS["llm/stream"] is HookSemantics.EMIT
    assert HOOK_POINTS["turn/start"] is HookSemantics.WATERFALL
    for hook in ("session/start", "session/end", "subagent/start", "subagent/end"):
        assert HOOK_POINTS[hook] is HookSemantics.EMIT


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


def test_reserved_point_registration_warns(bus, caplog):
    """注册到预留点要告警，说明监听器不会触发（§十三 #7）。"""
    import logging
    with caplog.at_level(logging.WARNING):
        bus.on("tools/pre-execute", lambda **kw: None)
    assert any("预留钩子点" in r.message for r in caplog.records)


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

    # tools/pre-execute 声明为 serial，用 waterfall 分发会被语义校验拦截；
    # 这里用一个 waterfall 点（turn/start）验证 fail_closed 本身。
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


@pytest.mark.parametrize("hook,method", [("turn/end", "emit"), ("turn/stopping", "serial")])
def test_empty_bus_is_noop(bus, hook, method):
    bus.freeze()
    assert getattr(bus, method)(hook) is None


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


# ─── R1 硬证据：内核脱离宿主运行 ─────────────────────────────────────
#
# 下面这组不用 conftest 的真实 runner，只用 SimpleNamespace 拼一个「刚好够」
# 的宿主。它跑通说明 loop / executor 只依赖 TurnContext 声明的契约，
# 不再伸手进 SessionRunner 的内部结构（R1 的验收标准）。


def _real_text_response(text="完成"):
    """真实 LLMResponse：走完整 run_round（含压缩与 llm/pre-call）时用。"""
    from core.llm import LLMResponse, TextBlock

    return LLMResponse(content=[TextBlock(text=text)], model="mock-model")


def _bare_host(bus, responses):
    """最小宿主：只有契约用到的成员，其余（会话、工具、权限）一概没有。"""
    from types import SimpleNamespace

    from core.kernel.turn_context import TurnContext

    sent: list[dict] = []
    saved: list[int] = []
    host = SimpleNamespace(
        role="master",
        role_cfg=SimpleNamespace(
            mode="interactive", check_phase=False, check_iterations=None,
            budget_notice=False, streaming=False, approval=True,
        ),
        config=SimpleNamespace(system=SimpleNamespace(parallel_tools=False)),
        messages=[],
        max_iterations=10,
        max_consecutive_failures=None,
        _hook_bus=bus,
        _stopped=False,
        _running=False,
        _streaming=False,
        _turn_iterations=0,
        _budget_warn_triggered=False,
        _budget_final_triggered=False,
        current_session_id="s",
        _session_id="s",
        master_session_id="s",
        task="",
        cwd=".",
        workspace_uuid="ws",
        current_turn_id="t",
        client=None,
        model=SimpleNamespace(name="m", protocol="anthropic"),
        cache_state=SimpleNamespace(on_compression=lambda n: None, on_llm_response=lambda **k: None),
        tools=[],
        tool_schemas=[],
        epoch=1,
        max_epochs=1,
        # sink：只需要被调用到的两个回调
        sink=SimpleNamespace(
            on_text=lambda t: sent.append({"text": t}),
            on_thinking=lambda t: None,
            on_tool_call=lambda *a, **k: None,
            on_tool_result=lambda *a, **k: None,
            on_tool_output=lambda *a, **k: None,
            on_user_message=lambda *a, **k: None,
        ),
        # 会话：只给 loop 实际调用的 save()/messages/metadata
        session=SimpleNamespace(
            messages=None, metadata={}, save=lambda: saved.append(1),
            mark_dirty=lambda: None, add_message=None, insert_message=None,
        ),
        # 契约写入点
        _usage={"input_tokens": 0, "output_tokens": 0, "api_calls": 0,
                "cache_read_tokens": 0, "cache_creation_tokens": 0},
    )
    host.session.messages = host.messages

    def add_message(role, content, meta=None):
        host.messages.append({"role": role, "content": content, "_meta": meta or {}})

    host.add_message = add_message
    host.get_valid_messages = lambda strip_meta=True: list(host.messages)
    host._count_messages_tokens = lambda msgs: 0
    host._build_system_prompt = lambda: ["sys"]
    host._get_messages_with_header = lambda: list(host.messages)
    host._invalidate_message_cache = lambda: None
    host._reset_usage_anchor = lambda: None
    host._sync_to_session = lambda: None
    host._pad_dangling_tool_results = lambda: None
    host._save_progress = lambda *a, **k: None
    host._finalize = lambda *a, **k: None
    host._update_usage = lambda **k: None
    host._elapsed_seconds = lambda: 0.0
    host._image_history_mode = lambda: "current_turn"
    host.get_usage = lambda: dict(host._usage)
    host.stats = lambda n: SimpleNamespace(to_dict=lambda: {"iterations": n})
    host._check_and_compress = lambda: None

    executor = SimpleNamespace(
        _check_and_compress=lambda: None,
        _demote_all_current_turn_images=lambda: 0,
        _mark_all_images_invalid=lambda: None,
        _last_user_input_text=lambda: "",
    )
    host.executor = executor
    responses = iter(responses)
    host._call_llm = lambda **kw: next(responses)
    host.turn_context = TurnContext(host)

    return host, sent, saved


def test_kernel_runs_on_simple_namespace_host():
    """R1：内核只需契约，SimpleNamespace 级替身即可跑完整回合。"""
    from types import SimpleNamespace

    from core.session_runner_runtime.loop import Loop, LoopPolicy

    bus, seen = _recording_bus()
    bus.freeze()
    host, _, _ = _bare_host(bus, [_real_text_response("完成")])

    Loop(host, LoopPolicy(host)).run_interactive()

    # 交互路径的 turn/start 由宿主的准入门分发（T4.3），loop 自己从 pre-step 开始
    assert seen[0] == "agent/pre-step"
    assert seen[-1] == "turn/end"
    assert "agent/pre-step" in seen
    assert "turn/stopping" in seen
    assert host.messages[-1]["role"] == "assistant"


def test_kernel_stop_path_on_simple_namespace_host():
    """R1：停止出口同样不碰宿主内部——契约上的 is_stopped 就够。"""
    from types import SimpleNamespace

    from core.session_runner_runtime.loop import Loop, LoopPolicy

    bus, seen = _recording_bus()
    bus.freeze()
    host, _, _ = _bare_host(bus, [_real_text_response()])

    def fake_llm(**kw):
        host._stopped = True
        return _real_text_response()

    host._call_llm = fake_llm
    Loop(host, LoopPolicy(host)).run_interactive()

    assert "turn/stopping" not in seen   # 用户停止不是模型收口
    assert "step/end" in seen


# ─── llm/pre-call 的 RequestSpec 消费（T4.2）──────────────────────────


def test_pre_call_spec_can_rewrite_system(runner):
    """监听器返回 RequestSpec 即改写请求体；分发在压缩之后。"""
    from core.kernel import HookBus, RequestSpec

    captured = {}

    def rewrite(state=None, spec=None, **kw):
        return RequestSpec(system="改写后的 system")

    bus = HookBus()
    bus.on("llm/pre-call", rewrite)
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.client, "chat", side_effect=lambda **kw: captured.update(kw)), \
         patch.object(runner.client, "chat_stream",
                      side_effect=lambda **kw: captured.update(kw) or _real_text_response()), \
         patch.object(runner.turn_context, "check_and_compress"):
        runner.run("你好")

    assert captured["system"] == "改写后的 system"


def test_pre_call_without_listener_sends_request_unchanged(runner):
    """无监听器时 system 就是本轮构建的 prompt，不被改写。"""
    captured = {}

    def fake_chat(**kw):
        captured.update(kw)
        return _real_text_response()

    with patch.object(runner.client, "chat", side_effect=fake_chat), \
         patch.object(runner.client, "chat_stream", side_effect=fake_chat), \
         patch.object(runner.turn_context, "check_and_compress"):
        runner.run("你好")

    assert captured["system"] == runner._build_system_prompt()


def test_pre_call_spec_fires_after_compression(runner):
    """分发顺序：check_and_compress 先于 llm/pre-call（缺陷 B）。"""
    from core.kernel import HookBus

    order = []
    bus = HookBus()
    bus.on("llm/pre-call", lambda **kw: order.append("pre-call"))
    bus.freeze()
    runner._hook_bus = bus

    def compress():
        order.append("compress")

    with patch.object(runner.turn_context, "check_and_compress", side_effect=compress), \
         patch.object(runner.client, "chat", return_value=_real_text_response()), \
         patch.object(runner.client, "chat_stream", return_value=_real_text_response()):
        runner.run("你好")

    assert order == ["compress", "pre-call"]


# ─── turn/start 准入（T4.3）─────────────────────────────────────────


def test_turn_start_reject_leaves_no_side_effects(runner):
    """Reject：messages / metadata 零变化、不落盘、不发 turn/end、不压缩。"""
    from core.kernel import HookBus, Reject

    runner.add_message("user", "历史")
    before_messages = [dict(m) for m in runner.messages]
    before_meta = dict(runner.session.metadata)

    bus = HookBus()
    bus.on("turn/start", lambda **kw: Reject("不接受"))
    bus.freeze()
    runner._hook_bus = bus

    saved = []
    compressed = []
    with patch.object(runner.session, "save", side_effect=lambda: saved.append(1)), \
         patch.object(runner.turn_context, "check_and_compress",
                      side_effect=lambda: compressed.append(1)), \
         patch.object(runner.turn_context, "call_llm",
                      side_effect=AssertionError("Reject 后不应调用 LLM")):
        runner.run("新输入")

    assert [m["content"] for m in runner.messages] == [m["content"] for m in before_messages]
    assert runner.session.metadata == before_meta
    assert saved == []
    assert compressed == []          # 压缩未执行（Accept 之后才可能跑）
    assert runner._running is False


def test_turn_start_accept_runs_normally(runner):
    """监听器返回 None = 放行，回合与无监听器时一致。"""
    from core.kernel import HookBus

    bus = HookBus()
    bus.on("turn/start", lambda **kw: None)
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.client, "chat", return_value=_real_text_response()), \
         patch.object(runner.client, "chat_stream", return_value=_real_text_response()), \
         patch.object(runner.turn_context, "check_and_compress"):
        runner.run("你好")

    from core.text_extract import message_text

    assert any(
        m["role"] == "user" and message_text(m["content"]) == "你好"
        for m in runner.messages
    )


def test_turn_start_fires_before_user_message_written(runner):
    """准入时 user 消息尚未写入：监听器看到的 messages 不含本次输入。"""
    from core.kernel import HookBus

    observed = []

    def rec(state, **kw):
        observed.append([m.get("content") for m in state.messages])

    bus = HookBus()
    bus.on("turn/start", rec)
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.client, "chat", return_value=_real_text_response()), \
         patch.object(runner.client, "chat_stream", return_value=_real_text_response()), \
         patch.object(runner.turn_context, "check_and_compress"):
        runner.run("本次输入")

    assert "本次输入" not in str(observed[0])


# ─── turn/stopping 的 steer 数据通道（T4.4）────────────────────────


def test_turn_stopping_steer_keeps_turn_running(runner):
    """监听器往 TurnStop.steer 追加文本 → 回合多跑一轮，然后正常收口。"""
    from core.kernel import HookBus

    fired = []

    def steerer(state, n, stop=None, **kw):
        if not fired:
            fired.append(n)
            stop.steer.append("请再检查一遍")

    bus = HookBus()
    bus.on("turn/stopping", steerer)
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.client, "chat", return_value=_real_text_response()), \
         patch.object(runner.client, "chat_stream", return_value=_real_text_response()), \
         patch.object(runner.turn_context, "check_and_compress"):
        runner.run("你好")

    assert fired == [1]                       # 只 steer 一次
    steered = [m for m in runner.messages if m.get("content") == "请再检查一遍"]
    assert len(steered) == 1
    # steer 后回合真的多跑了一轮（第二轮无工具调用才收口）
    assert runner._turn_iterations == 2


def test_turn_stopping_without_steer_closes_normally(runner):
    """不 steer 时行为与原来完全一致：只发一次 turn/stopping。"""
    from core.kernel import HookBus

    bus, seen = _recording_bus()
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.client, "chat", return_value=_real_text_response()), \
         patch.object(runner.client, "chat_stream", return_value=_real_text_response()), \
         patch.object(runner.turn_context, "check_and_compress"):
        runner.run("你好")

    assert seen.count("turn/stopping") == 1


# ─── turn/resume 的 Continue / Abort（T4.5）────────────────────────


def test_turn_resume_abort_stops_before_llm(runner):
    """Abort：不进入循环、不调 LLM，runner 状态复位、锁已释放。"""
    from core.kernel import Abort, HookBus

    bus = HookBus()
    bus.on("turn/resume", lambda **kw: Abort("不允许恢复"))
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.turn_context, "call_llm",
                      side_effect=AssertionError("Abort 后不应调用 LLM")):
        runner.resume_after_ask_user()

    assert runner._running is False
    assert runner._resume_lock.acquire(blocking=False) is True
    runner._resume_lock.release()


def test_turn_resume_continue_resumes_normally(runner):
    """Continue / None：恢复回合照常进行。"""
    from core.kernel import Continue, HookBus

    bus = HookBus()
    bus.on("turn/resume", lambda **kw: Continue())
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.client, "chat", return_value=_real_text_response()), \
         patch.object(runner.client, "chat_stream", return_value=_real_text_response()), \
         patch.object(runner.turn_context, "check_and_compress"):
        runner.resume_after_ask_user()

    assert runner._running is False
    assert any(m["role"] == "assistant" for m in runner.messages)


# ─── agent/pre-step 的固定监听顺序（T4.6）──────────────────────────


def test_pre_step_listener_order_is_fixed(runner):
    """loop_guard → budget → notifications → user_queue（priority 常量）。"""
    from core.kernel import PRE_STEP_BUDGET, PRE_STEP_LOOP_GUARD, PRE_STEP_NOTIFICATIONS, PRE_STEP_USER_QUEUE

    assert PRE_STEP_LOOP_GUARD < PRE_STEP_BUDGET < PRE_STEP_NOTIFICATIONS < PRE_STEP_USER_QUEUE

    order = []

    def named(tag):
        def listener(state, **kw):
            order.append(tag)
        return listener

    bus = HookBus()
    for tag, prio in (
        ("user_queue", PRE_STEP_USER_QUEUE),
        ("loop_guard", PRE_STEP_LOOP_GUARD),
        ("notifications", PRE_STEP_NOTIFICATIONS),
        ("budget", PRE_STEP_BUDGET),
    ):
        bus.on("agent/pre-step", named(tag), priority=prio)
    bus.freeze()
    bus.waterfall("agent/pre-step", state=None, n=1)
    assert order == ["loop_guard", "budget", "notifications", "user_queue"]


# ─── 缺陷 D：检查阶段各内部出口也发 step/end（T4.6）─────────────────


def _worker_runner_with_check_phase():
    """构造开启检查阶段的 autonomous runner（不碰网络）。"""
    from test.test_worker_runner import _make_runner

    runner = _make_runner(task="t", exec_id="exec_check")
    runner.role_cfg.check_phase = True
    runner.role_cfg.check_iterations = 3
    runner.role_cfg.budget_notice = False
    runner.max_iterations = 10
    return runner


def test_check_phase_enter_and_text_exit_both_fire_step_end():
    """进入检查阶段、检查阶段文本收口两个出口都发 step/end。"""
    runner = _worker_runner_with_check_phase()
    steps = []
    bus = HookBus()
    bus.on("step/end", lambda state, n, had_tools: steps.append((n, had_tools)))
    bus.freeze()
    runner._hook_bus = bus

    resp = _real_text_response("完成")
    with patch.object(runner.client, "chat", return_value=resp), \
         patch.object(runner.client, "chat_stream", return_value=resp), \
         patch.object(runner.turn_context, "check_and_compress"):
        runner.run()

    # 第 1 轮：无工具调用 → 进入检查阶段（step/end, had_tools=False）
    # 第 2 轮：检查阶段文本收口 → 关闭回合（step/end, had_tools=False）
    assert (1, False) in steps
    assert (2, False) in steps


# ─── agent/pre-step 的 Enter / PredicateReject（T4.6）───────────────


def test_pre_step_enter_injects_message(runner):
    """Enter(messages)：监听器注入的文本进入本轮上下文。"""
    from core.kernel import Enter, HookBus

    injected = []

    def enter(state, **kw):
        if not injected:
            injected.append(True)
            return Enter(messages=("来自 pre-step 的额外上下文",))

    bus = HookBus()
    bus.on("agent/pre-step", enter)
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.client, "chat", return_value=_real_text_response()), \
         patch.object(runner.client, "chat_stream", return_value=_real_text_response()), \
         patch.object(runner.turn_context, "check_and_compress"):
        runner.run("你好")

    assert any(m.get("content") == "来自 pre-step 的额外上下文" for m in runner.messages)


def test_pre_step_reject_closes_without_llm(runner):
    """PredicateReject：本步不请求模型，按关闭出口收口。"""
    from core.kernel import HookBus, PredicateReject

    bus = HookBus()
    bus.on("agent/pre-step", lambda **kw: PredicateReject("上下文不满足"))
    bus.freeze()
    runner._hook_bus = bus

    with patch.object(runner.client, "chat",
                      side_effect=AssertionError("否决后不应调用 LLM")), \
         patch.object(runner.client, "chat_stream",
                      side_effect=AssertionError("否决后不应调用 LLM")):
        runner.run("你好")

    assert runner._turn_iterations == 1


# ─── M6 生命周期钩子：session/start,end · subagent/start,end ─────────


def test_session_lifecycle_emit_no_listener_is_noop():
    """无总线的宿主（测试替身）调用生命周期 helper 不报错、无副作用。"""
    from types import SimpleNamespace

    from core.session.session_registry import SessionRegistry

    host = SimpleNamespace()  # 没有 _hook_bus
    SessionRegistry._emit_session_lifecycle(host, "session/start", reason="new")
    SessionRegistry._emit_session_lifecycle(host, "session/end", reason="removed")


def test_session_lifecycle_emit_reaches_listeners():
    """有总线的宿主：session/start,end 携带 exec_id 与 reason。"""
    from types import SimpleNamespace

    from core.kernel import HookBus
    from core.session.session_registry import SessionRegistry

    seen = []
    bus = HookBus()
    bus.on("session/start", lambda **kw: seen.append(("start", kw)))
    bus.on("session/end", lambda **kw: seen.append(("end", kw)))
    bus.freeze()

    host = SimpleNamespace(_hook_bus=bus, _exec_id="exec-1")
    SessionRegistry._emit_session_lifecycle(host, "session/start", reason="resume")
    SessionRegistry._emit_session_lifecycle(host, "session/end", reason="removed")

    assert [name for name, _ in seen] == ["start", "end"]
    assert all(kw["exec_id"] == "exec-1" for _, kw in seen)
    assert seen[0][1]["reason"] == "resume"
    assert seen[1][1]["reason"] == "removed"


def test_subagent_hooks_fire_around_delegation():
    """subagent/start 与 subagent/end 都只触发一次，且 end 在 complete 时。"""
    from core.kernel import HookBus
    from core.tools.agent import AgentTool

    seen = []
    bus = HookBus()
    bus.on("subagent/start", lambda **kw: seen.append(("start", kw["exec_id"])))
    bus.on("subagent/end", lambda **kw: seen.append(("end", kw["exec_id"], kw["status"])))
    bus.freeze()

    tool = AgentTool(cwd=".")
    tool.hook_bus = bus
    tool._notify_session_start("sub-1", "任务摘要")
    tool._notify_session_complete("sub-1", status="completed")

    assert seen == [("start", "sub-1"), ("end", "sub-1", "completed")]


def test_subagent_hooks_without_bus_are_noop():
    """未注入总线时（独立工具/测试替身）生命周期事件静默跳过。"""
    from core.tools.agent import AgentTool

    tool = AgentTool(cwd=".")
    assert tool.hook_bus is None
    tool._notify_session_start("sub-1", "任务摘要")
    tool._notify_session_complete("sub-1", status="failed")


def test_switch_session_emits_session_start_switch():
    """switch_session 命中既有会话时发 session/start(reason=switch)。"""
    from unittest.mock import patch as _patch

    from core.kernel import HookBus
    from test.support import make_dgx_config

    from core.session.session import SessionStore
    from core.session.session_runner import SessionRunner

    runner = SessionRunner(make_dgx_config("anthropic"), role="master", cwd=".")
    seen = []
    bus = HookBus()
    bus.on("session/start", lambda **kw: seen.append(kw))
    bus.freeze()
    runner._hook_bus = bus

    fake_session = runner.session
    with _patch.object(SessionStore, "load_session", return_value=fake_session), \
         _patch.object(runner, "attach_session"):
        runner.switch_session("some-id")

    assert seen and seen[-1]["reason"] == "switch"
