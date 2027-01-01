"""工作流路由：直接调用端点函数（仓库约定，不用 TestClient）。"""

import asyncio
from pathlib import Path

import pytest

from core.config import get_workspace_data_dir
from core.workflows import service, store
from core.workflows.model import WorkflowValidationError
from web import routes_workflows

WS = "test"


def ws_dir():
    return Path(get_workspace_data_dir(WS))


def call(coro):
    return asyncio.run(coro)


def test_crud_endpoints():
    created = call(routes_workflows.create_workflow(WS, {
        "version": 3, "name": "路由工作流",
        "steps": [
            {"name": "一", "requirement": "做事", "executor": "worker", "sources": []},
            {"name": "二", "requirement": "接着做", "executor": "worker", "sources": [0]},
        ],
    }, ws_dir=ws_dir()))
    workflow_id = created["workflow"]["id"]

    detail = call(routes_workflows.get_workflow(WS, workflow_id, ws_dir=ws_dir()))
    assert detail["workflow"]["name"] == "路由工作流"
    assert detail["state"]["status"] == "idle"

    updated = call(routes_workflows.update_workflow(WS, workflow_id, {
        "version": 3, "name": "改名",
        "steps": [
            {"name": "一", "requirement": "做事", "executor": "worker", "sources": []},
        ],
    }, ws_dir=ws_dir()))
    assert updated["workflow"]["name"] == "改名"

    listed = call(routes_workflows.list_workflows(WS, ws_dir=ws_dir()))
    assert any(item["workflow"]["id"] == workflow_id for item in listed["workflows"])

    deleted = call(routes_workflows.delete_workflow(WS, workflow_id, ws_dir=ws_dir()))
    assert deleted["ok"] is True


def test_panel_session_is_the_only_conversation():
    workflow = service.create_workflow(WS, {
        "version": 3, "name": "会话工作流",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })
    panel = call(routes_workflows.panel_session(WS, {"workflow_id": workflow.id}, ws_dir=ws_dir()))
    assert panel["session_id"]
    again = call(routes_workflows.panel_session(WS, {"workflow_id": workflow.id}, ws_dir=ws_dir()))
    assert again["session_id"] == panel["session_id"]

    binding = call(routes_workflows.panel_session_binding(
        WS, panel["session_id"], ws_dir=ws_dir()))
    assert binding["workflow_id"] == workflow.id
    assert service.get_state(WS, workflow.id).panel_session_id == panel["session_id"]


def test_update_workflow_keeps_last_run_state():
    from core.workflows.model import StepState

    workflow = service.create_workflow(WS, {
        "version": 3, "name": "保留状态",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })
    state = store.load_state(WS, workflow.id)
    state.status = "failed"
    state.started_at = "2026-01-01 00:00:00"
    state.finished_at = "2026-01-01 00:01:00"
    state.current_index = 0
    state.run_inputs = {"x": "y"}
    state.items[workflow.steps[0].id] = StepState(status="failed", error="boom")
    store.save_state(WS, workflow.id, state)

    service.update_workflow(WS, workflow.id, {
        "version": 3, "name": "保留状态改",
        "steps": [{
            "id": workflow.steps[0].id, "name": "一改",
            "requirement": "做事 2", "executor": "worker", "sources": [],
        }],
    })

    again = store.load_state(WS, workflow.id)
    assert again.status == "failed"
    assert again.started_at == "2026-01-01 00:00:00"
    assert again.run_inputs == {"x": "y"}
    assert again.items[workflow.steps[0].id].status == "failed"
    assert service.get_workflow(WS, workflow.id).name == "保留状态改"


def test_panel_session_without_workflow_creates_reusable_draft():
    panel = call(routes_workflows.panel_session(WS, {}, ws_dir=ws_dir()))
    assert panel["workflow_id"]
    workflow = service.get_workflow(WS, panel["workflow_id"])
    assert workflow.steps == []

    again = call(routes_workflows.panel_session(WS, {}, ws_dir=ws_dir()))
    assert again["workflow_id"] == panel["workflow_id"]
    assert again["session_id"] == panel["session_id"]


