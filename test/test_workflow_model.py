"""工作流模型 v3：version/executor/outputs/timeout、来源解析与状态结构。"""

import re

import pytest

from core.workflows.model import (
    DEFAULT_STEP_TIMEOUT_SECONDS,
    MAX_REQ,
    MAX_STEPS,
    WORKFLOW_VERSION,
    Workflow,
    WorkflowState,
    WorkflowValidationError,
    is_short_id,
    new_short_id,
)


def payload(**overrides):
    data = {
        "version": WORKFLOW_VERSION,
        "name": "季度财报分析",
        "description": "读取原始财报，清洗后产出报告。",
        "steps": [
            {"name": "收集财报数据", "requirement": "读取 data/raw，输出 report.csv", "sources": []},
            {"name": "清洗数据", "requirement": "输出 clean.csv", "sources": [0]},
            {"name": "撰写报告", "requirement": "输出 report.md", "sources": [0, 1]},
        ],
    }
    data.update(overrides)
    return data


def test_valid_workflow_and_positions_mapped_to_ids():
    workflow = Workflow.from_dict(payload())
    assert re.match(r"^[0-9a-f]{8}$", workflow.id)
    ids = [step.id for step in workflow.steps]
    assert all(is_short_id(i) for i in ids)
    assert len(set(ids)) == 3
    assert workflow.steps[1].sources == [ids[0]]
    assert workflow.steps[2].sources == [ids[0], ids[1]]
    assert workflow.version == 3
    assert workflow.to_dict()["version"] == 3


@pytest.mark.parametrize("version", [None, 1, 2, 4])
def test_version_3_required(version):
    data = payload()
    if version is None:
        data.pop("version")
    else:
        data["version"] = version
    with pytest.raises(WorkflowValidationError, match="version: 3"):
        Workflow.from_dict(data)


def test_explicit_ids_are_preserved():
    data = payload()
    data["steps"][0]["id"] = "1a2b3c4d"
    data["steps"][1]["id"] = "5e6f7a8b"
    data["steps"][2]["id"] = "9c0d1e2f"
    data["steps"][1]["sources"] = ["1a2b3c4d"]
    data["steps"][2]["sources"] = ["1a2b3c4d", "5e6f7a8b"]
    workflow = Workflow.from_dict(data)
    assert [s.id for s in workflow.steps] == ["1a2b3c4d", "5e6f7a8b", "9c0d1e2f"]


@pytest.mark.parametrize("bad_id", ["../../../escape", "a/../../b", "not-an-id", "../x"])
def test_unsafe_explicit_id_is_regenerated(bad_id):
    """回归 D4：显式 id 必须是 8 位短 id，否则重生成，防止目录穿越。"""
    data = payload()
    data["id"] = bad_id
    workflow = Workflow.from_dict(data)
    assert workflow.id != bad_id
    assert is_short_id(workflow.id)


def test_explicit_valid_workflow_id_kept():
    data = payload()
    data["id"] = "abcdef12"
    assert Workflow.from_dict(data).id == "abcdef12"


@pytest.mark.parametrize("sources", [[1], [2], [0, 0], [9], ["deadbeef"], [True]])
def test_invalid_sources_rejected(sources):
    data = payload()
    data["steps"][1]["sources"] = sources
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(data)


def test_duplicate_ids_rejected():
    data = payload()
    data["steps"][0]["id"] = "1a2b3c4d"
    data["steps"][1]["id"] = "1a2b3c4d"
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(data)


def test_length_limits():
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(name=""))
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(name="x" * 51))
    data = payload()
    data["steps"][0]["requirement"] = "x" * (MAX_REQ + 1)
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(data)


def test_step_count_limits():
    assert Workflow.from_dict(payload(steps=[])).steps == []  # 新建工作流的空草稿
    many = [
        {"name": f"步骤{i}", "requirement": "做点事", "sources": []}
        for i in range(MAX_STEPS + 1)
    ]
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(steps=many))


def test_new_short_id_format_matches_workspace():
    assert re.match(r"^[0-9a-f]{8}$", new_short_id())


def test_state_roundtrip_keeps_unknown_status_as_idle():
    state = WorkflowState.from_dict({"status": "weird", "items": {"1a2b3c4d": {"status": "done"}}})
    assert state.status == "idle"
    assert state.items["1a2b3c4d"].status == "done"
    data = state.to_dict()
    again = WorkflowState.from_dict(data)
    assert again.items["1a2b3c4d"].status == "done"


