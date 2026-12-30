"""Tests for core/runner.py — Worker (autonomous) construction and pure logic."""

import os
from unittest.mock import MagicMock, patch

from core.context_budget import compute_budget
from core.output_sink import OutputSink
from core.session.session_runner import SessionRunner
from test.support import make_text_response as _make_text_response, make_tool_result as _make_tool_result


def _make_mock_config(max_iterations=200):
    """构造 worker 测试用 mock 全局配置。"""
    config = MagicMock()
    config.model = MagicMock()
    config.system.max_iterations = max_iterations
    return config


def _make_runner(config=None, tools=None, **kwargs):
    """构造 Worker Agent，mock 掉工具实例化与 LLM client。"""
    if config is None:
        config = _make_mock_config()
    with patch("core.session.session_runner.create_tools") as mock_tools, \
         patch("core.session.session_runner.create_llm_client") as mock_client:
        mock_tools.return_value = tools or []
        mock_client.return_value = MagicMock()
        return SessionRunner(config, role="worker", **kwargs)


class TestWorkerConstruction:
    """Worker Agent initialization."""

    def test_basic_construction(self):
        """Worker can be created with minimal params."""
        runner = _make_runner(task="test task")

        assert runner.task == "test task"
        assert runner.plan is None
        assert runner.role == "worker"
        assert runner.max_iterations == 200  # default (from config fallback)
        assert runner.max_consecutive_failures == 5  # default (from role JSON)
        assert runner.messages == []

    def test_custom_parameters(self):
        """Worker accepts custom parameters."""
        runner = _make_runner(
            task="complex task",
            plan=["step 1", "step 2"],
            max_consecutive_failures=10,
            workspace_uuid="test-ws",
            cwd="/tmp",
        )

        assert runner.task == "complex task"
        assert runner.plan == ["step 1", "step 2"]
        assert runner.max_iterations == 200  # from config
        assert runner.max_consecutive_failures == 10
        assert runner.workspace_uuid == "test-ws"
        assert os.path.abspath("/tmp") == runner.cwd

    def test_stop_check_stored(self):
        """stop_check callable is stored."""
        def stop_fn():
            return False
        runner = _make_runner(task="test", stop_check=stop_fn)

        assert runner.stop_check is stop_fn

    def test_exec_id_stored(self):
        """exec_id is stored for session tracking."""
        runner = _make_runner(task="test", exec_id="exec_abc123")

        assert runner._exec_id == "exec_abc123"

    def test_builds_tool_schemas(self):
        """Tool schemas are built from tool instances."""
        mock_tool1 = MagicMock()
        mock_tool1.to_schema.return_value = {"name": "bash", "description": "run commands", "input_schema": {}}
        mock_tool2 = MagicMock()
        mock_tool2.to_schema.return_value = {"name": "read", "description": "read files", "input_schema": {}}

        runner = _make_runner(task="test", tools=[mock_tool1, mock_tool2])

        assert len(runner.tool_schemas) == 2
        assert runner.tool_schemas[0]["name"] == "bash"
        assert runner.tool_schemas[1]["name"] == "read"


class TestWorkerBuildTaskSection:
    """SessionRunner._build_task_message() task description formatting."""

    def test_task_only(self):
        """Task without plan."""
        runner = _make_runner(task="translate the file")
        section = runner._build_task_message()

        assert "translate the file" in section

    def test_task_with_plan(self):
        """Task with plan includes plan steps."""
        runner = _make_runner(task="deploy app", plan=["build", "test", "deploy"])
        section = runner._build_task_message()

        assert "deploy app" in section
        assert "build" in section
        assert "test" in section
        assert "deploy" in section


class TestWorkerElapsedSeconds:
    """SessionRunner._elapsed_seconds() timing."""

    def test_not_started(self):
        """Returns 0 when not started."""
        runner = _make_runner(task="test")

        assert runner._elapsed_seconds() == 0.0


