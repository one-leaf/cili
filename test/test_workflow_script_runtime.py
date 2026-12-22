"""脚本运行时：模板、语法校验、stats/注册/stale 严格门与子进程执行。"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from core.workflows import script_runtime as rt
from core.workflows import store
from core.workflows.model import WorkflowValidationError

WS = "test"


def _workflow(steps=None, *, inputs=None, name="脚本运行时测试"):
    data = {
        "version": 3,
        "name": name,
        "steps": steps if steps is not None else [{
            "name": "第一步", "requirement": "算一算", "executor": "script",
            "outputs": ["answer"],
        }],
    }
    if inputs is not None:
        data["inputs"] = inputs
    return store.create_workflow(WS, data)


def _write(workflow, step, content):
    return rt.write_step_script(WS, workflow, step, content)


SIMPLE_SCRIPT = """
import json, os, sys
from pathlib import Path
ctx = json.load(sys.stdin)
run_dir = Path(os.environ["CILI_RUN_DIR"])
result = {
    "status": "done",
    "summary": "ok",
    "answer": ctx["inputs"].get("x", 1),
}
(run_dir / "result.json").write_text(json.dumps(result), encoding="utf-8")
"""


def _run(workflow, step, run_dir, run_id="run_0001", *, inputs=None, upstream=None,
         secrets_map=None, timeout=10, stop_event=None, artifacts_rel="", on_log=None):
    return rt.run_script_step(
        workflow, step,
        workspace_uuid=WS,
        workspace_root=store.workflow_dir(WS, workflow.id).parents[2],
        run_dir=run_dir,
        run_id=run_id,
        workflow_run_id="20261222_100000_ab12",
        inputs=inputs or {},
        upstream=upstream or {},
        secrets_map=secrets_map or {},
        timeout_seconds=timeout,
        artifacts_rel=artifacts_rel,
        stop_event=stop_event,
        on_log=on_log,
    )


# ─── 模板 / 语法 ─────────────────────────────────────────────


def test_script_template_is_blocked_todo_and_parses():
    wf = _workflow()
    step = wf.steps[0]
    text = rt.render_script_template(step)
    rt.validate_script_syntax(text)
    assert '"status": "blocked"' in text
    assert "TODO: 尚未实现步骤脚本" in text
    assert '"answer": None' in text
    # 模板步骤名含引号也能保持语法合法
    weird = step.__class__(id=step.id, name='a """ b\\c', requirement="r", outputs=["x"])
    rt.validate_script_syntax(rt.render_script_template(weird))


def test_write_step_script_validates_syntax_atomically():
    wf = _workflow()
    step = wf.steps[0]
    _write(wf, step, SIMPLE_SCRIPT)
    path = store.script_path(WS, wf.id, step.id)
    assert path.read_text(encoding="utf-8") == SIMPLE_SCRIPT
    with pytest.raises(WorkflowValidationError, match="语法错误"):
        _write(wf, step, "def broken(:\n")
    # 失败不覆盖已有脚本
    assert path.read_text(encoding="utf-8") == SIMPLE_SCRIPT


def test_write_step_script_rejects_agent_step():
    wf = _workflow([{"name": "代理", "requirement": "r", "executor": "worker"}])
    with pytest.raises(WorkflowValidationError, match="不是脚本步骤"):
        _write(wf, wf.steps[0], SIMPLE_SCRIPT)


# ─── stats / 注册 / stale 门 ────────────────────────────────


