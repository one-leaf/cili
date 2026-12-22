"""v3 工作流运行器：纯脚本/混合链路、证据、门、重跑、事件与通知回归。"""

from __future__ import annotations

import json
import queue
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import core.workflows.runner as runner_mod
from core.event_bus import get_event_bus
from core.output_sink import OutputSink
from core.workflows import script_runtime as rt
from core.workflows import service, store
from core.workflows.model import (
    SECRET_MASK,
    StepState,
    WorkflowState,
    WorkflowValidationError,
)
from core.workflows.runner import WorkflowRunner
from core.ws.workspaces import get_workspace_cwd

WS = "test"


def _ws_root() -> Path:
    return Path(get_workspace_cwd(WS))


def _create(payload: dict, *, register: bool = False):
    payload = {"version": 3, **payload}
    wf = service.create_workflow(WS, payload)
    return wf


def _run_script(loop_sleep: float = 0.0) -> str:
    return f"""
import json, os, sys, time
from pathlib import Path
ctx = json.load(sys.stdin)
run_dir = Path(os.environ["CILI_RUN_DIR"])
artifacts = Path(os.environ["CILI_ARTIFACTS_DIR"])
print("开始 " + ctx["step"]["name"], flush=True)
time.sleep({loop_sleep})
out = artifacts / "report.txt"
out.write_text("报告 " + ctx["inputs"].get("url", ""), encoding="utf-8")
rel = out.relative_to(Path(ctx["workspace"])).as_posix()
result = {{
    "status": "done",
    "summary": "完成 " + ctx["step"]["name"],
    "answer": ctx["inputs"].get("url", "") + "!",
    "artifacts": [rel],
}}
(run_dir / "result.json").write_text(
    json.dumps(result, ensure_ascii=False), encoding="utf-8")
print("结束", flush=True)
"""


def _simple_script(result_expr: str = '{"status": "done", "summary": "ok", "answer": 1}') -> str:
    return f"""
import json, os, sys
from pathlib import Path
ctx = json.load(sys.stdin)
result = {result_expr}
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps(result, ensure_ascii=False), encoding="utf-8")
"""


def _wait_terminal(workflow_id: str, timeout: float = 20.0) -> WorkflowState:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        runner = runner_mod.get_runner(WS, workflow_id)
        if runner is None:
            break
        time.sleep(0.05)
    state = store.load_state(WS, workflow_id)
    return state


def _setup_script_step(workflow, index: int, content: str, *, register: bool = True) -> None:
    service.update_workflow_script(WS, workflow.id, index, content)
    if register:
        service.register_workflow_scripts(WS, workflow.id, index)


# ── 事件收集辅助 ─────────────────────────────────────────────


def _subscribe():
    q = queue.Queue()
    get_event_bus().subscribe(q, WS)
    return q


def _drain(q) -> list[dict]:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def _unsubscribe(q):
    get_event_bus().unsubscribe(q)


# ── Fake 代理执行器 ─────────────────────────────────────────


class FakeAgentRunner:
    calls: list[dict] = []
    behavior = None  # callable(runner_instance, prompt, sink) -> None

    def __init__(self, *, config=None, role="worker", cwd="", workspace_uuid="",
                 initial_session=None, run_mode=None, master_session_id="", **kwargs):
        del config, run_mode, master_session_id, kwargs
        self.role = role
        self.cwd = cwd
        self.workspace_uuid = workspace_uuid
        self.session = initial_session
        self.current_session_id = initial_session.session_id
        self.tools = []
        self._turn_iterations = 1
        self._stopped = False
        self.permission_store = None
        self.permission_rules = None
        self.default_sink = OutputSink()
        self.prompts: list[str] = []
        FakeAgentRunner.calls.append(self)

    def run(self, user_input=None, sink=None):
        self.prompts.append(str(user_input or ""))
        behavior = FakeAgentRunner.behavior
        if behavior is not None:
            behavior(self, str(user_input or ""), sink)

    def stop(self):
        self._stopped = True

    def close(self):
        pass


def _submit_tool(instance: FakeAgentRunner):
    for tool in instance.tools:
        if getattr(tool, "name", "") == "submit_step_result":
            return tool
    raise AssertionError("submit_step_result 未注入")


@pytest.fixture
def fake_agents(monkeypatch):
    FakeAgentRunner.calls = []
    FakeAgentRunner.behavior = None
    monkeypatch.setattr(runner_mod, "new_runner", FakeAgentRunner)
    monkeypatch.setattr(runner_mod, "load_config", lambda *a, **k: object())
    return FakeAgentRunner


# ── 纯脚本链路 ─────────────────────────────────────────────