def test_step_executor_and_io_contract_roundtrip():
    workflow = Workflow.from_dict(payload(steps=[{
        "name": "轻量步骤", "requirement": "读文件", "executor": "lite",
        "reads": ["a.md"], "outputs": ["result_summary", "items"],
        "timeout_seconds": 120,
    }]))
    step = workflow.steps[0]
    assert step.executor == "lite"
    assert step.reads == ["a.md"]
    assert step.outputs == ["result_summary", "items"]
    assert step.timeout_seconds == 120
    again = Workflow.from_dict(workflow.to_dict())
    assert again.steps[0].executor == "lite"
    assert again.steps[0].outputs == ["result_summary", "items"]
    assert again.steps[0].timeout_seconds == 120


def test_reads_drop_placeholders():
    workflow = Workflow.from_dict(payload(steps=[{
        "name": "审查", "requirement": "输出报告",
        "reads": [
            "runs/{run_id}/report.md",
            "data/input.csv",
            "docs/research/assets/<YYYY-MM-DD>.png",
        ],
    }]))
    assert workflow.steps[0].reads == ["data/input.csv"]


def test_step_executor_defaults_to_script():
    workflow = Workflow.from_dict(payload(steps=[
        {"name": "x", "requirement": "y"},
    ]))
    assert workflow.steps[0].executor == "script"
    assert workflow.steps[0].reads == []
    assert workflow.steps[0].timeout_seconds == DEFAULT_STEP_TIMEOUT_SECONDS


def test_invalid_executor_rejected():
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(steps=[
            {"name": "x", "requirement": "y", "executor": "master"},
        ]))
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(steps=[
            {"name": "x", "requirement": "y", "executor": "workflow"},
        ]))


def test_outputs_are_result_key_names():
    workflow = Workflow.from_dict(payload(steps=[
        {"name": "x", "requirement": "y", "outputs": ["articles", "article_count"]},
        {"name": "z", "requirement": "w", "outputs": []},
    ]))
    assert workflow.steps[0].outputs == ["articles", "article_count"]
    assert workflow.steps[1].outputs == []
    assert workflow.to_dict()["steps"][0]["outputs"] == ["articles", "article_count"]


@pytest.mark.parametrize("bad_outputs", [
    ["report.md"],
    ["out/report.md"],
    ["foo-bar"],
    ["1abc"],
    ["", "ok"],
    "articles",
    ["a", "a"],
    ["status"],
    ["summary"],
    ["artifacts"],
    ["blocked_reason"],
    ["generated_at"],
])
def test_invalid_outputs_rejected(bad_outputs):
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(steps=[
            {"name": "x", "requirement": "y", "outputs": bad_outputs},
        ]))


@pytest.mark.parametrize("timeout", [4, 14401, 0, -1, True, "900", 12.5])
def test_timeout_range_and_type(timeout):
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(steps=[
            {"name": "x", "requirement": "y", "timeout_seconds": timeout},
        ]))


def test_timeout_bounds_accepted():
    for value in (5, 900, 14400):
        wf = Workflow.from_dict(payload(steps=[
            {"name": "x", "requirement": "y", "timeout_seconds": value},
        ]))
        assert wf.steps[0].timeout_seconds == value


def test_step_state_v3_fields_roundtrip():
    from core.workflows.model import StepState

    item = StepState(
        status="blocked", run_id="run_0002", result_path=".cili/runtime/x/result.json",
        session_id="s1", executor="script", started_at="2026-12-22 10:00:00",
        finished_at="2026-12-22 10:00:01", duration_ms=1000,
        summary="缺数据", error="", blocked_reason="缺 key",
        exec_id="wfstep-r1-step-run_0002", outdated=True,
        phase="done", current_tool="", iterations=0,
    )
    data = item.to_dict()
    again = StepState.from_dict(data)
    assert again == item
    # 旧字段（如 artifact/attempt）不再读取/写出
    assert "artifact" not in data and "attempt" not in data