def test_stats_state_machine_and_static_gate():
    wf = _workflow()
    step = wf.steps[0]
    status, _ = rt.effective_status(WS, wf, step)
    assert status == "unregistered"
    assert rt.static_precheck(WS, wf)

    _write(wf, step, SIMPLE_SCRIPT)
    assert rt.effective_status(WS, wf, step)[0] == "unregistered"
    assert any("尚未注册" in e for e in rt.static_precheck(WS, wf))

    rt.register_steps(WS, wf)
    assert rt.effective_status(WS, wf, step)[0] == "ok"
    assert rt.static_precheck(WS, wf) == []

    # 脚本改动 → unverified（拒绝运行，不自动注册）
    _write(wf, step, SIMPLE_SCRIPT + "\n# changed\n")
    assert rt.effective_status(WS, wf, step)[0] == "unverified"
    assert any("未验证" in e for e in rt.static_precheck(WS, wf))
    rt.register_steps(WS, wf)
    assert rt.effective_status(WS, wf, step)[0] == "ok"

    # 步骤定义改动（requirement）→ unverified
    step.requirement = "改了要求"
    assert rt.effective_status(WS, wf, step)[0] == "unverified"
    rt.register_steps(WS, wf)
    assert rt.effective_status(WS, wf, step)[0] == "ok"

    # 一次失败仍 ok，第二次自动 stale
    rt.record_step_success(WS, wf, step, "run_0001")
    stats = rt.load_stats(WS, wf.id, step.id)
    assert stats["usage_count"] == 1 and stats["fail_count"] == 0
    rt.record_step_failure(WS, wf, step, "run_0002", "炸了")
    assert rt.effective_status(WS, wf, step)[0] == "ok"
    assert rt.load_stats(WS, wf.id, step.id)["fail_count"] == 1
    rt.record_step_failure(WS, wf, step, "run_0003", "又炸了")
    status, stats = rt.effective_status(WS, wf, step)
    assert status == "stale"
    assert "又炸了" in stats["stale_reason"]
    assert any("stale" in e for e in rt.static_precheck(WS, wf))

    # stale 粘滞：改脚本/定义不会解除，必须 register
    _write(wf, step, SIMPLE_SCRIPT + "\n# fixed\n")
    step.requirement = "新要求"
    assert rt.effective_status(WS, wf, step)[0] == "stale"
    rt.register_steps(WS, wf)
    assert rt.effective_status(WS, wf, step)[0] == "ok"
    stats = rt.load_stats(WS, wf.id, step.id)
    assert stats["fail_count"] == 0 and stats["stale_reason"] == ""

    # 成功运行清零 fail_count 并累计 usage
    rt.record_step_failure(WS, wf, step, "run_0004", "失败")
    rt.record_step_success(WS, wf, step, "run_0005")
    stats = rt.load_stats(WS, wf.id, step.id)
    assert stats["fail_count"] == 0 and stats["usage_count"] == 2
    assert stats["last_run"] == "run_0005"


def test_stale_success_blocked_counts_as_success_and_stop_not_counted():
    wf = _workflow()
    step = wf.steps[0]
    _write(wf, step, SIMPLE_SCRIPT)
    rt.register_steps(WS, wf)
    rt.record_step_success(WS, wf, step, "run_0001")
    before = rt.load_stats(WS, wf.id, step.id)
    # 用户停止不调用 record_step_failure；这里只验证成功计数与 blocked 同路径
    rt.record_step_success(WS, wf, step, "run_0002")
    after = rt.load_stats(WS, wf.id, step.id)
    assert after["usage_count"] == before["usage_count"] + 1
    assert after["fail_count"] == 0


def test_effective_status_priority_and_unregistered_when_script_missing():
    wf = _workflow()
    step = wf.steps[0]
    _write(wf, step, SIMPLE_SCRIPT)
    rt.register_steps(WS, wf)
    rt.mark_stale(WS, wf, step, "站点改版")
    assert rt.effective_status(WS, wf, step)[0] == "stale"
    # stale 优先于 unverified：改脚本仍是 stale
    _write(wf, step, SIMPLE_SCRIPT + "\n# x\n")
    assert rt.effective_status(WS, wf, step)[0] == "stale"
    # 脚本缺失优先于 stale → unregistered
    store.script_path(WS, wf.id, step.id).unlink()
    status, _ = rt.effective_status(WS, wf, step)
    assert status == "unregistered"
    assert any("脚本文件不存在" in e for e in rt.static_precheck(WS, wf))


