"""Integration tests for BaseSessionRunner architecture.

用剧本化假传输层（``ScriptedTransport``）跑完整回合，同时覆盖 Anthropic 和
OpenAI 两种协议。原先直连 DGX 真机，依赖网络与模型随机性，既不稳也不验证
cili 代码；现在断言的是「回合编排 / 工具执行 / 会话持久化 / usage 记账」。
"""

from __future__ import annotations

import json
import secrets

import pytest

from core.output_sink import OutputSink
from core.session.session import SessionStore
from test.support import ScriptedTransport, make_dgx_config, patch_llm_transport

# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(params=["anthropic", "openai"], ids=["anthropic", "openai"])
def protocol(request):
    """当前测试使用的协议类型（anthropic / openai），参数化两种协议。"""
    return request.param


@pytest.fixture
def dgx_config(monkeypatch, protocol, request):
    """当前协议对应的配置，LLM 走剧本化假传输层。

    测试用 ``@pytest.mark.parametrize("dgx_config", [...], indirect=True)``
    指定剧本；未指定时默认一条纯文本回复。
    """
    steps = getattr(request, "param", None) or [ScriptedTransport.text("ok")]
    patch_llm_transport(monkeypatch, steps)
    return make_dgx_config(protocol)


@pytest.fixture
def workspace_uuid(tmp_path):
    """测试用独立临时工作区 UUID。

    每个测试函数创建全新工作区并整体清理，避免：① 污染真实工作区；
    ② 集成测试的 Agent 会加载「最新会话」，若复用真实工作区则每次运行
    都追加消息、越滚越大（曾导致 test_tool_execution 因 289 条历史而
    LLM 不再可靠调用工具）。
    """
    import shutil

    from core.config import get_workspace_data_dir, upsert_workspace_entry
    test_uuid = secrets.token_hex(4)
    ws_dir = tmp_path / test_uuid
    ws_dir.mkdir(parents=True, exist_ok=True)
    upsert_workspace_entry({
        "uuid": test_uuid,
        "workspace_name": "Integration Test",
        "directory": str(ws_dir),
    })
    yield test_uuid
    # 整体删除测试工作区（含 sessions/memory），避免残留累积
    shutil.rmtree(get_workspace_data_dir(test_uuid), ignore_errors=True)
    shutil.rmtree(ws_dir, ignore_errors=True)


@pytest.fixture
def test_workspace_dir(tmp_path):
    """临时工作目录。"""
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    (workspace_dir / "test.txt").write_text("Hello, World!", encoding="utf-8")
    return workspace_dir


# ── Master Agent 集成测试（参数化协议）─────────────────────────────────────────