def test_workflow_state_outcome_and_reset_run():
    state = WorkflowState.from_dict({
        "status": "completed",
        "outcome": "partial",
        "workflow_run_id": "20261222_100000_ab12",
        "current_index": 2,
        "panel_session_id": "panel-1",
        "origin_session_id": "origin-1",
        "results_dir": "workflows/demo-12345678",
        "run_inputs": {"url": "https://x"},
        "items": {"1a2b3c4d": {"status": "outdated", "outdated": True}},
    })
    # outdated 不是合法步骤状态，回落 pending；bool 标记自身仍可保存
    assert state.items["1a2b3c4d"].status == "pending"
    assert state.items["1a2b3c4d"].outdated is True
    assert state.outcome == "partial"
    assert state.workflow_run_id == "20261222_100000_ab12"
    assert state.results_dir == "workflows/demo-12345678"
    again = WorkflowState.from_dict(state.to_dict())
    assert again.outcome == "partial"
    assert again.run_inputs == {"url": "https://x"}
    state.reset_run()
    assert state.status == "running"
    assert state.outcome == ""
    assert state.workflow_run_id == ""
    assert state.items == {}
    assert state.run_inputs == {}
    assert state.current_index == 0
    assert state.panel_session_id == "panel-1"
    assert state.results_dir == "workflows/demo-12345678"


INPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "document_no": {"type": "string", "title": "单据号", "description": "例如 PO-1"},
        "remark": {"type": "string", "format": "textarea", "title": "备注"},
    },
    "required": ["document_no"],
}


def test_inputs_schema_and_run_validation():
    from core.workflows.model import WorkflowInputRequiredError, validate_run_inputs
    workflow = Workflow.from_dict(payload(
        inputs=INPUT_SCHEMA,
        steps=[{"name": "x", "requirement": "y"}],
    ))
    assert workflow.inputs == INPUT_SCHEMA
    assert workflow.to_dict()["inputs"]["required"] == ["document_no"]
    with pytest.raises(WorkflowInputRequiredError) as exc:
        validate_run_inputs(workflow, {"remark": "hi"})
    assert exc.value.missing[0]["key"] == "document_no"
    assert exc.value.missing[0]["label"] == "单据号"
    assert validate_run_inputs(workflow, {"document_no": " PO-1 ", "x": "ignored"}) == {
        "document_no": "PO-1"}


def test_input_types_and_run_values():
    from core.workflows.model import (
        format_input_value,
        input_fields,
        validate_run_inputs,
    )
    schema = {
        "type": "object",
        "properties": {
            "level": {"type": "string", "title": "级别", "enum": ["A", "B"]},
            "tags": {"type": "array", "title": "标签",
                     "items": {"type": "string", "enum": ["x", "y"]}},
            "urgent": {"type": "boolean", "title": "加急"},
            "count": {"type": "integer", "title": "数量", "default": 2},
            "ratio": {"type": "number", "title": "比例"},
            "day": {"type": "string", "format": "date", "title": "日期"},
            "at": {"type": "string", "format": "date-time", "title": "时间"},
        },
    }
    workflow = Workflow.from_dict(payload(inputs=schema, steps=[
        {"name": "x", "requirement": "y"}]))
    fields = input_fields(workflow.inputs)
    assert [f["kind"] for f in fields] == [
        "select", "multi", "boolean", "integer", "number", "date", "datetime"]
    assert fields[3]["default"] == 2
    assert validate_run_inputs(workflow, {
        "level": "A", "tags": ["x", "y"], "urgent": False,
        "count": "3", "ratio": "2.5", "day": "2026-11-29",
    }) == {
        "level": "A", "tags": ["x", "y"], "urgent": False,
        "count": 3, "ratio": 2.5, "day": "2026-11-29",
    }
    assert format_input_value(False) == "否"
    assert format_input_value(["x", "y"]) == "x、y"
    with pytest.raises(WorkflowValidationError):
        validate_run_inputs(workflow, {"level": "C"})
    with pytest.raises(WorkflowValidationError):
        validate_run_inputs(workflow, {"tags": ["z"]})
    with pytest.raises(WorkflowValidationError):
        validate_run_inputs(workflow, {"count": 1.5})
    with pytest.raises(WorkflowValidationError):
        validate_run_inputs(workflow, {"day": "2026/11/29"})
    with pytest.raises(WorkflowValidationError):
        validate_run_inputs(workflow, {"ratio": 10 ** 400})
    assert validate_run_inputs(workflow, {
        "at": "2026-11-29T10:00:45+08:00"}) == {
        "at": "2026-11-29T10:00:45+08:00"}


def test_empty_inputs_and_empty_schema_both_mean_no_fields():
    steps = [{"name": "x", "requirement": "y"}]
    assert Workflow.from_dict(payload(inputs=[], steps=steps)).inputs == {}
    assert Workflow.from_dict(payload(inputs={}, steps=steps)).inputs == {}
    schema = {"type": "object", "properties": {}}
    assert Workflow.from_dict(payload(inputs=schema, steps=steps)).inputs == schema


