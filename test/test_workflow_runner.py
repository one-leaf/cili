"""工作流编排器：业务无关监督者 + worker/lite 执行器 + 产物契约。"""

import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.workflows.runner as runner_mod
from core.output_sink import OutputSink
from core.tools.result import ToolResult
from core.workflows import store
from core.workflows.model import Workflow, WorkflowState
from core.workflows.runner import WorkflowRunner

WS = "test"


def make_workflow() -> Workflow:
    return Workflow.from_dict({
        "name": "测试工作流",
        "description": "总体目标",
        "steps": [
            {"name": "第一步", "requirement": "做事", "sources": [],
             "executor": "worker"},
            {"name": "第二步", "requirement": "接着做", "sources": [0],
             "executor": "lite"},
        ],
    })


class FakeSession:
    def __init__(self, session_id="step-session"):
        self.session_id = session_id
        self.messages = []


class FakeRunner:
    result_path: Path | None = None
    roles: list[str] = []

    def __init__(self, *, config=None, role="worker", initial_session=None, **kwargs):
        self.role = role
        FakeRunner.roles.append(role)
        self.session = initial_session or FakeSession()
        self.current_session_id = self.session.session_id
        self._stopped = False
        self._turn_iterations = 3
        self._tool_call_count = 5
        self.permission_store = None
        self.permission_rules = None
        self.max_iterations = 200
        self._event_publisher = None
        self.default_sink = OutputSink()

    def run(self, user_input=None, sink=None):
        self.session.messages.append({"role": "user", "content": user_input})
        text = "本步完成\n状态: 完成"
        self.session.messages.append({"role": "assistant", "content": text})
        if FakeRunner.result_path is not None:
            FakeRunner.result_path.parent.mkdir(parents=True, exist_ok=True)
            FakeRunner.result_path.write_text("结果\n", encoding="utf-8")
        return None

    def stop(self):
        self._stopped = True

    def close(self):
        pass


class FakeRegistry:
    def remove(self, *args, **kwargs):
        pass

    def register_hosted(self, *args, **kwargs):
        pass

    def claim(self, *args, **kwargs):
        return True

    def release(self, *args, **kwargs):
        pass

    def get(self, *args, **kwargs):
        return None


@pytest.fixture(autouse=True)
def patch_runner(monkeypatch):
    FakeRunner.roles = []
    monkeypatch.setattr(runner_mod, "new_runner", FakeRunner)
    monkeypatch.setattr(runner_mod, "registry", FakeRegistry())
    monkeypatch.setattr(runner_mod, "classify_pending", lambda *a, **k: None)
    # 配置由 FakeRunner 忽略；不打桩会读真实 setting.json（CI 无此文件）
    monkeypatch.setattr(runner_mod, "load_config", lambda *a, **k: object())
    monkeypatch.setattr("core.default_sink.bind_default_sink", lambda *a, **k: None)


def test_resolve_step_by_index_name_and_range():
    runner = WorkflowRunner(WS, make_workflow(), WorkflowState())
    assert runner._resolve_step(1) == 1
    assert runner._resolve_step("第二步") == 1
    assert runner._resolve_step("0") == 0
    with pytest.raises(ValueError):
        runner._resolve_step(9)


def test_supervisor_prompt_is_business_agnostic():
    workflow = make_workflow()
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    prompt = runner._build_supervisor_prompt(1, workflow.steps[1])
    assert "第二步" in prompt
    assert "lite" in prompt
    assert "workflow_agent" in prompt
    assert "只传步骤标识" in prompt
    assert "接着做" not in prompt          # 不传业务要求
    assert "## 依赖" not in prompt


def test_step_prompt_uses_default_reads_and_outputs():
    workflow = make_workflow()
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    prompt = runner._build_step_prompt(1, workflow.steps[1])
    assert "接着做" in prompt
    assert "steps/1/result.md" in prompt   # 默认读取上游产物
    assert "steps/2/result.md" in prompt   # 默认输出
    assert "workflows/" in prompt and ".cili/workflows" not in prompt
    assert "状态: 完成" in prompt


