"""Tests for core/runner.py — Lite（最小 autonomous 角色）构造与行为。

Lite 由 core/agents/lite.json 定义：只读 read/write/edit/bash 四工具、
无检查阶段、无预算预警、streaming。验证配置驱动行为分叉与流式中断路径。
"""

import threading
import time
from unittest.mock import MagicMock, patch

from core.session.session_runner import SessionRunner


def _make_mock_config(max_iterations=200):
    config = MagicMock()
    config.model = MagicMock()
    config.system.max_iterations = max_iterations
    return config


def _make_runner(config=None, tools=None, **kwargs):
    """构造 Lite Agent，mock 掉工具实例化与 LLM client。"""
    if config is None:
        config = _make_mock_config()
    with patch("core.session.session_runner.create_tools") as mock_tools, \
         patch("core.session.session_runner.create_llm_client") as mock_client:
        mock_tools.return_value = tools if tools is not None else []
        mock_client.return_value = MagicMock()
        return SessionRunner(config, role="lite", **kwargs)


def _make_tool_call_response(call_id="toolu_1", name="read"):
    tc = MagicMock()
    tc.name = name
    tc.id = call_id
    tc.parse_arguments.return_value = {"file_path": "a.txt"}
    resp = MagicMock()
    resp.get_tool_calls.return_value = [tc]
    resp.content_as_dicts.return_value = [
        {"type": "tool_use", "id": call_id, "name": name, "input": {"file_path": "a.txt"}}
    ]
    return resp


def _make_text_response(text):
    resp = MagicMock()
    resp.get_tool_calls.return_value = []
    resp.get_text.return_value = text
    resp.content_as_dicts.return_value = [{"type": "text", "text": text}]
    return resp


def _make_tool_result():
    return {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"}


class TestLiteConstruction:
    """Lite 角色构造：白名单/行为开关从 JSON 加载。"""

    def test_construction(self):
        runner = _make_runner(task="read file")
        assert runner.role == "lite"
        assert runner._mode == "autonomous"
        assert runner.task == "read file"
        # lite.json 显式 max_iterations=200，支持批量循环，不继承 config 默认
        assert runner.max_iterations == 200
        assert runner.max_consecutive_failures == 5  # 缺省
        assert runner.role_cfg.check_phase is False
        assert runner.role_cfg.budget_notice is False
        assert runner.role_cfg.streaming is True

    def test_tool_whitelist(self):
        """Lite 白名单含 read/write/edit/bash/python/message_bus/clock。"""
        runner = _make_runner(task="t")
        assert runner.role_cfg.tools == [
            "read", "write", "edit", "bash",
            "python", "message_bus", "clock", "runtime_status",
        ]

    def test_tools_instantiated(self):
        tools = []
        for i in range(4):
            tool = MagicMock()
            tool.name = f"tool{i}"
            tool.to_schema.return_value = {"name": f"tool{i}"}
            tools.append(tool)
        runner = _make_runner(task="t", tools=tools)
        assert len(runner.tools) == 4

    def test_system_prompt_no_skills_section(self):
        """Lite 无 skills 块：system prompt 不含技能列表，只含固定 role 文案。"""
        runner = _make_runner(task="t")
        prompt = "\n\n".join(runner._system_prompt) if isinstance(runner._system_prompt, list) else runner._system_prompt
        assert "## Available Skills" not in prompt
        assert "autonomous task-execution agent" in prompt

    def test_pinned_task_message(self):
        """任务消息首条 pinned 且含目标描述。"""
        runner = _make_runner(task="读取 a.txt 并追加一行")
        section = runner._build_task_message()
        assert "读取 a.txt 并追加一行" in section


class TestLiteRunFlow:
    """Lite autonomous 执行流：无检查阶段、直接交付。"""

    def _make_runner(self):
        return _make_runner(task="read file")

    def test_delivers_directly_no_check_phase(self):
        """工具调用后模型输出文本 → 直接 completed，无检查阶段与预算消息。"""
        runner = self._make_runner()
        responses = [_make_tool_call_response(), _make_text_response("已完成")]
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "execute_tool", return_value=_make_tool_result()), \
             patch.object(runner.turn_context, "call_llm", side_effect=responses):
            result = runner.run()

        assert result["status"] == "completed"
        assert result["summary"] == "已完成"
        assert result["stats"]["iterations"] == 2
        assert "check_iterations" not in result
        assert not any(m.get("_meta", {}).get("budget") for m in runner.messages)
        assert not any(
            isinstance(m.get("content"), str) and "检查阶段" in m["content"]
            for m in runner.messages
        )

    def test_stop_check_immediate(self):
        """stop_check 恒真 → 循环顶部直接返回 stopped。"""
        runner = _make_runner(task="t", stop_check=lambda: True)
        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "call_llm") as mock_call:
            result = runner.run()

        assert result["status"] == "stopped"
        mock_call.assert_not_called()

    def test_stopped_after_llm_call(self):
        """流式中断后检查：LLM 返回时 _stopped 已置位 → stopped（不误判完成）。"""
        runner = self._make_runner()

        def interrupt(*args, **kwargs):
            runner._stopped = True
            return _make_text_response("done")

        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "call_llm", side_effect=interrupt):
            result = runner.run()

        assert result["status"] == "stopped"
        assert result["stats"]["iterations"] == 0

    def test_stop_from_background_thread(self):
        """后台线程 run + runner.stop() → 返回 stopped。"""
        runner = self._make_runner()
        release = threading.Event()
        results: list[dict] = []

        def slow_llm(*args, **kwargs):
            release.wait(timeout=5)
            return _make_text_response("done")

        with patch.object(runner.turn_context, "check_and_compress"), \
             patch.object(runner.turn_context, "call_llm", side_effect=slow_llm):
            thread = threading.Thread(target=lambda: results.append(runner.run()))
            thread.start()
            time.sleep(0.2)
            runner.stop()
            release.set()
            thread.join(timeout=5)

        assert not thread.is_alive()
        assert len(results) == 1
        assert results[0]["status"] == "stopped"

    def test_no_tools_uses_real_tool_whitelist(self):
        """无 mock 工具时由注册表实例化（lite 白名单内）。"""
        # 注册表按 lite 白名单实例化
        config = MagicMock()
        config.model = MagicMock()
        config.system.max_iterations = 50
        config.workspaces = []
        with patch("core.session.session_runner.create_llm_client", return_value=MagicMock()):
            runner = SessionRunner(config, role="lite", task="t", cwd=".")
        names = {t.name for t in runner.tools}
        assert names == {
            "read", "write", "edit", "bash",
            "python", "message_bus", "clock", "runtime_status",
        }
