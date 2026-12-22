"""workflow 工具：面板会话绑定与 get/update/status。"""

import json
from types import SimpleNamespace

from core.tools.workflow import WorkflowTool
from core.workflows import store

WS = "test"

INPUT_SCHEMA = {
    "type": "object",
    "properties": {"document_no": {"type": "string", "title": "单据号"}},
    "required": ["document_no"],
}


class FakeSession:
    def __init__(self, metadata=None, session_id="panel1"):
        self.metadata = dict(metadata or {})
        self.session_id = session_id
        self.name = "面板会话"
        self.messages = []

    def rename(self, name):
        self.name = name

    def save(self, force=False):
        pass


def make_tool(session):
    return WorkflowTool(cwd=".", workspace_uuid=WS, session=session)


def test_tool_requires_panel_metadata():
    tool = make_tool(FakeSession())
    result = tool.execute(action="get")
    assert result.is_error


def test_update_draft_sets_name_and_steps():
    draft = store.create_workflow(WS, {"name": "未命名工作流", "steps": []})
    session = FakeSession({"workflow_panel": {"workflow_id": draft.id}})
    tool = make_tool(session)
    result = tool.execute(
        action="update",
        name="测试工作流",
        description="目标",
        steps=[
            {"name": "一", "requirement": "做事", "sources": []},
            {"name": "二", "requirement": "接着做", "sources": [0]},
        ],
    )
    assert not result.is_error
    assert session.name == "[工作流面板] 测试工作流"

    get_result = tool.execute(action="get")
    payload = json.loads(get_result.output)
    assert payload["workflow"]["id"] == draft.id
    assert payload["workflow"]["name"] == "测试工作流"
    assert payload["workflow"]["steps"][1]["sources"] == [payload["workflow"]["steps"][0]["id"]]
    assert len(store.load_workflow(WS, draft.id).steps) == 2


def test_create_action_is_gone():
    draft = store.create_workflow(WS, {"name": "未命名工作流", "steps": []})
    tool = make_tool(FakeSession({"workflow_panel": {"workflow_id": draft.id}}))
    result = tool.execute(action="create", name="x",
                          steps=[{"name": "a", "requirement": "b", "sources": []}])
    assert result.is_error and "unknown action" in result.output


def test_update_renames_session_and_keeps_ids(monkeypatch):
    workflow = store.create_workflow(WS, {
        "name": "旧名",
        "steps": [
            {"name": "一", "requirement": "做事", "sources": []},
            {"name": "二", "requirement": "接着做", "sources": [0]},
        ],
    })
    session = FakeSession({"workflow_panel": {"workflow_id": workflow.id}})
    tool = make_tool(session)

    payload = {
        "name": "新名",
        "steps": [
            {"id": workflow.steps[0].id, "name": "一改", "requirement": "做事 2",
             "sources": []},
            {"id": workflow.steps[1].id, "name": "二", "requirement": "接着做",
             "sources": [workflow.steps[0].id]},
        ],
    }
    result = tool.execute(action="update", **payload)
    assert not result.is_error
    updated = store.load_workflow(WS, workflow.id)
    assert updated.name == "新名"
    assert [s.id for s in updated.steps] == [s.id for s in workflow.steps]
    assert session.name == "[工作流面板] 新名"


def test_status_reports_steps():
    workflow = store.create_workflow(WS, {
        "name": "状态工作流",
        "steps": [
            {"name": "一", "requirement": "做事", "sources": []},
            {"name": "二", "requirement": "接着做", "sources": [0]},
        ],
    })
    state = store.load_state(WS, workflow.id)
    from core.workflows.model import StepState
    state.items[workflow.steps[0].id] = StepState(status="done", duration_ms=1000)
    store.save_state(WS, workflow.id, state)
    tool = make_tool(FakeSession({"workflow_panel": {"workflow_id": workflow.id}}))
    payload = json.loads(tool.execute(action="status").output)
    assert payload["items"][0]["status"] == "done"
    assert payload["items"][1]["status"] == "pending"