def test_step_prompt_prefers_declared_paths():
    workflow = Workflow.from_dict({
        "name": "x",
        "steps": [{
            "name": "a", "requirement": "b", "executor": "worker",
            "reads": ["data/in.json"], "outputs": ["out/result.md"],
        }],
    })
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    prompt = runner._build_step_prompt(0, workflow.steps[0])
    assert "data/in.json" in prompt and "out/result.md" in prompt


def test_step_prompt_always_includes_source_results():
    workflow = Workflow.from_dict({
        "name": "x",
        "steps": [
            {"name": "a", "requirement": "b", "executor": "worker"},
            {"name": "c", "requirement": "d", "sources": [0],
             "reads": ["data/extra.csv"], "outputs": []},
        ],
    })
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    prompt = runner._build_step_prompt(1, workflow.steps[1])
    assert "steps/1/result.md" in prompt          # 上游默认产物始终加入
    assert "data/extra.csv" in prompt             # 声明的具体读取路径保留
    assert "{run_id}" not in prompt


def test_step_prompt_drops_result_contract_outputs():
    workflow = Workflow.from_dict({
        "name": "x",
        "steps": [{
            "name": "a", "requirement": "b", "executor": "worker",
            "outputs": ["runs/{run_id}/steps/0/result.md"],
        }],
    })
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    prompt = runner._build_step_prompt(0, workflow.steps[0])
    assert "{run_id}" not in prompt
    assert "steps/1/result.md" in prompt
    assert "本步结果文件" in prompt


def test_tool_execute_runs_worker_and_returns_short_receipt(tmp_path):
    workflow = make_workflow()
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    runner._expected_index = 0
    FakeRunner.result_path = tmp_path / "steps" / "1" / "result.md"
    # 让默认产物路径落在 tmp_path 下
    runner._default_result_rel = lambda index: str(FakeRunner.result_path)

    result = runner._tool_execute(0)

    assert isinstance(result, ToolResult)
    assert result.is_error is False
    assert "第 1 步「第一步」完成" in result.output
    assert "本步完成" not in result.output     # 不把业务正文回传给监督者
    assert FakeRunner.roles == ["worker"]
    state_step = runner.state.items[workflow.steps[0].id]
    assert state_step.status == "done"
    assert state_step.executor == "worker"
    assert state_step.artifact == str(FakeRunner.result_path)
    assert state_step.stats["tool_call_count"] == 5

    again = runner._tool_execute(0)
    assert again.is_error is True and "已执行" in again.output


def test_tool_execute_uses_lite_executor(tmp_path):
    workflow = make_workflow()
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    runner._expected_index = 1
    FakeRunner.result_path = tmp_path / "steps" / "2" / "result.md"
    runner._default_result_rel = lambda index: str(FakeRunner.result_path)

    result = runner._tool_execute(1)
    assert result.is_error is False
    assert FakeRunner.roles == ["lite"]


def test_tool_execute_rejects_out_of_order():
    runner = WorkflowRunner(WS, make_workflow(), WorkflowState())
    runner._expected_index = 1
    result = runner._tool_execute(0)
    assert result.is_error is True and "应先执行第 2 步" in result.output


def test_missing_declared_output_fails(tmp_path):
    workflow = Workflow.from_dict({
        "name": "x",
        "steps": [{
            "name": "a", "requirement": "b", "executor": "worker",
            "outputs": ["must/exist.md"],
        }],
    })
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    runner._expected_index = 0
    FakeRunner.result_path = tmp_path / "steps" / "1" / "result.md"
    runner._default_result_rel = lambda index: str(FakeRunner.result_path)
    runner._build_step_prompt = lambda index, step: "x"

    result = runner._tool_execute(0)
    assert result.is_error is True and "缺少输出产物" in result.output


