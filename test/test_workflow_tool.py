"""workflow 工具 v3：定义/脚本编辑、注册门、静态门、表单、权限与查询。"""

from __future__ import annotations

import json
from types import SimpleNamespace

from core.tools.result import Await
from core.tools.workflow import WorkflowTool
from core.workflows import script_runtime as rt
from core.workflows import service, store
from core.workflows.model import (
    StepState,
)

WS = "test"

INPUT_SCHEMA = {
    "type": "object",
    "properties": {"document_no": {"type": "string", "title": "单据号"}},
    "required": ["document_no"],
}

SIMPLE_SCRIPT = """
import json, os, sys
from pathlib import Path
json.load(sys.stdin)
result = {"status": "done", "summary": "ok", "answer": 1}
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps(result), encoding="utf-8")
"""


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


def panel_session(workflow_id, session_id="panel1"):
    return FakeSession({"workflow_panel": {"workflow_id": workflow_id}}, session_id=session_id)


def _agent_workflow(name="代理工作流", *, inputs=None, steps=None):
    payload = {
        "version": 3,
        "name": name,
        "steps": steps or [
            {"name": "一", "requirement": "做事", "executor": "worker", "sources": []},
            {"name": "二", "requirement": "接着做", "executor": "lite", "sources": [0]},
        ],
    }
    if inputs is not None:
        payload["inputs"] = inputs
    return service.create_workflow(WS, payload)


def _script_workflow(name="脚本工作流", *, outputs=("answer",)):
    return service.create_workflow(WS, {
        "version": 3,
        "name": name,
        "steps": [{"name": "脚本步骤", "requirement": "算一下",
                   "executor": "script", "outputs": list(outputs),
                   "timeout_seconds": 30}],
    })


# ── 基本查询 / 权限 ────────────────────────────────────────


def test_tool_requires_workflow_id_or_panel_binding():
    tool = make_tool(FakeSession())
    result = tool.execute(action="get")
    assert result.is_error and "workflow_id" in result.output


def test_create_action_is_gone_and_unknown_rejected():
    draft = service.get_or_create_draft(WS)
    tool = make_tool(panel_session(draft.id))
    result = tool.execute(action="create", name="x")
    assert result.is_error and "unknown action" in result.output


def test_update_draft_sets_steps_creates_script_skeletons():
    draft = service.get_or_create_draft(WS)
    session = panel_session(draft.id)
    tool = make_tool(session)
    result = tool.execute(
        action="update",
        name="测试工作流",
        description="目标",
        steps=[
            {"name": "脚本一", "requirement": "做事", "sources": [],
             "executor": "script", "outputs": ["answer"]},
            {"name": "代理二", "requirement": "接着做", "sources": [0],
             "executor": "worker"},
        ],
    )
    assert not result.is_error, result.output
    assert session.name == "[工作流面板] 测试工作流"
    payload = json.loads(result.output)
    assert payload["ok"] is True
    assert [s["step_name"] for s in payload["scripts"]] == ["脚本一"]
    assert payload["scripts"][0]["stats_status"] == "unregistered"
    assert "steps/" in payload["scripts"][0]["script_path"]
    workflow = store.load_workflow(WS, draft.id)
    assert len(workflow.steps) == 2
    script_path = store.script_path(WS, draft.id, workflow.steps[0].id)
    assert script_path.is_file()
    assert "TODO: 尚未实现步骤脚本" in script_path.read_text(encoding="utf-8")

    get_payload = json.loads(tool.execute(action="get").output)
    assert get_payload["workflow"]["steps"][0]["executor"] == "script"
    assert get_payload["workflow"]["steps"][0]["stats"]["status"] == "unregistered"
    assert get_payload["workflow"]["steps"][0]["script_path"].endswith("script.py")
    assert get_payload["workflow"]["steps"][1]["executor"] == "worker"
    assert "script_path" not in get_payload["workflow"]["steps"][1]