def test_pure_script_chain_zero_llm_with_evidence_and_summary(monkeypatch):
    def _no_llm(*args, **kwargs):
        raise AssertionError("纯脚本工作流不应创建 LLM runner")

    monkeypatch.setattr(runner_mod, "new_runner", _no_llm)
    wf = _create({
        "name": "纯脚本链路",
        "inputs": {"type": "object", "properties": {
            "url": {"type": "string", "title": "网址"},
        }, "required": ["url"]},
        "steps": [
            {"name": "抓取", "requirement": "r1", "executor": "script",
             "outputs": ["answer"], "timeout_seconds": 30},
            {"name": "汇总", "requirement": "r2", "executor": "script",
             "sources": [0], "outputs": ["doubled"], "timeout_seconds": 30},
        ],
    })
    s1, s2 = wf.steps
    _setup_script_step(wf, 0, _run_script())
    script2 = """
import json, os, sys
from pathlib import Path
ctx = json.load(sys.stdin)
up = ctx["upstream"][%r]
assert up["result"]["answer"] == "https://example.com!"
result = {
    "status": "done",
    "summary": "汇总完成",
    "doubled": up["result"]["answer"] * 2,
}
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps(result, ensure_ascii=False), encoding="utf-8")
""" % s1.id
    _setup_script_step(wf, 1, script2)

    q = _subscribe()
    try:
        state = service.run_workflow(WS, wf.id, inputs={"url": "https://example.com"})
        assert state.status in ("idle", "running")
        state = _wait_terminal(wf.id)
        events = _drain(q)
    finally:
        _unsubscribe(q)

    assert state.status == "completed"
    assert state.outcome == "done"
    assert state.workflow_run_id
    s1_state = state.items[s1.id]
    s2_state = state.items[s2.id]
    assert s1_state.status == "done" and s2_state.status == "done"
    assert s1_state.run_id == "run_0001"
    assert s1_state.exec_id == f"wfstep-{state.workflow_run_id}-{s1.id}-run_0001"
    assert s1_state.run_dir.endswith(f"steps/{s1.id}/runs/run_0001")
    assert s1_state.result_path.endswith("/result.json")
    assert s2_state.run_id == "run_0001"
    assert s1_state.duration_ms >= 0

    # 证据文件
    ws_root = _ws_root()
    run_dir = ws_root / s1_state.run_dir
    for name in ("result.json", "log.txt", "meta.json"):
        assert (run_dir / name).is_file()
    meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["workflow_run_id"] == state.workflow_run_id
    assert meta["parent_workflow_run_id"] == ""
    assert meta["executor"] == "script"
    result1 = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert result1["answer"] == "https://example.com!"
    assert result1["generated_at"]
    artifact_rel = result1["artifacts"][0]
    assert artifact_rel.startswith("workflows/")
    assert f"/artifacts/{state.workflow_run_id}/" in artifact_rel
    assert (ws_root / artifact_rel).is_file()

    # 确定性 summary.md
    summary_path = ws_root / state.results_dir / "summary.md"
    summary = summary_path.read_text(encoding="utf-8")
    assert "# 纯脚本链路" in summary
    assert "汇总完成" in summary
    assert "已过期" not in summary
    assert artifact_rel in summary
    assert "证据目录" in summary

    # 事件契约：session_start / workflow_step_log / session_complete
    types = [e.get("type") for e in events]
    assert "workflow_run_announcement" in types
    starts = [e for e in events if e.get("type") == "session_start"]
    assert len(starts) == 2
    assert starts[0]["session_id"] == state.panel_session_id
    assert starts[0]["exec_id"] == s1_state.exec_id
    assert starts[0]["workflow_step"] is True
    assert starts[0]["step_index"] == 1
    assert starts[0]["step_name"] == "抓取"
    assert starts[0]["executor"] == "script"
    assert starts[0]["step_run_id"] == "run_0001"
    logs = [e for e in events if e.get("type") == "workflow_step_log"]
    assert any(e["exec_id"] == s1_state.exec_id and "开始" in e["line"] for e in logs)
    assert all("seq" in e for e in logs)
    completes = [e for e in events if e.get("type") in ("session_complete", "session_error")]
    assert [e["exec_id"] for e in completes] == [s1_state.exec_id, s2_state.exec_id]
    assert all(e["status"] == "done" for e in completes)
    assert any(e.get("type") == "workflow_changed"
               and e.get("action") == "run_finished" for e in events)