def test_result_contract_outputs_are_ignored(tmp_path):
    # 对话创建的工作流会把默认 result.md 写进 outputs，不能因此判失败。
    workflow = Workflow.from_dict({
        "name": "x",
        "steps": [{
            "name": "a", "requirement": "b", "executor": "worker",
            "outputs": ["runs/{run_id}/steps/0/result.md"],
        }],
    })
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    runner._expected_index = 0
    FakeRunner.result_path = tmp_path / "steps" / "1" / "result.md"
    runner._default_result_rel = lambda index: str(FakeRunner.result_path)
    runner._build_step_prompt = lambda index, step: "x"

    result = runner._tool_execute(0)
    assert result.is_error is False
    assert workflow.steps[0].outputs == []


def test_timeout_is_failed():
    runner = WorkflowRunner(WS, make_workflow(), WorkflowState())
    runner._step_timed_out = True
    assert runner._assess_step(None, "", make_workflow().steps[0], 0)[0] == "failed"


class FakeConversationStore:
    def __init__(self, session_id="results"):
        self.session_id = session_id
        self.messages = []

    def add_message(self, role, content, meta=None):
        self.messages.append({"role": role, "content": content, "_meta": meta})

    def save(self, force=False):
        pass


class FakeSupervisor:
    def __init__(self, runner):
        self.runner = runner
        self.session = FakeConversationStore()
        self.runs = 0

    def run(self, user_input=None, sink=None):
        self.runs += 1
        idx = self.runner._expected_index
        if idx >= 0:
            self.runner._tool_execute(idx)
        self.session.messages.append({"role": "assistant", "content": "汇总"})


def test_loop_runs_steps_in_order_and_summarizes(monkeypatch, tmp_path):
    workflow = make_workflow()
    workflow = workflow.__class__.from_dict(workflow.to_dict())
    state = WorkflowState()
    FakeRunner.result_path = tmp_path / "step-result.md"

    monkeypatch.setattr(runner_mod, "ensure_panel_session",
                        lambda ws, wf, st: FakeConversationStore())
    supervisor = FakeSupervisor(None)

    def fake_make_supervisor(self, results):
        supervisor.runner = self
        self._supervisor = supervisor
        return supervisor

    monkeypatch.setattr(WorkflowRunner, "_make_supervisor", fake_make_supervisor)
    monkeypatch.setattr(WorkflowRunner, "_default_result_rel",
                        lambda self, index: str(tmp_path / f"step-{index + 1}.md"))
    monkeypatch.setattr(WorkflowRunner, "_notify_maintenance", lambda self, text: None)
    monkeypatch.setattr(WorkflowRunner, "_missing_outputs",
                        lambda self, step, index, started_at="": "")
    monkeypatch.setattr(WorkflowRunner, "_write_visible_summary", lambda self: None)

    runner = WorkflowRunner(WS, workflow, state)
    runner._run()

    assert state.status == "completed"
    assert [s.status for s in state.items.values()] == ["done", "done"]
    assert supervisor.runs == 3          # 两步 + 最终总结
    assert FakeRunner.roles == ["worker", "lite"]
    assert state.results_dir.startswith("workflows/")
    assert state.results_dir.endswith(f"-{workflow.id}")


def test_loop_fails_when_supervisor_does_not_call_tool(monkeypatch):
    workflow = make_workflow()
    state = WorkflowState()

    conversation = FakeConversationStore(session_id="conv1")
    monkeypatch.setattr(runner_mod, "ensure_panel_session",
                        lambda ws, wf, st: conversation)

    class NoCallSupervisor:
        def __init__(self):
            self.session = FakeConversationStore()

        def run(self, user_input=None, sink=None):
            pass

    monkeypatch.setattr(WorkflowRunner, "_make_supervisor",
                        lambda self, conv: NoCallSupervisor())
    monkeypatch.setattr(WorkflowRunner, "_notify_maintenance", lambda self, text: None)
    monkeypatch.setattr(WorkflowRunner, "_write_visible_summary", lambda self: None)

    runner = WorkflowRunner(WS, workflow, state)
    runner._run()

    assert state.status == "failed"
    step_state = state.items[workflow.steps[0].id]
    assert "未调用 workflow_agent" in step_state.error
    notice = runner._supervisor.session.messages[-1]["content"]
    assert "工作流终止" in notice and "第一步" in notice
    # 编辑与运行共用一套对话：运行开始时先插入一条 user 消息
    first = conversation.messages[0]
    assert first["role"] == "user" and "运行工作流" in first["content"]