def test_update_preserves_ids_and_keeps_existing_script():
    wf = _script_workflow()
    step = wf.steps[0]
    service.update_workflow_script(WS, wf.id, 0, SIMPLE_SCRIPT)
    tool = make_tool(panel_session(wf.id))
    updated = tool.execute(
        action="update",
        name="新名",
        steps=[{"id": step.id, "name": "脚本步骤改", "requirement": "需求 2",
                "executor": "script", "outputs": ["answer"], "sources": []}],
    )
    assert not updated.is_error, updated.output
    payload = json.loads(updated.output)
    assert payload["workflow"]["name"] == "新名"
    assert store.load_workflow(WS, wf.id).steps[0].id == step.id
    assert store.script_path(WS, wf.id, step.id).read_text(encoding="utf-8") == SIMPLE_SCRIPT
    # 定义改动使已注册状态失效
    assert payload["scripts"][0]["stats_status"] == "unregistered"


def test_update_forbidden_for_non_creator():
    wf = _agent_workflow("他人的工作流")
    workflow = store.load_workflow(WS, wf.id)
    workflow.owner = {
        "owner_node_id": "other-node", "owner_node_name": "Other",
        "owner_user_id": "other-user", "owner_user_label": "Other",
    }
    store.save_workflow(WS, workflow)
    tool = make_tool(panel_session(wf.id))
    result = tool.execute(action="update", steps=[])
    assert result.is_error and "不能修改" in result.output


def test_edit_actions_are_panel_only():
    wf = _agent_workflow()
    normal = make_tool(FakeSession({}, session_id="chat1"))
    for action, kwargs in [
        ("update", {"name": "x"}),
        ("update_inputs", {"input_schema": INPUT_SCHEMA}),
        ("update_script", {"step": 0, "content": SIMPLE_SCRIPT}),
        ("register", {}),
        ("mark_stale", {"step": 0}),
        ("delete", {}),
    ]:
        result = normal.execute(action=action, workflow_id=wf.id, **kwargs)
        assert result.is_error and "面板会话" in result.output, action


def test_edit_actions_require_creator_and_not_running(monkeypatch):
    wf = _script_workflow()
    tool = make_tool(panel_session(wf.id))
    service.update_workflow_script(WS, wf.id, 0, SIMPLE_SCRIPT)
    service.register_workflow_scripts(WS, wf.id)
    # 运行中拒绝
    monkeypatch.setattr(service.runner_mod, "is_workflow_running", lambda *a, **k: True)
    for action, kwargs in [
        ("update", {"name": "x"}),
        ("update_script", {"step": 0, "content": SIMPLE_SCRIPT}),
        ("register", {}),
        ("mark_stale", {"step": 0}),
    ]:
        result = tool.execute(action=action, **kwargs)
        assert result.is_error and "正在运行" in result.output, action
    monkeypatch.setattr(service.runner_mod, "is_workflow_running", lambda *a, **k: False)
    # 非创建者拒绝
    workflow = store.load_workflow(WS, wf.id)
    workflow.owner = {
        "owner_node_id": "other-node", "owner_node_name": "Other",
        "owner_user_id": "", "owner_user_label": "",
    }
    store.save_workflow(WS, workflow)
    for action, kwargs in [
        ("update_script", {"step": 0, "content": SIMPLE_SCRIPT}),
        ("register", {}),
        ("mark_stale", {"step": 0}),
    ]:
        result = tool.execute(action=action, **kwargs)
        assert result.is_error and "不能修改" in result.output, action


# ── update_script / register / mark_stale 状态机 ─────────────