def test_legacy_unbound_panel_session_is_adopted():
    from core.config import get_workspace_sessions_dir
    from core.session.session import SessionStore
    from core.workflows.sessions import ensure_panel_session

    sessions_dir = get_workspace_sessions_dir(WS)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    legacy = SessionStore.create_new_session(
        sessions_dir, "[工作流面板] 新建工作流",
        metadata={"hidden": True, "workflow_panel": {"workflow_id": ""}})

    workflow = service.create_workflow(WS, {"version": 3, "name": "草稿", "steps": []})
    state = store.load_state(WS, workflow.id)
    state.panel_session_id = ""
    store.save_state(WS, workflow.id, state)
    session = ensure_panel_session(WS, workflow, state)
    assert session.session_id == legacy.session_id
    reloaded = SessionStore.load_session(legacy.session_id, sessions_dir)
    assert reloaded.metadata["workflow_panel"]["workflow_id"] == workflow.id


def test_named_empty_workflow_is_not_reused_as_draft():
    named = service.create_workflow(WS, {"version": 3, "name": "我的草稿", "steps": []})
    draft = service.get_or_create_draft(WS)
    assert draft.id != named.id


def test_panel_session_of_deleted_workflow_is_removed():
    from core.config import get_workspace_sessions_dir
    from core.session.session import SessionStore
    from core.workflows.sessions import ensure_panel_session

    workflow = service.create_workflow(WS, {
        "version": 3, "name": "将被删除",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })
    state = store.load_state(WS, workflow.id)
    state.panel_session_id = ""
    store.save_state(WS, workflow.id, state)
    session = ensure_panel_session(WS, workflow, state)
    old_session_id = session.session_id

    service.delete_workflow(WS, workflow.id)
    sessions_dir = get_workspace_sessions_dir(WS)
    assert SessionStore.load_session(old_session_id, sessions_dir) is None
    draft = service.create_workflow(WS, {"version": 3, "name": "未命名工作流", "steps": []})
    draft_state = store.load_state(WS, draft.id)
    draft_state.panel_session_id = ""
    store.save_state(WS, draft.id, draft_state)
    adopted = ensure_panel_session(WS, draft, draft_state)
    assert adopted.session_id != old_session_id
    assert adopted.metadata["workflow_panel"]["workflow_id"] == draft.id


def test_delete_purges_step_sessions_and_unbinds_active_panel():
    from core.config import get_workspace_sessions_dir
    from core.session.session import SessionStore
    from core.session.session_purge import purge_session
    from core.workflows.sessions import ensure_panel_session, workflow_metadata

    workflow = service.create_workflow(WS, {
        "version": 3, "name": "会话清理",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })
    state = store.load_state(WS, workflow.id)
    state.panel_session_id = ""
    store.save_state(WS, workflow.id, state)
    panel = ensure_panel_session(WS, workflow, state)
    panel.add_message("user", "删除前的面板对话")
    panel.save(force=True)
    sessions_dir = get_workspace_sessions_dir(WS)
    step = SessionStore.create_new_session(
        sessions_dir, "[工作流] 步骤",
        metadata=workflow_metadata(workflow.id, step_id="s1", executor="worker"))
    step.save(force=True)
    other = SessionStore.create_new_session(
        sessions_dir, "[工作流] 其他",
        metadata=workflow_metadata("deadbeef", step_id="s1", executor="worker"))
    other.save(force=True)
    try:
        service.delete_workflow(
            WS, workflow.id, keep_session_id=panel.session_id)
        unbound = SessionStore.load_session(panel.session_id, sessions_dir)
        assert unbound is not None
        assert unbound.metadata["workflow_panel"] == {"workflow_id": ""}
        assert unbound.name == "[工作流面板] 新建工作流"
        assert SessionStore.load_session(step.session_id, sessions_dir) is None
        assert SessionStore.load_session(other.session_id, sessions_dir) is not None
    finally:
        purge_session(WS, other.session_id, sessions_dir)