class TestMasterAgentIntegration:
    """Master Agent 回合编排：剧本驱动，覆盖两种协议。"""

    @pytest.mark.parametrize("dgx_config", [
        [ScriptedTransport.text("4")],
    ], indirect=True)
    def test_basic_conversation(self, dgx_config, workspace_uuid, test_workspace_dir):
        """基本对话：回复进入 sink、消息落成 user → assistant。"""
        from core.session.session_runner import SessionRunner

        runner = SessionRunner(dgx_config, role="master",
                               cwd=str(test_workspace_dir), workspace_uuid=workspace_uuid)
        outputs = []
        runner.run(
            "What is 2 + 2? Reply with just the number.",
            sink=OutputSink(on_text=lambda t: outputs.append(t)),
        )

        assert "4" in "".join(outputs)
        assert runner.messages[0]["role"] == "user"
        assert any(m["role"] == "assistant" for m in runner.messages)
        runner.cleanup()

    @pytest.mark.parametrize("dgx_config", [
        [
            ScriptedTransport.tool_call("bash", {"command": "echo Hello Test"}),
            ScriptedTransport.text("命令输出是 Hello Test"),
        ],
    ], indirect=True)
    def test_tool_execution(self, dgx_config, workspace_uuid, test_workspace_dir):
        """工具调用：bash 真的执行，结果回到对话，第二轮拿到收尾文本。"""
        from core.session.session_runner import SessionRunner

        tool_calls = []
        tool_results = []
        runner = SessionRunner(dgx_config, role="master",
                               cwd=str(test_workspace_dir), workspace_uuid=workspace_uuid)
        runner.run(
            "Run the command 'echo Hello Test' and show me the output.",
            sink=OutputSink(
                on_text=lambda t: None,
                on_tool_call=lambda name, inp, tid: tool_calls.append((name, inp, tid)),
                on_tool_result=lambda name, out, err, tid: tool_results.append(
                    (name, out, err, tid)),
            ),
        )
        runner.cleanup()

        assert [tc[0] for tc in tool_calls] == ["bash"]
        assert tool_results and "Hello Test" in tool_results[0][1]

    @pytest.mark.parametrize("dgx_config", [
        [ScriptedTransport.text("记住了")],
    ], indirect=True)
    def test_session_persistence(self, dgx_config, workspace_uuid, test_workspace_dir):
        """会话持久化：跨 runner 实例加载同一会话的消息。"""
        from core.session.session_runner import SessionRunner

        agent1 = SessionRunner(dgx_config, role="master",
                               cwd=str(test_workspace_dir), workspace_uuid=workspace_uuid)
        session_id = agent1.current_session_id

        agent1.run(
            "Remember this: The secret word is 'pineapple'.",
            sink=OutputSink(on_text=lambda t: None),
        )
        agent1._sync_to_session()
        agent1.session.save()
        msg_count_1 = len(agent1.messages)
        assert msg_count_1 >= 2
        agent1.cleanup()

        agent2 = SessionRunner(dgx_config, role="master",
                               cwd=str(test_workspace_dir), workspace_uuid=workspace_uuid)
        agent2.switch_session(session_id)

        assert len(agent2.messages) == msg_count_1

        from core.media.text_extract import real_user_text
        assert any("pineapple" in real_user_text(m) for m in agent2.messages)
        agent2.cleanup()

    @pytest.mark.parametrize("dgx_config", [
        [ScriptedTransport.text("hello")],
    ], indirect=True)
    def test_usage_tracking(self, dgx_config, workspace_uuid, test_workspace_dir):
        """使用量追踪：一次调用计入 1 次 API、输入/输出 token。"""
        from core.session.session_runner import SessionRunner

        runner = SessionRunner(dgx_config, role="master",
                               cwd=str(test_workspace_dir), workspace_uuid=workspace_uuid)
        runner.run("Say 'hello'", sink=OutputSink(on_text=lambda t: None))

        usage = runner.get_usage()
        assert usage["api_calls"] >= 1
        assert usage["input_tokens"] > 0
        assert usage["output_tokens"] > 0
        runner.cleanup()

    @pytest.mark.parametrize("dgx_config", [
        [ScriptedTransport.text("ok")],
    ], indirect=True)
    def test_session_switch(self, dgx_config, workspace_uuid, test_workspace_dir):
        """会话切换：切到新会话为空，切回旧会话恢复消息。"""
        from core.session.session_runner import SessionRunner

        runner = SessionRunner(dgx_config, role="master",
                               cwd=str(test_workspace_dir), workspace_uuid=workspace_uuid)

        session1_id = runner.current_session_id
        runner.run("Session 1 message", sink=OutputSink(on_text=lambda t: None))
        runner._sync_to_session()
        runner.session.save()
        session1_msg_count = len(runner.messages)

        new_session = SessionStore.create_new_session(runner.sessions_dir, "Test Session 2")
        runner.switch_session(new_session.session_id)
        assert len(runner.messages) == 0

        runner.run("Session 2 message", sink=OutputSink(on_text=lambda t: None))

        runner.switch_session(session1_id)
        assert len(runner.messages) == session1_msg_count
        runner.cleanup()


# ── Agent 集成测试（worker 角色，剧本驱动）─────────────────────────────


