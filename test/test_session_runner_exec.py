"""Step 3 契约测试：TurnExecutor 执行层抽取后的转发与语义。

覆盖：_call_llm 转发 → run_round（压缩先于 LLM 调用）、
静态转发与 TurnExecutor 同源、_prepare_messages_for_llm 参数透传、
resolve/strip 经 agent 与经 runner 产物一致、_execute_tool 经转发正常。
"""

from unittest.mock import patch

import pytest

from core.compression import count_messages_tokens
from core.session.base_session_runner import BaseSessionRunner
from core.session_runner_runtime.executor import TurnExecutor
from core.tools.result import ToolResult


class _FakeTool:
    name = "fake"

    def __init__(self):
        self.output_file = None
        self.on_output = None

    def coerce_input(self, data):
        return data

    def execute(self, **kw):
        return ToolResult("ok")

    def save_output_to_file(self, result):
        pass


class TestCallLlmForwardsToRunRound:
    def test_compress_before_llm_call(self, runner):
        """_call_llm 转发 → run_round：压缩先于 LLM 调用，参数透传。"""
        order = []

        def fake_call(**kw):
            order.append("call")
            return kw

        with patch.object(runner.runner, "_check_and_compress",
                          side_effect=lambda record=None: order.append("compress")), \
             patch.object(runner.runner, "_call_llm", side_effect=fake_call):
            resp = runner._call_llm(streaming=True, system_prompt="sp")
        assert order == ["compress", "call"]
        assert resp["streaming"] is True
        assert resp["system_prompt"] == "sp"
        # 基线记录与 tools 随主请求透传（显式非空 system_prompt 保留为初始覆盖）
        assert isinstance(resp["tools"], list)
        assert resp["record"]["state"]["system"] == runner._build_system_prompt()

    def test_loop_no_longer_calls_compress_explicitly(self, runner):
        """Loop 骨架不再显式调用 _check_and_compress（压缩收敛在 run_round）。

        若有人在 loop 里重新加回 self._check_and_compress()，本测试即失败。
        """
        with patch.object(runner.turn_context, "check_and_compress") as compress_spy, \
             patch.object(runner.turn_context, "call_llm", return_value=_FakeLLMResponse()) as call_mock:
            runner.loop.run_interactive()
        assert compress_spy.call_count == 0
        assert call_mock.call_count == 1


class _FakeLLMResponse:
    def __init__(self):
        self.usage = None
        self.model = "fake-model"  # assistant 消息 _meta.model 与 usage 分桶需要

    def get_tool_calls(self):
        return []

    def content_as_dicts(self):
        return []


class TestStaticForwardsEquivalent:
    def test_iter_content_blocks(self):
        messages = [
            {"role": "user", "content": "text"},
            {"role": "assistant", "content": [{"type": "tool_use", "name": "bash", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "out"}]},
        ]
        assert list(BaseSessionRunner.iter_content_blocks(messages)) == list(TurnExecutor.iter_content_blocks(messages))

    def test_safe_output_filename(self):
        assert BaseSessionRunner._safe_output_filename("toolu_01ab") == TurnExecutor._safe_output_filename("toolu_01ab")
        assert BaseSessionRunner._safe_output_filename("") == ""
        assert BaseSessionRunner._safe_output_filename("../evil") != "../evil"

    def test_is_413_error(self):
        assert BaseSessionRunner._is_413_error(Exception("413 Request Entity Too Large")) is True
        assert BaseSessionRunner._is_413_error(Exception("other")) is False

    def test_find_split_equivalent(self):
        messages = [
            {"role": "user", "content": "q1", "_meta": {}},
            {"role": "assistant", "content": "a1", "_meta": {}},
            {"role": "user", "content": "q2", "_meta": {}},
            {"role": "assistant", "content": "a2", "_meta": {}},
        ]
        assert BaseSessionRunner._find_split_by_user_messages(messages, 1) == 2