def test_panel_session_binding_ignores_missing_workflow():
    from core.config import get_workspace_sessions_dir
    from core.session.session import SessionStore
    from core.session.session_purge import purge_session

    sessions_dir = get_workspace_sessions_dir(WS)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session = SessionStore.create_new_session(
        sessions_dir, "[工作流面板] 旧会话",
        metadata={"hidden": True, "workflow_panel": {"workflow_id": "deadbeef"}})
    session.save(force=True)
    try:
        binding = call(routes_workflows.panel_session_binding(
            WS, session.session_id, ws_dir=ws_dir()))
        assert binding["workflow_id"] == ""
    finally:
        purge_session(WS, session.session_id, sessions_dir)


def test_empty_draft_cannot_run():
    workflow = service.create_workflow(WS, {"version": 3, "name": "未命名工作流", "steps": []})
    with pytest.raises(WorkflowValidationError):
        service.run_workflow(WS, workflow.id, {})


def test_step_execution_fallback_slices_step_prompt():
    from core.session.session import SessionStore
    from web.session_history import _step_session_execution
    sessions_dir = get_workspace_data_dir(WS) / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    step = SessionStore.create_new_session(
        sessions_dir, "[工作流] 步骤", metadata={"hidden": True,
                                              "workflow": {"workflow_id": "x", "subworkflow_id": "y"}})
    step.add_message("user", "继承来的上游上下文")
    step.add_message("user", "# 工作流「示例」· 第 1/2 步：收集数据\n\n## 本步要求\n做事")
    step.add_message("assistant", "完成，产出 report.csv")
    step.save(force=True)

    payload = _step_session_execution(step.session_id, sessions_dir)
    assert payload is not None
    assert payload["metadata"]["step_session_id"] == step.session_id
    assert payload["messages"][0]["content"].startswith("# 工作流「")
    assert "继承来的上游上下文" not in str(payload["messages"])

    normal = SessionStore.create_new_session(sessions_dir, "普通会话")
    normal.add_message("user", "你好")
    normal.save(force=True)
    assert _step_session_execution(normal.session_id, sessions_dir) is None


def test_step_execution_fallback_skips_injected_blocks():
    """步骤会话首条 user 前面会有记忆/接口注入 block：仍要识别出步骤提示词。"""
    import secrets

    from core.session.session import SessionStore
    from web.session_history import _step_session_execution
    sessions_dir = get_workspace_data_dir(WS) / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    # 旧格式会话才把注入块下标写进 messages.jsonl 行 meta
    step = SessionStore(f"legacy-step-{secrets.token_hex(3)}", sessions_dir)
    step._new_format = False
    step.name = "[工作流] 步骤"
    step.metadata.update({"hidden": True,
                          "workflow": {"workflow_id": "x", "step_id": "s1"}})
    step.add_message("user", [
        {"type": "text", "text": "<system-reminder>memory</system-reminder>"},
        {"type": "text", "text": "# 工作流「示例」· 第 1/2 步：收集数据\n\n## 本步要求\n做事"},
    ], meta={"injected_blocks": [0], "real_input_block": 1})
    step.add_message("assistant", "完成")
    step.save(force=True)

    payload = _step_session_execution(step.session_id, sessions_dir)
    assert payload is not None
    assert payload["metadata"]["step_session_id"] == step.session_id
    assert len(payload["messages"]) == 2