def test_results_live_under_visible_workflows_dir(monkeypatch, tmp_path):
    workflow = make_workflow()
    state = WorkflowState()
    state.status = "completed"
    state.started_at = "2026-11-20 10:00:00"
    state.finished_at = "2026-11-20 10:01:00"
    runner = WorkflowRunner(WS, workflow, state)
    monkeypatch.setattr(runner_mod, "workspace_cwd", lambda ws: str(tmp_path))
    runner._prepare_results_dir()
    root = runner._results_root()
    assert root.parent == tmp_path / "workflows"
    assert root.name.endswith(f"-{workflow.id}")
    rel = runner._default_result_rel(0)
    assert rel == f"workflows/{root.name}/steps/1/result.md"
    runner._write_visible_summary()
    summary = (root / "summary.md").read_text(encoding="utf-8")
    assert "# 测试工作流" in summary and "## 步骤产物" in summary


def test_step_prompt_injects_run_inputs(monkeypatch, tmp_path):
    workflow = Workflow.from_dict({
        "name": "带参数",
        "inputs": {"type": "object", "properties": {
            "document_no": {"type": "string", "title": "单据号"}}, "required": ["document_no"]},
        "steps": [{"name": "a", "requirement": "处理单据", "sources": []}],
    })
    runner = WorkflowRunner(WS, workflow, WorkflowState(),
                            run_inputs={"document_no": "PO-2026-1"})
    monkeypatch.setattr(runner_mod, "workspace_cwd", lambda ws: str(tmp_path))
    prompt = runner._build_step_prompt(0, workflow.steps[0])
    assert "运行参数（用户提供）" in prompt
    assert "单据号：PO-2026-1" in prompt
    runner.state.run_inputs = {"document_no": "PO-2026-1"}
    runner._prepare_results_dir()
    runner._write_visible_summary()
    text = (runner._results_root() / "summary.md").read_text(encoding="utf-8")
    assert "单据号：PO-2026-1" in text


def test_single_step_rerun_publishes_terminal_state(monkeypatch, tmp_path):
    """E1/E2/E3：单步重跑完成后 summary/inbox 必须同步为 completed。"""
    workflow = Workflow.from_dict({
        "name": "回归",
        "steps": [{"name": "唯一步骤", "requirement": "做事", "executor": "worker"}],
    })
    state = WorkflowState(
        started_at="2026-12-01 10:00:00",
        panel_session_id="panel",
        origin_session_id="origin",
    )
    runner = WorkflowRunner(WS, workflow, state)
    monkeypatch.setattr(runner_mod, "workspace_cwd", lambda ws: str(tmp_path))

    runner._prepare_results_dir()
    run_dir = runner._results_root()
    FakeRunner.result_path = run_dir / "steps" / "1" / "result.md"
    monkeypatch.setattr(WorkflowRunner, "_default_result_rel",
                        lambda self, index: str(FakeRunner.result_path))
    monkeypatch.setattr(runner_mod, "ensure_panel_session",
                        lambda ws, wf, st: FakeConversationStore())
    monkeypatch.setattr(WorkflowRunner, "_notify_maintenance", lambda self, text: None)
    monkeypatch.setattr(runner_mod, "get_workspace_meta",
                        lambda ws: {"workspace_name": "Test"})

    class FakeInbox:
        def __init__(self):
            self.calls = []

        def add(self, title, body="", **kw):
            self.calls.append((title, body, kw))
            return None

    inbox = FakeInbox()
    monkeypatch.setattr(runner_mod, "get_inbox_store", lambda: inbox)

    supervisor = FakeSupervisor(runner)

    def fake_make_supervisor(self, results):
        supervisor.runner = self
        self._supervisor = supervisor
        return supervisor

    monkeypatch.setattr(WorkflowRunner, "_make_supervisor", fake_make_supervisor)

    runner._run_single_step(0, "failed")

    assert state.status == "completed"
    saved = store.load_state(WS, workflow.id)
    assert saved.status == "completed"
    assert saved.items[workflow.steps[0].id].status == "done"
    summary = (run_dir / "summary.md").read_text(encoding="utf-8")
    assert "状态：completed" in summary
    assert inbox.calls and inbox.calls[-1][2].get("replace_existing") is True