class TestForwardsPassthrough:
    def test_prepare_messages_forwards_kwargs(self, runner):
        with patch.object(runner.runner, "_prepare_messages_for_llm", return_value=[]) as m:
            runner._prepare_messages_for_llm(pad_dangling=False, resolve_results=False)
        m.assert_called_once_with(pad_dangling=False, resolve_results=False)

    def test_execute_tool_forwards_to_runner(self, runner):
        tool = _FakeTool()
        runner.tools.append(tool)
        result = runner._execute_tool("fake", {}, "tu_1")
        assert result["type"] == "tool_result"
        assert result["tool_use_id"] == "tu_1"
        assert result["content"] == "ok"
        assert result["is_error"] is False

class TestImageDemotion:
    def test_demote_all_images_in_batches_without_touching_messages(self, runner):
        images = []
        for i in range(10):
            images.append({
                "role": "user",
                "content": [{
                    "type": "image",
                    "id": f"img{i}",
                    "source": {"data": "base64data"},
                    "_meta": {"path": f"img{i}.png"},
                }],
                "_meta": {},
            })
        runner.messages = images

        with patch.object(runner.runner, "_image_mode", return_value="full"), \
             patch.object(runner.runner, "_measure_context", return_value=999999):
            added = runner.runner._demote_oldest_images(batch=8, soft_limit=0)

        assert added == 10
        assert runner._demoted_image_paths == {f"img{i}.png" for i in range(10)}
        # 降级只改请求投影，不改原消息
        assert all(m["content"][0]["type"] == "image" for m in images)

    def test_soft_line_demotion_records_l1_compaction_event(self, runner, monkeypatch):
        """80% 软线图片降级记为 L1 图片压缩事件（时间线可见）并归因 L1。"""
        monkeypatch.setattr(runner.model, "max_context_tokens", 1000)
        for i in range(2):
            runner.add_message("user", [{
                "type": "image",
                "id": f"img{i}",
                "source": {"data": "base64data"},
                "_meta": {"path": f"img{i}.png"},
            }])
        events = []
        session = runner.session
        monkeypatch.setattr(
            session, "append_ui_event",
            lambda content, event: events.append((content, event)),
        )

        with patch.object(runner.runner, "_image_mode", return_value="full"), \
             patch.object(runner.runner, "_measure_context", return_value=900), \
             patch.object(runner.runner, "_enforce_context_pressure", return_value=False):
            runner._check_and_compress()

        assert events == [
            ("[上下文压缩] L1 图片压缩：降级 2 张图片", {"layer": 1, "images_demoted": 2})
        ]
        assert runner.cache_state.l1_triggered is True


    def test_413_demotion_records_l1_event(self, runner, monkeypatch):
        """413 去图重试同样记为 L1 图片压缩事件。"""
        events = []
        monkeypatch.setattr(
            runner.session, "append_ui_event",
            lambda content, event: events.append((content, event)),
        )
        runner.runner._record_413_image_demotion(3)
        assert events == [
            ("[上下文压缩] L1 图片压缩：降级 3 张图片", {"layer": 1, "images_demoted": 3})
        ]
        assert runner.cache_state.l1_triggered is True


class TestMessageRepairStage:
    def test_repair_marks_orphans_without_compaction_event(self, runner, monkeypatch):
        """修复环节补占位/修配对，但不算压缩、不写压缩时间线事件。"""
        runner.messages.clear()
        runner.add_message("user", [{
            "type": "tool_result", "tool_use_id": "orphan", "content": "x",
        }])
        events = []
        monkeypatch.setattr(
            runner.session, "append_ui_event",
            lambda content, event: events.append((content, event)),
        )

        runner.runner._repair_messages()

        assert runner.messages[0]["_meta"].get("valid") is False
        assert events == []
        assert runner.cache_state.repair_triggered is True
        assert runner.cache_state.l1_triggered is False

    def test_dangling_tool_use_padded_on_prepare(self, runner):
        """悬挂 tool_use 的占位仍由 _prepare_messages_for_llm 的 pad_dangling 补。"""
        runner.messages.clear()
        runner.add_message("assistant", [{
            "type": "tool_use", "id": "tu1", "name": "bash", "input": {},
        }])
        runner._prepare_messages_for_llm(include_baseline=False)
        assert any(
            m.get("role") == "user"
            and (m.get("content") or [{}])[0].get("tool_use_id") == "tu1"
            for m in runner.messages
        )


