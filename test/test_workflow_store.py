"""工作流存储：工作流/状态读写、运行日志与保留策略。"""

import json
import time

import pytest

from core.workflows import store
from core.workflows.model import StepState

WS = "test"


def sample_payload():
    return {
        "version": 3,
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


def test_create_normalizes_outputs_as_result_keys():
    payload = sample_payload()
    payload["steps"][0]["outputs"] = ["articles", "article_count"]
    workflow = store.create_workflow(WS, payload)
    loaded = store.load_workflow(WS, workflow.id)
    assert loaded is not None
    assert loaded.steps[0].outputs == ["articles", "article_count"]


def test_step_script_and_runtime_paths():
    workflow = store.create_workflow(WS, sample_payload())
    step_id = workflow.steps[0].id
    assert store.script_path(WS, workflow.id, step_id) == (
        store.workflow_dir(WS, workflow.id) / "steps" / step_id / "script.py"
    )
    assert store.step_runs_dir(WS, workflow.id, step_id) == (
        store.runtime_dir(WS, workflow.id) / "steps" / step_id / "runs"
    )
    assert store.step_stats_path(WS, workflow.id, step_id) == (
        store.runtime_dir(WS, workflow.id) / "steps" / step_id / "stats.json"
    )


def test_update_rejects_legacy_definition():
    workflow = store.create_workflow(WS, sample_payload())
    with pytest.raises(Exception):
        store.update_workflow(WS, workflow.id, {
            "name": "旧版", "steps": [{"name": "一", "requirement": "做"}],
        })
    # 磁盘上旧版定义加载为 None（定义损坏/不再支持）
    store.workflow_path(WS, workflow.id).write_text(
        '{"name": "旧版", "steps": [{"name": "一", "requirement": "做"}]}',
        encoding="utf-8",
    )
    assert store.load_workflow(WS, workflow.id) is None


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
        "version": 3, "name": "改名",
        "steps": [{"name": "一", "requirement": "做", "sources": []}],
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


def test_list_workflows_scans_only_valid_without_backup(caplog):
    import logging
    import shutil
    from pathlib import Path

    workflow = store.create_workflow(WS, sample_payload())
    legacy_id, corrupt_id = "0bad0001", "0bad0002"
    legacy_dir = store.workflow_dir(WS, legacy_id)
    corrupt_dir = store.workflow_dir(WS, corrupt_id)
    legacy_dir.mkdir(parents=True, exist_ok=True)
    corrupt_dir.mkdir(parents=True, exist_ok=True)
    legacy_path = store.workflow_path(WS, legacy_id)
    corrupt_path = store.workflow_path(WS, corrupt_id)
    legacy_path.write_text(json.dumps({
        "version": 1, "id": legacy_id, "name": "旧版", "steps": [],
    }, ensure_ascii=False), encoding="utf-8")
    corrupt_path.write_text("{broken", encoding="utf-8")
    try:
        with caplog.at_level(logging.WARNING, logger="core.workflows.store"):
            items = store.list_workflows(WS)
        ids = {item["workflow"]["id"] for item in items}
        assert workflow.id in ids
        assert legacy_id not in ids and corrupt_id not in ids
        assert "定义损坏" not in caplog.text
        # 扫描不生成损坏备份，也不改写原文件
        assert legacy_path.is_file()
        assert corrupt_path.read_text(encoding="utf-8") == "{broken"
        assert not list(Path(corrupt_dir).glob("*.corrupt-*"))
    finally:
        shutil.rmtree(legacy_dir, ignore_errors=True)
        shutil.rmtree(corrupt_dir, ignore_errors=True)
        store.delete_workflow(WS, workflow.id)


def test_delete_removes_runtime_and_all_result_dirs():
    from pathlib import Path

    from core.workflows import service
    from core.ws.workspaces import get_workspace_cwd

    workflow = store.create_workflow(WS, sample_payload())
    base = Path(get_workspace_cwd(WS)) / "workflows"
    cur_dir = base / f"新名字-{workflow.id}"
    old_dir = base / f"改名之前-{workflow.id}"
    unrelated = base / "别的工作流-12345678"
    for directory in (cur_dir, old_dir, unrelated):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "summary.md").write_text("summary", encoding="utf-8")
    state = store.load_state(WS, workflow.id)
    state.results_dir = f"workflows/{cur_dir.name}"
    store.save_state(WS, workflow.id, state)
    store.save_secrets(WS, workflow.id, {"pwd": "s3cret"})
    try:
        service.delete_workflow(WS, workflow.id)
        assert not store.workflow_dir(WS, workflow.id).exists()
        assert not store.runtime_dir(WS, workflow.id).exists()
        assert not cur_dir.exists()
        assert not old_dir.exists()
        assert unrelated.exists()
    finally:
        if unrelated.exists():
            import shutil
            shutil.rmtree(unrelated, ignore_errors=True)


def test_delete_legacy_definition_and_cleanup():
    from pathlib import Path

    from core.session.session_owner import owner_metadata
    from core.workflows import service
    from core.ws.workspaces import get_workspace_cwd

    legacy_id = "0bad00aa"
    directory = store.workflow_dir(WS, legacy_id)
    runtime = store.runtime_dir(WS, legacy_id)
    result = Path(get_workspace_cwd(WS)) / "workflows" / f"旧版工作流-{legacy_id}"
    for path in (directory, runtime, result):
        path.mkdir(parents=True, exist_ok=True)
    store.workflow_path(WS, legacy_id).write_text(json.dumps({
        "version": 1, "id": legacy_id, "name": "旧版工作流",
        "steps": [], "owner": owner_metadata(),
    }, ensure_ascii=False), encoding="utf-8")
    assert store.load_workflow(WS, legacy_id, warn=False) is None
    service.delete_workflow(WS, legacy_id)
    assert not directory.exists()
    assert not runtime.exists()
    assert not result.exists()
