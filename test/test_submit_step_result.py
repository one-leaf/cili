"""submit_step_result 工具：动态 schema、校验错误回传、扁平写入与接受即止。"""

from __future__ import annotations

import json

from core.tools.result import Conclude
from core.tools.submit_step_result import SubmitStepResultTool
from core.workflows.model import WorkflowStep


def _step(outputs=("answer", "detail")):
    return WorkflowStep(
        id="1a2b3c4d", name="代理步骤", requirement="做事",
        executor="worker", outputs=list(outputs),
    )


def _tool(tmp_path, outputs=("answer", "detail"), secrets=None):
    run_dir = tmp_path / "runs" / "run_0001"
    return SubmitStepResultTool(
        step=_step(outputs), run_dir=run_dir,
        workspace_root=tmp_path, secrets=secrets,
    ), run_dir


def test_dynamic_schema_matches_declared_outputs(tmp_path):
    tool, _ = _tool(tmp_path)
    assert tool.name == "submit_step_result"
    schema = tool.to_schema()
    assert schema["name"] == "submit_step_result"
    params = schema["input_schema"]
    assert set(params["required"]) == {"status", "summary"}
    assert params["properties"]["status"]["enum"] == ["done", "blocked"]
    outputs_props = params["properties"]["outputs"]["properties"]
    assert set(outputs_props) == {"answer", "detail"}
    # 无类型占位 schema：不编造值类型约束
    assert all("type" not in spec for spec in outputs_props.values())
    assert "answer" in schema["description"] and "detail" in schema["description"]

    empty, _ = _tool(tmp_path, outputs=[])
    assert empty.parameters["properties"]["outputs"]["properties"] == {}


def test_done_requires_all_output_keys_and_records_error(tmp_path):
    tool, run_dir = _tool(tmp_path)
    bad = tool.execute(status="done", summary="缺输出", outputs={"answer": 1})
    assert bad.is_error
    assert "detail" in bad.output
    assert tool.accepted is False
    assert tool.last_error
    assert not (run_dir / "result.json").exists()

    ok = tool.execute(
        status="done", summary="完成了",
        outputs={"answer": 42, "detail": {"nested": True}, "extra": "allowed"},
    )
    assert not ok.is_error
    assert isinstance(ok.conclusion, Conclude)
    assert tool.accepted is True
    assert tool.last_error == ""
    saved = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert saved["status"] == "done"
    assert saved["summary"] == "完成了"
    assert saved["answer"] == 42
    assert saved["detail"] == {"nested": True}
    assert saved["extra"] == "allowed"
    assert saved["generated_at"]

    # 接受后重复提交被拒且不覆盖
    again = tool.execute(status="blocked", summary="改主意了",
                         blocked_reason="x")
    assert again.is_error and "已提交" in again.output
    saved2 = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert saved2["status"] == "done"


def test_blocked_requires_reason_and_does_not_need_outputs(tmp_path):
    tool, run_dir = _tool(tmp_path)
    bad = tool.execute(status="blocked", summary="受阻")
    assert bad.is_error and "blocked_reason" in bad.output
    assert tool.accepted is False
    ok = tool.execute(status="blocked", summary="受阻", blocked_reason="缺数据")
    assert not ok.is_error
    saved = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert saved["status"] == "blocked"
    assert saved["blocked_reason"] == "缺数据"
    assert "answer" not in saved


def test_validation_errors_cover_status_reserved_outputs_and_size(tmp_path):
    tool, _run_dir = _tool(tmp_path)
    bad_status = tool.execute(status="weird", summary="s", outputs={})
    assert bad_status.is_error
    reserved = tool.execute(
        status="done", summary="s",
        outputs={"answer": 1, "detail": 2, "status": "done"})
    assert reserved.is_error and "保留键" in reserved.output
    no_outputs = tool.execute(status="done", summary="s", outputs="bad")
    assert no_outputs.is_error and "outputs" in no_outputs.output
    too_large = tool.execute(
        status="done", summary="s",
        outputs={"answer": "x" * (1024 * 1024 + 10), "detail": 1})
    assert too_large.is_error and "上限" in too_large.output
    assert tool.accepted is False


def test_artifacts_validation_workspace_relative_existing_not_runtime(tmp_path):
    tool, run_dir = _tool(tmp_path)
    missing = tmp_path / "out" / "missing.txt"
    bad_missing = tool.execute(
        status="done", summary="s",
        outputs={"answer": 1, "detail": 2},
        artifacts=["out/missing.txt"])
    assert bad_missing.is_error and "不存在" in bad_missing.output

    runtime_dir = tmp_path / ".cili" / "runtime" / "workflows" / "x"
    runtime_dir.mkdir(parents=True)
    secret_runtime = runtime_dir / "f.txt"
    secret_runtime.write_text("x", encoding="utf-8")
    bad_runtime = tool.execute(
        status="done", summary="s",
        outputs={"answer": 1, "detail": 2},
        artifacts=[".cili/runtime/workflows/x/f.txt"])
    assert bad_runtime.is_error and ".cili/runtime" in bad_runtime.output

    bad_abs = tool.execute(
        status="done", summary="s",
        outputs={"answer": 1, "detail": 2},
        artifacts=["/abs/path.txt"])
    assert bad_abs.is_error and "工作区相对路径" in bad_abs.output

    # 已有缺失文件不影响其他错误路径；现在创建合法产物
    (tmp_path / "out").mkdir()
    missing.write_text("report", encoding="utf-8")
    ok = tool.execute(
        status="done", summary="s",
        outputs={"answer": 1, "detail": 2},
        artifacts=["out/missing.txt"])
    assert not ok.is_error
    saved = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert saved["artifacts"] == ["out/missing.txt"]


def test_secrets_are_redacted_in_written_result(tmp_path):
    tool, run_dir = _tool(tmp_path, secrets=["pw-secret-99"])
    ok = tool.execute(
        status="done", summary="用 pw-secret-99 登录",
        outputs={"answer": "ok pw-secret-99", "detail": 1})
    assert not ok.is_error
    raw = (run_dir / "result.json").read_text(encoding="utf-8")
    assert "pw-secret-99" not in raw
    saved = json.loads(raw)
    assert saved["summary"] == "用 *** 登录"
    assert saved["answer"] == "ok ***"