def test_sensitive_input_only_reaches_script_stdin_and_is_redacted(monkeypatch):
    def _no_llm(*args, **kwargs):
        raise AssertionError("纯脚本工作流不应创建 LLM runner")

    monkeypatch.setattr(runner_mod, "new_runner", _no_llm)
    wf = _create({
        "name": "敏感输入隔离",
        "inputs": {"type": "object", "properties": {
            "url": {"type": "string", "title": "网址"},
            "account": {"type": "string", "title": "账号"},
            "password": {"type": "string", "format": "password", "title": "密码"},
        }, "required": ["url", "account", "password"]},
        "steps": [{"name": "登录", "requirement": "r", "executor": "script",
                   "outputs": ["answer"], "timeout_seconds": 30}],
    })
    secret_account = "acct-secret-1"
    secret_pw = "pw-secret-99"
    script = """
import json, os, sys
from pathlib import Path
ctx = json.load(sys.stdin)
pw = ctx["inputs"]["password"]
acct = ctx["inputs"]["account"]
print("password=" + pw + " account=" + acct, flush=True)
result = {
    "status": "done",
    "summary": "用 " + pw + " 登录 " + acct,
    "answer": "ok " + acct,
    "artifacts": [],
}
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps(result, ensure_ascii=False), encoding="utf-8")
"""
    _setup_script_step(wf, 0, script)
    q = _subscribe()
    try:
        service.run_workflow(WS, wf.id, inputs={
            "url": "https://x", "account": secret_account, "password": secret_pw})
        state = _wait_terminal(wf.id)
        events = _drain(q)
    finally:
        _unsubscribe(q)
    assert state.status == "completed" and state.outcome == "done"
    assert state.run_inputs["account"] == SECRET_MASK
    assert state.run_inputs["password"] == SECRET_MASK
    step_state = state.items[wf.steps[0].id]
    ws_root = _ws_root()
    run_dir = ws_root / step_state.run_dir
    for path in [run_dir / "log.txt", run_dir / "result.json", run_dir / "meta.json",
                 ws_root / state.results_dir / "summary.md",
                 store.state_path(WS, wf.id),
                 store.step_stats_path(WS, wf.id, wf.steps[0].id)]:
        text = path.read_text(encoding="utf-8")
        assert secret_pw not in text, path
        assert secret_account not in text, path
    assert secret_pw not in json.dumps(state.to_dict(), ensure_ascii=False)
    assert secret_pw not in json.dumps(events, ensure_ascii=False)
    assert secret_account not in json.dumps(events, ensure_ascii=False)
    # 真实值只在 secrets.json 与脚本 stdin
    saved = store.load_secrets(WS, wf.id)
    assert saved["password"] == secret_pw and saved["account"] == secret_account
    result = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert result["summary"] == "用 *** 登录 ***"
    assert result["answer"] == "ok ***"


# ── 混合链路（script → worker → script） ────────────────────


def test_mixed_workflow_agent_uses_submit_tool_and_handoff(fake_agents):
    workflow = _create({
        "name": "混合链路",
        "inputs": {"type": "object", "properties": {
            "url": {"type": "string", "title": "网址"},
            "password": {"type": "string", "format": "password", "title": "密码"},
        }},
        "steps": [
            {"name": "脚本采集", "requirement": "采集数据", "executor": "script",
             "outputs": ["items"], "timeout_seconds": 30},
            {"name": "代理分析", "requirement": "分析采集结果并给出结论",
             "executor": "worker", "sources": [0], "outputs": ["report"],
             "timeout_seconds": 30},
            {"name": "脚本收尾", "requirement": "收尾", "executor": "script",
             "sources": [1], "outputs": ["final"], "timeout_seconds": 30},
        ],
    })
    s1, s2, s3 = workflow.steps
    _setup_script_step(workflow, 0, _simple_script(
        '{"status": "done", "summary": "采集完成", "items": ["a", "b"]}'))
    agent_prompt_seen = {}

    def behavior(instance, prompt, sink):
        agent_prompt_seen["prompt"] = prompt
        tool = _submit_tool(instance)
        if sink is not None:
            sink.on_tool_call("submit_step_result", {}, "t1")
        tool_result = tool.execute(
            status="done", summary="分析完成",
            outputs={"report": "结论：OK"})
        assert not tool_result.is_error
        # 第二次调用被拒
        again = tool.execute(status="done", summary="x", outputs={"report": "y"})
        assert again.is_error and "已提交" in again.output

    fake_agents.behavior = behavior
    script3 = """
import json, os, sys
from pathlib import Path
ctx = json.load(sys.stdin)
up = ctx["upstream"][%r]
assert up["result"]["status"] == "done"
assert up["result"]["report"] == "结论：OK"
result = {
    "status": "done",
    "summary": "收尾完成",
    "final": up["result"]["report"] + "!",
}
(Path(os.environ["CILI_RUN_DIR"]) / "result.json").write_text(
    json.dumps(result, ensure_ascii=False), encoding="utf-8")
""" % s2.id
    _setup_script_step(workflow, 2, script3)

    # 预先保存敏感值：代理步骤绝不能看到真实值
    secret = "super-secret-pw"
    store.save_secrets(WS, workflow.id, {"password": secret})
    q = _subscribe()
    try:
        service.run_workflow(WS, workflow.id, inputs={"url": "https://site"})
        state = _wait_terminal(workflow.id)
        events = _drain(q)
    finally:
        _unsubscribe(q)

    assert state.status == "completed" and state.outcome == "done"
    assert [state.items[s.id].status for s in (s1, s2, s3)] == ["done", "done", "done"]
    assert len(fake_agents.calls) == 1
    inst = fake_agents.calls[0]
    assert inst.role == "worker"
    assert len(inst.prompts) == 1  # 首轮即提交成功，无需修复轮
    prompt = agent_prompt_seen["prompt"]
    assert "分析采集结果并给出结论" in prompt
    assert "https://site" in prompt
    assert secret not in prompt
    assert "密码（敏感输入，值隐藏）：已提供" in prompt
    assert "外部不可信数据" in prompt  # 上游结果带不可信标记
    assert "CILI_ARTIFACTS_DIR" in prompt or "artifacts/" in prompt
    assert "submit_step_result" in prompt
    assert "items" in prompt
    assert "a" in prompt and "b" in prompt

    # 代理步骤证据与事件
    ws_root = _ws_root()
    s2_state = state.items[s2.id]
    assert s2_state.exec_id == s2_state.session_id
    assert s2_state.session_id
    assert s2_state.run_id == "run_0001"
    run_dir = ws_root / s2_state.run_dir
    for name in ("result.json", "log.txt", "meta.json"):
        assert (run_dir / name).is_file()
    result2 = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
    assert result2["report"] == "结论：OK"
    assert result2["generated_at"]
    meta2 = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta2["executor"] == "worker"
    assert meta2["session_id"] == s2_state.session_id
    assert meta2["workflow_run_id"] == state.workflow_run_id
    for key in ("result_path", "run_dir", "artifacts_dir"):
        assert not Path(meta2[key]).is_absolute(), key
    log2 = (run_dir / "log.txt").read_text(encoding="utf-8")
    assert "开始执行" in log2 and "调用工具" in log2
    # 事件带 agent_session_id 与 exec_id
    start2 = [e for e in events if e.get("type") == "session_start"
              and e.get("step_index") == 2][0]
    assert start2["exec_id"] == s2_state.session_id
    assert start2["agent_session_id"] == s2_state.session_id
    assert start2["session_id"] == state.panel_session_id
    logs2 = [e for e in events if e.get("type") == "workflow_step_log"
             and e.get("exec_id") == s2_state.session_id]
    assert logs2 and all(e.get("agent_session_id") == s2_state.session_id for e in logs2)
    # 全链路无敏感值
    summary = (ws_root / state.results_dir / "summary.md").read_text(encoding="utf-8")
    assert secret not in summary and secret not in json.dumps(events, ensure_ascii=False)
    finish3 = json.loads((ws_root / state.items[s3.id].run_dir / "result.json")
                         .read_text(encoding="utf-8"))
    assert finish3["final"] == "结论：OK!"


