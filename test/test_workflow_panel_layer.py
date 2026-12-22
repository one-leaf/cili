"""workflow_panel 动态 user layer：只对维护会话渲染。"""

from types import SimpleNamespace

from core.prompt.prompt_builder import _gen_workflow_panel
from core.workflows import store

WS = "test"


def make_runner(session):
    session.metadata = getattr(session, "metadata", {})
    return SimpleNamespace(session=session, workspace_uuid=WS)


def test_unbound_panel_points_to_sidebar():
    session = SimpleNamespace(metadata={"workflow_panel": {"workflow_id": ""}}, session_id="s")
    message = _gen_workflow_panel(make_runner(session))
    assert message is not None
    assert "workflow.create" not in message["content"]
    assert "侧栏" in message["content"]


def test_empty_draft_prompts_update():
    workflow = store.create_workflow(WS, {"version": 3, "name": "未命名工作流", "steps": []})
    session = SimpleNamespace(metadata={"workflow_panel": {"workflow_id": workflow.id}},
                              session_id="s")
    message = _gen_workflow_panel(make_runner(session))
    content = message["content"]
    assert "空草稿" in content
    assert "workflow.update" in content


def test_bound_panel_renders_workflow():
    workflow = store.create_workflow(WS, {
        "version": 3,
        "name": "季度财报分析",
        "description": "总目标",
        "steps": [
            {"name": "收集数据", "requirement": "读 data/raw", "executor": "script",
             "outputs": ["rows"], "sources": []},
            {"name": "清洗数据", "requirement": "输出 clean.csv", "executor": "worker",
             "outputs": ["clean_path"], "sources": [0]},
        ],
    })
    session = SimpleNamespace(metadata={"workflow_panel": {"workflow_id": workflow.id}},
                              session_id="s")
    message = _gen_workflow_panel(make_runner(session))
    content = message["content"]
    assert "季度财报分析" in content
    assert "1. 收集数据" in content
    assert "执行器：script" in content
    assert "脚本状态：unregistered" in content
    assert "来源：1" in content  # 第二个步骤来源显示序号
    assert "运行状态：idle" in content
    assert "workflow.update_script" in content
    assert "workflow.register" in content
    assert "submit_step_result" in content
    assert "web_task" not in content
    assert "workflow_agent" not in content


def test_other_sessions_get_no_layer():
    session = SimpleNamespace(metadata={}, session_id="s")
    assert _gen_workflow_panel(make_runner(session)) is None