def test_step_execution_redacts_password_for_ui():
    """步骤会话原始轨迹保留真实密码（执行器需要），返回给 UI 前替换为 ***。"""
    import json

    from core.session.session import SessionStore
    from web.session_history import _step_session_execution, redact_workflow_secrets

    workflow = store.create_workflow(WS, {
        "version": 3, "name": "脱敏",
        "inputs": {"type": "object", "properties": {
            "password": {"type": "string", "title": "登录密码"}}},
        "steps": [{"name": "登录", "requirement": "登录", "executor": "worker", "sources": []}],
    })
    assert workflow.inputs["properties"]["password"]["format"] == "password"
    store.save_secrets(WS, workflow.id, {"password": "s3cret"})
    sessions_dir = get_workspace_data_dir(WS) / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    step = SessionStore.create_new_session(
        sessions_dir, "[工作流] 步骤",
        metadata={"hidden": True,
                  "workflow": {"workflow_id": workflow.id, "step_id": "s1"}})
    step.add_message(
        "user",
        "# 工作流「脱敏」· 第 1/1 步：登录\n\n## 运行参数（用户提供）\n- 登录密码：s3cret")
    step.add_message("assistant", [{
        "type": "tool_use", "id": "call1", "name": "browser_fill_form",
        "input": {"fields": {"password": "s3cret"}},
    }])
    step.save(force=True)

    payload = _step_session_execution(step.session_id, sessions_dir)
    assert payload is not None
    assert payload["metadata"]["workflow_id"] == workflow.id
    assert "s3cret" in json.dumps(payload["messages"], ensure_ascii=False)
    metadata = {"workflow": {"workflow_id": workflow.id}}
    redacted = redact_workflow_secrets(payload["messages"], WS, metadata)
    dumped = json.dumps(redacted, ensure_ascii=False)
    assert "s3cret" not in dumped
    assert "***" in dumped

    # secrets.json 为空时不再回退 state.run_inputs（v3 无旧明文兼容）
    store.save_secrets(WS, workflow.id, {})
    state = store.load_state(WS, workflow.id)
    state.run_inputs = {"password": "s3cret"}
    store.save_state(WS, workflow.id, state)
    redacted_old = redact_workflow_secrets(payload["messages"], WS, metadata)
    assert "s3cret" in json.dumps(redacted_old, ensure_ascii=False)


def test_panel_session_is_reused_across_runs():
    from core.workflows.sessions import ensure_panel_session
    workflow = service.create_workflow(WS, {
        "version": 3, "name": "唯一对话",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })
    first = ensure_panel_session(WS, workflow, store.load_state(WS, workflow.id))
    first.add_message("user", "第一次运行")
    first.save(force=True)
    again = ensure_panel_session(WS, workflow, store.load_state(WS, workflow.id))
    assert again.session_id == first.session_id
    assert any(m.get("content") == "第一次运行" for m in again.messages)


def test_run_requires_declared_inputs():
    from fastapi import HTTPException
    workflow = service.create_workflow(WS, {
        "version": 3, "name": "需要单据号",
        "inputs": {"type": "object", "properties": {
            "document_no": {"type": "string", "title": "单据号"}}, "required": ["document_no"]},
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })
    with pytest.raises(HTTPException) as exc:
        call(routes_workflows.run_workflow(
            WS, workflow.id, {"inputs": {}}, ws_dir=ws_dir()))
    assert exc.value.status_code == 400
    assert "单据号" in str(exc.value.detail)


def test_service_run_validates_and_passes_inputs(monkeypatch):
    from types import SimpleNamespace

    from core.workflows import runner as runner_mod

    workflow = service.create_workflow(WS, {
        "version": 3, "name": "运行参数",
        "inputs": {"type": "object", "properties": {
            "document_no": {"type": "string", "title": "单据号"}}, "required": ["document_no"]},
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })
    captured = {}

    def fake_start(workspace_uuid, wf, state, inputs=None, origin_session_id=""):
        captured.update(inputs=inputs, origin=origin_session_id)
        return SimpleNamespace()

    monkeypatch.setattr(runner_mod, "is_workflow_running", lambda *a, **k: False)
    monkeypatch.setattr(runner_mod, "start_workflow_runner", fake_start)
    state = service.run_workflow(WS, workflow.id,
                                 inputs={"document_no": "PO-9"},
                                 origin_session_id="chat1")
    assert captured == {"inputs": {"document_no": "PO-9"}, "origin": "chat1"}
    assert state.origin_session_id == "chat1"


