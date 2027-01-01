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

class _TextOutputTool(_FakeTool):
    name = "fake_text"

    def __init__(self, output, meta=None):
        super().__init__()
        self._output = output
        self._meta = meta

    def execute(self, **kw):
        return ToolResult(self._output, meta=self._meta)


class TestToolResultStorage:
    def test_small_text_inline_without_file(self, runner):
        from core.session.session_format import derive_tool_result_path

        tool = _TextOutputTool("hello")
        runner.tools.append(tool)
        out = runner._execute_tool("fake_text", {}, "toolu_small")
        assert out["content"] == "hello"
        assert "truncated" not in out["_meta"]
        assert "output_path" not in out["_meta"]
        assert not derive_tool_result_path(
            runner.session.session_dir, "toolu_small", "txt",
        ).exists()

    def test_large_text_externalized_to_tool_results(self, runner):
        from core.session.session_format import derive_tool_result_path

        text = "x" * 50_001
        tool = _TextOutputTool(text)
        runner.tools.append(tool)
        out = runner._execute_tool("fake_text", {}, "toolu_large")
        assert out["content"] is None
        meta = out["_meta"]
        assert meta["truncated"] is True
        assert meta["file_size"] == len(text.encode("utf-8"))
        assert "output_path" not in meta
        path = derive_tool_result_path(runner.session.session_dir, "toolu_large", "txt")
        assert path.is_file()
        assert path.read_text(encoding="utf-8") == text

    def test_shell_meta_truncated_externalizes_even_if_short(self, runner):
        from core.session.session_format import derive_tool_result_path

        tool = _TextOutputTool("short shell output", meta={"truncated": True})
        runner.tools.append(tool)
        out = runner._execute_tool("fake_text", {}, "toolu_shell")
        assert out["content"] is None
        assert out["_meta"]["truncated"] is True
        path = derive_tool_result_path(runner.session.session_dir, "toolu_shell", "txt")
        assert path.read_text(encoding="utf-8") == "short shell output"

    def test_arbitrary_tool_id_uses_deterministic_path(self, runner):
        from core.session.session_format import derive_tool_result_path, safe_filename

        tool = _TextOutputTool("x" * 50_001)
        runner.tools.append(tool)
        bad_id = "../bad id"
        runner._execute_tool("fake_text", {}, bad_id)
        path = derive_tool_result_path(runner.session.session_dir, bad_id, "txt")
        assert path.name == f"{safe_filename(bad_id)}.txt"
        assert path.is_file()
        assert path.parent == runner.session.session_dir / "tool-results"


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
        # 水位推进到最后一个载体，落 state.json 当前态
        assert runner.session.get_demoted_until() == "img9"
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

    def test_summary_snapshot_keeps_main_request_prefix_for_cache(self, runner, monkeypatch):
        """摘要快照必须与主请求消息前缀一致（含基线 user_blocks 注入），否则 cache 失配。"""
        from core.llm import LLMResponse, TextBlock
        from core.runtime.providers import compaction
        from core.session import baseline

        monkeypatch.setattr(
            runner, "_build_user_layer_blocks",
            lambda: [{"kind": "project_instructions",
                      "text": "<system-reminder>INSTRUCTIONS</system-reminder>"}],
        )
        rec = runner.ensure_baseline_record()
        assert rec["state"]["user_blocks"]

        runner.messages.clear()
        runner.add_message("user", "第一条用户消息")
        runner.add_message("assistant", "回复一")
        runner.add_message("user", "第二条用户消息")
        main_msgs = runner.runner._prepare_messages_for_llm(include_baseline=True, record=rec)
        old = baseline.filter_legacy_messages(runner.get_valid_messages(strip_meta=False)[:2])

        captured = {}

        class _Client:
            model_name = "fake"
            base_url = "https://example.invalid"

            def chat(self, **kwargs):
                captured.update(kwargs)
                return LLMResponse(
                    content=[TextBlock(text=(
                        "## Original User Requests\n- q\n\n## Current Goal\n- g\n\n"
                        "## Success Criteria\n- s\n\n## Next Steps\n- n"
                    ))],
                    stop_reason="end_turn",
                )

        runner.client = _Client()
        with patch.object(compaction, "_build_summary_client", return_value=None), \
             patch.object(compaction, "_prefix_record", return_value=rec):
            out = compaction.summarize_messages(
                runner, runner.runner, instruction="SUMMARIZE",
                messages_snapshot=old,
                image_state=runner.runner._summary_image_state(),
            )
        assert out.startswith("## Original User Requests")
        sum_msgs = captured["messages"]
        # 摘要在旧区间（2 条）之后追加一条指令消息
        assert len(sum_msgs) == 3
        for main_msg, sum_msg in zip(main_msgs[:2], sum_msgs[:2]):
            a = main_msg.to_dict() if hasattr(main_msg, "to_dict") else main_msg
            b = sum_msg.to_dict() if hasattr(sum_msg, "to_dict") else sum_msg
            assert a == b