def test_stale_result_does_not_satisfy_missing_outputs(monkeypatch, tmp_path):
    """E4：旧 result.md 不能冒充本步新产物。"""
    workflow = make_workflow()
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    result = tmp_path / "result.md"
    result.write_text("旧结果", encoding="utf-8")
    os.utime(result, (0, 0))
    monkeypatch.setattr(runner, "_default_result_rel", lambda index: str(result))
    missing = runner._missing_outputs(workflow.steps[0], 0, "2026-12-01 10:00:00")
    assert "旧产物" in missing


def test_archive_previous_result(tmp_path):
    """E4：重跑前把旧 result.md 归档到 attempts/，不删除。"""
    workflow = make_workflow()
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    step_dir = tmp_path / "steps" / "1"
    step_dir.mkdir(parents=True)
    (step_dir / "result.md").write_text("上一轮", encoding="utf-8")
    stamp = runner._archive_step_result(step_dir)
    assert not (step_dir / "result.md").exists()
    archived = step_dir / "attempts" / stamp / "result.md"
    assert archived.read_text(encoding="utf-8") == "上一轮"


def test_terminal_notification_prefers_origin_session(monkeypatch):
    workflow = make_workflow()
    state = WorkflowState(origin_session_id="chat1", panel_session_id="panel1")
    runner = WorkflowRunner(WS, workflow, state)
    seen = {}

    class FakeStore:
        def add_message(self, role, content, meta=None):
            seen["role"] = role
            seen["content"] = content

        def save(self, force=False):
            pass

    def fake_load(session_id, sessions_dir):
        seen["session_id"] = session_id
        return FakeStore()

    monkeypatch.setattr("core.session.session.SessionStore.load_session", staticmethod(fake_load))
    runner._notify_maintenance("done")
    assert seen["session_id"] == "chat1"
    assert "done" in seen["content"]


def test_password_input_goes_to_step_prompt_only(monkeypatch, tmp_path):
    """密码真实值只进步骤提示词；状态/summary/公告只出现掩码。"""
    workflow = Workflow.from_dict({
        "name": "带密码",
        "inputs": {"type": "object", "properties": {
            "document_no": {"type": "string", "title": "单据号"},
            "pwd": {"type": "string", "format": "password", "title": "密码"},
        }, "required": ["document_no", "pwd"]},
        "steps": [{"name": "a", "requirement": "处理单据", "sources": []}],
    })
    store.save_secrets(WS, workflow.id, {"pwd": "s3cret"})
    state = WorkflowState(run_inputs={"document_no": "PO-1", "pwd": "***"})
    runner = WorkflowRunner(WS, workflow, state,
                            run_inputs={"document_no": "PO-1", "pwd": "***"})
    monkeypatch.setattr(runner_mod, "workspace_cwd", lambda ws: str(tmp_path))

    prompt = runner._build_step_prompt(0, workflow.steps[0])
    assert "单据号：PO-1" in prompt
    assert "密码：s3cret" in prompt
    assert "s3cret" not in runner._run_announcement_text()
    assert "***" in runner._run_announcement_text()

    runner._prepare_results_dir()
    runner._write_visible_summary()
    summary = (runner._results_root() / "summary.md").read_text(encoding="utf-8")
    assert "单据号：PO-1" in summary
    assert "***" in summary
    assert "s3cret" not in summary
    saved = store.load_state(WS, workflow.id)
    assert "s3cret" not in str(saved.to_dict())