class TestWorkerLLMError:
    """LLM 错误路径：_call_llm 抛异常时 run() 必须返回 status=error，不得误判为完成。"""

    def _make_runner(self):
        return _make_runner(task="test task")

    def test_llm_error_returns_error_status(self):
        """_call_llm 抛 RuntimeError → run() 返回 status=error，错误文本透传"""
        runner = self._make_runner()

        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "call_llm",
                          side_effect=RuntimeError("LLM 错误 500: overloaded")):
            result = runner.run()

        assert result["status"] == "error"
        assert "500" in (result.get("summary") or result.get("message") or "")
        assert result["stats"]["iterations"] == 0

    def test_llm_error_stops_immediately(self):
        """错误后不应继续迭代（只调用一次 _call_llm）"""
        runner = self._make_runner()

        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "call_llm",
                          side_effect=RuntimeError("LLM 请求失败: connection refused")) as mock_call:
            result = runner.run()

        assert mock_call.call_count == 1
        assert result["status"] == "error"


def _make_tool_call_response(call_id="toolu_1", name="bash"):
    """构造带 tool_calls 的 LLM 响应 mock。"""
    tc = MagicMock()
    tc.name = name
    tc.id = call_id
    tc.parse_arguments.return_value = {}
    resp = MagicMock()
    resp.get_tool_calls.return_value = [tc]
    resp.content_as_dicts.return_value = [{"type": "tool_use", "id": call_id, "name": name, "input": {}}]
    return resp




class TestWorkerBudgetAwareness:
    """迭代额度感知：预警注入、跳过检查、timeout 兜底。"""

    def _make_runner(self):
        return _make_runner(task="test task")

    def test_warn_injected_once(self):
        """额度用到 80% 时注入一次预警，内容含已用/总额"""
        runner = self._make_runner()
        runner.max_iterations = 10  # warn 阈值 = int(10*0.8) = 8，final 阈值 = 9

        responses = [_make_tool_call_response() for _ in range(9)] + [_make_text_response("done")]
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "execute_tool", return_value=_make_tool_result()), \
             patch.object(runner.turn_context, "call_llm", side_effect=responses):
            runner.run()

        warn_msgs = [m for m in runner.messages if m.get("_meta", {}).get("budget") == "warn"]
        assert len(warn_msgs) == 1
        assert warn_msgs[0]["role"] == "system"
        assert "8/10" in warn_msgs[0]["content"]

    def test_final_notice_skips_check_phase(self):
        """final 预警后模型输出文本 → 跳过检查阶段，直接返回 budget_wrapup"""
        runner = self._make_runner()
        runner.max_iterations = 10  # i=9 触发 final，i=9 模型输出文本

        responses = [_make_tool_call_response() for _ in range(9)] + [_make_text_response("最终总结")]
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "execute_tool", return_value=_make_tool_result()), \
             patch.object(runner.turn_context, "call_llm", side_effect=responses):
            result = runner.run()

        assert result["status"] == "completed"
        assert result["budget_wrapup"] is True
        assert result["summary"] == "最终总结"
        assert result["stats"]["iterations"] == 10
        # 未注入检查提示
        assert not any(
            isinstance(m.get("content"), str) and "检查阶段" in m["content"]
            for m in runner.messages
        )

    def test_same_iteration_dual_hit_injects_final_only(self):
        """同一轮同时命中 warn 和 final 阈值时只注入 final"""
        runner = self._make_runner()
        runner.max_iterations = 2  # warn 阈值 = int(1.6) = 1，final 阈值 = int(1.9) = 1

        responses = [_make_tool_call_response(), _make_text_response("done")]
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "execute_tool", return_value=_make_tool_result()), \
             patch.object(runner.turn_context, "call_llm", side_effect=responses):
            result = runner.run()

        final_msgs = [m for m in runner.messages if m.get("_meta", {}).get("budget") == "final"]
        warn_msgs = [m for m in runner.messages if m.get("_meta", {}).get("budget") == "warn"]
        assert len(final_msgs) == 1
        assert len(warn_msgs) == 0
        assert result["budget_wrapup"] is True

    def test_iteration_exhaustion_hard_stops(self):
        """迭代耗尽：无工具兜底总结一次（tools=None，不占迭代），hard-stop 标 truncated。"""
        runner = self._make_runner()
        runner.max_iterations = 3

        responses = [_make_tool_call_response() for _ in range(3)]
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "execute_tool", return_value=_make_tool_result()), \
             patch.object(runner.turn_context, "call_llm", side_effect=responses), \
             patch.object(runner.client, "chat",
                          return_value=_make_text_response("已完成 A，未完成 B")) as mock_chat:
            result = runner.run()

        assert result["status"] == "timeout"
        assert result["summary"] == "已完成 A，未完成 B"
        assert result["truncated"] is True
        # 兜底总结只能有一次、且不传 tools（杜绝再次进入工具循环）
        assert mock_chat.call_count == 1
        assert mock_chat.call_args.kwargs.get("tools") is None

    def test_iteration_exhaustion_fallback_on_summary_error(self):
        """兜底总结调用失败时退回已有文本，不中断收尾。"""
        runner = self._make_runner()
        runner.max_iterations = 3

        responses = [_make_tool_call_response() for _ in range(3)]
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "execute_tool", return_value=_make_tool_result()), \
             patch.object(runner.turn_context, "call_llm", side_effect=responses), \
             patch.object(runner.client, "chat", side_effect=RuntimeError("超时")):
            result = runner.run()

        assert result["status"] == "timeout"
        assert result["summary"] == "Exceeded max iterations (3)"
        assert result["truncated"] is True

    def test_wrapup_reply_delivers_as_wrapup(self):
        """90% 收尾提示后模型纯文本回复 → 直接以 wrapup 交付，不进检查阶段。"""
        from core.session_runner_runtime.loop import LoopTurnState

        runner = self._make_runner()
        runner.max_iterations = 10
        runner._turn_iterations = 9
        with patch.object(
            runner.runner, "_context_budget",
            return_value=compute_budget(0, 1000, 0),
        ):
            assert runner.runner._enforce_context_pressure([]) is True
        assert runner._wrapup_triggered is True

        keep, result = runner.loop._handle_no_tool_calls(
            True, 9, _make_text_response("交接总结"), LoopTurnState()
        )

        assert keep is False
        assert result["status"] == "wrapup"
        assert result["summary"] == "交接总结"
        assert result["wrapup_summary"] == "交接总结"
        # 未进入检查阶段
        assert not any(
            isinstance(m.get("content"), str) and "检查阶段" in m["content"]
            for m in runner.messages
        )

    def test_no_notice_below_threshold(self):
        """额度充足时正常走完执行+检查流程，无任何预算消息"""
        runner = self._make_runner()
        runner.max_iterations = 200

        responses = [
            _make_tool_call_response(),
            _make_tool_call_response(),
            _make_text_response("主阶段结束"),
            _make_text_response("检查完成"),
        ]
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "execute_tool", return_value=_make_tool_result()), \
             patch.object(runner.turn_context, "call_llm", side_effect=responses):
            result = runner.run()

        assert result["status"] == "completed"
        assert result["check_iterations"] == 1
        assert "budget_wrapup" not in result
        assert not any(m.get("_meta", {}).get("budget") for m in runner.messages)