def test_get_and_status_compact_omit_long_text():
    """compact 只回状态与产物路径，不展开 requirement/summary。"""
    from core.workflows.model import StepState
    workflow = store.create_workflow(WS, {
        "name": "长工作流",
        "steps": [
            {"name": "一", "requirement": "需" * 500, "sources": []},
            {"name": "二", "requirement": "求" * 500, "sources": [0]},
        ],
    })
    state = store.load_state(WS, workflow.id)
    state.items[workflow.steps[0].id] = StepState(status="done", summary="总" * 3000)
    store.save_state(WS, workflow.id, state)
    tool = make_tool(FakeSession({}, session_id="chat1"))

    full = json.loads(tool.execute(action="get", workflow_id=workflow.id).output)
    assert "requirement" in full["workflow"]["steps"][0]
    assert full["state"]["items"][workflow.steps[0].id]["summary"] == "总" * 3000

    compact = json.loads(tool.execute(
        action="get", workflow_id=workflow.id, compact=True).output)
    assert "requirement" not in compact["workflow"]["steps"][0]
    assert compact["workflow"]["steps"][0]["name"] == "一"
    assert "summary" not in compact["state"]["items"][workflow.steps[0].id]
    assert compact["state"]["items"][workflow.steps[0].id]["status"] == "done"

    status = json.loads(tool.execute(
        action="status", workflow_id=workflow.id, compact=True).output)
    assert "summary" not in status["items"][0]
    assert status["items"][0]["status"] == "done"

    # 字符串布尔按语义解析："false" 不能当成 compact
    coerced = json.loads(tool.execute(
        action="get", workflow_id=workflow.id, compact="false").output)
    assert "requirement" in coerced["workflow"]["steps"][0]