def test_update_script_syntax_errors_and_status_transitions():
    wf = _script_workflow()
    step = wf.steps[0]
    tool = make_tool(panel_session(wf.id))

    # 语法错误不写入
    bad = tool.execute(action="update_script", step=0, content="def broken(:\n")
    assert bad.is_error and "语法错误" in bad.output
    assert "TODO" in store.script_path(WS, wf.id, step.id).read_text(encoding="utf-8")

    # 写入成功 → 未注册
    ok = tool.execute(action="update_script", step=0, content=SIMPLE_SCRIPT)
    assert not ok.is_error, ok.output
    payload = json.loads(ok.output)
    assert payload["stats_status"] == "unregistered"
    assert store.script_path(WS, wf.id, step.id).read_text(encoding="utf-8") == SIMPLE_SCRIPT
    assert "尚未注册" in "\n".join(rt.static_precheck(WS, wf))

    # register → ok
    reg = tool.execute(action="register")
    assert not reg.is_error, reg.output
    assert json.loads(reg.output)["registered"][0]["status"] == "ok"
    assert rt.static_precheck(WS, wf) == []

    # 再改脚本 → unverified（拒绝运行，不自动注册）
    edited = SIMPLE_SCRIPT + "\n# v2\n"
    again = tool.execute(action="update_script", step=step.id, content=edited)
    assert json.loads(again.output)["stats_status"] == "unverified"
    assert any("未验证" in e for e in rt.static_precheck(WS, wf))

    # register 单步 → ok
    reg_single = tool.execute(action="register", step=0)
    assert json.loads(reg_single.output)["registered"][0]["step_id"] == step.id

    # mark_stale → stale；改脚本仍粘滞 stale；register 清除
    marked = tool.execute(action="mark_stale", step=0, reason="站点改版")
    assert not marked.is_error, marked.output
    assert json.loads(marked.output)["stale_reason"] == "站点改版"
    tool.execute(action="update_script", step=0, content=SIMPLE_SCRIPT + "\n# v3\n")
    assert rt.effective_status(WS, wf, step)[0] == "stale"
    assert any("stale" in e for e in rt.static_precheck(WS, wf))
    tool.execute(action="register", step=0)
    assert rt.effective_status(WS, wf, step)[0] == "ok"


def test_update_script_register_mark_stale_reject_agent_steps():
    wf = _agent_workflow()
    tool = make_tool(panel_session(wf.id))
    res = tool.execute(action="update_script", step=0, content=SIMPLE_SCRIPT)
    assert res.is_error and "不是脚本步骤" in res.output
    res = tool.execute(action="register", step=0)
    assert res.is_error and "代理步骤" in res.output
    res = tool.execute(action="mark_stale", step=0)
    assert res.is_error and "代理步骤" in res.output
    # 没有脚本步骤时 register 全部也报错
    res = tool.execute(action="register")
    assert res.is_error and "没有脚本步骤" in res.output


def test_register_requires_scripts_exist_and_valid_syntax():
    wf = _script_workflow()
    tool = make_tool(panel_session(wf.id))
    step = wf.steps[0]
    script = store.script_path(WS, wf.id, step.id)
    script.unlink()
    missing = tool.execute(action="register")
    assert missing.is_error and "不存在" in missing.output
    script.write_text("def bad(:\n", encoding="utf-8")
    bad = tool.execute(action="register")
    assert bad.is_error and "语法错误" in bad.output


def test_get_and_status_hide_result_for_failed_step():
    wf = _script_workflow()
    tool = make_tool(panel_session(wf.id))
    step = wf.steps[0]
    ws_root = store.workflow_dir(WS, wf.id).parents[2]
    run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
    result_path = run_dir / "result.json"
    result_path.write_text(json.dumps({
        "status": "done", "summary": "假成功", "answer": 1, "artifacts": [],
        "generated_at": "2026-12-22 10:00:00",
    }, ensure_ascii=False), encoding="utf-8")
    state = store.load_state(WS, wf.id)
    state.status = "failed"
    state.outcome = "failed"
    state.items[step.id] = StepState(
        status="failed", run_id=run_id,
        run_dir=run_dir.relative_to(ws_root).as_posix(),
        result_path=result_path.relative_to(ws_root).as_posix(),
        executor="script", error="脚本退出码 1",
    )
    store.save_state(WS, wf.id, state)

    payload = json.loads(tool.execute(action="get", workflow_id=wf.id).output)
    item = payload["state"]["items"][step.id]
    assert item["status"] == "failed"
    assert "result" not in item
    status = json.loads(tool.execute(action="status", workflow_id=wf.id).output)
    assert "result" not in status["items"][0]