class TestSummaryValidation:
    def test_truncated_summary_is_rejected(self, runner):
        from core.llm import LLMResponse, TextBlock

        class _Client:
            model_name = "fake"
            base_url = "https://example.invalid"

            def chat(self, **kwargs):
                return LLMResponse(
                    content=[TextBlock(text="被截断的摘要")],
                    stop_reason="length",
                )

        runner.client = _Client()
        runner.runner._last_request_prefix = None
        result = runner.runner._summarize_messages(
            messages_snapshot=[{"role": "user", "content": "旧消息"}],
        )
        assert "摘要生成失败" in result
        assert runner.runner._last_summary_error == "stop_reason=length"


class TestUsageAnchor:
    def test_anchor_uses_provider_usage_plus_delta(self, runner):
        runner.add_message("user", "旧消息")
        record = runner.ensure_baseline_record()
        messages = runner.build_projected_messages()
        state = record["state"]
        fingerprint = runner.runner._prefix_fingerprint(
            state["system"], record, state["tools"],
        )
        runner._last_usage_anchor = {
            "total": 1000,
            "message_count": len(messages),
            "fingerprint": fingerprint,
            "model": getattr(runner.client, "model_name", ""),
            "base_url": getattr(runner.client, "base_url", "") or "",
        }
        runner.add_message("user", "新增消息")
        messages = runner.build_projected_messages()
        delta = count_messages_tokens(messages[len(messages) - 1:])
        # anchor.total 已含 system/tools，不再加 overhead
        assert runner.runner._measure_context(messages, record) == 1000 + delta

    def test_anchor_invalidated_on_model_switch(self, runner):
        runner.add_message("user", "旧消息")
        record = runner.ensure_baseline_record()
        messages = runner.build_projected_messages()
        state = record["state"]
        runner._last_usage_anchor = {
            "total": 1000,
            "message_count": len(messages),
            "fingerprint": runner.runner._prefix_fingerprint(
                state["system"], record, state["tools"],
            ),
            "model": "another-model",
            "base_url": "https://example.invalid",
        }
        assert runner.runner._measure_context(messages, record) == (
            count_messages_tokens(messages) + runner.runner._prompt_overhead_tokens(record)
        )