def test_hidden_flag_roundtrip_and_update_preserves():
    created = call(routes_workflows.create_workflow(WS, {
        "version": 3, "name": "隐藏工作流",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    }, ws_dir=ws_dir()))
    workflow_id = created["workflow"]["id"]
    assert created["workflow"]["hidden"] is False

    hidden = call(routes_workflows.set_workflow_hidden(
        WS, workflow_id, {"hidden": True}, ws_dir=ws_dir()))
    assert hidden == {"ok": True, "hidden": True}

    listed = call(routes_workflows.list_workflows(WS, ws_dir=ws_dir()))
    item = next(i for i in listed["workflows"] if i["workflow"]["id"] == workflow_id)
    assert item["workflow"]["hidden"] is True

    # 面板编辑（只提交定义字段，不带 hidden）不应重置隐藏状态
    call(routes_workflows.update_workflow(WS, workflow_id, {
        "version": 3, "name": "隐藏工作流改",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    }, ws_dir=ws_dir()))
    detail = call(routes_workflows.get_workflow(WS, workflow_id, ws_dir=ws_dir()))
    assert detail["workflow"]["hidden"] is True
    assert detail["workflow"]["name"] == "隐藏工作流改"

    # 取消隐藏
    call(routes_workflows.set_workflow_hidden(
        WS, workflow_id, {"hidden": False}, ws_dir=ws_dir()))
    detail = call(routes_workflows.get_workflow(WS, workflow_id, ws_dir=ws_dir()))
    assert detail["workflow"]["hidden"] is False


def test_owner_only_can_modify_and_others_can_fork():
    from fastapi import HTTPException

    from core.session.session_owner import is_mine
    from core.workflows import service

    workflow = service.create_workflow(WS, {
        "version": 3, "name": "归属工作流",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })
    assert is_mine(workflow.owner) is True

    # 模拟另一位用户创建的工作流
    workflow.owner = {
        "owner_node_id": "other-node", "owner_node_name": "Other",
        "owner_user_id": "other-user", "owner_user_label": "Other",
    }
    store.save_workflow(WS, workflow)

    with pytest.raises(service.WorkflowForbiddenError):
        service.update_workflow(WS, workflow.id, {
            "version": 3, "name": "改名", "steps": [],
        })
    with pytest.raises(service.WorkflowForbiddenError):
        service.delete_workflow(WS, workflow.id)

    forked = service.fork_workflow(WS, workflow.id)
    assert forked.id != workflow.id
    assert forked.name.endswith("（副本）")
    assert is_mine(forked.owner) is True
    assert forked.steps and forked.steps[0].name == "一"

    # 路由层把禁止修改映射成 403
    with pytest.raises(HTTPException) as excinfo:
        call(routes_workflows.update_workflow(WS, workflow.id, {
            "version": 3, "name": "改名", "steps": [],
        }, ws_dir=ws_dir()))
    assert excinfo.value.status_code == 403

    copied = call(routes_workflows.fork_workflow(WS, workflow.id, ws_dir=ws_dir()))
    assert copied["workflow"]["owner"]["owner_mine"] is True


def test_draft_does_not_reuse_other_users_draft():
    from core.session.session_owner import is_mine
    from core.workflows import service

    draft = service.create_workflow(WS, {
        "version": 3, "name": service.DRAFT_WORKFLOW_NAME, "description": "", "steps": [],
    })
    draft.owner = {
        "owner_node_id": "other-node", "owner_node_name": "Other",
        "owner_user_id": "other-user", "owner_user_label": "Other",
    }
    store.save_workflow(WS, draft)

    created = service.get_or_create_draft(WS)
    assert created.id != draft.id
    assert is_mine(created.owner) is True


def test_create_ignores_spoofed_owner_and_copies_are_unique():
    from core.session.session_owner import is_mine
    from core.workflows import service

    workflow = service.create_workflow(WS, {
        "version": 3, "name": "伪造归属",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
        "owner": {"owner_node_id": "other-node", "owner_user_id": "other-user"},
    })
    assert is_mine(workflow.owner) is True

    first = service.fork_workflow(WS, workflow.id)
    second = service.fork_workflow(WS, workflow.id)
    assert first.name.endswith("（副本）")
    assert second.name.endswith("（副本 2）")
    assert first.id != second.id


def _script_detail_workflow():
    workflow = service.create_workflow(WS, {
        "version": 3, "name": "脚本详情",
        "inputs": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "title": "网址"},
                "pwd": {"type": "string", "format": "password", "title": "密码"},
            },
            "required": ["url"],
        },
        "steps": [{
            "name": "采集", "requirement": "r", "executor": "script",
            "outputs": ["answer"], "timeout_seconds": 30,
        }],
    })
    return workflow