def test_get_and_status_report_stats_result_and_outdated():
    wf = _script_workflow()
    tool = make_tool(panel_session(wf.id))
    tool.execute(action="update_script", step=0, content=SIMPLE_SCRIPT)
    tool.execute(action="register")
    step = wf.steps[0]
    ws_root = store.workflow_dir(WS, wf.id).parents[2]
    run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
    result_path = run_dir / "result.json"
    result_path.write_text(json.dumps({
        "status": "done", "summary": "跑完了", "answer": 42,
        "artifacts": [], "generated_at": "2026-12-22 10:00:00",
    }, ensure_ascii=False), encoding="utf-8")
    state = store.load_state(WS, wf.id)
    state.outcome = "partial"
    state.workflow_run_id = "20261222_100000_ab12"
    state.results_dir = f"workflows/x-{wf.id}"
    rel_result = result_path.relative_to(ws_root).as_posix()
    rel_run = run_dir.relative_to(ws_root).as_posix()
    state.items[step.id] = StepState(
        status="done", run_id=run_id, run_dir=rel_run, result_path=rel_result,
        executor="script", outdated=True, summary="跑完了", exec_id="wfstep-x",
    )
    store.save_state(WS, wf.id, state)

    payload = json.loads(tool.execute(action="get", workflow_id=wf.id).output)
    assert payload["state"]["outcome"] == "partial"
    assert payload["state"]["workflow_run_id"] == "20261222_100000_ab12"
    item = payload["state"]["items"][step.id]
    assert item["status"] == "done" and item["outdated"] is True
    assert item["result"]["status"] == "done"
    assert item["result"]["summary"] == "跑完了"
    assert item["stats"]["status"] == "ok"

    status = json.loads(tool.execute(action="status", workflow_id=wf.id).output)
    assert status["outcome"] == "partial"
    assert status["items"][0]["executor"] == "script"
    assert status["items"][0]["script_path"].endswith("script.py")
    assert status["items"][0]["stats"]["status"] == "ok"
    assert status["items"][0]["result"]["summary"] == "跑完了"
    assert status["items"][0]["outdated"] is True
    assert status["items"][0]["run_id"] == run_id

    compact_status = json.loads(tool.execute(
        action="status", workflow_id=wf.id, compact=True).output)
    assert "summary" not in compact_status["items"][0]
    assert "summary" not in compact_status["items"][0]["result"]
    compact_get = json.loads(tool.execute(
        action="get", workflow_id=wf.id, compact=True).output)
    assert "requirement" not in compact_get["workflow"]["steps"][0]
    assert compact_get["state"]["items"][step.id]["status"] == "done"
    assert "summary" not in compact_get["state"]["items"][step.id]["result"]
    # 字符串布尔按语义解析
    coerced = json.loads(tool.execute(
        action="get", workflow_id=wf.id, compact="false").output)
    assert "requirement" in coerced["workflow"]["steps"][0]


# ── 静态门 / Web 表单 / 非 Web 缺参 ─────────────────────────


def test_static_gate_blocks_run_before_form(monkeypatch):
    wf = service.create_workflow(WS, {
        "version": 3,
        "name": "未注册脚本",
        "inputs": INPUT_SCHEMA,
        "steps": [{"name": "一", "requirement": "r", "executor": "script",
                   "outputs": ["a"]}],
    })
    tool = make_tool(FakeSession({}, session_id="chat1"))
    tool.set_interface_profile(SimpleNamespace(name="web"))
    result = tool.execute(action="run", workflow_id=wf.id, inputs={})
    assert result.is_error
    assert result.conclusion is None
    payload = json.loads(result.output)
    assert payload["error"] == "static_gate"
    assert "尚未注册" in payload["message"]

    # stale 同样阻止表单
    service.update_workflow_script(WS, wf.id, 0, SIMPLE_SCRIPT)
    service.register_workflow_scripts(WS, wf.id)
    service.mark_workflow_step_stale(WS, wf.id, 0, "站点改版")
    stale = tool.execute(action="run", workflow_id=wf.id, inputs={})
    assert stale.is_error and stale.conclusion is None
    assert json.loads(stale.output)["error"] == "static_gate"
    assert "stale" in json.loads(stale.output)["message"]


def test_web_run_busy_returns_busy_before_form(monkeypatch):
    wf = _agent_workflow("忙碌中", inputs=INPUT_SCHEMA)
    monkeypatch.setattr(service.runner_mod, "is_workflow_running", lambda *a, **k: True)
    monkeypatch.setattr(
        service, "run_workflow",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("忙碌时不应启动")))
    tool = make_tool(FakeSession({}, session_id="chat1"))
    tool.set_interface_profile(SimpleNamespace(name="web"))
    result = tool.execute(action="run", workflow_id=wf.id, inputs={})
    assert result.is_error
    assert result.conclusion is None
    assert json.loads(result.output)["error"] == "busy"