class TestWorkerCheckIterations:
    """检查阶段迭代上限：null（不设上限）与数字上限两态"""

    def test_worker_loads_check_iterations_none_from_role(self):
        """worker.json 配置 check_iterations=null → role_cfg 解析为 None（不设上限）"""
        runner = _make_runner(task="test task")
        assert runner.role_cfg.check_phase is True
        assert runner.role_cfg.check_iterations is None

    def test_no_cap_when_check_iterations_none(self):
        """check_iterations=None 时检查阶段不受轮次上限约束，直至正常收尾"""
        runner = _make_runner(task="test task")
        runner.role_cfg.check_iterations = None
        runner.max_iterations = 200

        # 主阶段 1 轮 → 进入检查 → 检查阶段连续 25 轮工具调用 → 最终文本收尾
        responses = (
            [_make_tool_call_response(), _make_text_response("主阶段结束")]
            + [_make_tool_call_response() for _ in range(25)]
            + [_make_text_response("检查完成")]
        )
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "execute_tool", return_value=_make_tool_result()), \
             patch.object(runner.turn_context, "call_llm", side_effect=responses):
            result = runner.run()

        assert result["status"] == "completed"
        # 25 轮检查工具 + 1 轮收尾文本 = 26，未被上限截断
        assert result["check_iterations"] == 26

    def test_numeric_cap_still_enforced(self):
        """check_iterations 为数字时仍按上限强制收尾"""
        runner = _make_runner(task="test task")
        runner.role_cfg.check_iterations = 5
        runner.max_iterations = 200

        # 主阶段 1 轮 → 进入检查（max(1,5)=5）→ 检查阶段 10 轮工具调用（无收尾文本）
        responses = (
            [_make_tool_call_response(), _make_text_response("主阶段结束")]
            + [_make_tool_call_response() for _ in range(10)]
        )
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "execute_tool", return_value=_make_tool_result()), \
             patch.object(runner.turn_context, "call_llm", side_effect=responses):
            result = runner.run()

        # 检查阶段第 6 轮（check_iters=6 > 5）触发上限强制收尾
        assert result["status"] == "completed"
        assert result["check_iterations"] == 6