def test_invalid_inputs_rejected():
    steps = [{"name": "x", "requirement": "y"}]
    # 旧数组格式不再支持
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(inputs=[{"key": "a", "label": "A"}], steps=steps))
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(inputs={"type": "object", "properties": {
            "a": {"type": "select"}}}, steps=steps))
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(inputs={"type": "object", "properties": {
            "a": {"type": "string", "enum": ["x"], "default": "y"}}}, steps=steps))
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(inputs={"type": "object", "properties": {
            "a": {"type": "string"}}, "required": ["b"]}, steps=steps))
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(inputs={"type": "object", "properties": {
            "a": {"type": "string", "format": "email"}}}, steps=steps))
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(inputs={"type": "object", "properties": {
            "a": {"type": "array"}}}, steps=steps))
    with pytest.raises(WorkflowValidationError):
        Workflow.from_dict(payload(inputs={"type": "object", "properties": {
            "a": {"type": "number", "default": 10 ** 400}}}, steps=steps))


def test_password_input_kind_and_secret_split():
    from core.workflows.model import (
        SECRET_MASK,
        input_fields,
        merge_run_inputs,
        split_secret_inputs,
        validate_run_inputs,
    )

    schema = {
        "type": "object",
        "properties": {
            "user": {"type": "string", "title": "账号"},
            "pwd": {"type": "string", "format": "password", "title": "密码"},
        },
        "required": ["user", "pwd"],
    }
    workflow = Workflow.from_dict(payload(
        inputs=schema, steps=[{"name": "x", "requirement": "y"}]))
    fields = input_fields(workflow.inputs)
    # password 字段存在时，账号/用户名类字段自动成对标记 secret（渲染同为 password 框）
    assert [f["kind"] for f in fields] == ["password", "password"]
    assert [f["secret"] for f in fields] == [True, True]
    values = validate_run_inputs(workflow, {"user": "alice", "pwd": "s3cret"})
    assert values == {"user": "alice", "pwd": "s3cret"}

    visible, secrets = split_secret_inputs(workflow, values)
    assert visible == {"user": SECRET_MASK, "pwd": SECRET_MASK}
    assert secrets == {"user": "alice", "pwd": "s3cret"}
    merged = merge_run_inputs(workflow, visible, secrets)
    assert merged == {"user": "alice", "pwd": "s3cret"}
    # 没有 secrets 时保留可见掩码
    assert merge_run_inputs(workflow, visible, {}) == visible


def test_password_like_fields_auto_marked():
    """未声明 format 的密码类字段自动按 password 处理（兼容模型漏标）。"""
    from core.workflows.model import input_fields

    schema = {
        "type": "object",
        "properties": {
            "password": {"type": "string", "title": "登录密码"},
            "access_token": {"type": "string"},
            "api_key": {"type": "string"},
            "note": {"type": "string", "title": "备注"},
            "token_type": {"type": "string", "enum": ["bearer", "basic"]},
            "body": {"type": "string", "format": "textarea"},
        },
    }
    workflow = Workflow.from_dict(payload(
        inputs=schema, steps=[{"name": "x", "requirement": "y"}]))
    props = workflow.inputs["properties"]
    assert props["password"]["format"] == "password"
    assert props["access_token"]["format"] == "password"
    assert props["api_key"]["format"] == "password"
    assert "format" not in props["note"]
    assert "format" not in props["token_type"]
    assert props["body"]["format"] == "textarea"
    assert [f["kind"] for f in input_fields(workflow.inputs)] == [
        "password", "password", "password", "text", "select", "textarea"]


def test_password_field_rejects_default():
    """密码类字段不能声明 default（默认值会明文写进工作流定义）。"""
    from core.workflows.model import WorkflowValidationError

    with pytest.raises(WorkflowValidationError, match="不能声明 default"):
        Workflow.from_dict(payload(inputs={"type": "object", "properties": {
            "password": {"type": "string", "title": "密码", "default": "s3cret"},
        }}, steps=[{"name": "x", "requirement": "y"}]))
    with pytest.raises(WorkflowValidationError, match="不能声明 default"):
        Workflow.from_dict(payload(inputs={"type": "object", "properties": {
            "api_key": {"type": "string", "format": "password", "default": "k"},
        }}, steps=[{"name": "x", "requirement": "y"}]))