def test_detail_exposes_script_fields_stats_result_and_saved_keys():
    import json

    from core.workflows.model import StepState
    from core.ws.workspaces import get_workspace_cwd

    workflow = _script_detail_workflow()
    step = workflow.steps[0]
    detail = call(routes_workflows.get_workflow(WS, workflow.id, ws_dir=ws_dir()))
    wf_step = detail["workflow"]["steps"][0]
    assert wf_step["script_path"] == (
        f".cili/workflows/{workflow.id}/steps/{step.id}/script.py")
    assert wf_step["stats"]["status"] == "unregistered"
    assert [f["key"] for f in detail["input_fields"]] == ["url", "pwd"]
    assert detail["input_fields"][1]["kind"] == "password"
    assert detail["saved_secret_keys"] == []
    assert detail["static_errors"]
    assert detail["is_running"] is False

    service.update_workflow_script(WS, workflow.id, 0, "print('ok')\n")
    registered = service.register_workflow_scripts(WS, workflow.id)
    assert registered[0]["status"] == "ok"
    detail = call(routes_workflows.get_workflow(WS, workflow.id, ws_dir=ws_dir()))
    assert detail["workflow"]["steps"][0]["stats"]["status"] == "ok"
    assert detail["static_errors"] == []

    store.save_secrets(WS, workflow.id, {"pwd": "S3CR3T-keep"})
    detail = call(routes_workflows.get_workflow(WS, workflow.id, ws_dir=ws_dir()))
    assert detail["saved_secret_keys"] == ["pwd"]

    # 伪造一份含敏感值的步骤结果，验证详情/状态/列表接口都会脱敏
    ws_root = Path(get_workspace_cwd(WS))
    run_rel = f".cili/runtime/workflows/{workflow.id}/steps/{step.id}/runs/run_0001"
    run_dir = ws_root / run_rel
    run_dir.mkdir(parents=True, exist_ok=True)
    artifact_rel = f"workflows/x-{workflow.id}/artifacts/rid1/out.txt"
    (ws_root / artifact_rel).parent.mkdir(parents=True, exist_ok=True)
    (ws_root / artifact_rel).write_text("ok", encoding="utf-8")
    (run_dir / "result.json").write_text(json.dumps({
        "status": "done",
        "summary": "含敏感 S3CR3T-keep",
        "answer": "答案 S3CR3T-keep",
        "artifacts": [artifact_rel],
    }, ensure_ascii=False), encoding="utf-8")
    state = store.load_state(WS, workflow.id)
    state.status = "completed"
    state.outcome = "done"
    state.workflow_run_id = "20260101_000000_abcd"
    state.items[step.id] = StepState(
        status="done", executor="script", run_id="run_0001", run_dir=run_rel,
        result_path=f"{run_rel}/result.json", summary="含敏感 S3CR3T-keep",
    )
    store.save_state(WS, workflow.id, state)

    detail = call(routes_workflows.get_workflow(WS, workflow.id, ws_dir=ws_dir()))
    item = detail["state"]["items"][step.id]
    assert item["executor"] == "script"
    assert item["log_path"] == f"{run_rel}/log.txt"
    assert item["meta_path"] == f"{run_rel}/meta.json"
    assert item["result"]["outputs"] == {"answer": "答案 ***"}
    assert item["result"]["artifacts"] == [artifact_rel]
    assert item["result"]["summary"] == "含敏感 ***"
    assert "S3CR3T-keep" not in json.dumps(detail, ensure_ascii=False)

    state_payload = call(routes_workflows.get_state(WS, workflow.id, ws_dir=ws_dir()))
    assert state_payload["state"]["items"][step.id]["result"]["summary"] == "含敏感 ***"
    assert "S3CR3T-keep" not in json.dumps(state_payload, ensure_ascii=False)

    listed = call(routes_workflows.list_workflows(WS, ws_dir=ws_dir()))
    entry = next(i for i in listed["workflows"] if i["workflow"]["id"] == workflow.id)
    assert entry["workflow"]["steps"][0]["script_path"].endswith("/script.py")
    assert entry["workflow"]["steps"][0]["stats"]["status"] == "ok"
    assert entry["saved_secret_keys"] == ["pwd"]
    assert entry["state"]["outcome"] == "done"
    assert entry["state"]["workflow_run_id"] == "20260101_000000_abcd"
    assert entry["state"]["items"][step.id]["result"]["summary"] == "含敏感 ***"
    assert "S3CR3T-keep" not in json.dumps(listed, ensure_ascii=False)