class TestContextPressure:
    """回合中途压力：100% 收尾提示 / 150% 强制全压缩。"""

    @pytest.fixture(autouse=True)
    def _no_prompt_overhead(self, monkeypatch):
        """这些用例只验证消息体阈值；系统/工具开销单独测。"""
        monkeypatch.setattr(
            TurnExecutor, "_prompt_overhead_tokens", lambda self: 0
        )

    def test_prompt_overhead_counts_toward_ratio(self, runner, monkeypatch):
        """压缩口径包含系统提示词 + 工具定义。"""
        monkeypatch.setattr(runner.model, "max_context_tokens", 1000)
        monkeypatch.setattr(runner.runner, "_prompt_overhead_tokens", lambda: 900)
        runner.add_message("user", "x" * 400)  # ≈ 100 tokens

        tokens, max_tokens, ratio = runner.runner._context_ratio(
            runner.get_valid_messages()
        )

        assert tokens >= 1000
        assert ratio >= 1.0

    def test_no_mid_turn_compact_between_80_and_100(self, runner, monkeypatch):
        """80%–100% 不压缩，只发一条 context_warning system 提示（同周期一次）。"""
        monkeypatch.setattr(runner.model, "max_context_tokens", 1000)
        runner.add_message("user", "x" * 4800)

        with patch.object(runner.runner, "_measure_context", return_value=900), \
             patch.object(runner.runner, "_perform_full_compact") as compact:
            runner._check_and_compress()
            runner._check_and_compress()

        compact.assert_not_called()
        warnings = [
            m for m in runner.messages
            if (m.get("_meta") or {}).get("context_warning")
        ]
        assert len(warnings) == 1
        assert warnings[0]["role"] == "system"
        assert runner._pending_compact_notified is True

    def test_force_compact_at_100_percent(self, runner, monkeypatch):
        monkeypatch.setattr(runner.model, "max_context_tokens", 1000)
        runner.add_message("user", "旧任务")
        runner.add_message("assistant", "旧答复")
        last_input = "x" * 7000
        runner.add_message("user", last_input)

        with patch.object(runner.runner, "_measure_context", return_value=1100), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 50)
             ) as compact:
            runner._check_and_compress()

        compact.assert_called_once()
        kwargs = compact.call_args.kwargs
        # 100% 使用标准切分（不再指定「只压当前轮之前」）
        assert "split_idx" not in kwargs
        assert "insert_before" not in kwargs
        assert last_input in kwargs["instruction"]
        assert "## Current Task (Keep Verbatim, Do Not Summarize)" in kwargs["instruction"]
        assert "100%" in kwargs["reason"]
        assert not any(
            (m.get("_meta") or {}).get("context_warning")
            for m in runner.messages
        )

    def test_force_compact_keeps_cache_baseline_and_marks_l2(self, runner, monkeypatch):
        """强制压缩不清缓存基线：下一轮响应检测到失效并归因 L2，标记一次性消费。"""
        monkeypatch.setattr(runner.model, "max_context_tokens", 1000)
        runner.add_message("user", "旧任务")
        runner.add_message("assistant", "旧答复")
        runner.add_message("user", "x" * 7000)
        cache_state = runner.cache_state
        cache_state.on_llm_response(cache_read=50000, cache_write=0, input_tokens=100)

        with patch.object(runner.runner, "_measure_context", return_value=1100), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 50)
             ):
            runner._check_and_compress()

        assert cache_state.l2_triggered is True
        cache_state.on_llm_response(cache_read=1000, cache_write=0, input_tokens=100)
        assert cache_state.cache_break_count == 1
        assert cache_state.l2_triggered is False

    def test_window_tokens_falls_back_when_missing_or_nonpositive(self, runner, monkeypatch, caplog):
        """模型窗口缺失/非正数时回退默认值并告警一次，不让压缩守卫静默失明。"""
        import logging

        from core.session_runner_runtime.executor import DEFAULT_MAX_CONTEXT_TOKENS

        monkeypatch.setattr(runner.model, "max_context_tokens", 0)
        with caplog.at_level(logging.WARNING, logger="core.session_runner_runtime.executor"):
            first = runner.runner._window_tokens()
            second = runner.runner._window_tokens()
        assert first == second == DEFAULT_MAX_CONTEXT_TOKENS
        assert caplog.text.count("max_context_tokens 缺失或非正数") == 1

        monkeypatch.setattr(runner.model, "max_context_tokens", None)
        assert runner.runner._window_tokens() == DEFAULT_MAX_CONTEXT_TOKENS

    def test_zero_window_still_enforces_pressure_and_user_compact(self, runner, monkeypatch):
        """窗口为 0 时压力检查/用户输入压缩仍按默认窗口工作，不静默跳过。"""
        monkeypatch.setattr(runner.model, "max_context_tokens", 0)
        monkeypatch.setattr(runner.runner, "_prompt_overhead_tokens", lambda: 0)
        tokens, max_tokens, ratio = runner.runner._context_ratio([])
        assert max_tokens == 320000
        assert ratio == tokens / 320000

        with patch.object(runner.runner, "_measure_context", return_value=330_000), \
             patch.object(runner.runner, "_perform_full_compact", return_value=(100, 50)) as compact:
            runner.runner._enforce_context_pressure([])
        compact.assert_called_once()

    def test_zero_window_user_input_threshold_uses_default(self, runner, monkeypatch):
        """窗口为 0 时用户输入压缩阈值按默认窗口算，而不是 0（避免每次都压缩）。"""
        monkeypatch.setattr(runner.model, "max_context_tokens", 0)
        runner.add_message("user", "hi")
        with patch.object(runner.runner, "_prompt_overhead_tokens", lambda: 0), \
             patch.object(runner.runner, "_perform_full_compact") as compact:
            runner.runner.maybe_full_compact_for_user_input("继续")
        compact.assert_not_called()

    def test_force_compact_uses_standard_split(self, runner, monkeypatch):
        """100% 强制压缩包含当前回合，使用标准 20k 尾巴切分。"""
        monkeypatch.setattr(runner.model, "max_context_tokens", 1000)
        runner.add_message("user", "旧任务")
        runner.add_message("assistant", "旧答复")
        current = "x" * 4000
        runner.add_message("user", current)
        runner.add_message("assistant", [{
            "type": "tool_use", "id": "t1", "name": "bash", "input": {},
        }])
        runner.add_message("user", [{
            "type": "tool_result", "tool_use_id": "t1", "content": "y" * 4000,
        }])

        with patch.object(runner.runner, "_measure_context", return_value=1100), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 50)
             ) as compact:
            runner._check_and_compress()

        kwargs = compact.call_args.kwargs
        assert "split_idx" not in kwargs
        assert "insert_before" not in kwargs
        assert current in kwargs["instruction"]

    def test_last_user_input_skips_tool_results_and_synthetic(self, runner):
        runner.add_message("user", "真实输入")
        runner.add_message("user", [{
            "type": "tool_result", "tool_use_id": "t1", "content": "工具结果",
        }])
        runner.add_message("user", "循环警告", meta={"loop_warning": True})
        assert runner.runner._last_user_input_text() == "真实输入"

    def test_last_user_input_attachment_only_turn(self, runner):
        """纯附件回合：不回退到上一轮任务描述。"""
        runner.add_message("user", "旧任务")
        runner.add_message("user", "", meta={"queued_ids": ["q1"]})
        runner.add_message("user", [{
            "type": "text", "text": "<ide_opened_file>a.png</ide_opened_file>",
        }], meta={"attachment": {"path": "a.png"}, "separate": True})
        assert runner.runner._last_user_input_text() == "（用户发送了附件）"

    def test_last_user_input_direct_attachment_only_turn(self, runner):
        """直连附件回合（没有空 user 消息）：不能回退到上一轮任务。"""
        runner.add_message("user", "旧任务")
        runner.add_message("assistant", "旧答复")
        runner.add_message("user", [{
            "type": "text", "text": "<ide_opened_file>a.png</ide_opened_file>",
        }], meta={"attachment": {"path": "a.png"}, "separate": True})
        assert runner.runner._last_user_input_text() == "（用户发送了附件）"

    def test_last_user_input_attachment_turn_keeps_same_turn_text(self, runner):
        """正文 + 附件同回合：仍取本回合正文。"""
        runner.add_message("user", "旧任务")
        runner.add_message("assistant", "旧答复")
        runner.add_message("user", "本轮问题")
        runner.add_message("user", [{
            "type": "text", "text": "<ide_opened_file>a.png</ide_opened_file>",
        }], meta={"attachment": {"path": "a.png"}, "separate": True})
        assert runner.runner._last_user_input_text() == "本轮问题"

    def test_force_compact_failure_does_not_inject_warning(self, runner, monkeypatch):
        """100% 压缩未生效（消息不足/摘要失败）时只记录，不注入收尾提示。"""
        monkeypatch.setattr(runner.model, "max_context_tokens", 1000)
        runner.add_message("user", "旧任务")
        runner.add_message("assistant", "旧答复")
        runner.add_message("user", "x" * 7000)

        with patch.object(runner.runner, "_measure_context", return_value=1100), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 100)
             ) as compact:
            runner._check_and_compress()

        compact.assert_called_once()
        assert not any(
            (m.get("_meta") or {}).get("context_warning")
            for m in runner.messages
        )