def test_register_all_or_nothing_and_agent_step_rules():
    wf = _workflow([
        {"name": "一", "requirement": "r", "executor": "script", "outputs": []},
        {"name": "二", "requirement": "r", "executor": "script", "outputs": []},
        {"name": "三", "requirement": "r", "executor": "lite", "outputs": []},
    ])
    one, two, agent = wf.steps
    _write(wf, one, SIMPLE_SCRIPT)
    _write(wf, two, SIMPLE_SCRIPT)
    # 第二个脚本写坏语法（绕过 write 校验直接落盘模拟人工编辑）
    store.script_path(WS, wf.id, two.id).write_text("def bad(:\n", encoding="utf-8")
    with pytest.raises(WorkflowValidationError, match="语法错误"):
        rt.register_steps(WS, wf)
    # 整次不落盘：第一步也未写 stats
    assert rt.load_stats(WS, wf.id, one.id) == {}

    with pytest.raises(WorkflowValidationError, match="代理步骤"):
        rt.register_steps(WS, wf, [agent])
    with pytest.raises(WorkflowValidationError, match="代理步骤"):
        rt.mark_stale(WS, wf, agent)

    # 代理步骤只记统计，无状态/哈希，不进静态门
    rt.record_step_success(WS, wf, agent, "run_0001")
    rt.record_step_failure(WS, wf, agent, "run_0002", "失败")
    rt.record_step_failure(WS, wf, agent, "run_0003", "失败2")
    agent_stats = rt.load_stats(WS, wf.id, agent.id)
    assert agent_stats["usage_count"] == 1
    assert agent_stats["fail_count"] == 2
    assert "status" not in agent_stats
    assert rt.static_precheck(WS, wf, [2]) == []

    # 单步注册：修好第二步后只注册第一步/第二步
    _write(wf, two, SIMPLE_SCRIPT)
    out = rt.register_steps(WS, wf)
    assert [item["step_id"] for item in out] == [one.id, two.id]


def test_static_precheck_targets_only_requested_steps_and_empty_workflow():
    empty = _workflow([])
    assert any("没有步骤" in e for e in rt.static_precheck(WS, empty))

    wf = _workflow([
        {"name": "一", "requirement": "r", "executor": "script", "outputs": []},
        {"name": "二", "requirement": "r", "executor": "script", "outputs": []},
    ])
    _write(wf, wf.steps[1], SIMPLE_SCRIPT)
    rt.register_steps(WS, wf, [wf.steps[1]])
    # 第二步已注册，第一步未注册：只检查第二步通过
    assert rt.static_precheck(WS, wf, [1]) == []
    assert len(rt.static_precheck(WS, wf)) == 1
    # 语法错误直接报错
    store.script_path(WS, wf.id, wf.steps[1].id).write_text("def bad(:\n", encoding="utf-8")
    assert any("语法错误" in e for e in rt.static_precheck(WS, wf, [1]))


def test_mark_stale_requires_script_file():
    wf = _workflow()
    step = wf.steps[0]
    with pytest.raises(WorkflowValidationError):
        rt.mark_stale(WS, wf, step)
    _write(wf, step, SIMPLE_SCRIPT)
    stats = rt.mark_stale(WS, wf, step)
    assert stats["status"] == "stale" and stats["stale_reason"] == "手动标记失效"
    rt.register_steps(WS, wf)
    stats = rt.load_stats(WS, wf.id, step.id)
    assert stats["status"] == "ok" and stats["last_verified"]


# ─── 路径 / 运行目录 ───────────────────────────────────────


def test_allocate_run_dir_incremental_and_artifacts_dir(tmp_path):
    wf = _workflow(name="测试/工作流:名字")
    step = wf.steps[0]
    ids = []
    for _ in range(3):
        run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
        ids.append(run_id)
        assert run_dir.is_dir()
    assert ids == ["run_0001", "run_0002", "run_0003"]

    rel, abs_dir = rt.ensure_artifacts_dir(tmp_path, wf, "20261222_100000_ab12")
    assert rel == f"workflows/{rt._workflow_dir_name(wf)}/artifacts/20261222_100000_ab12"
    assert "测试/工作流" not in rel and ":" not in rel
    assert abs_dir.is_dir()


# ─── 子进程执行 ───────────────────────────────────────────