def test_notify_origin_sends_mailbox_and_wakes_idle_session(monkeypatch):
    workflow = make_workflow()
    state = WorkflowState(origin_session_id="chat1", panel_session_id="panel1")
    runner = WorkflowRunner(WS, workflow, state)

    sent = {}

    class FakeMailbox:
        def send(self, sender, target, content, message_type="text"):
            sent.update(sender=sender, target=target, content=content,
                        message_type=message_type)
            return True

    monkeypatch.setattr("core.agent_mailbox.get_agent_mailbox", lambda: FakeMailbox())
    events = []
    monkeypatch.setattr(runner_mod, "get_event_bus",
                        lambda: SimpleNamespace(publish=events.append))

    resumed = threading.Event()
    origin = SimpleNamespace(_mode="interactive", session=FakeSession("chat1"))
    origin.resume_from_notification = resumed.set
    actions = []
    key = runner_mod.session_key(WS, "chat1")

    class WakeRegistry:
        def get(self, k):
            return origin if k == key else None

        def claim(self, k):
            actions.append(("claim", k))
            return True

        def release(self, k):
            actions.append(("release", k))

    monkeypatch.setattr(runner_mod, "registry", WakeRegistry())
    runner._notify_origin("工作流运行结束：1/1 完成")

    assert resumed.wait(2)
    assert sent["target"] == "chat1"
    assert sent["message_type"] == "notification"
    assert "工作流运行通知" in sent["content"]
    assert events[0]["type"] == "background_runner_resume"
    assert events[0]["session_id"] == "chat1"
    assert actions[0] == ("claim", key)
    deadline = time.time() + 2
    while time.time() < deadline and len(actions) < 2:
        time.sleep(0.01)
    assert actions[1] == ("release", key)


def test_notify_origin_wakes_remote_channel_with_delivery_sink(monkeypatch):
    """QQ/微信/邮件来源的会话被唤醒时注入通道 sink，回合末把回复推回来源聊天。"""
    import core.channel_delivery as channel_delivery

    workflow = make_workflow()
    state = WorkflowState(origin_session_id="chat1", panel_session_id="panel1")
    runner = WorkflowRunner(WS, workflow, state)

    delivered = []
    monkeypatch.setattr(channel_delivery, "_DELIVERERS", {
        "qq": lambda acc, chat, text: delivered.append((acc, chat, text)) or True,
    })
    base_done = []
    base = OutputSink(on_turn_complete=lambda: base_done.append(True))
    origin = SimpleNamespace(
        _mode="interactive",
        session=SimpleNamespace(
            session_id="chat1", messages=[],
            metadata={"channel": "qq", "channel_account": "acc1", "channel_chat": "u1"}),
        default_sink=base,
    )
    captured = {}
    resumed = threading.Event()

    def resume(**kwargs):
        captured.update(kwargs)
        resumed.set()

    origin.resume_from_notification = resume
    key = runner_mod.session_key(WS, "chat1")

    class WakeRegistry:
        def get(self, k):
            return origin if k == key else None

        def claim(self, k):
            return True

        def release(self, k):
            pass

    monkeypatch.setattr(runner_mod, "registry", WakeRegistry())
    runner._wake_origin_session("chat1")
    assert resumed.wait(2)
    assert captured["interface"] == "qq"
    sink = captured["sink"]
    sink.on_text("工作流已完成")
    sink.on_turn_complete()
    assert delivered == [("acc1", "u1", "工作流已完成")]
    assert base_done == [True]