class TestUsageAnchor:
    @staticmethod
    def _usage_meta(total, fingerprint, epoch=0):
        return {"model": "m", "context_usage": {
            "version": 1, "epoch": epoch, "total": total,
            "output_tokens": 0, "fingerprint": fingerprint,
        }}

    @staticmethod
    def _record_fp(runner, record):
        state = record["state"]
        return runner.runner._prefix_fingerprint(state["system"], record, state["tools"])

    def test_anchor_uses_provider_usage_plus_delta(self, runner):
        record = runner.ensure_baseline_record()
        fp = self._record_fp(runner, record)
        runner.add_message("user", "旧消息")
        runner.add_message("assistant", "答复", meta=self._usage_meta(1000, fp))
        runner.add_message("user", "新增消息")
        messages = runner.build_projected_messages()
        delta = count_messages_tokens(messages[-1:])
        assert runner.runner._measure_context(messages, record) == 1000 + delta
        budget = runner.runner._context_budget(messages, record)
        assert budget.used == 1000 + delta
        assert budget.source == "usage"

    def test_anchor_skipped_on_fingerprint_mismatch(self, runner):
        record = runner.ensure_baseline_record()
        runner.add_message("user", "旧消息")
        runner.add_message("assistant", "答复", meta=self._usage_meta(1000, "stale"))
        messages = runner.build_projected_messages()
        expected = (
            count_messages_tokens(messages)
            + runner.runner._prompt_overhead_tokens(record)
        )
        assert runner.runner._measure_context(messages, record) == expected

    def test_anchor_skipped_on_epoch_mismatch(self, runner):
        record = runner.ensure_baseline_record()
        fp = self._record_fp(runner, record)
        runner.add_message("user", "旧消息")
        runner.add_message("assistant", "答复")
        runner.session.set_server_usage({
            "version": 1, "epoch": 0, "total": 1000, "fingerprint": fp,
        })
        runner.session.set_context_epoch(1)
        messages = runner.build_projected_messages()
        expected = (
            count_messages_tokens(messages)
            + runner.runner._prompt_overhead_tokens(record)
        )
        assert runner.runner._measure_context(messages, record) == expected

    def test_anchor_skips_synthetic_assistant(self, runner):
        record = runner.ensure_baseline_record()
        fp = self._record_fp(runner, record)
        runner.add_message("user", "旧消息")
        runner.add_message("assistant", "答复", meta=self._usage_meta(1000, fp))
        runner.add_message("user", "新增")
        runner.add_message("assistant", "错误: x", meta={"error_notice": True})
        messages = runner.build_projected_messages()
        delta = count_messages_tokens(messages[2:])
        assert runner.runner._measure_context(messages, record) == 1000 + delta

    def test_anchor_fallback_when_messages_shorter(self, runner):
        record = runner.ensure_baseline_record()
        fp = self._record_fp(runner, record)
        runner.add_message("user", "旧消息")
        runner.add_message("assistant", "答复", meta=self._usage_meta(1000, fp))
        expected = 0 + runner.runner._prompt_overhead_tokens(record)
        assert runner.runner._measure_context([], record) == expected

    def test_anchor_survives_session_save_and_reload(self, tmp_path):
        from core.session.session import SessionStore

        sm = SessionStore.create_new_session(tmp_path, "锚点会话")
        usage = {"version": 1, "epoch": 0, "total": 1234, "fingerprint": "fp"}
        sm.add_message("assistant", "答复", meta={"context_usage": usage})
        sm.set_server_usage(usage)
        sm.save()
        loaded = SessionStore.load_session(sm.session_id, tmp_path)
        assert loaded is not None
        assert loaded.get_server_usage()["total"] == 1234
        assistant = [m for m in loaded.messages if m.get("role") == "assistant"][-1]
        assert "context_usage" not in (assistant.get("_meta") or {})

    def test_state_anchor_matches_after_compaction_view(self, runner):
        """新格式锚点挂在 state，投影视图最后一条 assistant 之后计 delta。"""
        record = runner.ensure_baseline_record()
        fp = self._record_fp(runner, record)
        runner.add_message("user", "旧消息")
        runner.add_message("assistant", "答复")
        runner.session.set_server_usage({
            "version": 1, "epoch": 0, "total": 1000,
            "output_tokens": 0, "fingerprint": fp,
        })
        runner.add_message("user", "新增")
        messages = runner.build_projected_messages()
        delta = count_messages_tokens(messages[-1:])
        assert runner.runner._measure_context(messages, record) == 1000 + delta
        budget = runner.runner._context_budget(messages, record)
        assert budget.used == 1000 + delta
        assert budget.source == "usage"

    def test_state_anchor_skips_synthetic_assistant_delta(self, runner):
        record = runner.ensure_baseline_record()
        fp = self._record_fp(runner, record)
        runner.add_message("user", "旧消息")
        runner.add_message("assistant", "答复")
        runner.session.set_server_usage({
            "version": 1, "epoch": 0, "total": 1000,
            "output_tokens": 0, "fingerprint": fp,
        })
        runner.add_message("user", "新增")
        runner.add_message("assistant", "错误: x", meta={"error_notice": True})
        messages = runner.build_projected_messages()
        delta = count_messages_tokens(messages[2:])
        assert runner.runner._measure_context(messages, record) == 1000 + delta

    def test_state_anchor_falls_back_when_no_assistant(self, runner):
        record = runner.ensure_baseline_record()
        fp = self._record_fp(runner, record)
        runner.add_message("user", "只有用户")
        runner.session.set_server_usage({
            "version": 1, "epoch": 0, "total": 1000, "fingerprint": fp,
        })
        messages = runner.build_projected_messages()
        expected = (
            count_messages_tokens(messages)
            + runner.runner._prompt_overhead_tokens(record)
        )
        assert runner.runner._measure_context(messages, record) == expected