def test_two_step_script_chain_stdin_env_artifacts_and_evidence(tmp_path):
    wf = _workflow(
        inputs={"type": "object", "properties": {"x": {"type": "string"}},
                "required": ["x"]},
        steps=[
            {"name": "抓取", "requirement": "r", "executor": "script",
             "outputs": ["answer"], "timeout_seconds": 30},
            {"name": "汇总", "requirement": "r", "executor": "script",
             "sources": [0], "outputs": ["doubled"], "timeout_seconds": 30},
        ],
    )
    s1, s2 = wf.steps
    script1 = """
import json, os, sys
from pathlib import Path
ctx = json.load(sys.stdin)
assert os.environ["CILI_WORKFLOW_ID"] == ctx["workflow"]["id"]
assert os.environ["CILI_STEP_ID"] == ctx["step"]["id"]
assert os.environ["CILI_RUN_ID"] == ctx["step"]["run_id"]
assert os.environ["CILI_WORKFLOW_RUN_ID"] == ctx["workflow"]["run_id"]
assert Path(os.environ["CILI_RUN_DIR"]) == Path(ctx["step"]["run_dir"])
artifacts = Path(os.environ["CILI_ARTIFACTS_DIR"])
assert artifacts.is_dir()
out = artifacts / "report.txt"
out.write_text("报告内容", encoding="utf-8")
rel = out.relative_to(Path(ctx["workspace"])).as_posix()
print("抓取完成", flush=True)
result = {
    "status": "done",
    "summary": "抓到 1 条",
    "answer": ctx["inputs"]["x"] + "!",
    "artifacts": [rel],
}
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps(result, ensure_ascii=False), encoding="utf-8")
"""
    script2 = """
import json, os, sys
from pathlib import Path
ctx = json.load(sys.stdin)
up = ctx["upstream"]
assert list(up.keys()) == [%r]
assert up[%r]["result"]["answer"] == "hello!"
result = {
    "status": "done",
    "summary": "翻倍完成",
    "doubled": up[%r]["result"]["answer"] * 2,
}
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps(result, ensure_ascii=False), encoding="utf-8")
""" % (s1.id, s1.id, s1.id)
    _write(wf, s1, script1)
    _write(wf, s2, script2)
    rt.register_steps(WS, wf)

    workflow_run_id = rt.new_workflow_run_id()
    artifacts_rel, _abs = rt.ensure_artifacts_dir(tmp_path, wf, workflow_run_id)
    run_id1, run_dir1 = rt.allocate_run_dir(WS, wf.id, s1.id)
    r1 = rt.run_script_step(
        wf, s1, workspace_uuid=WS, workspace_root=tmp_path, run_dir=run_dir1,
        run_id=run_id1, workflow_run_id=workflow_run_id,
        inputs={"x": "hello"}, upstream={},
        timeout_seconds=30, artifacts_rel=artifacts_rel,
    )
    assert r1["result"]["status"] == "done"
    assert r1["result"]["answer"] == "hello!"
    assert r1["result"]["generated_at"]
    assert r1["error"] == ""
    artifact = r1["result"]["artifacts"][0]
    assert artifact.startswith(f"workflows/{rt._workflow_dir_name(wf)}/artifacts/")
    assert (tmp_path / artifact).read_text(encoding="utf-8") == "报告内容"

    run_id2, run_dir2 = rt.allocate_run_dir(WS, wf.id, s2.id)
    assert run_id2 == "run_0001"
    upstream = {s1.id: {
        "status": "done",
        "summary": r1["result"]["summary"],
        "result": r1["result"],
        "run_dir": str(run_dir1),
        "result_path": r1["result_path"],
        "artifacts": r1["result"]["artifacts"],
    }}
    r2 = rt.run_script_step(
        wf, s2, workspace_uuid=WS, workspace_root=tmp_path, run_dir=run_dir2,
        run_id=run_id2, workflow_run_id=workflow_run_id,
        inputs={"x": "hello"}, upstream=upstream,
        timeout_seconds=30, artifacts_rel=artifacts_rel,
    )
    assert r2["result"]["doubled"] == "hello!hello!"
    assert r2["error"] == ""

    # 证据文件
    for run_dir, run_id in ((run_dir1, run_id1), (run_dir2, run_id2)):
        assert (run_dir / "result.json").is_file()
        assert (run_dir / "log.txt").is_file()
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        assert meta["workflow_run_id"] == workflow_run_id
        assert meta["run_id"] == run_id
        assert meta["executor"] == "script"
        assert meta["returncode"] == 0
    assert "抓取完成" in (run_dir1 / "log.txt").read_text(encoding="utf-8")
    # 再次分配不覆盖旧目录
    run_id3, _ = rt.allocate_run_dir(WS, wf.id, s1.id)
    assert run_id3 == "run_0002"