def test_notify_origin_web_session_uses_default_sink(monkeypatch):
    """Web 会话唤醒保持原样：不传 sink/interface（沿用 default_sink 与最近接口）。"""
    workflow = make_workflow()
    state = WorkflowState(origin_session_id="chat1", panel_session_id="panel1")
    runner = WorkflowRunner(WS, workflow, state)
    origin = SimpleNamespace(
        _mode="interactive",
        session=SimpleNamespace(
            session_id="chat1", messages=[],
            metadata={"channel": "web", "channel_account": "", "channel_chat": ""}),
        default_sink=OutputSink(),
    )
    called = []
    resumed = threading.Event()

    def resume(*args, **kwargs):
        called.append((args, kwargs))
        resumed.set()

    origin.resume_from_notification = resume
    key = runner_mod.session_key(WS, "chat1")

    class WakeRegistry:
        def get(self, k):
            return origin if k == key else None

        def claim(self, k):
            return True

        def release(self, k):
            pass

    monkeypatch.setattr(runner_mod, "registry", WakeRegistry())
    runner._wake_origin_session("chat1")
    assert resumed.wait(2)
    assert called == [((), {})]


def test_effective_run_inputs_drops_masked_password_when_secrets_missing(monkeypatch, tmp_path):
    """secrets 丢失时不把 *** 当密码注入步骤；旧数据 state 明文可作为兜底。"""
    workflow = Workflow.from_dict({
        "name": "带密码",
        "inputs": {"type": "object", "properties": {
            "user": {"type": "string", "title": "账号"},
            "pwd": {"type": "string", "format": "password", "title": "密码"},
        }},
        "steps": [{"name": "a", "requirement": "x", "sources": []}],
    })
    store.save_secrets(WS, workflow.id, {})
    visible = {"user": "alice", "pwd": "***"}
    state = WorkflowState(run_inputs=dict(visible))
    runner = WorkflowRunner(WS, workflow, state, run_inputs=dict(visible))
    monkeypatch.setattr(runner_mod, "workspace_cwd", lambda ws: str(tmp_path))

    assert runner._effective_run_inputs() == {"user": "alice"}
    prompt = runner._build_step_prompt(0, workflow.steps[0])
    assert "alice" in prompt
    assert "***" not in prompt

    # 旧数据（state.run_inputs 仍是明文）兜底使用明文
    state.run_inputs = {"user": "alice", "pwd": "legacy-secret"}
    assert runner._effective_run_inputs()["pwd"] == "legacy-secret"


def test_notify_origin_falls_back_to_disk_when_mailbox_unregistered(monkeypatch):
    workflow = make_workflow()
    state = WorkflowState(origin_session_id="chat1", panel_session_id="panel1")
    runner = WorkflowRunner(WS, workflow, state)

    class NoTargetMailbox:
        def send(self, *args, **kwargs):
            return False

    monkeypatch.setattr("core.agent_mailbox.get_agent_mailbox", lambda: NoTargetMailbox())
    fallback = []
    monkeypatch.setattr(runner, "_notify_maintenance", fallback.append)
    runner._notify_origin("done")
    assert fallback == ["done"]


def test_step_publishes_card_events_and_result_meta(monkeypatch, tmp_path):
    workflow = make_workflow()
    runner = WorkflowRunner(WS, workflow, WorkflowState())
    runner._expected_index = 0
    FakeRunner.result_path = tmp_path / "steps" / "1" / "result.md"
    runner._default_result_rel = lambda index: str(FakeRunner.result_path)
    events = []
    monkeypatch.setattr(runner, "_publish_parent",
                        lambda ev, sid, **kw: events.append((ev, sid, kw)))

    result = runner._tool_execute(0)
    assert not result.is_error
    names = [e[0] for e in events]
    assert "session_start" in names
    assert "session_complete" in names
    state_step = runner.state.items[workflow.steps[0].id]
    assert result.meta["exec_id"] == state_step.session_id
    assert result.meta["status"] == "completed"