def test_web_run_with_inputs_returns_form_with_saved_secret_keys(monkeypatch):
    schema = {
        "type": "object",
        "properties": {
            "document_no": {"type": "string", "title": "单据号"},
            "password": {"type": "string", "format": "password", "title": "密码"},
            "account": {"type": "string", "title": "账号"},
            "token": {"type": "string", "title": "令牌"},
        },
        "required": ["document_no", "password", "token"],
    }
    wf = _agent_workflow("表单运行", inputs=schema)
    store.save_secrets(WS, wf.id, {"password": "saved-pw", "token": ""})
    monkeypatch.setattr(
        service, "run_workflow",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("有输入项时 Web 不应直接启动")))
    tool = make_tool(FakeSession({}, session_id="chat1"))
    tool.set_interface_profile(SimpleNamespace(name="web"))
    result = tool.execute(action="run", workflow_id=wf.id, inputs={
        "document_no": "PO-1", "password": "s3cret", "token": "tok-12345"})
    # 敏感键直接拒绝且不回显值
    assert json.loads(result.output)["error"] == "sensitive_input_rejected"
    assert "s3cret" not in result.output and "tok-12345" not in result.output

    result = tool.execute(action="run", workflow_id=wf.id, inputs={"document_no": "PO-1"})
    assert not result.is_error
    assert isinstance(result.conclusion, Await)
    assert result.conclusion.kind == "workflow_inputs"
    payload = result.meta["workflow_inputs"]
    assert payload["workflow_id"] == wf.id
    assert payload["workflow_name"] == "表单运行"
    assert payload["values"] == {"document_no": "PO-1"}
    assert payload["saved_secret_keys"] == ["password"]
    assert payload["missing"] == ["token"]
    assert [s["executor"] for s in payload["steps"]] == ["worker", "lite"]
    assert "s3cret" not in json.dumps(result.meta, ensure_ascii=False)


def test_web_optional_inputs_still_open_form_and_no_input_runs_directly(monkeypatch):
    schema = {
        "type": "object",
        "properties": {
            "url": {"type": "string", "title": "地址", "default": "https://example.com"},
            "password": {"type": "string", "format": "password", "title": "密码"},
            "note": {"type": "string", "title": "备注"},
        },
    }
    wf = _agent_workflow("可选输入表单", inputs=schema)
    monkeypatch.setattr(
        service, "run_workflow",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("有输入项时 Web 不应直接启动")))
    tool = make_tool(FakeSession({}, session_id="chat1"))
    tool.set_interface_profile(SimpleNamespace(name="web"))
    empty = tool.execute(action="run", workflow_id=wf.id, inputs={})
    assert not empty.is_error and isinstance(empty.conclusion, Await)
    assert empty.meta["workflow_inputs"]["missing"] == []
    assert empty.meta["workflow_inputs"]["saved_secret_keys"] == []
    filled = tool.execute(action="run", workflow_id=wf.id,
                          inputs={"url": "https://x.test", "note": "备注"})
    assert filled.meta["workflow_inputs"]["values"] == {
        "url": "https://x.test", "note": "备注"}

    plain = _agent_workflow("无输入直接跑")
    captured = {}

    def fake_run(workspace_uuid, workflow_id, inputs=None, origin_session_id=""):
        captured.update(inputs=inputs, origin=origin_session_id)
        return SimpleNamespace(panel_session_id="wf-chat-2", workflow_run_id="run-x")

    monkeypatch.setattr(service, "run_workflow", fake_run)
    direct = tool.execute(action="run", workflow_id=plain.id)
    assert not direct.is_error, direct.output
    assert captured == {"inputs": None, "origin": "chat1"}
    assert direct.meta["workflow_link"]["session_id"] == "wf-chat-2"
    # 面板会话不挂跳转
    panel = make_tool(panel_session(plain.id, session_id="wf-chat-2"))
    panel.set_interface_profile(SimpleNamespace(name="web"))
    res = panel.execute(action="run", workflow_id=plain.id)
    assert not res.is_error and res.meta is None