class TestWorkerEventCallbacks:
    """worker 事件回调：_on_text/_on_thinking/_on_tool_call/_on_tool_result 逐事件触发"""

    def _make_tool(self, name="bash"):
        """构造最小 mock 工具：coerce_input 透传入参，execute 返回固定结果"""
        from core.tools.result import ToolResult
        tool = MagicMock()
        tool.name = name
        tool.coerce_input.side_effect = lambda x: x
        tool.execute.return_value = ToolResult("ok", meta={})
        return tool

    def test_text_and_thinking_deltas(self):
        """流式 delta 触发 _on_text/_on_thinking，顺序与内容正确"""
        runner = _make_runner(task="test task")
        texts = []
        thinkings = []
        runner.sink = OutputSink(on_text=texts.append, on_thinking=thinkings.append)

        mock_resp = MagicMock()
        mock_resp.get_tool_calls.return_value = []
        mock_resp.get_text.return_value = "最终回答"
        mock_resp.content_as_dicts.return_value = [{"type": "text", "text": "最终回答"}]
        mock_resp.usage = None

        round_count = [0]

        def fake_chat_stream(messages, system, tools, on_text, on_thinking, **kwargs):
            # 仅第一轮模拟流式 delta（worker 有检查阶段会再调一次，但回调只盯第一轮）
            round_count[0] += 1
            if round_count[0] == 1:
                on_thinking("我先思考")
                on_text("最终")
                on_text("回答")
            return mock_resp

        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.client, "chat_stream", side_effect=fake_chat_stream):
            result = runner.run()

        assert result["status"] == "completed"
        assert "".join(thinkings) == "我先思考"
        assert "".join(texts) == "最终回答"

    def test_tool_call_then_result_order(self):
        """tool_call 在 execute 前触发、tool_result 在 execute 后触发，携带正确 payload"""
        tool = self._make_tool()
        runner = _make_runner(task="test task", tools=[tool])
        calls = []
        results = []
        runner.sink = OutputSink(
            on_tool_call=lambda name, inp, tid: calls.append((name, inp, tid)),
            on_tool_result=lambda name, content, is_error, tid: results.append((name, content, is_error)),
        )

        resp_tool = MagicMock()
        tc = MagicMock()
        tc.name = "bash"
        tc.id = "toolu_1"
        tc.parse_arguments.return_value = {"command": "echo hi"}
        resp_tool.get_tool_calls.return_value = [tc]
        resp_tool.content_as_dicts.return_value = [
            {"type": "tool_use", "id": "toolu_1", "name": "bash", "input": {"command": "echo hi"}}
        ]
        resp_tool.usage = None

        resp_text = _make_text_response("done")

        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "call_llm", side_effect=[resp_tool, resp_text, resp_text]):
            result = runner.run()

        assert result["status"] == "completed"
        assert calls, "应触发 _on_tool_call"
        assert calls[0][0] == "bash"
        assert calls[0][1] == {"command": "echo hi"}
        assert results, "应触发 _on_tool_result"
        assert results[0][0] == "bash"
        assert "ok" in results[0][1]
        assert results[0][2] is False  # 非错误

    def test_tool_result_preview_truncated_500(self):
        """大工具输出 preview 截断到 500 字符并标注总量"""
        tool = self._make_tool()
        from core.tools.result import ToolResult
        big_output = "x" * 1000
        tool.execute.return_value = ToolResult(big_output, meta={})
        runner = _make_runner(task="test task", tools=[tool])
        results = []
        runner.sink = OutputSink(on_tool_result=lambda name, content, is_error, tid: results.append(content))

        resp_tool = MagicMock()
        tc = MagicMock()
        tc.name = "bash"
        tc.id = "toolu_2"
        tc.parse_arguments.return_value = {}
        resp_tool.get_tool_calls.return_value = [tc]
        resp_tool.content_as_dicts.return_value = [
            {"type": "tool_use", "id": "toolu_2", "name": "bash", "input": {}}
        ]
        resp_tool.usage = None

        resp_text = _make_text_response("done")

        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "call_llm", side_effect=[resp_tool, resp_text, resp_text]):
            runner.run()

        assert results and len(results[0]) == 500 + len("\n... (1000 chars total)")
        assert "1000 chars total" in results[0]
        assert results[0].count("x") == 500