def test_autonomous_exec_uses_session_store(tmp_path):
    """worker/lite 的 exec 目录与主会话同构：messages/index/meta 三件套。"""
    from unittest.mock import MagicMock

    from core.session.session import SessionStore
    from core.session.session_runner import SessionRunner
    from test.support import make_dgx_config

    master = SessionStore.create_new_session(tmp_path, "M")
    exec_id = "exec_ab12"
    exec_dir = master.session_dir / exec_id
    with patch("core.session.session_runner.create_tools", return_value=[]), \
         patch("core.session.session_runner.create_llm_client", return_value=MagicMock()):
        runner = SessionRunner(
            make_dgx_config("anthropic"), role="worker", task="测试任务",
            exec_id=exec_id, session_dir=exec_dir,
        )

    assert runner.session is not None
    runner.add_message("user", "hello", meta={"pinned": True})
    runner._finalize("completed", "done", 1)

    assert (exec_dir / "messages.jsonl").exists()
    assert (exec_dir / "meta.json").exists()
    data = master.agent_logs.load_execution(exec_id)
    assert data["status"] == "completed"
    assert data["task"] == "测试任务"
    assert any(m["content"] == "hello" for m in data["messages"])


class TestToolCallAnnounce:
    def test_reexecute_same_tool_use_id_announces_once(self, tmp_path):
        """权限判定放行后的原地重执行复用同一 tool_use_id，不重复广播 on_tool_call。"""
        from types import SimpleNamespace

        from core.output_sink import OutputSink

        class _ShellTool(_FakeTool):
            name = "fake_shell"

        announced: list[str] = []
        session_dir = tmp_path / "sessions" / "s"
        session_dir.mkdir(parents=True)
        fake = SimpleNamespace(
            tools=[_ShellTool()],
            session_dir=session_dir,
            cwd=str(tmp_path),
            sink=OutputSink(on_tool_call=lambda name, inp, tid: announced.append(tid)),
        )
        executor = TurnExecutor(fake)
        executor.execute_tool("fake_shell", {}, "tu1")
        executor.execute_tool("fake_shell", {}, "tu1")   # 权限放行后原地重执行

        assert announced == ["tu1"]