def test_web_run_with_registered_script_workflow_starts(monkeypatch):
    wf = _script_workflow("已注册脚本")
    service.update_workflow_script(WS, wf.id, 0, SIMPLE_SCRIPT)
    service.register_workflow_scripts(WS, wf.id)
    captured = {}

    def fake_run(workspace_uuid, workflow_id, inputs=None, origin_session_id=""):
        captured.update(workflow=workflow_id, inputs=inputs)
        return SimpleNamespace(panel_session_id="p", workflow_run_id="r")

    monkeypatch.setattr(service, "run_workflow", fake_run)
    tool = make_tool(FakeSession({}, session_id="chat1"))
    tool.set_interface_profile(SimpleNamespace(name="web"))
    result = tool.execute(action="run", workflow_id=wf.id)
    assert not result.is_error
    assert captured == {"workflow": wf.id, "inputs": None}


def test_non_web_missing_inputs_and_need_secure_input(monkeypatch):
    wf = _agent_workflow("非 Web 缺参", inputs={
        "type": "object",
        "properties": {
            "document_no": {"type": "string", "title": "单据号"},
            "password": {"type": "string", "format": "password", "title": "密码"},
        },
        "required": ["document_no", "password"],
    })
    tool = make_tool(FakeSession({}, session_id="chat1"))

    # 只缺非敏感输入 → missing_inputs
    wf_plain = _agent_workflow("只缺非敏感", inputs=INPUT_SCHEMA)
    result = tool.execute(action="run", workflow_id=wf_plain.id, inputs={})
    assert result.is_error
    payload = json.loads(result.output)
    assert payload["error"] == "missing_inputs"
    assert payload["missing"][0]["key"] == "document_no"

    # 缺必填敏感输入且无已保存值 → need_secure_input（绝不索要密码）
    result = tool.execute(action="run", workflow_id=wf.id,
                          inputs={"document_no": "PO-1"})
    assert result.is_error
    payload = json.loads(result.output)
    assert payload["error"] == "need_secure_input"
    assert payload["secret_fields"] == [{"key": "password", "label": "密码"}]
    assert "Web" in payload["message"]

    # 已保存敏感值 → 不拦截，启动调用只带非敏感 inputs
    store.save_secrets(WS, wf.id, {"password": "saved-pw"})
    captured = {}

    def fake_run(workspace_uuid, workflow_id, inputs=None, origin_session_id=""):
        captured.update(inputs=inputs, origin=origin_session_id)
        return SimpleNamespace(panel_session_id="p", workflow_run_id="r")

    monkeypatch.setattr(service, "run_workflow", fake_run)
    ok = tool.execute(action="run", workflow_id=wf.id,
                      inputs={"document_no": "PO-1"})
    assert not ok.is_error, ok.output
    assert captured == {"inputs": {"document_no": "PO-1"}, "origin": "chat1"}


# ── run_step / stop / fork / send_to_user / delete ─────────


def test_run_step_dispatches_with_origin_and_validation(monkeypatch):
    wf = _agent_workflow("按步重跑")
    tool = make_tool(FakeSession({}, session_id="chat1"))
    missing = tool.execute(action="run_step", workflow_id=wf.id)
    assert missing.is_error and "step" in missing.output
    calls = []
    monkeypatch.setattr(
        service, "run_workflow_step",
        lambda ws, wid, step, origin_session_id="": calls.append(
            (ws, wid, step, origin_session_id)) or SimpleNamespace(
            status="running", outcome="", workflow_run_id="r2",
            panel_session_id="p2"))
    result = tool.execute(action="run_step", workflow_id=wf.id, step=0)
    assert not result.is_error, result.output
    payload = json.loads(result.output)
    assert payload["workflow_run_id"] == "r2"
    assert calls == [(WS, wf.id, 0, "chat1")]
    assert result.meta["workflow_link"]["session_id"] == "p2"