def test_failed_step_hides_stale_result_file():
    import json

    from core.workflows.model import StepState
    from core.ws.workspaces import get_workspace_cwd

    workflow = _script_detail_workflow()
    step = workflow.steps[0]
    ws_root = Path(get_workspace_cwd(WS))
    run_rel = f".cili/runtime/workflows/{workflow.id}/steps/{step.id}/runs/run_0001"
    run_dir = ws_root / run_rel
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "result.json").write_text(json.dumps({
        "status": "done", "summary": "假成功", "answer": "x",
    }, ensure_ascii=False), encoding="utf-8")
    state = store.load_state(WS, workflow.id)
    state.status = "failed"
    state.outcome = "failed"
    state.items[step.id] = StepState(
        status="failed", executor="script", run_id="run_0001", run_dir=run_rel,
        result_path=f"{run_rel}/result.json", error="脚本退出码 1",
    )
    store.save_state(WS, workflow.id, state)

    detail = call(routes_workflows.get_workflow(
        WS, workflow.id, ws_dir=ws_dir()))
    item = detail["state"]["items"][step.id]
    assert item["status"] == "failed"
    assert "result" not in item


def test_agent_step_stats_restore_iterations():
    from core.workflows.model import StepState

    workflow = service.create_workflow(WS, {
        "version": 3, "name": "代理统计恢复",
        "steps": [{"name": "一", "requirement": "r", "executor": "worker"}],
    })
    step = workflow.steps[0]
    state = store.load_state(WS, workflow.id)
    state.status = "completed"
    state.outcome = "done"
    state.items[step.id] = StepState(
        status="done", executor="worker", run_id="run_0001",
        iterations=4, summary="ok",
    )
    store.save_state(WS, workflow.id, state)
    detail = call(routes_workflows.get_workflow(
        WS, workflow.id, ws_dir=ws_dir()))
    item = detail["state"]["items"][step.id]
    assert item["stats"]["iterations"] == 4


