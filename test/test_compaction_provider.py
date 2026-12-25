"""compaction 提供者：摘要模板、hosts 拼接、摘要请求的三种消息形态。

原实现是 TurnExecutor._perform_full_compact / _summarize_messages（P2 第 3 步）。
这里只测「重建规则」与「摘要请求怎么拼」；压缩触发与阈值由
test_session_runner_exec / test_compression 覆盖。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.llm import LLMResponse, TextBlock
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