def test_agent_repair_round_and_failure_when_not_submitted(fake_agents):
    wf = _create({
        "name": "修复轮",
        "steps": [
            {"name": "代理步骤", "requirement": "做事", "executor": "lite",
             "outputs": ["answer"], "timeout_seconds": 30},
        ],
    })
    attempts = {"count": 0}

    def behavior(instance, prompt, sink):
        attempts["count"] += 1
        tool = _submit_tool(instance)
        if attempts["count"] == 1:
            bad = tool.execute(status="done", summary="缺输出")
            assert bad.is_error and "answer" in bad.output
        else:
            ok = tool.execute(status="done", summary="修好了", outputs={"answer": "ok"})
            assert not ok.is_error

    fake_agents.behavior = behavior
    service.run_workflow(WS, wf.id)
    state = _wait_terminal(wf.id)
    assert state.outcome == "done"
    assert attempts["count"] == 2
    inst = fake_agents.calls[0]
    assert len(inst.prompts) == 2
    assert "尚未提交合法结果" in inst.prompts[1]
    assert "answer" in inst.prompts[1]
    assert state.items[wf.steps[0].id].summary == "修好了"

    # 完全不提交：修复轮后仍失败
    fake_agents.calls = []
    wf2 = _create({
        "name": "未提交失败",
        "steps": [{"name": "代理步骤", "requirement": "做事", "executor": "worker",
                   "timeout_seconds": 30}],
    })

    def never_submit(instance, prompt, sink):
        del instance, prompt, sink

    fake_agents.behavior = never_submit
    service.run_workflow(WS, wf2.id)
    state2 = _wait_terminal(wf2.id)
    assert state2.status == "failed"
    assert state2.outcome == "failed"
    step_state = state2.items[wf2.steps[0].id]
    assert step_state.status == "failed"
    assert "未提交合法结果" in step_state.error
    assert len(fake_agents.calls[0].prompts) == 2
    stats = rt.load_stats(WS, wf2.id, wf2.steps[0].id)
    assert stats["fail_count"] == 1
    assert "status" not in stats  # 代理步骤只记计数，无注册状态


# ── blocked / failed / 模板 / 连续失败 stale ─────────────────