class TestLogCallUsageStopReason:
    def test_includes_stop_reason_when_present(self, runner, caplog):
        import logging

        from core.llm.types import LLMResponse, TextBlock, UsageData
        from core.session_runner_runtime.executor import _log_call_usage

        runner._turn_iterations = 3
        response = LLMResponse(
            content=[TextBlock(text="hi")],
            stop_reason="max_tokens",
            usage=UsageData(input_tokens=10, output_tokens=4096),
            model="dgx",
        )
        with caplog.at_level(logging.INFO, logger="core.session_runner_runtime.executor"):
            _log_call_usage(runner.runner, response.usage, "anthropic",
                            response.model, stop_reason=response.stop_reason)
        line = [r.message for r in caplog.records if "[LLM]" in r.message][0]
        assert "out=4,096 stop=max_tokens" in line

    def test_omits_stop_suffix_when_absent(self, runner, caplog):
        import logging

        from core.llm.types import UsageData
        from core.session_runner_runtime.executor import _log_call_usage

        with caplog.at_level(logging.INFO, logger="core.session_runner_runtime.executor"):
            _log_call_usage(runner.runner, UsageData(input_tokens=10, output_tokens=5),
                            "anthropic", "dgx")
        line = [r.message for r in caplog.records if "[LLM]" in r.message][0]
        assert line.endswith("out=5")
        assert "stop=" not in line