def test_normal_chat_list_and_missing_inputs_are_structured():
    workflow = store.create_workflow(WS, {
        "name": "聊天运行",
        "inputs": INPUT_SCHEMA,
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    tool = make_tool(FakeSession({}, session_id="chat1"))

    listed = json.loads(tool.execute(action="list").output)
    item = next(item for item in listed["workflows"] if item["id"] == workflow.id)
    assert item["input_fields"][0]["key"] == "document_no"

    result = tool.execute(action="run", workflow_id=workflow.id, inputs={})
    assert result.is_error
    payload = json.loads(result.output)
    assert payload["error"] == "missing_inputs"
    assert payload["missing"][0]["key"] == "document_no"

    create = tool.execute(action="create", name="x",
                          steps=[{"name": "a", "requirement": "b"}])
    assert create.is_error


def test_panel_update_inputs_definition():
    draft = store.create_workflow(WS, {"name": "未命名工作流", "steps": []})
    session = FakeSession({"workflow_panel": {"workflow_id": draft.id}})
    tool = make_tool(session)
    result = tool.execute(
        action="update", name="带输入", steps=[{"name": "a", "requirement": "b"}],
        input_schema=INPUT_SCHEMA,
    )
    assert not result.is_error
    workflow = store.load_workflow(WS, draft.id)
    assert workflow.inputs == INPUT_SCHEMA

    optional_schema = {
        "type": "object",
        "properties": {"document_no": {"type": "string", "title": "单据号"}},
    }
    updated = tool.execute(action="update", input_schema=optional_schema)
    assert not updated.is_error
    assert store.load_workflow(WS, draft.id).inputs == optional_schema


def test_normal_chat_run_passes_inputs_and_origin(monkeypatch):
    from types import SimpleNamespace

    from core.workflows import service

    captured = {}

    def fake_run(workspace_uuid, workflow_id, inputs=None, origin_session_id=""):
        captured.update(workspace=workspace_uuid, workflow=workflow_id,
                        inputs=inputs, origin=origin_session_id)
        return SimpleNamespace(panel_session_id="res1")

    monkeypatch.setattr(service, "run_workflow", fake_run)
    tool = make_tool(FakeSession({}, session_id="chat1"))
    result = tool.execute(action="run", workflow_id="wf1",
                          inputs={"document_no": "PO-1"})
    assert not result.is_error
    assert captured == {"workspace": WS, "workflow": "wf1",
                        "inputs": {"document_no": "PO-1"},
                        "origin": "chat1"}


def test_update_inputs_action_replaces_definitions():
    workflow = store.create_workflow(WS, {
        "name": "输入维护",
        "inputs": INPUT_SCHEMA,
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    tool = make_tool(FakeSession({"workflow_panel": {"workflow_id": workflow.id}}))
    result = tool.execute(action="update_inputs", input_schema={
        "type": "object",
        "properties": {
            "document_no": {"type": "string", "title": "单据号"},
            "day": {"type": "string", "format": "date", "title": "日期"},
        },
        "required": ["day"],
    })
    assert not result.is_error
    updated = store.load_workflow(WS, workflow.id)
    assert list(updated.inputs["properties"]) == ["document_no", "day"]
    assert updated.inputs["required"] == ["day"]
    assert updated.inputs["properties"]["day"]["format"] == "date"


def test_delete_action_unbinds_panel():
    workflow = store.create_workflow(WS, {
        "name": "删除",
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    session = FakeSession({"workflow_panel": {"workflow_id": workflow.id}})
    tool = make_tool(session)

    deleted = tool.execute(action="delete")
    assert not deleted.is_error
    assert store.load_workflow(WS, workflow.id) is None
    assert session.metadata["workflow_panel"]["workflow_id"] == ""


def test_delete_other_workflow_keeps_panel_binding():
    current = store.create_workflow(WS, {
        "name": "当前工作流",
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    other = store.create_workflow(WS, {
        "name": "别的工作流",
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    session = FakeSession({"workflow_panel": {"workflow_id": current.id}})
    tool = make_tool(session)

    result = tool.execute(action="delete", workflow_id=other.id)
    assert not result.is_error
    assert store.load_workflow(WS, other.id) is None
    assert session.metadata["workflow_panel"]["workflow_id"] == current.id
    assert store.load_workflow(WS, current.id) is not None


def test_send_to_user_enqueues_step_files(monkeypatch):
    from types import SimpleNamespace

    import core.outbox as outbox
    from core.workflows import service

    monkeypatch.setattr(service, "collect_result_files",
                        lambda ws, wid: [
                            {"path": "C:/ws/summary.md", "note": "运行总结"},
                        ])
    captured = {}

    def fake_enqueue(session_key, entries, limit=None):
        captured.update(key=session_key, entries=entries)
        return SimpleNamespace(accepted=["C:/ws/summary.md"],
                               duplicates=[], overflow=False)

    monkeypatch.setattr(outbox, "enqueue_files", fake_enqueue)
    tool = make_tool(FakeSession({}, session_id="chat1"))
    result = tool.execute(action="send_to_user", workflow_id="wf1")
    assert not result.is_error
    assert captured["key"] == f"{WS}:chat1"
    assert captured["entries"][0][0].endswith("summary.md")


def test_results_session_binds_workflow_and_blocks_edit():
    """结果会话可读/运行绑定的工作流，但不能 update"""
    workflow = store.create_workflow(WS, {
        "name": "结果会话工作流",
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    session = FakeSession({"run_results": {"workflow_id": workflow.id}}, session_id="res1")
    tool = make_tool(session)

    got = tool.execute(action="get")
    assert not got.is_error
    assert json.loads(got.output)["workflow"]["id"] == workflow.id

    created = tool.execute(action="create", name="x",
                           steps=[{"name": "a", "requirement": "b", "sources": []}])
    assert created.is_error


def test_run_step_dispatches_with_bound_workflow(monkeypatch):
    from core.workflows import service

    workflow = store.create_workflow(WS, {
        "name": "按步重跑",
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    session = FakeSession({"run_results": {"workflow_id": workflow.id}}, session_id="res1")
    tool = make_tool(session)

    calls = []
    monkeypatch.setattr(
        service, "run_workflow_step",
        lambda ws, wid, step, origin_session_id="": calls.append(
            (ws, wid, step, origin_session_id)) or SimpleNamespace(
            status="running", panel_session_id="res2"))

    result = tool.execute(action="run_step", step="一")
    assert not result.is_error
    assert calls == [(WS, workflow.id, "一", "res1")]


def test_results_session_gets_workflow_tool():
    """结果会话挂 workflow 工具（运行类动作），步骤会话仍然不可用"""
    from core.tools.registry import _workflow_tool_allowed

    assert _workflow_tool_allowed(
        SimpleNamespace(metadata={"run_results": {"workflow_id": "wf1"}}))
    assert not _workflow_tool_allowed(
        SimpleNamespace(metadata={"workflow": {"workflow_id": "wf1"}}))


def test_fork_action_copies_to_own_account(monkeypatch):
    from types import SimpleNamespace

    from core.workflows import service

    calls = []

    def fake_fork(workspace_uuid, workflow_id):
        calls.append((workspace_uuid, workflow_id))
        return SimpleNamespace(id="new12345", name="工作流（副本）")

    monkeypatch.setattr(service, "fork_workflow", fake_fork)
    tool = make_tool(FakeSession({}, session_id="chat1"))
    result = tool.execute(action="fork", workflow_id="wf1")
    assert not result.is_error
    payload = json.loads(result.output)
    assert payload["workflow_id"] == "new12345"
    assert calls == [(WS, "wf1")]


def test_update_forbidden_is_reported():
    workflow = store.create_workflow(WS, {
        "name": "他人的工作流",
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    workflow.owner = {
        "owner_node_id": "other-node", "owner_node_name": "Other",
        "owner_user_id": "other-user", "owner_user_label": "Other",
    }
    store.save_workflow(WS, workflow)
    tool = make_tool(FakeSession({"workflow_panel": {"workflow_id": workflow.id}}))
    result = tool.execute(action="update", steps=[])
    assert result.is_error
    assert "不能修改" in result.output


def test_workflow_tool_deferred_in_normal_and_active_in_panel_session(config, tmp_path):
    """普通 master 会话 workflow 工具默认 deferred；面板/结果会话自动激活。"""
    from core.session.session import SessionStore
    from core.session.session_runner import SessionRunner
    from core.tools import get_tool_by_name

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    normal = SessionStore("normal-test", sessions_dir)
    runner = SessionRunner(config, role="master", cwd=str(tmp_path),
                           workspace_uuid="test", initial_session=normal)

    assert get_tool_by_name(runner.tools, "workflow") is not None
    assert "workflow" in runner._deferred_names
    assert "workflow" not in {s["name"] for s in runner.tool_schemas}

    panel = SessionStore("panel-test", sessions_dir)
    panel.metadata["workflow_panel"] = {"workflow_id": "x"}
    runner.attach_session(panel)
    assert "workflow" not in runner._deferred_names
    assert "workflow" in {s["name"] for s in runner.tool_schemas}

    normal2 = SessionStore("normal-test-2", sessions_dir)
    runner.attach_session(normal2)
    assert "workflow" in runner._deferred_names
    assert "workflow" not in {s["name"] for s in runner.tool_schemas}


def test_web_missing_inputs_returns_await_form(monkeypatch):
    """Web 接口缺必填参数时返回 Await(workflow_inputs) 表单元数据，密码不预填。"""
    from core.tools.result import Await

    schema = {
        "type": "object",
        "properties": {
            "document_no": {"type": "string", "title": "单据号"},
            "password": {"type": "string", "format": "password", "title": "密码"},
            "token": {"type": "string", "title": "令牌"},
        },
        "required": ["document_no", "password", "token"],
    }
    workflow = store.create_workflow(WS, {
        "name": "表单运行",
        "inputs": schema,
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    tool = make_tool(FakeSession({}, session_id="chat1"))
    tool.set_interface_profile(SimpleNamespace(name="web"))

    result = tool.execute(action="run", workflow_id=workflow.id,
                          inputs={"document_no": "PO-1", "password": "s3cret"})
    assert not result.is_error
    assert isinstance(result.conclusion, Await)
    assert result.conclusion.kind == "workflow_inputs"
    assert result.meta["kind"] == "workflow_inputs"
    payload = result.meta["workflow_inputs"]
    assert payload["workflow_id"] == workflow.id
    assert payload["missing"] == ["token"]
    assert payload["values"] == {"document_no": "PO-1"}
    assert "s3cret" not in json.dumps(result.meta, ensure_ascii=False)


def test_web_run_with_optional_inputs_returns_form_without_starting(monkeypatch):
    """Web 上只要声明了输入项（即使全部可选），run 也弹运行表单而不是直接启动。"""
    from core.tools.result import Await
    from core.workflows import service

    def fail_run(*args, **kwargs):
        raise AssertionError("有输入项时 Web 不应直接启动运行")

    monkeypatch.setattr(service, "run_workflow", fail_run)
    schema = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "title": "地址", "default": "https://example.com"},
            "password": {"type": "string", "format": "password", "title": "密码"},
            "note": {"type": "string", "title": "备注"},
        },
    }
    workflow = store.create_workflow(WS, {
        "name": "可选输入表单",
        "inputs": schema,
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    tool = make_tool(FakeSession({}, session_id="chat1"))
    tool.set_interface_profile(SimpleNamespace(name="web"))

    empty = tool.execute(action="run", workflow_id=workflow.id, inputs={})
    assert not empty.is_error
    assert isinstance(empty.conclusion, Await)
    assert empty.conclusion.kind == "workflow_inputs"
    payload = empty.meta["workflow_inputs"]
    assert payload["workflow_id"] == workflow.id
    assert payload["workflow_name"] == "可选输入表单"
    assert payload["missing"] == []
    assert payload["values"] == {}
    assert payload["input_schema"] == workflow.inputs

    filled = tool.execute(action="run", workflow_id=workflow.id,
                          inputs={"url": "https://x.test", "password": "s3cret", "note": "备注"})
    assert isinstance(filled.conclusion, Await)
    assert filled.conclusion.kind == "workflow_inputs"
    assert filled.meta["workflow_inputs"]["values"] == {
        "url": "https://x.test", "note": "备注"}
    assert "s3cret" not in json.dumps(filled.meta, ensure_ascii=False)


def test_web_run_busy_returns_error_without_form(monkeypatch):
    """工作流正在运行时 Web run 直接报 busy，不再弹出注定 409 的运行表单。"""
    from core.workflows import service

    workflow = store.create_workflow(WS, {
        "name": "忙碌中",
        "inputs": INPUT_SCHEMA,
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    monkeypatch.setattr(service, "is_workflow_running", lambda *a, **k: True)
    monkeypatch.setattr(
        service, "run_workflow",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("忙碌时不应启动")))
    tool = make_tool(FakeSession({}, session_id="chat1"))
    tool.set_interface_profile(SimpleNamespace(name="web"))
    result = tool.execute(action="run", workflow_id=workflow.id, inputs={})
    assert result.is_error
    payload = json.loads(result.output)
    assert payload["error"] == "busy"
    assert result.conclusion is None


def test_web_run_without_inputs_starts_directly(monkeypatch):
    """没有声明输入项的工作流在 Web 上 run 仍直接启动。"""
    from core.workflows import service

    captured = {}

    def fake_run(workspace_uuid, workflow_id, inputs=None, origin_session_id=""):
        captured.update(inputs=inputs, origin=origin_session_id)
        return SimpleNamespace(panel_session_id="wf-chat-2")

    monkeypatch.setattr(service, "run_workflow", fake_run)
    workflow = store.create_workflow(WS, {
        "name": "无输入直接跑",
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    tool = make_tool(FakeSession({}, session_id="chat1"))
    tool.set_interface_profile(SimpleNamespace(name="web"))
    result = tool.execute(action="run", workflow_id=workflow.id)
    assert not result.is_error
    assert captured == {"inputs": None, "origin": "chat1"}
    assert result.meta["workflow_link"]["session_id"] == "wf-chat-2"


def test_run_result_links_to_workflow_conversation(monkeypatch):
    """普通会话运行成功后挂「查看工作流对话」跳转信息；面板会话不挂。"""
    from core.workflows import service

    workflow = store.create_workflow(WS, {
        "name": "带跳转",
        "steps": [{"name": "一", "requirement": "做事", "sources": []}],
    })
    monkeypatch.setattr(
        service, "run_workflow",
        lambda ws, wid, inputs=None, origin_session_id="": SimpleNamespace(
            panel_session_id="wf-chat-1"))

    chat = make_tool(FakeSession({}, session_id="chat1"))
    result = chat.execute(action="run", workflow_id=workflow.id, inputs={})
    assert not result.is_error
    assert result.meta["workflow_link"] == {
        "workflow_id": workflow.id,
        "workflow_name": "带跳转",
        "session_id": "wf-chat-1",
    }

    panel = make_tool(FakeSession({"workflow_panel": {"workflow_id": workflow.id}},
                                  session_id="wf-chat-1"))
    result = panel.execute(action="run", workflow_id=workflow.id, inputs={})
    assert not result.is_error
    assert result.meta is None