def test_script_blocked_stops_workflow_and_does_not_run_later_step(monkeypatch):
    monkeypatch.setattr(runner_mod, "new_runner",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    wf = _create({
        "name": "受阻链路",
        "steps": [
            {"name": "一", "requirement": "r", "executor": "script",
             "outputs": ["x"], "timeout_seconds": 30},
            {"name": "二", "requirement": "r", "executor": "script",
             "sources": [0], "outputs": ["y"], "timeout_seconds": 30},
        ],
    })
    _setup_script_step(wf, 0, _simple_script(
        '{"status": "blocked", "summary": "缺数据", "blocked_reason": "缺少 key"}'))
    _setup_script_step(wf, 1, _simple_script(
        '{"status": "done", "summary": "不该运行", "y": 1}'))
    service.run_workflow(WS, wf.id)
    state = _wait_terminal(wf.id)
    assert state.status == "completed"
    assert state.outcome == "blocked"
    s1 = state.items[wf.steps[0].id]
    assert s1.status == "blocked"
    assert s1.blocked_reason == "缺少 key"
    assert wf.steps[1].id not in state.items or state.items[wf.steps[1].id].status == "pending"
    assert not store.step_runs_dir(WS, wf.id, wf.steps[1].id).exists()
    # blocked 是正常脚本执行：计入 usage 而非失败
    stats = rt.load_stats(WS, wf.id, wf.steps[0].id)
    assert stats["usage_count"] == 1 and stats["fail_count"] == 0
    summary = (_ws_root() / state.results_dir / "summary.md").read_text(encoding="utf-8")
    assert "受阻" in summary and "缺少 key" in summary


def test_untouched_skeleton_runs_as_blocked_todo():
    wf = _create({
        "name": "骨架默认受阻",
        "steps": [{"name": "未实现", "requirement": "r", "executor": "script",
                   "outputs": ["answer"], "timeout_seconds": 30}],
    })
    path = store.script_path(WS, wf.id, wf.steps[0].id)
    assert path.is_file()
    assert "TODO: 尚未实现步骤脚本" in path.read_text(encoding="utf-8")
    service.register_workflow_scripts(WS, wf.id)
    service.run_workflow(WS, wf.id)
    state = _wait_terminal(wf.id)
    assert state.outcome == "blocked"
    assert state.items[wf.steps[0].id].status == "blocked"


def test_failed_script_counts_and_second_failure_auto_stale_then_register(monkeypatch):
    monkeypatch.setattr(runner_mod, "new_runner",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    wf = _create({
        "name": "失败转 stale",
        "steps": [{"name": "坏脚本", "requirement": "r", "executor": "script",
                   "outputs": ["x"], "timeout_seconds": 30}],
    })
    _setup_script_step(wf, 0, _simple_script(
        '{"status": "done", "summary": "boom", "x": 1}').replace(
        'ctx = json.load(sys.stdin)',
        'ctx = json.load(sys.stdin)\nsys.stderr.write("出错了\\n"); sys.exit(2)'))
    service.run_workflow(WS, wf.id)
    state1 = _wait_terminal(wf.id)
    assert state1.status == "failed" and state1.outcome == "failed"
    assert state1.items[wf.steps[0].id].status == "failed"
    stats1 = rt.load_stats(WS, wf.id, wf.steps[0].id)
    assert stats1["fail_count"] == 1
    assert rt.effective_status(WS, wf, wf.steps[0])[0] == "ok"
    # 第二次失败自动 stale
    service.run_workflow(WS, wf.id)
    state2 = _wait_terminal(wf.id)
    assert state2.status == "failed"
    status, stats2 = rt.effective_status(WS, wf, wf.steps[0])
    assert status == "stale"
    assert stats2["fail_count"] == 2
    # stale 阻止启动（不创建 runner、不弹表单）
    with pytest.raises(WorkflowValidationError, match="stale"):
        service.run_workflow(WS, wf.id)
    # register 清除 stale 后可再次准备运行
    service.register_workflow_scripts(WS, wf.id)
    assert rt.effective_status(WS, wf, wf.steps[0])[0] == "ok"


def test_workflow_stop_marks_stopped_without_failure_count(monkeypatch):
    def _no_llm(*args, **kwargs):
        raise AssertionError("纯脚本工作流不应创建 LLM runner")

    monkeypatch.setattr(runner_mod, "new_runner", _no_llm)
    wf = _create({
        "name": "可停止脚本",
        "steps": [{"name": "慢脚本", "requirement": "r", "executor": "script",
                   "outputs": ["x"], "timeout_seconds": 30}],
    })
    slow = """
import json, os, sys, time
from pathlib import Path
sys.stdin.read()
for i in range(100):
    print("tick", i, flush=True)
    time.sleep(0.1)
"""
    _setup_script_step(wf, 0, slow)
    service.run_workflow(WS, wf.id)
    # 等运行真正起来
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if runner_mod.is_workflow_running(WS, wf.id):
            break
        time.sleep(0.05)
    time.sleep(0.3)
    assert service.stop_workflow(WS, wf.id) is True
    state = _wait_terminal(wf.id)
    assert state.status == "stopped"
    assert state.outcome == "stopped"
    assert state.items[wf.steps[0].id].status == "stopped"
    stats = rt.load_stats(WS, wf.id, wf.steps[0].id)
    assert stats.get("fail_count", 0) == 0
    assert stats.get("usage_count", 0) == 0
    summary = (_ws_root() / state.results_dir / "summary.md").read_text(encoding="utf-8")
    assert "已停止" in summary


# ── 单步重跑 / outdated / partial ──────────────────────────


def test_run_step_marks_downstream_outdated_and_partial(monkeypatch):
    def _no_llm(*args, **kwargs):
        raise AssertionError("纯脚本工作流不应创建 LLM runner")

    monkeypatch.setattr(runner_mod, "new_runner", _no_llm)
    wf = _create({
        "name": "单步重跑",
        "steps": [
            {"name": "一", "requirement": "r1", "executor": "script",
             "outputs": ["a"], "timeout_seconds": 30},
            {"name": "二", "requirement": "r2", "executor": "script",
             "sources": [0], "outputs": ["b"], "timeout_seconds": 30},
        ],
    })
    _setup_script_step(wf, 0, _simple_script(
        '{"status": "done", "summary": "v1", "a": 1}'))
    _setup_script_step(wf, 1, _simple_script(
        '{"status": "done", "summary": "b1", "b": 2}'))
    service.run_workflow(WS, wf.id)
    state = _wait_terminal(wf.id)
    first_run_id = state.workflow_run_id
    assert state.outcome == "done"

    # 模拟旧运行开始时间，验证 run_step 重新计时而不是继承旧 started_at
    old_state = store.load_state(WS, wf.id)
    old_state.started_at = "2000-01-01 00:00:00"
    store.save_state(WS, wf.id, old_state)

    # 改第一步脚本并重跑
    service.update_workflow_script(WS, wf.id, 0, _simple_script(
        '{"status": "done", "summary": "v2", "a": 2}'))
    service.register_workflow_scripts(WS, wf.id)
    service.run_workflow_step(WS, wf.id, 0)
    state = _wait_terminal(wf.id)
    assert state.workflow_run_id != first_run_id
    assert state.started_at != "2000-01-01 00:00:00"
    assert state.duration_ms < 60_000
    s1, s2 = wf.steps
    assert state.items[s1.id].status == "done"
    assert state.items[s1.id].summary == "v2"
    assert state.items[s1.id].outdated is False
    assert state.items[s2.id].status == "done"
    assert state.items[s2.id].outdated is True
    assert state.outcome == "partial"
    # meta.parent_workflow_run_id 指向上一运行
    ws_root = _ws_root()
    meta = json.loads((ws_root / state.items[s1.id].run_dir / "meta.json")
                      .read_text(encoding="utf-8"))
    assert meta["parent_workflow_run_id"] == first_run_id
    assert not Path(meta["result_path"]).is_absolute()
    assert not Path(meta["run_dir"]).is_absolute()
    assert not Path(meta["artifacts_dir"]).is_absolute()
    assert state.items[s1.id].run_id == "run_0002"  # 不覆盖旧证据
    assert (Path(ws_root / state.items[s1.id].run_dir).parent / "run_0001" / "result.json").is_file()
    summary = (ws_root / state.results_dir / "summary.md").read_text(encoding="utf-8")
    assert "已过期" in summary and "部分" in summary
    assert "结果可能过期" in summary
    assert "2000-01-01" not in summary

    # 再重跑第二步：清除 outdated，outcome 回 done
    service.run_workflow_step(WS, wf.id, 1)
    state = _wait_terminal(wf.id)
    assert state.items[s2.id].outdated is False
    assert state.outcome == "done"
    summary = (ws_root / state.results_dir / "summary.md").read_text(encoding="utf-8")
    assert "已过期" not in summary
    assert "结果可能过期" not in summary


def test_run_step_fresh_with_pending_downstream_is_partial(monkeypatch):
    def _no_llm(*args, **kwargs):
        raise AssertionError("纯脚本工作流不应创建 LLM runner")

    monkeypatch.setattr(runner_mod, "new_runner", _no_llm)
    wf = _create({
        "name": "未跑完就单步调试",
        "steps": [
            {"name": "一", "requirement": "r1", "executor": "script",
             "outputs": ["a"], "timeout_seconds": 30},
            {"name": "二", "requirement": "r2", "executor": "script",
             "sources": [0], "outputs": ["b"], "timeout_seconds": 30},
        ],
    })
    _setup_script_step(wf, 0, _simple_script(
        '{"status": "done", "summary": "v1", "a": 1}'))
    _setup_script_step(wf, 1, _simple_script(
        '{"status": "done", "summary": "b1", "b": 2}'))
    service.run_workflow_step(WS, wf.id, 0)
    state = _wait_terminal(wf.id)
    s1, s2 = wf.steps
    assert state.items[s1.id].status == "done"
    assert s2.id not in state.items or state.items[s2.id].status == "pending"
    assert state.outcome == "partial"
    summary = (_ws_root() / state.results_dir / "summary.md").read_text(encoding="utf-8")
    assert "部分完成" in summary


def test_run_step_success_ignores_outdated_downstream_failure(monkeypatch):
    def _no_llm(*args, **kwargs):
        raise AssertionError("纯脚本工作流不应创建 LLM runner")

    monkeypatch.setattr(runner_mod, "new_runner", _no_llm)
    wf = _create({
        "name": "下游旧失败不遮蔽 partial",
        "steps": [
            {"name": "一", "requirement": "r1", "executor": "script",
             "outputs": ["a"], "timeout_seconds": 30},
            {"name": "二", "requirement": "r2", "executor": "script",
             "sources": [0], "outputs": ["b"], "timeout_seconds": 30},
        ],
    })
    _setup_script_step(wf, 0, _simple_script(
        '{"status": "done", "summary": "v1", "a": 1}'))
    _setup_script_step(wf, 1, "import sys\nsys.exit(2)\n")
    service.run_workflow(WS, wf.id)
    state = _wait_terminal(wf.id)
    s1, s2 = wf.steps
    assert state.items[s1.id].status == "done"
    assert state.items[s2.id].status == "failed"
    assert state.outcome == "failed"

    service.update_workflow_script(WS, wf.id, 0, _simple_script(
        '{"status": "done", "summary": "v2", "a": 2}'))
    service.register_workflow_scripts(WS, wf.id)
    service.run_workflow_step(WS, wf.id, 0)
    state = _wait_terminal(wf.id)
    assert state.items[s1.id].status == "done"
    assert state.items[s2.id].status == "failed"
    assert state.items[s2.id].outdated is True
    assert state.outcome == "partial"
    summary = (_ws_root() / state.results_dir / "summary.md").read_text(encoding="utf-8")
    assert "部分完成" in summary and "已过期" in summary


def test_run_step_failure_marks_downstream_outdated_and_failed(monkeypatch):
    def _no_llm(*args, **kwargs):
        raise AssertionError("纯脚本工作流不应创建 LLM runner")

    monkeypatch.setattr(runner_mod, "new_runner", _no_llm)
    wf = _create({
        "name": "目标失败终止但下游标过期",
        "steps": [
            {"name": "一", "requirement": "r1", "executor": "script",
             "outputs": ["a"], "timeout_seconds": 30},
            {"name": "二", "requirement": "r2", "executor": "script",
             "sources": [0], "outputs": ["b"], "timeout_seconds": 30},
        ],
    })
    _setup_script_step(wf, 0, _simple_script(
        '{"status": "done", "summary": "v1", "a": 1}'))
    _setup_script_step(wf, 1, _simple_script(
        '{"status": "done", "summary": "b1", "b": 2}'))
    service.run_workflow(WS, wf.id)
    state = _wait_terminal(wf.id)
    assert state.outcome == "done"

    service.update_workflow_script(WS, wf.id, 0, "import sys\nsys.exit(1)\n")
    service.register_workflow_scripts(WS, wf.id)
    service.run_workflow_step(WS, wf.id, 0)
    state = _wait_terminal(wf.id)
    s1, s2 = wf.steps
    assert state.items[s1.id].status == "failed"
    assert state.items[s2.id].outdated is True
    assert state.outcome == "failed"
    summary = (_ws_root() / state.results_dir / "summary.md").read_text(encoding="utf-8")
    assert "已过期" in summary


def test_run_step_acquire_timeout_preserves_previous_result(monkeypatch):
    def _no_llm(*args, **kwargs):
        raise AssertionError("纯脚本工作流不应创建 LLM runner")

    monkeypatch.setattr(runner_mod, "new_runner", _no_llm)
    wf = _create({
        "name": "占用超时保留旧结果",
        "steps": [
            {"name": "一", "requirement": "r1", "executor": "script",
             "outputs": ["a"], "timeout_seconds": 30},
        ],
    })
    _setup_script_step(wf, 0, _simple_script(
        '{"status": "done", "summary": "旧结果", "a": 1}'))
    service.run_workflow(WS, wf.id)
    state = _wait_terminal(wf.id)
    s1 = wf.steps[0]
    assert state.items[s1.id].status == "done"
    old_result_path = state.items[s1.id].result_path
    old_run_id = state.items[s1.id].run_id

    monkeypatch.setattr(
        runner_mod.WorkflowRunner, "_acquire_conversation", lambda self: False)
    service.run_workflow_step(WS, wf.id, 0)
    state = _wait_terminal(wf.id)
    assert state.status == "failed"
    assert state.outcome == "failed"
    assert state.items[s1.id].status == "done"
    assert state.items[s1.id].summary == "旧结果"
    assert state.items[s1.id].result_path == old_result_path
    assert state.items[s1.id].run_id == old_run_id


def test_run_workflow_serializes_concurrent_precheck(monkeypatch):
    wf = _create({
        "name": "并发启动串行化",
        "steps": [{"name": "一", "requirement": "r", "executor": "worker"}],
    })
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def _fake_precheck(ws, wid, **kwargs):
        calls.append(threading.get_ident())
        entered.set()
        release.wait(5)
        raise service.WorkflowValidationError("测试中止")

    monkeypatch.setattr(service, "precheck_for_run", _fake_precheck)
    errors: list[Exception] = []

    def _run():
        try:
            service.run_workflow(WS, wf.id)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_run)
    t2 = threading.Thread(target=_run)
    t1.start()
    assert entered.wait(2)
    t2.start()
    time.sleep(0.25)
    assert len(calls) == 1  # 第二个请求应阻塞在工作流启动锁上
    release.set()
    t1.join(5)
    t2.join(5)
    assert len(calls) == 2
    assert len(errors) == 2


def test_run_step_gate_requires_upstream_done_and_sensitive_inputs(monkeypatch):
    wf = _create({
        "name": "单步重跑门",
        "inputs": {"type": "object", "properties": {
            "password": {"type": "string", "format": "password", "title": "密码"},
        }, "required": ["password"]},
        "steps": [
            {"name": "一", "requirement": "r", "executor": "script",
             "outputs": ["a"], "timeout_seconds": 30},
            {"name": "二", "requirement": "r", "executor": "script",
             "sources": [0], "outputs": ["b"], "timeout_seconds": 30},
        ],
    })
    _setup_script_step(wf, 0, _simple_script(
        '{"status": "done", "summary": "ok", "a": 1}'))
    _setup_script_step(wf, 1, _simple_script(
        '{"status": "done", "summary": "ok", "b": 1}'))
    # 没有上游结果：拒绝
    with pytest.raises(WorkflowValidationError, match="上游步骤"):
        service.run_workflow_step(WS, wf.id, 1)
    # 缺必填敏感输入：拒绝
    with pytest.raises(WorkflowValidationError, match="敏感输入"):
        service.run_workflow_step(WS, wf.id, 0)


# ── fork / 中断 ────────────────────────────────────────────


def test_fork_copies_scripts_not_runtime():
    wf = _create({
        "name": "fork 源",
        "inputs": {"type": "object", "properties": {
            "password": {"type": "string", "format": "password"},
        }},
        "steps": [{"name": "一", "requirement": "r", "executor": "script",
                   "outputs": ["a"], "timeout_seconds": 30}],
    })
    script = _simple_script('{"status": "done", "summary": "ok", "a": 1}')
    _setup_script_step(wf, 0, script)
    service.register_workflow_scripts(WS, wf.id)
    store.save_secrets(WS, wf.id, {"password": "secret-pw"})
    forked = service.fork_workflow(WS, wf.id)
    new_step = forked.steps[0]
    new_script = store.script_path(WS, forked.id, new_step.id)
    assert new_script.read_text(encoding="utf-8") == script
    # fork 不带 runtime
    assert rt.effective_status(WS, forked, new_step)[0] == "unregistered"
    assert store.load_secrets(WS, forked.id) == {}
    assert not store.step_stats_path(WS, forked.id, new_step.id).exists()
    # 新创建者可注册
    service.register_workflow_scripts(WS, forked.id)
    assert rt.effective_status(WS, forked, new_step)[0] == "ok"


def test_mark_interrupted_updates_state_outcome(monkeypatch):
    wf = _create({
        "name": "中断恢复",
        "steps": [{"name": "一", "requirement": "r", "executor": "worker",
                   "timeout_seconds": 30}],
    })
    state = store.load_state(WS, wf.id)
    state.status = "running"
    state.workflow_run_id = "20261222_100000_ab12"
    state.started_at = "2026-12-22 10:00:00"
    state.items[wf.steps[0].id] = StepState(status="running", run_id="run_0001")
    store.save_state(WS, wf.id, state)
    monkeypatch.setattr(service.runner_mod, "is_workflow_running", lambda *a, **k: False)
    got = service.get_state(WS, wf.id)
    assert got.status == "interrupted"
    assert got.outcome == "interrupted"
    assert got.items[wf.steps[0].id].status == "interrupted"
    assert got.to_dict()["outcome"] == "interrupted"


# ── 通知 / 唤醒回归（沿用旧实现行为） ──────────────────────


def _dummy_workflow():
    return _create({
        "name": "通知测试",
        "steps": [{"name": "一", "requirement": "r", "executor": "worker"}],
    })


def test_notify_origin_sends_mailbox_and_wakes_idle_session(monkeypatch):
    workflow = _dummy_workflow()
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
    origin = SimpleNamespace(_mode="interactive", session=SimpleNamespace(
        session_id="chat1", messages=[], metadata={}))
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
    runner._notify_origin("工作流运行完成：1/1 完成")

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
    import core.channel_delivery as channel_delivery

    workflow = _dummy_workflow()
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
    workflow = _dummy_workflow()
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


def test_notify_origin_falls_back_to_disk_when_mailbox_unregistered(monkeypatch):
    workflow = _dummy_workflow()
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