def test_stop_fork_send_to_user_and_delete(monkeypatch):
    import core.outbox as outbox

    wf = _agent_workflow("管理动作")
    tool = make_tool(FakeSession({}, session_id="chat1"))
    monkeypatch.setattr(service, "stop_workflow", lambda ws, wid: True)
    stopped = json.loads(tool.execute(action="stop", workflow_id=wf.id).output)
    assert stopped == {"ok": True, "stopped": True}

    monkeypatch.setattr(
        service, "fork_workflow",
        lambda ws, wid: SimpleNamespace(id="new12345", name="管理动作（副本）"))
    fork = json.loads(tool.execute(action="fork", workflow_id=wf.id).output)
    assert fork["workflow_id"] == "new12345"

    monkeypatch.setattr(service, "collect_result_files",
                        lambda ws, wid: [{"path": "C:/ws/summary.md", "note": "运行总结"}])
    captured = {}

    def fake_enqueue(session_key, entries, limit=None):
        captured.update(key=session_key, entries=entries)
        return SimpleNamespace(accepted=["C:/ws/summary.md"],
                               duplicates=[], overflow=False)

    monkeypatch.setattr(outbox, "enqueue_files", fake_enqueue)
    sent = tool.execute(action="send_to_user", workflow_id=wf.id)
    assert not sent.is_error
    assert captured["key"] == f"{WS}:chat1"
    assert captured["entries"][0][0].endswith("summary.md")


def test_delete_unbinds_only_bound_workflow():
    current = _agent_workflow("当前工作流")
    other = _agent_workflow("别的工作流")
    session = panel_session(current.id)
    session.metadata = {"workflow_panel": {"workflow_id": current.id}}
    session.save = lambda force=False: None
    tool = make_tool(session)
    result = tool.execute(action="delete", workflow_id=other.id)
    assert not result.is_error, result.output
    assert store.load_workflow(WS, other.id) is None
    assert session.metadata["workflow_panel"]["workflow_id"] == current.id
    assert store.load_workflow(WS, current.id) is not None

    deleted = tool.execute(action="delete")
    assert not deleted.is_error
    assert store.load_workflow(WS, current.id) is None
    assert session.metadata["workflow_panel"]["workflow_id"] == ""
    assert session.name == "[工作流面板] 新建工作流"


def test_update_inputs_and_update_schema_cleanup():
    wf = _script_workflow("输入维护")
    tool = make_tool(panel_session(wf.id))
    result = tool.execute(action="update_inputs", input_schema={
        "type": "object",
        "properties": {
            "document_no": {"type": "string", "title": "单据号"},
            "day": {"type": "string", "format": "date", "title": "日期"},
        },
        "required": ["day"],
    })
    assert not result.is_error, result.output
    updated = store.load_workflow(WS, wf.id)
    assert list(updated.inputs["properties"]) == ["document_no", "day"]
    assert updated.inputs["required"] == ["day"]
    assert updated.inputs["properties"]["day"]["format"] == "date"


def test_workflow_tool_visibility_blocks_step_sessions():
    from core.tools.registry import workflow_tool_allowed

    assert workflow_tool_allowed(
        SimpleNamespace(metadata={"workflow_panel": {"workflow_id": "wf1"}}))
    assert workflow_tool_allowed(SimpleNamespace(metadata={}))
    assert not workflow_tool_allowed(
        SimpleNamespace(metadata={"workflow": {"workflow_id": "wf1"}}))


def test_workflow_tool_deferred_in_normal_and_active_in_panel_session(config, tmp_path):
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

def test_workflow_tool_survives_step_session_initial_then_panel_attach(config, tmp_path):
    """初始会话是隐藏步骤会话时 workflow 实例仍须存在，切到面板会话后可用。"""
    from core.session.session import SessionStore
    from core.session.session_runner import SessionRunner
    from core.tools import get_tool_by_name

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    step = SessionStore("step-test", sessions_dir)
    step.metadata["workflow"] = {"workflow_id": "wf1", "step_id": "s1"}
    runner = SessionRunner(config, role="master", cwd=str(tmp_path),
                           workspace_uuid="test", initial_session=step)

    tool = get_tool_by_name(runner.tools, "workflow")
    assert tool is not None
    ts = get_tool_by_name(runner.tools, "tool_search")
    assert "workflow" not in {s["name"] for s in runner.tool_schemas}
    assert "workflow" not in {t.name for t in ts.searchable_tools}

    panel = SessionStore("panel-test", sessions_dir)
    panel.metadata["workflow_panel"] = {"workflow_id": "wf1"}
    runner.attach_session(panel)
    assert "workflow" in {s["name"] for s in runner.tool_schemas}
    assert "workflow" in {t.name for t in ts.searchable_tools}

    normal = SessionStore("normal-test", sessions_dir)
    runner.attach_session(normal)
    assert "workflow" in runner._deferred_names
    assert "workflow" in {t.name for t in ts.searchable_tools}