def test_run_endpoint_forwards_clear_secrets_and_maps_gate_errors(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from core.workflows import runner as runner_mod
    from core.workflows import service as service_mod

    workflow = _script_detail_workflow()
    captured = {}

    def fake_run(ws, wid, inputs=None, origin_session_id="", clear_secrets=None):
        captured.update(ws=ws, wid=wid, inputs=inputs,
                        origin=origin_session_id, clear_secrets=clear_secrets)
        return SimpleNamespace(status="running", outcome="partial",
                               workflow_run_id="rid-1")

    monkeypatch.setattr(service_mod, "run_workflow", fake_run)
    result = call(routes_workflows.run_workflow(WS, workflow.id, {
        "inputs": {"url": "https://x"},
        "clear_secrets": ["pwd"],
        "origin_session_id": "chat1",
    }, ws_dir=ws_dir()))
    assert result == {"ok": True, "status": "running", "outcome": "partial",
                      "workflow_run_id": "rid-1"}
    assert captured == {
        "ws": WS, "wid": workflow.id, "inputs": {"url": "https://x"},
        "origin": "chat1", "clear_secrets": ["pwd"],
    }

    # 静态门（未注册脚本）→ 400
    monkeypatch.undo()
    with pytest.raises(HTTPException) as exc:
        call(routes_workflows.run_workflow(
            WS, workflow.id, {"inputs": {"url": "https://x"}}, ws_dir=ws_dir()))
    assert exc.value.status_code == 400
    assert "register" in exc.value.detail

    # 运行中 → 409
    monkeypatch.setattr(runner_mod, "is_workflow_running", lambda *a, **k: True)
    with pytest.raises(HTTPException) as exc:
        call(routes_workflows.run_workflow(
            WS, workflow.id, {"inputs": {"url": "https://x"}}, ws_dir=ws_dir()))
    assert exc.value.status_code == 409


def test_panel_workflow_missing_detects_invalid_or_empty():
    from core.workflows.sessions import panel_workflow_missing

    workflow = service.create_workflow(WS, {
        "version": 3, "name": "存在的工作流",
        "steps": [{"name": "一", "requirement": "做事", "executor": "worker", "sources": []}],
    })
    assert not panel_workflow_missing(
        WS, {"workflow_panel": {"workflow_id": workflow.id}})
    assert panel_workflow_missing(WS, {"workflow_panel": {"workflow_id": ""}})
    assert panel_workflow_missing(
        WS, {"workflow_panel": {"workflow_id": "deadbeef"}})
    assert not panel_workflow_missing(WS, {})
    # 旧版定义被 store 拒绝，等同工作流不可用（id 必须是合法 8 位十六进制）
    import shutil
    old_id = "0bad01d0"
    old_dir = store.workflow_dir(WS, old_id)
    old_dir.mkdir(parents=True, exist_ok=True)
    (old_dir / "workflow.json").write_text(
        f'{{"version": 1, "id": "{old_id}", "name": "旧版", "steps": []}}',
        encoding="utf-8",
    )
    try:
        assert panel_workflow_missing(
            WS, {"workflow_panel": {"workflow_id": old_id}})
    finally:
        shutil.rmtree(old_dir, ignore_errors=True)


def test_send_message_rejects_panel_session_without_workflow(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from core.workflows.sessions import PANEL_WORKFLOW_MISSING_MESSAGE
    from web import routes_chat
    from web.routes_chat import SendMessageRequest

    fake_runner = SimpleNamespace(session=SimpleNamespace(
        metadata={"workflow_panel": {"workflow_id": "deadbeef"}}))

    async def fake_get_runner(ws, sid):
        return fake_runner

    monkeypatch.setattr(routes_chat, "_get_or_create_runner", fake_get_runner)
    with pytest.raises(HTTPException) as exc:
        call(routes_chat.send_message(
            WS, "sess-stale", SendMessageRequest(content="hi")))
    assert exc.value.status_code == 409
    assert exc.value.detail == PANEL_WORKFLOW_MISSING_MESSAGE


def test_enqueue_rejects_panel_session_without_workflow():
    from fastapi import HTTPException

    from core.config import get_workspace_sessions_dir
    from core.session.session import SessionStore
    from core.workflows.sessions import PANEL_WORKFLOW_MISSING_MESSAGE
    from web import routes_chat
    from web.routes_chat import QueueRequest

    sessions_dir = get_workspace_sessions_dir(WS)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    session = SessionStore.create_new_session(
        sessions_dir, "[工作流面板] 旧会话",
        metadata={"hidden": True, "workflow_panel": {"workflow_id": "deadbeef"}},
    )
    with pytest.raises(HTTPException) as exc:
        call(routes_chat.enqueue_message(
            WS, session.session_id, QueueRequest(content="hi"), ws_dir=ws_dir()))
    assert exc.value.status_code == 409
    assert exc.value.detail == PANEL_WORKFLOW_MISSING_MESSAGE


def test_answer_ask_user_rejects_panel_session_without_workflow(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from core.workflows.sessions import PANEL_WORKFLOW_MISSING_MESSAGE
    from web import routes_ask_user
    from web.routes_ask_user import AnswerAskUserRequest

    fake_runner = SimpleNamespace(session=SimpleNamespace(
        metadata={"workflow_panel": {"workflow_id": "deadbeef"}}))

    async def fake_get_runner(ws, sid):
        return fake_runner

    monkeypatch.setattr(routes_ask_user, "_get_or_create_runner", fake_get_runner)
    with pytest.raises(HTTPException) as exc:
        call(routes_ask_user.answer_ask_user(
            WS, "sess-stale", AnswerAskUserRequest(tool_use_id="t1", answer="yes")))
    assert exc.value.status_code == 409
    assert exc.value.detail == PANEL_WORKFLOW_MISSING_MESSAGE