class TestAutonomousDynamicContext:
    def test_baseline_written_to_exec_dir(self, tmp_path):
        """worker 有 exec 会话时：主请求前把统一基线落盘到 {exec_dir}/baseline.jsonl。"""
        from core.session import baseline

        exec_dir = tmp_path / "exec_dyn"
        exec_dir.mkdir()
        runner = _make_runner(task="t", exec_id="exec_dyn", session_dir=exec_dir)
        with patch.object(runner.runner, "_check_and_compress", lambda record=None: None), \
             patch.object(
                 runner.runner, "_call_llm",
                 return_value=_make_text_response("done"),
             ):
            runner.run()

        path = exec_dir / "baseline.jsonl"
        assert path.exists()
        record = baseline.read_last_valid_record(path)
        assert baseline.is_valid_record(record)
        assert record["state"]["system"]  # 完整 system 进入基线
        first = runner.messages[0]
        assert first["role"] == "user"
        assert "injected_blocks" not in (first.get("_meta") or {})


class TestSubagentWrapup:
    def test_warn_line_wrapup_once_no_full_compact(self):
        from unittest.mock import patch

        runner = _make_runner(task="t", exec_id="exec_x")
        runner.max_iterations = 10
        runner._turn_iterations = 0

        # M=1000, R_out=0 → warn_line=750；used=800 达警告线触发收尾
        with patch.object(
            runner.runner, "_context_budget",
            return_value=compute_budget(800, 1000, 0),
        ), patch.object(runner.runner, "_perform_full_compact") as compact:
            assert runner.runner._enforce_context_pressure([]) is True
            assert runner.runner._enforce_context_pressure([]) is False

        compact.assert_not_called()
        wraps = [
            m for m in runner.messages
            if (m.get("_meta") or {}).get("agent_wrapup")
        ]
        assert len(wraps) == 1
        assert wraps[0]["role"] == "user"

    def test_wrapup_after_trailing_system_keeps_boundary(self, tmp_path):
        """尾部刚有 system 事件时，wrapup 用户消息不能直接跟在 system 之后。"""
        from unittest.mock import patch

        from core.session_runner_runtime.events import add_system_event

        runner = _make_runner(task="t", exec_id="exec_z", session_dir=tmp_path)
        runner.max_iterations = 10
        runner._turn_iterations = 9
        runner.add_message("user", "工具结果")
        add_system_event(runner, "循环警告", {"loop_warning": True, "scope": "turn"})
        assert runner.messages[-1]["role"] == "system"

        with patch.object(
            runner.runner, "_context_budget",
            return_value=compute_budget(0, 1000, 0),
        ):
            assert runner.runner._enforce_context_pressure([]) is True

        assert runner.messages[-1]["role"] == "user"
        assert (runner.messages[-1].get("_meta") or {}).get("agent_wrapup")
        pending = runner.session.metadata.get("pending_system_events") or []
        assert any("循环警告" in str(e.get("text", "")) for e in pending)

    def test_90_percent_iterations_triggers_wrapup(self):
        from unittest.mock import patch

        runner = _make_runner(task="t", exec_id="exec_y")
        runner.max_iterations = 10
        runner._turn_iterations = 9

        with patch.object(
            runner.runner, "_context_budget",
            return_value=compute_budget(0, 1000, 0),
        ):
            assert runner.runner._enforce_context_pressure([]) is True