def test_large_context_and_output_do_not_deadlock(tmp_path):
    wf = _workflow()
    step = wf.steps[0]
    script = """
import json, os, sys
from pathlib import Path
ctx = json.load(sys.stdin)
assert len(ctx["upstream"]["u"]["result"]["big"]) > 500000
for i in range(300):
    print("line " + str(i) + " " + "x" * 200, flush=True)
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps({"status": "done", "summary": "ok", "answer": 1}), encoding="utf-8")
"""
    _write(wf, step, script)
    rt.register_steps(WS, wf)
    run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
    upstream = {"u": {"result": {"big": "y" * 800_000}}}
    started = time.monotonic()
    out = _run(wf, step, run_dir, run_id, upstream=upstream, timeout=20)
    assert out["result"]["answer"] == 1
    assert time.monotonic() - started < 15
    assert len((run_dir / "log.txt").read_text(encoding="utf-8")) > 10_000


def test_log_tail_cap_and_drain(tmp_path, monkeypatch):
    monkeypatch.setattr(rt, "LOG_MAX_BYTES", 600)
    wf = _workflow()
    step = wf.steps[0]
    script = """
import json, os, sys
from pathlib import Path
for i in range(200):
    print("LINE-%03d " % i + "a" * 100, flush=True)
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps({"status": "done", "summary": "ok", "answer": 1}), encoding="utf-8")
"""
    _write(wf, step, script)
    rt.register_steps(WS, wf)
    run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
    events = []
    out = _run(wf, step, run_dir, run_id, on_log=events.append, timeout=15)
    assert out["result"]["answer"] == 1
    assert out["log_truncated"] is True
    log_text = (run_dir / "log.txt").read_text(encoding="utf-8")
    assert "LINE-199" in log_text
    assert "LINE-000" not in log_text
    assert "已截断" in log_text
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["log_truncated"] is True
    # 事件也是脱敏后的流式行（尾部仍有推送，且不因截断阻塞）
    assert any("LINE-199" in line for line in events)


def test_secret_redaction_in_log_result_and_meta(tmp_path):
    wf = _workflow(inputs={"type": "object", "properties": {
        "password": {"type": "string", "format": "password"},
    }})
    step = wf.steps[0]
    secrets_map = {"password": "s3cret-pw"}
    script = """
import json, os, sys
from pathlib import Path
ctx = json.load(sys.stdin)
pw = ctx["inputs"]["password"]
print("连接中 password=" + pw, flush=True)
result = {
    "status": "done",
    "summary": "用 " + pw + " 登录成功",
    "answer": {"nested": ["prefix " + pw + " suffix"]},
    "artifacts": [],
}
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps(result, ensure_ascii=False), encoding="utf-8")
"""
    _write(wf, step, script)
    rt.register_steps(WS, wf)
    run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
    events = []
    out = _run(wf, step, run_dir, run_id, inputs={"password": "s3cret-pw"},
               secrets_map=secrets_map, on_log=events.append)
    assert out["error"] == ""
    assert "s3cret-pw" not in json.dumps(out["result"], ensure_ascii=False)
    assert out["result"]["summary"] == "用 *** 登录成功"
    assert out["result"]["answer"]["nested"] == ["prefix *** suffix"]
    for path in (run_dir / "log.txt", run_dir / "result.json", run_dir / "meta.json"):
        assert "s3cret-pw" not in path.read_text(encoding="utf-8")
    assert all("s3cret-pw" not in line for line in events)
    assert any("***" in line for line in events)
    # stats 不落敏感值
    stats_text = store.step_stats_path(WS, wf.id, step.id).read_text(encoding="utf-8")
    assert "s3cret-pw" not in stats_text


def test_nonzero_exit_sanitizes_result_and_log(tmp_path):
    wf = _workflow()
    step = wf.steps[0]
    secrets_map = {"token": "tok-12345"}
    script = """
import json, os, sys
from pathlib import Path
print("error tok-12345", flush=True)
result = {"status": "done", "summary": "tok-12345", "answer": "tok-12345"}
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps(result), encoding="utf-8")
sys.exit(3)
"""
    _write(wf, step, script)
    rt.register_steps(WS, wf)
    run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
    out = _run(wf, step, run_dir, run_id, secrets_map=secrets_map)
    assert out["returncode"] == 3
    assert out["result"] is None
    assert out["error"].startswith("脚本退出码 3")
    assert "tok-12345" not in out["error"]
    for name in ("log.txt", "result.json", "meta.json"):
        text = (run_dir / name).read_text(encoding="utf-8")
        assert "tok-12345" not in text, name
    saved = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert saved["summary"] == "***"
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["returncode"] == 3
    for key in ("result_path", "run_dir", "artifacts_dir"):
        assert not Path(meta[key]).is_absolute(), key