class TestContextPressure:
    """请求前阈值：警告线 / L2 自动压缩 / 阻断线 / 熔断。"""

    @pytest.fixture(autouse=True)
    def _no_prompt_overhead(self, monkeypatch):
        """这些用例只验证消息体阈值；系统/工具开销单独测。"""
        monkeypatch.setattr(
            TurnExecutor, "_prompt_overhead_tokens", lambda self: 0
        )

    def _runner_with_window(self, runner, monkeypatch, window=1000):
        monkeypatch.setattr(runner.model, "max_context_tokens", window)
        monkeypatch.setattr(runner.model, "max_output_tokens", 0)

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

    def test_warning_once_at_warn_line_without_compact(self, runner, monkeypatch):
        """达到警告线（未到 L2 线）只发一条 context_warning，同周期不重复。"""
        self._runner_with_window(runner, monkeypatch)
        runner.add_message("user", "x" * 4800)
        # M=1000, R_out=0 → W_eff=1000；warn_line=750，compact_line=920
        with patch.object(runner.runner, "_measure_context", return_value=800), \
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
        assert "剩余" in warnings[0]["content"]
        assert "自动压缩" in warnings[0]["content"]

    def test_warning_dedup_through_pending_events(self, runner, monkeypatch):
        """最后一条是 assistant 时警告暂存 pending；重启/再检查也不重复发。"""
        self._runner_with_window(runner, monkeypatch)
        runner.add_message("user", "旧")
        runner.add_message("assistant", "答")
        with patch.object(runner.runner, "_measure_context", return_value=800), \
             patch.object(runner.runner, "_perform_full_compact"):
            runner._check_and_compress()
            runner._check_and_compress()
        pending = runner.session.metadata.get("pending_system_events") or []
        assert sum(
            1 for e in pending if (e.get("meta") or {}).get("context_warning")
        ) == 1

    def test_l2_auto_compact_at_compact_line(self, runner, monkeypatch):
        self._runner_with_window(runner, monkeypatch)
        runner.add_message("user", "旧任务")
        runner.add_message("assistant", "旧答复")
        last_input = "x" * 7000
        runner.add_message("user", last_input)
        # M=1000, R_out=0 → warn_line=750，compact_line=920，block_line=970
        with patch.object(runner.runner, "_measure_context", return_value=930), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 50)
             ) as compact:
            runner._check_and_compress()

        compact.assert_called_once()
        kwargs = compact.call_args.kwargs
        assert "split_idx" not in kwargs
        assert "insert_before" not in kwargs
        assert last_input in kwargs["instruction"]
        assert "## Current Task (Keep Verbatim, Do Not Summarize)" in kwargs["instruction"]
        assert "L2" in kwargs["reason"]
        # L2 成功后旧警告失效（消息保留但 valid=False）
        assert not any(
            (m.get("_meta") or {}).get("context_warning")
            and (m.get("_meta") or {}).get("valid") is not False
            for m in runner.messages
        )

    def test_l2_failure_keeps_warning_and_counts(self, runner, monkeypatch):
        self._runner_with_window(runner, monkeypatch)
        runner.add_message("user", "旧任务")
        runner.add_message("assistant", "旧答复")
        runner.add_message("user", "x" * 7000)
        with patch.object(runner.runner, "_measure_context", return_value=930), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 100)
             ) as compact:
            runner._check_and_compress()

        compact.assert_called_once()
        assert runner.runner._compact_failures == 1
        warnings = [
            m for m in runner.messages
            if (m.get("_meta") or {}).get("context_warning")
        ]
        assert len(warnings) == 1
        assert warnings[0]["_meta"].get("valid") is not False

    def test_circuit_breaker_after_three_failures(self, runner, monkeypatch):
        self._runner_with_window(runner, monkeypatch)
        runner.add_message("user", "x" * 7000)
        with patch.object(runner.runner, "_measure_context", return_value=930), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 100)
             ) as compact:
            for _ in range(4):
                runner._check_and_compress()
        assert compact.call_count == 3
        assert runner.runner._compact_failures == 3

        # 模型/端点/会话切换后熔断清零，可再次尝试并成功
        runner.runner._compact_failure_scope = "switched"
        with patch.object(runner.runner, "_measure_context", return_value=930), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 50)
             ) as compact:
            runner._check_and_compress()
        compact.assert_called_once()
        assert runner.runner._compact_failures == 0

    def test_blocking_at_block_line_raises(self, runner, monkeypatch):
        self._runner_with_window(runner, monkeypatch)
        runner.add_message("user", "x" * 7000)
        with patch.object(runner.runner, "_measure_context", return_value=980), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 100)
             ) as compact:
            from core.session_runner_runtime.executor import ContextBlockedError

            with pytest.raises(ContextBlockedError):
                runner._check_and_compress()
        compact.assert_called_once()

    def test_blocking_turn_ends_with_error_notice_without_api_call(
        self, runner, monkeypatch
    ):
        """阻断线：不调用 LLM API，回合以 error_notice 结束且不进上下文。"""
        from core.session_runner_runtime.executor import ContextBlockedError

        self._runner_with_window(runner, monkeypatch)
        with patch.object(
            runner.executor, "maybe_full_compact_for_user_input", lambda *a, **k: None
        ), patch.object(runner.runner, "_measure_context", return_value=980), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 100)
             ), patch.object(
                 runner.client, "chat", side_effect=AssertionError("不应调用 LLM")
             ):
            with pytest.raises(ContextBlockedError):
                runner.run("hi")

        notices = [
            m for m in runner.session.messages
            if (m.get("_meta") or {}).get("error_notice")
        ]
        assert len(notices) == 1
        assert notices[0]["content"].startswith("错误: 上下文已满")
        from core.session.session import is_message_in_context

        assert not is_message_in_context(notices[0])

    def test_l2_keeps_cache_baseline_and_marks_l2(self, runner, monkeypatch):
        """自动压缩不清缓存基线：下一轮响应检测到失效并归因 L2，标记一次性消费。"""
        self._runner_with_window(runner, monkeypatch)
        runner.add_message("user", "旧任务")
        runner.add_message("assistant", "旧答复")
        runner.add_message("user", "x" * 7000)
        cache_state = runner.cache_state
        cache_state.on_llm_response(cache_read=50000, cache_write=0, input_tokens=100)

        with patch.object(runner.runner, "_measure_context", return_value=930), \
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
        monkeypatch.setattr(runner.model, "max_output_tokens", 4096)
        monkeypatch.setattr(runner.runner, "_prompt_overhead_tokens", lambda: 0)
        tokens, max_tokens, ratio = runner.runner._context_ratio([])
        assert max_tokens == 320000
        assert ratio == tokens / 320000

        # 默认窗口 320k，max_output=4096 → compact_line=302904，block_line=312904
        with patch.object(runner.runner, "_measure_context", return_value=305_000), \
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

    def test_l2_uses_standard_split(self, runner, monkeypatch):
        """回合中途 L2 压缩包含当前回合，使用标准 20k 尾巴切分。"""
        self._runner_with_window(runner, monkeypatch)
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

        with patch.object(runner.runner, "_measure_context", return_value=930), \
             patch.object(
                 runner.runner, "_perform_full_compact", return_value=(100, 50)
             ) as compact:
            runner._check_and_compress()

        kwargs = compact.call_args.kwargs
        assert "split_idx" not in kwargs
        assert "insert_before" not in kwargs
        assert current in kwargs["instruction"]

    def test_l1_demotion_target_then_below_l2_line(self, runner, monkeypatch):
        """L1 按滞回目标线收敛：降一批后跌破 target 即停，不降完剩余图片。"""
        self._runner_with_window(runner, monkeypatch)
        for i in range(10):
            runner.add_message("user", [{
                "type": "image", "id": f"img{i}", "source": {"data": "x"},
                "_meta": {"path": f"img{i}.png"},
            }])
        # M=1000, R_out=0 → l1_line=700, l1_target=650；初始 800 触发 L1，
        # 每降 1 张减 60：首批 8 张后 320 <= 650 即停，剩 2 张不降。
        def fake_measure(messages, record=None):
            return 800 - 60 * len(runner.runner._demoted_carrier_ids())

        with patch.object(runner.runner, "_measure_context", side_effect=fake_measure), \
             patch.object(runner.runner, "_perform_full_compact") as compact:
            runner._check_and_compress()
        compact.assert_not_called()
        demoted = runner.runner._demoted_carrier_ids()
        assert len(demoted) == 8
        assert "img8" not in demoted
        assert "img9" not in demoted

    def test_full_mode_demotion_projects_and_updates_inline_keys(self, runner):
        """full 模式：demoted 图片在投影与内联 key 集合里都算引用。"""
        runner.add_message("user", [{
            "type": "image", "id": "img_full", "source": {"data": "x"},
            "_meta": {"path": "a.png"},
        }])
        with patch.object(runner.runner, "_image_mode", return_value="full"):
            assert "a.png" in runner.runner._collect_inline_image_keys()
            from core.media.image_budget import set_image_watermark
            set_image_watermark(runner, "img_full")
            assert "a.png" not in runner.runner._collect_inline_image_keys()
            projected = runner.build_projected_messages()
        content = projected[0]["content"]
        assert content[0]["type"] == "text"
        assert "image ref" in content[0]["text"]

    def test_user_input_compact_respects_circuit_breaker(self, runner, monkeypatch):
        """熔断后用户输入前也不再发起全压缩摘要请求。"""
        self._runner_with_window(runner, monkeypatch)
        runner.add_message("user", "x" * 7000)
        runner.runner._sync_compact_breaker_scope()
        runner.runner._compact_failures = 3
        with patch.object(runner.runner, "_measure_context", return_value=950), \
             patch.object(runner.runner, "_perform_full_compact") as compact:
            runner.runner.maybe_full_compact_for_user_input("继续")
        compact.assert_not_called()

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
