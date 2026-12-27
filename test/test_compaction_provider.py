"""compaction 提供者：摘要模板、hosts 拼接、摘要请求的三种消息形态。

原实现是 TurnExecutor._perform_full_compact / _summarize_messages（P2 第 3 步）。
这里只测「重建规则」与「摘要请求怎么拼」；压缩触发与阈值由
test_session_runner_exec / test_compression 覆盖。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.llm import LLMClient, LLMResponse, TextBlock
from core.runtime.providers import compaction


def _runner(messages, *, client=None, model=None, session=None):
    return SimpleNamespace(
        messages=messages,
        client=client or MagicMock(),
        model=model or SimpleNamespace(max_context_tokens=100_000, protocol="anthropic"),
        master_session_id="master-1",
        tool_schemas=[],
        session=session,
        _count_messages_tokens=lambda msgs: sum(
            len(str(m.get("content", ""))) for m in msgs
        ),
        _find_split_by_token_budget=lambda msgs, budget: 2,
        _find_split_by_user_messages=lambda msgs, keep: 2,
        get_valid_messages=lambda strip_meta=False: [m for m in messages],
        insert_message=lambda idx, role, content, meta: messages.insert(
            idx, {"role": role, "content": content, "_meta": meta}
        ),
        _invalidate_message_cache=lambda: None,
        _build_system_prompt=lambda: ["sys"],
        context=SimpleNamespace(is_message_in_context=lambda m: True),
        _last_usage_anchor=None,
        _pending_usage_anchor=None,
        _last_request_prefix=None,
    )


def _executor(**over):
    base = dict(
        build_projected_messages=lambda **kw: [],
        _prompt_overhead_tokens=lambda record=None: 0,
        _compact_keep_tokens=lambda: 1000,
        _summary_image_state=lambda: {},
        _current_last_prefix=lambda: {},
        _messages_to_api=lambda msgs, **kw: [],
        _prepare_messages_for_llm=lambda **kw: [],
        pad_dangling_in_messages=lambda *a, **kw: None,
        _last_summary_error="",
    )
    base.update(over)
    return SimpleNamespace(**base)


# ─── 模板常量 ────────────────────────────────────────────────────────


def test_template_has_expected_sections():
    for section in (
        "## 用户原始请求", "## 当前目标", "## 验证状态", "## 下一步",
    ):
        assert section in compaction.SUMMARY_INSTRUCTION_TEMPLATE


def test_kind_constant_matches_executor():
    """executor 的类属性转发到同一常量，避免两份模板漂移。"""
    from core.session_runner_runtime.executor import TurnExecutor

    assert TurnExecutor._SUMMARY_INSTRUCTION_TEMPLATE is compaction.SUMMARY_INSTRUCTION_TEMPLATE


# ─── perform_full_compact ───────────────────────────────────────────


def test_compact_marks_old_invalid_and_prepends_summary():
    messages = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "q2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "latest"},
    ]
    runner = _runner(messages)
    executor = _executor(_run_summary=lambda *a, **kw: "摘要")
    # 提供者内部调用 runner._summarize_messages
    runner._summarize_messages = lambda **kw: "摘要"

    before, after = compaction.perform_full_compact(
        runner, executor, keep_user_messages=1, keep_tokens=0,
    )

    assert messages[0]["_meta"]["summary"] is True
    assert isinstance(messages[0]["content"], str)
    assert messages[0]["content"].startswith("[Previous conversation summary]")
    assert "摘要" in messages[0]["content"]
    # 旧区间被标记失效，tail 保留
    assert messages[1]["_meta"]["valid"] is False
    assert messages[-1].get("_meta", {}).get("valid") is not False


def test_compact_aborts_on_summary_failure():
    messages = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "tail"},
    ]
    runner = _runner(messages)
    runner._summarize_messages = lambda **kw: "（摘要生成失败，请查看完整历史）"
    executor = _executor()

    before, after = compaction.perform_full_compact(
        runner, executor, keep_user_messages=1, keep_tokens=0,
    )
    assert before == after
    assert all(m.get("_meta", {}).get("valid") is not False for m in messages)


def test_compact_aborts_when_summary_not_smaller():
    """摘要比旧区间还长时跳过压缩，避免越压越大。"""
    messages = [
        {"role": "user", "content": "ok"},          # 很短
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "tail"},
    ]
    runner = _runner(messages)
    runner._summarize_messages = lambda **kw: "很长的摘要" * 100
    executor = _executor()

    before, after = compaction.perform_full_compact(
        runner, executor, keep_user_messages=1, keep_tokens=0,
    )
    assert before == after


def test_compact_not_fooled_by_cjk_byte_measure():
    """回归 D3：中文摘要按 CJK 口径估算应判为「缩小」，不能被字节/4 误判跳过。

    旧代码用 approx_token_count（UTF-8 字节/4）对比 count_messages_tokens
    （CJK 2.5 字符/token），中文场景高估约 1.75 倍。取旧区间 500 个中文字、
    摘要 400 个中文字：CJK 口径下摘要(160) < 原文(200) 应压缩；字节口径下
    摘要(300) >= 原文(200) 会误判跳过。
    """
    from core.compression import count_messages_tokens

    old_text = "旧" * 500
    summary_text = "摘要" * 200  # 400 个中文字

    messages = [
        {"role": "user", "content": old_text},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "tail"},
    ]
    runner = _runner(messages)
    runner._count_messages_tokens = count_messages_tokens
    runner._summarize_messages = lambda **kw: summary_text
    executor = _executor()

    compaction.perform_full_compact(
        runner, executor, keep_user_messages=1, keep_tokens=0,
    )
    # 压缩发生 = 首条被替换为摘要消息
    first = messages[0]
    assert isinstance(first.get("content"), str)
    assert first["content"].startswith("[Previous conversation summary]")
    assert first["_meta"].get("summary") is True


def test_compact_passes_only_old_region_snapshot():
    messages = [
        {"role": "user", "content": "最初的请求"},
        {"role": "assistant", "content": "旧答案"},
        {"role": "user", "content": "最近的请求"},
    ]
    runner = _runner(messages)
    received = {}

    def fake_summary(**kw):
        received.update(kw)
        return "摘要"

    runner._summarize_messages = fake_summary
    executor = _executor()

    compaction.perform_full_compact(
        runner, executor, keep_user_messages=1, keep_tokens=0,
    )
    snapshot = received["messages_snapshot"]
    assert [m["content"] for m in snapshot] == ["最初的请求", "旧答案"]


# ─── summarize_messages ─────────────────────────────────────────────


def _complete(monkeypatch, *, summary="摘要", stop_reason="end_turn"):
    client = MagicMock()
    client.chat.return_value = LLMResponse(
        content=[TextBlock(text=summary)], stop_reason=stop_reason,
    )
    runner = _runner([], client=client)
    runner._update_usage = MagicMock()
    return runner, client


def test_summarize_uses_snapshot_path(monkeypatch):
    runner, client = _complete(monkeypatch)
    seen = {}

    def messages_to_api(msgs, **kw):
        seen["kw"] = kw
        return []

    executor = _executor(_messages_to_api=messages_to_api)
    out = compaction.summarize_messages(
        runner, executor,
        messages_snapshot=[{"role": "user", "content": "x"}],
        image_state={"turn_id": "t1", "demoted_paths": set(), "retired_ids": set()},
    )
    assert out == "摘要"
    assert seen["kw"]["image_turn_id"] == "t1"
    assert seen["kw"]["latch_budget"] is False


def test_summarize_returns_failure_on_length_stop(monkeypatch):
    runner, _ = _complete(monkeypatch, stop_reason="length")
    executor = _executor()

    out = compaction.summarize_messages(
        runner, executor, messages_snapshot=[{"role": "user", "content": "x"}],
    )
    assert out.startswith("（摘要生成失败")
    assert executor._last_summary_error == "stop_reason=length"


def test_summarize_returns_failure_on_empty(monkeypatch):
    runner, _ = _complete(monkeypatch, summary="   ")
    executor = _executor()
    out = compaction.summarize_messages(
        runner, executor, messages_snapshot=[{"role": "user", "content": "x"}],
    )
    assert out.startswith("（摘要生成失败")
    assert executor._last_summary_error == "empty_summary"


def test_summarize_returns_failure_on_exception(monkeypatch):
    runner, client = _complete(monkeypatch)
    client.chat.side_effect = RuntimeError("boom")
    executor = _executor()
    out = compaction.summarize_messages(
        runner, executor, messages_snapshot=[{"role": "user", "content": "x"}],
    )
    assert out.startswith("（摘要生成失败")
    assert executor._last_summary_error == "exception"


def test_summarize_handoff_closes_pending_tool_use(monkeypatch):
    """pending_tool_use_id 路径：闭合快照里的该 tool_use，不污染原消息。"""
    runner, client = _complete(monkeypatch)
    padded = MagicMock()
    executor = _executor(pad_dangling_in_messages=padded)

    compaction.summarize_messages(
        runner, executor, pending_tool_use_id="tu-1",
        instruction="交接文档指令",
    )
    padded.assert_called_once()
    assert padded.call_args.kwargs["exclude_ids"] == {"tu-1"}



if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# ─── 摘要输出预算 / 缩小旧区间重试 / 压缩后 checkpoint ───────────────


def _budget_runner(messages, *, max_ctx=1000, max_out=400, full=900):
    runner = _runner(
        messages,
        model=SimpleNamespace(
            max_context_tokens=max_ctx, max_output_tokens=max_out, protocol="anthropic",
        ),
    )
    runner._count_messages_tokens = lambda msgs: sum(
        len(str(m.get("content", ""))) for m in msgs
    )
    return runner


def test_summary_output_budget_is_window_minus_estimated_input():
    messages = [
        {"role": "user", "content": "x" * 200},
        {"role": "assistant", "content": "a" * 100},
        {"role": "user", "content": "tail"},
    ]
    runner = _budget_runner(messages, max_ctx=10_000, max_out=4_000)
    executor = _executor(
        build_projected_messages=lambda **kw: messages,
        _measure_context=lambda msgs, record=None: 7_000,
    )
    # 完整请求 7000 − 尾巴（"tail" 4） − 指令（"指示" 2 汉字 → 0）= 6996
    budget = compaction._summary_output_budget(
        runner, executor, messages, 2, None, 7_000, instruction="指示",
    )
    assert budget == 10_000 - (7_000 - 4) - compaction._SUMMARY_OUTPUT_RESERVE
    # 窗口远大于输入时受模型 max_output_tokens 限制
    big = _budget_runner(messages, max_ctx=100_000, max_out=400)
    executor2 = _executor(
        build_projected_messages=lambda **kw: messages,
        _measure_context=lambda msgs, record=None: 5_000,
    )
    assert compaction._summary_output_budget(
        big, executor2, messages, 2, None, 5_000, instruction="指示",
    ) == 400
    # 窗口几乎用满时退回下限（不低于 floor）
    tight = _budget_runner(messages, max_ctx=1_000, max_out=0)
    assert compaction._summary_output_budget(
        tight, executor2, messages, 2, None, 5_000, instruction="指示",
    ) == compaction._SUMMARY_OUTPUT_FLOOR


def test_summary_output_budget_none_when_window_unknown():
    messages = [{"role": "user", "content": "q"}]
    runner = _runner(messages, model=SimpleNamespace(max_context_tokens=0))
    executor = _executor()
    assert compaction._summary_output_budget(runner, executor, messages, 0, None, 10) is None


def _valid_projection(messages):
    return lambda **kw: [
        m for m in messages if (m.get("_meta") or {}).get("valid") is not False
    ]


def test_compact_retries_with_halved_old_region_on_length_stop():
    """摘要被截断（stop_reason=length）时旧区间减半重试一次，成功则按新切分压缩。"""
    long1, long2, long3, long4 = ("旧" * 100, "答" * 100, "问" * 100, "复" * 100)
    messages = [
        {"role": "user", "content": long1},
        {"role": "assistant", "content": long2},
        {"role": "user", "content": long3},
        {"role": "assistant", "content": long4},
        {"role": "user", "content": "tail"},
    ]
    runner = _runner(messages)
    runner._find_split_by_user_messages = lambda msgs, keep: 4
    calls = []
    executor = _executor(
        _last_summary_error="",
        build_projected_messages=_valid_projection(messages),
    )

    def fake_summary(**kw):
        calls.append(kw["messages_snapshot"])
        if len(calls) == 1:
            executor._last_summary_error = "stop_reason=length"
            return "（摘要生成失败，请查看完整历史）"
        executor._last_summary_error = ""
        return "摘要"

    runner._summarize_messages = fake_summary

    before, after = compaction.perform_full_compact(
        runner, executor, keep_user_messages=1, keep_tokens=0,
    )
    assert len(calls) == 2
    assert [m["content"] for m in calls[0]] == [long1, long2, long3, long4]
    assert [m["content"] for m in calls[1]] == [long1, long2]
    assert after < before
    assert messages[0]["_meta"]["summary"] is True
    # 摘要之前的旧区间按减半后的切分失效
    assert messages[1]["_meta"]["valid"] is False
    assert messages[2]["_meta"]["valid"] is False
    assert messages[3]["content"] == long3
    assert messages[3].get("_meta", {}).get("valid") is not False
    assert messages[-1].get("_meta", {}).get("valid") is not False


def test_compact_retry_split_aligns_to_tool_round():
    """减半后的重试切分点对齐 tool 轮次：不能停在 assistant(tool_use) 之后。"""
    messages = [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "A", "name": "x", "input": {}},
            {"type": "tool_use", "id": "B", "name": "x", "input": {}},
        ]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "A", "content": "ok"}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "B", "name": "x", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "B", "content": "ok"}]},
        {"role": "user", "content": "tail"},
    ]
    runner = _runner(messages)
    runner._find_split_by_user_messages = lambda msgs, keep: 4
    calls = []
    executor = _executor(
        _last_summary_error="",
        build_projected_messages=_valid_projection(messages),
    )

    def fake_summary(**kw):
        calls.append(kw["messages_snapshot"])
        if len(calls) == 1:
            executor._last_summary_error = "stop_reason=length"
            return "（摘要生成失败，请查看完整历史）"
        executor._last_summary_error = ""
        return "摘要"

    runner._summarize_messages = fake_summary

    compaction.perform_full_compact(runner, executor, keep_user_messages=1, keep_tokens=0)
    assert len(calls) == 2
    # split=4 → 2 落在 assistant(tool_use) 之后，对齐后退到 1（只含 task）
    assert [m["content"] for m in calls[1]] == ["task"]
    # 旧区间末尾不能是带 tool_use 的 assistant（快照分支不补悬挂 tool_result）
    last = calls[1][-1]
    assert last["role"] == "user" or not any(
        isinstance(b, dict) and b.get("type") == "tool_use"
        for b in (last["content"] if isinstance(last["content"], list) else [])
    )


def test_align_split_keeps_tool_round_whole():
    messages = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "A", "name": "x", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "A", "content": "ok"}]},
        {"role": "user", "content": "tail"},
    ]
    # 2 落在 tool_use 之后 → 退到 1；3 落在 tool_result 之后但下一条是连续 user → 推到 4
    assert compaction._align_split(messages, 2) == 1
    assert compaction._align_split(messages, 3) == 4


def test_compact_does_not_retry_on_empty_summary():
    messages = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "tail"},
    ]
    runner = _runner(messages)
    calls = []

    def fake_summary(**kw):
        calls.append(1)
        runner._last_summary_error = "empty_summary"
        return "（摘要生成失败，请查看完整历史）"

    runner._summarize_messages = fake_summary
    executor = _executor()
    before, after = compaction.perform_full_compact(
        runner, executor, keep_user_messages=1, keep_tokens=0,
    )
    assert len(calls) == 1
    assert before == after


def test_compact_checkpoints_session_after_success():
    """压缩成功后立即 session.save()：回合中途崩溃不会丢压缩状态。"""
    messages = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "tail"},
    ]
    session = MagicMock()
    session.metadata = {}
    runner = _runner(messages, session=session)
    runner._summarize_messages = lambda **kw: "摘要"
    executor = _executor(build_projected_messages=_valid_projection(messages))

    compaction.perform_full_compact(runner, executor, keep_user_messages=1, keep_tokens=0)
    session.save.assert_called_once_with()


def test_compact_checkpoint_failure_does_not_break_compaction():
    messages = [
        {"role": "user", "content": "q" * 200},
        {"role": "assistant", "content": "a" * 200},
        {"role": "user", "content": "tail"},
    ]
    session = MagicMock()
    session.metadata = {}
    session.save.side_effect = OSError("disk full")
    runner = _runner(messages, session=session)
    runner._summarize_messages = lambda **kw: "摘要"
    executor = _executor(build_projected_messages=_valid_projection(messages))

    before, after = compaction.perform_full_compact(
        runner, executor, keep_user_messages=1, keep_tokens=0,
    )
    assert after < before
    assert messages[0]["_meta"]["summary"] is True


def test_compact_passes_budget_to_summarize():
    messages = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "tail"},
    ]
    runner = _budget_runner(messages, max_ctx=1000, max_out=400)
    received = {}

    def fake_summary(**kw):
        received.update(kw)
        return "摘要"

    runner._summarize_messages = fake_summary
    executor = _executor(
        build_projected_messages=lambda **kw: messages,
        _measure_context=lambda msgs, record=None: 500,
    )

    compaction.perform_full_compact(runner, executor, keep_user_messages=1, keep_tokens=0)
    assert received["max_tokens"] == 400
    # 预算偏小（<2048）时指令追加篇幅收窄提示
    assert "字以内" in received["instruction"]


def test_budget_hint_only_when_budget_small():
    instruction = "总结指令"
    assert compaction._with_budget_hint(instruction, None) == instruction
    assert compaction._with_budget_hint(instruction, 4096) == instruction
    small = compaction._with_budget_hint(instruction, 1024)
    assert small.startswith(instruction)
    assert "1024 token" in small
    assert "624 字以内" in small


def test_compact_large_budget_keeps_template_instruction():
    messages = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "tail"},
    ]
    runner = _runner(messages)
    received = {}

    def fake_summary(**kw):
        received.update(kw)
        return "摘要"

    runner._summarize_messages = fake_summary
    executor = _executor(build_projected_messages=lambda **kw: [])

    compaction.perform_full_compact(runner, executor, keep_user_messages=1, keep_tokens=0)
    assert "## 用户原始请求" in received["instruction"]
    assert "字以内" not in received["instruction"]


def test_summarize_uses_reasoning_off_client(monkeypatch):
    """摘要请求关闭思考（reasoning=off），避免思考 token 挤占输出预算。"""
    from core.config import ResolvedModel

    fake_client = MagicMock()
    fake_client.chat.return_value = LLMResponse(
        content=[TextBlock(text="摘要")], stop_reason="end_turn",
    )
    created = {}

    def fake_create(config, sensitive_dir=None):
        created["config"] = config
        created["sensitive_dir"] = sensitive_dir
        return fake_client

    monkeypatch.setattr(compaction, "create_llm_client", fake_create)
    model = ResolvedModel(name="m", protocol="anthropic", reasoning="medium")
    base_client = LLMClient(MagicMock(), MagicMock(), model)
    base_client.chat = MagicMock()
    runner = _runner([], client=base_client, model=model)
    runner._update_usage = MagicMock()
    executor = _executor()

    out = compaction.summarize_messages(
        runner, executor,
        messages_snapshot=[{"role": "user", "content": "x"}],
    )
    assert out == "摘要"
    assert created["config"].reasoning == "off"
    assert created["sensitive_dir"] is None
    base_client.chat.assert_not_called()
    fake_client.chat.assert_called_once()
    fake_client.close.assert_called_once_with()


def test_summarize_reuses_client_when_thinking_already_off(monkeypatch):
    """思考已关闭（off / chat 模型）时不重建客户端，直接沿用主客户端。"""
    from core.config import ResolvedModel

    model = ResolvedModel(name="m", protocol="anthropic", reasoning="off")
    base_client = LLMClient(MagicMock(), MagicMock(), model)
    base_client.chat = MagicMock(return_value=LLMResponse(
        content=[TextBlock(text="摘要")], stop_reason="end_turn",
    ))
    created = []
    monkeypatch.setattr(
        compaction, "create_llm_client",
        lambda *args, **kwargs: created.append(args) or MagicMock(),
    )
    runner = _runner([], client=base_client, model=model)
    runner._update_usage = MagicMock()

    out = compaction.summarize_messages(
        runner, _executor(),
        messages_snapshot=[{"role": "user", "content": "x"}],
    )
    assert out == "摘要"
    assert created == []
    base_client.chat.assert_called_once()


def test_summarize_client_keeps_workspace_sensitive_dir(monkeypatch):
    """摘要客户端沿用主客户端的工作区敏感词目录。"""
    from pathlib import Path

    from core.config import ResolvedModel

    fake_client = MagicMock()
    fake_client.chat.return_value = LLMResponse(
        content=[TextBlock(text="摘要")], stop_reason="end_turn",
    )
    created = {}
    sensitive = Path("ws/.cili")
    monkeypatch.setattr(
        compaction, "get_workspace_data_dir", lambda uuid: sensitive,
    )
    monkeypatch.setattr(
        compaction, "create_llm_client",
        lambda config, sensitive_dir=None: created.update(
            config=config, sensitive_dir=sensitive_dir,
        ) or fake_client,
    )
    model = ResolvedModel(name="m", protocol="anthropic", reasoning="medium")
    base_client = LLMClient(MagicMock(), MagicMock(), model)
    runner = _runner([], client=base_client, model=model)
    runner.workspace_uuid = "ws-1"
    runner._update_usage = MagicMock()

    out = compaction.summarize_messages(
        runner, _executor(),
        messages_snapshot=[{"role": "user", "content": "x"}],
    )
    assert out == "摘要"
    assert created["sensitive_dir"] == sensitive
    assert created["config"].reasoning == "off"


def test_summarize_keeps_injected_custom_client(monkeypatch):
    """主 client 不是 LLMClient（测试替身/自定义客户端）时沿用，不按模型重建。"""
    from core.config import ResolvedModel

    client = MagicMock()
    client.chat.return_value = LLMResponse(
        content=[TextBlock(text="摘要")], stop_reason="end_turn",
    )
    created = []
    monkeypatch.setattr(
        compaction, "create_llm_client",
        lambda *args, **kwargs: created.append(args) or MagicMock(),
    )
    model = ResolvedModel(name="m", protocol="anthropic", reasoning="medium")
    runner = _runner([], client=client, model=model)
    runner._update_usage = MagicMock()

    out = compaction.summarize_messages(
        runner, _executor(),
        messages_snapshot=[{"role": "user", "content": "x"}],
    )
    assert out == "摘要"
    assert created == []
    client.chat.assert_called_once()