class TestAgentIntegration:
    """Agent 集成测试：worker 角色跑完整自主回合。"""

    def _run_agent(self, dgx_config, task, test_workspace_dir, exec_id=None):
        """创建并运行 Worker Agent。"""
        from core.session.session_runner import SessionRunner

        dgx_config = make_dgx_config(dgx_config.providers["dgx"].protocol)
        # session_dir 与 exec_id 必须同名：新格式里 SessionStore 的会话目录是
        # sessions_dir/exec_id，目录名与 exec_id 不一致时消息会落到另一个目录。
        exec_id = exec_id or f"agent_{secrets.token_hex(4)}"
        session_dir = test_workspace_dir / exec_id
        session_dir.mkdir(parents=True, exist_ok=True)

        kwargs = {
            "task": task,
            "cwd": str(test_workspace_dir),
            "session_dir": session_dir,
            # 不传 exec_id 时不会落盘消息，测试就查不到历史。
            "exec_id": exec_id,
        }

        runner = SessionRunner(dgx_config, role="worker", **kwargs)
        result = runner.run()
        runner.close()

        return result, session_dir

    @pytest.mark.parametrize("dgx_config", [
        [
            ScriptedTransport.tool_call("bash", {"command": "echo Agent Test"}),
            ScriptedTransport.text("输出是 Agent Test"),
        ],
    ], indirect=True)
    def test_basic_execution(self, dgx_config, test_workspace_dir):
        """Agent 基本执行：调工具 → 交付总结，消息落盘。"""
        result, session_dir = self._run_agent(
            dgx_config,
            "Run the command 'echo Agent Test' and report the output.",
            test_workspace_dir,
        )

        assert result["status"] in ("completed", "timeout")
        if result["status"] == "completed":
            assert "Agent Test" in result.get("summary", "")
        assert len(_read_agent_messages(session_dir)) > 0

    @pytest.mark.parametrize("dgx_config", [
        [
            ScriptedTransport.tool_call("bash", {"command": "ls -la"}),
            ScriptedTransport.text("目录里有若干文件"),
        ],
    ], indirect=True)
    def test_tool_execution_creates_files(self, dgx_config, test_workspace_dir):
        """Agent 工具调用：小输出内联进消息，不残留外部 .txt 文件。"""
        result, session_dir = self._run_agent(
            dgx_config,
            "Use bash to run 'ls -la' in the current directory and report what files you see.",
            test_workspace_dir,
        )

        assert result["status"] in ("completed", "timeout")
        if result["status"] == "completed":
            assert list(session_dir.glob("call_*.txt")) == []
            messages = _read_agent_messages(session_dir)
            tool_results = [
                block for msg in messages if msg.get("role") == "user"
                for block in (msg.get("content") if isinstance(msg.get("content"), list) else [])
                if isinstance(block, dict) and block.get("type") == "tool_result"
            ]
            assert any(tr.get("content") for tr in tool_results)

    @pytest.mark.parametrize("dgx_config", [
        [
            ScriptedTransport.tool_call("bash", {"command": "echo Cron Test"}),
            ScriptedTransport.text("输出是 Cron Test"),
        ],
    ], indirect=True)
    def test_cron_session_persistence(self, dgx_config, test_workspace_dir):
        """Cron 风格的会话持久化（exec_id）。"""
        exec_id = "exec_abc123"
        session_dir = test_workspace_dir / "cron_sessions" / exec_id
        session_dir.mkdir(parents=True, exist_ok=True)

        from core.session.session_runner import SessionRunner
        runner = SessionRunner(
            dgx_config,
            role="worker",
            task="Run 'echo Cron Test' and report the output.",
            cwd=str(test_workspace_dir),
            session_dir=session_dir,
            exec_id=exec_id,
        )
        runner.run()
        runner.close()

        index_file = session_dir / "index.json"
        assert index_file.exists(), f"index.json should exist at {index_file}"
        meta_file = session_dir / "meta.json"
        assert meta_file.exists(), f"meta.json should exist at {meta_file}"

        # 新格式：session_id 在 meta.json，index.json 只留提交视图
        with open(meta_file, "r", encoding="utf-8") as f:
            saved_meta = json.load(f)
        assert saved_meta.get("session_id") == exec_id
        # 消息已独立到 messages.jsonl（index.json 只留 commits 元数据）
        with open(index_file, "r", encoding="utf-8") as f:
            saved_index = json.load(f)
        assert "messages" not in saved_index
        assert _read_agent_messages(session_dir), "messages.jsonl should exist"


# ── 辅助函数 ──────────────────────────────────────────────────────────────────


def _read_agent_messages(session_dir):
    """读取 Agent 的消息列表：优先新格式 messages.jsonl，回退旧 epoch / index。"""
    jsonl = session_dir / "messages.jsonl"
    if jsonl.exists():
        return [
            json.loads(line)
            for line in jsonl.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    epoch_files = sorted(
        (session_dir / "epochs").glob("*.messages.jsonl"),
        key=lambda p: int(p.name.split(".", 1)[0]) if p.name.split(".", 1)[0].isdigit() else 0,
    )
    if epoch_files:
        messages = []
        for path in epoch_files:
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line:
                    messages.append(json.loads(line))
        return messages
    index_file = session_dir / "index.json"
    if not index_file.exists():
        return []
    with open(index_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("messages", [])