def test_invalid_result_failure_paths_redact_and_validate(tmp_path):
    wf = _workflow(inputs={"type": "object", "properties": {
        "password": {"type": "string", "format": "password"},
    }})
    step = wf.steps[0]
    secret = "pw-secret-99"
    scripts = {
        "missing": "import sys; sys.stdin.read()\n",
        "non_json": """
import json, os, sys
from pathlib import Path
sys.stdin.read()
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    "not json pw-secret-99", encoding="utf-8")
""",
        "invalid_dict": """
import json, os, sys
from pathlib import Path
sys.stdin.read()
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps({"status": "done", "summary": "pw-secret-99"}), encoding="utf-8")
""",
        "secret_status": """
import json, os, sys
from pathlib import Path
sys.stdin.read()
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps({"status": "pw-secret-99", "summary": "x"}), encoding="utf-8")
""",
        "too_large": """
import json, os, sys
from pathlib import Path
sys.stdin.read()
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    "x" * (1024 * 1024 + 10) + "pw-secret-99", encoding="utf-8")
""",
    }
    for case, script in scripts.items():
        # 每个 case 新步骤，避免 stats 相互影响
        wf = _workflow(steps=[{
            "name": case, "requirement": "r", "executor": "script",
            "outputs": ["answer"],
        }])
        step = wf.steps[0]
        _write(wf, step, script)
        rt.register_steps(WS, wf)
        run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
        out = _run(wf, step, run_dir, run_id,
                   inputs={"password": secret}, secrets_map={"password": secret})
        assert out["result"] is None, case
        assert out["validation_error"], case
        if case == "missing":
            assert "未生成" in out["validation_error"]
            assert not (run_dir / "result.json").exists()
        else:
            raw = (run_dir / "result.json").read_text(encoding="utf-8")
            assert secret not in raw, case
            json.loads(raw)  # 失败路径也写成合法 JSON
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
        assert meta["validation_error"] == out["validation_error"]
        assert secret not in json.dumps(meta, ensure_ascii=False)
        if case == "secret_status":
            assert "***" in out["validation_error"]


def test_script_timeout_and_stop_kill_process(tmp_path):
    wf = _workflow()
    step = wf.steps[0]
    sleep_script = """
import json, os, sys, time
from pathlib import Path
sys.stdin.read()
print("sleeping", flush=True)
time.sleep(20)
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps({"status": "done", "summary": "late", "answer": 1}), encoding="utf-8")
"""
    _write(wf, step, sleep_script)
    rt.register_steps(WS, wf)

    run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
    t0 = time.monotonic()
    out = _run(wf, step, run_dir, run_id, timeout=0.5)
    elapsed = time.monotonic() - t0
    assert out["timed_out"] is True
    assert out["stopped"] is False
    assert out["result"] is None
    assert "超时" in out["error"]
    assert elapsed < 8
    assert (run_dir / "meta.json").is_file()

    stop_event = threading.Event()
    timer = threading.Timer(0.3, stop_event.set)
    timer.start()
    try:
        run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
        t0 = time.monotonic()
        out = _run(wf, step, run_dir, run_id, timeout=20, stop_event=stop_event)
        elapsed = time.monotonic() - t0
    finally:
        timer.cancel()
    assert out["stopped"] is True
    assert out["timed_out"] is False
    assert out["result"] is None
    assert out["error"] == "用户停止"
    assert elapsed < 8


def test_stopped_before_spawn_and_broken_pipe(tmp_path):
    wf = _workflow()
    step = wf.steps[0]
    # 不读 stdin 直接退出
    script = """
import json, os, sys
from pathlib import Path
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps({"status": "done", "summary": "ok", "answer": 7}), encoding="utf-8")
"""
    _write(wf, step, script)
    rt.register_steps(WS, wf)
    run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
    out = _run(wf, step, run_dir, run_id, inputs={"big": "z" * 4000})
    assert out["error"] == ""
    assert out["result"]["answer"] == 7

    run_id, run_dir = rt.allocate_run_dir(WS, wf.id, step.id)
    ev = threading.Event()
    ev.set()
    out = _run(wf, step, run_dir, run_id, stop_event=ev)
    assert out["stopped"] is True
    assert out["result"] is None
    assert out["error"] == "用户停止"