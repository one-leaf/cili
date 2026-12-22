"""工作流存储：工作流/状态读写、运行日志与保留策略。"""

import time

from core.workflows import store
from core.workflows.model import StepState

WS = "test"


def sample_payload():
    return {
        "name": "测试工作流",
        "description": "desc",
        "steps": [
            {"name": "第一步", "requirement": "做事", "sources": []},
            {"name": "第二步", "requirement": "接着做", "sources": [0]},
        ],
    }


def test_create_load_list_and_delete():
    workflow = store.create_workflow(WS, sample_payload())
    from core.workflows.model import is_short_id
    assert is_short_id(workflow.id)
    loaded = store.load_workflow(WS, workflow.id)
    assert loaded is not None and loaded.name == "测试工作流"
    assert loaded.steps[1].sources == [loaded.steps[0].id]

    items = store.list_workflows(WS)
    assert any(item["workflow"]["id"] == workflow.id for item in items)

    assert store.delete_workflow(WS, workflow.id) is True
    assert store.load_workflow(WS, workflow.id) is None


def test_create_normalizes_step_io_paths():
    payload = sample_payload()
    payload["steps"][0]["outputs"] = [
        "runs/{run_id}/steps/0/result.md", "out/report.md"]
    workflow = store.create_workflow(WS, payload)
    loaded = store.load_workflow(WS, workflow.id)
    assert loaded is not None
    assert loaded.steps[0].outputs == ["out/report.md"]


def test_update_preserves_created_at():
    workflow = store.create_workflow(WS, sample_payload())
    time.sleep(0.01)
    updated = store.update_workflow(WS, workflow.id, {**sample_payload(), "name": "改名"})
    assert updated.name == "改名"
    assert updated.created_at == workflow.created_at


def test_state_roundtrip():
    workflow = store.create_workflow(WS, sample_payload())
    state = store.load_state(WS, workflow.id)
    state.status = "running"
    state.items["abc"] = StepState(status="running", session_id="s1",
                                   phase="running", current_tool="bash")
    store.save_state(WS, workflow.id, state)
    again = store.load_state(WS, workflow.id)
    assert again.status == "running"
    assert again.items["abc"].current_tool == "bash"


def test_invalid_workflow_id_is_rejected():
    assert store.load_workflow(WS, "../etc") is None
    assert store.load_workflow(WS, "no-such") is None


def test_create_sets_owner_and_update_preserves():
    workflow = store.create_workflow(WS, sample_payload())
    assert workflow.owner.get("owner_node_id")

    workflow.owner = {
        "owner_node_id": "other-node", "owner_node_name": "Other",
        "owner_user_id": "", "owner_user_label": "",
    }
    store.save_workflow(WS, workflow)

    updated = store.update_workflow(WS, workflow.id, {
        "name": "改名", "steps": [{"name": "一", "requirement": "做", "sources": []}],
    })
    assert updated.owner["owner_node_id"] == "other-node"


def test_secrets_save_load_and_cleanup():
    workflow = store.create_workflow(WS, sample_payload())
    assert store.load_secrets(WS, workflow.id) == {}

    store.save_secrets(WS, workflow.id, {"pwd": "s3cret"})
    assert store.secrets_path(WS, workflow.id).exists()
    assert store.load_secrets(WS, workflow.id) == {"pwd": "s3cret"}

    # 空敏感项清掉文件；删除工作流一并清 runtime/secrets.json
    store.save_secrets(WS, workflow.id, {})
    assert not store.secrets_path(WS, workflow.id).exists()

    store.save_secrets(WS, workflow.id, {"pwd": "s3cret"})
    assert store.delete_workflow(WS, workflow.id) is True
    assert not store.secrets_path(WS, workflow.id).exists()
