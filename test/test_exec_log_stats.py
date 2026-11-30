"""Exec log stats / epoch merge tests."""

import json
from types import SimpleNamespace

from core.agent_run import AgentRunManager, AgentRunStore
from core.agent_stats import AgentStats
from core.session import ExecLogStore


def _exec_store(tmp_path):
    return ExecLogStore(SimpleNamespace(session_dir=tmp_path, session_id="s1"))


def _write_index(tmp_path, messages, stats, status="running"):
    exec_dir = tmp_path / "exec_x"
    exec_dir.mkdir(exist_ok=True)
    (exec_dir / "index.json").write_text(json.dumps({
        "exec_id": "exec_x",
        "session_id": "s1",
        "task": "task",
        "summary": "",
        "metadata": {"status": status, "stats": stats.to_dict()},
        "messages": messages,
    }), encoding="utf-8")


def test_agent_stats_add_and_roundtrip():
    total = AgentStats(1, 2, 3) + AgentStats(2, 3, 4)
    assert total.to_dict() == {
        "iterations": 3,
        "message_count": 5,
        "tool_call_count": 7,
    }
    assert AgentStats.from_dict({"iterations": "5", "message_count": None}) == AgentStats(5, 0, 0)
    assert AgentStats.from_dict(None) == AgentStats()


def test_load_execution_merges_running_epoch(tmp_path):
    mgr = AgentRunManager(tmp_path)
    mgr.create(exec_id="exec_x", root_session_id="s1", role="worker", task="t", max_epochs=2)
    mgr.start("exec_x", epoch=1)
    mgr.archive_epoch(
        "exec_x", epoch=1, status="handoff", exit_reason="max_iterations",
        truncated=True, max_iterations=10, summary="h",
        stats=AgentStats(iterations=2, message_count=1, tool_call_count=3),
        messages=[{"role": "assistant", "content": "a1"}],
    )
    mgr.start("exec_x", epoch=2)
    _write_index(
        tmp_path,
        [{"role": "assistant", "content": "a2"}],
        AgentStats(iterations=3, message_count=2, tool_call_count=4),
    )

    payload = _exec_store(tmp_path).load_execution("exec_x")

    assert [m["_meta"]["epoch"] for m in payload["messages"]] == [1, 2]
    assert payload["stats"] == {
        "iterations": 3,
        "message_count": 2,
        "tool_call_count": 4,
    }
    assert [e["epoch"] for e in payload["epochs"]] == [1, 2]


def test_load_execution_does_not_duplicate_archived_epoch(tmp_path):
    mgr = AgentRunManager(tmp_path)
    mgr.create(exec_id="exec_x", root_session_id="s1", role="worker", task="t")
    mgr.start("exec_x", epoch=1)
    mgr.archive_epoch(
        "exec_x", epoch=1, status="completed", exit_reason="completed",
        truncated=False, max_iterations=10, summary="done",
        stats=AgentStats(iterations=2, message_count=1, tool_call_count=3),
        messages=[{"role": "assistant", "content": "a1"}],
    )
    _write_index(
        tmp_path,
        [{"role": "assistant", "content": "a1"}],
        AgentStats(iterations=2, message_count=1, tool_call_count=3),
        status="completed",
    )

    payload = _exec_store(tmp_path).load_execution("exec_x")

    assert len(payload["messages"]) == 1
    assert payload["messages"][0]["_meta"]["epoch"] == 1
    assert payload["status"] == "completed"


def test_archive_epoch_writes_messages_jsonl(tmp_path):
    """epoch 消息写独立 JSONL，epoch JSON 只留元数据"""
    mgr = AgentRunManager(tmp_path)
    mgr.create(exec_id="exec_x", root_session_id="s1", role="worker", task="t")
    mgr.start("exec_x", epoch=1)
    mgr.archive_epoch(
        "exec_x", epoch=1, status="completed", exit_reason="completed",
        truncated=False, max_iterations=10, summary="done",
        stats=AgentStats(iterations=1, message_count=2, tool_call_count=0),
        messages=[
            {"role": "assistant", "content": "a1"},
            {"role": "user", "content": "a2"},
        ],
    )
    exec_dir = tmp_path / "exec_x"
    epoch_json = json.loads((exec_dir / "epochs" / "1.json").read_text(encoding="utf-8"))
    assert "messages" not in epoch_json
    lines = (exec_dir / "epochs" / "1.messages.jsonl").read_text(
        encoding="utf-8").splitlines()
    assert len(lines) == 2

    payload = _exec_store(tmp_path).load_execution("exec_x")
    assert [m["content"] for m in payload["messages"]] == ["a1", "a2"]


def test_load_execution_skips_corrupt_epoch_message_line(tmp_path):
    """epoch 消息 JSONL 单行损坏：跳过该行，其余消息照常返回"""
    mgr = AgentRunManager(tmp_path)
    mgr.create(exec_id="exec_x", root_session_id="s1", role="worker", task="t")
    mgr.start("exec_x", epoch=1)
    mgr.archive_epoch(
        "exec_x", epoch=1, status="completed", exit_reason="completed",
        truncated=False, max_iterations=10, summary="done",
        stats=AgentStats(iterations=1, message_count=2, tool_call_count=0),
        messages=[
            {"role": "assistant", "content": "a1"},
            {"role": "assistant", "content": "a2"},
        ],
    )
    path = tmp_path / "exec_x" / "epochs" / "1.messages.jsonl"
    lines = path.read_text(encoding="utf-8").split("\n")
    lines.insert(1, "{broken json")
    path.write_text("\n".join(lines), encoding="utf-8")

    payload = _exec_store(tmp_path).load_execution("exec_x")
    assert [m["content"] for m in payload["messages"]] == ["a1", "a2"]


def test_append_exec_messages_appends_and_rewrites_on_insert(tmp_path):
    """追加游标：尾部增长只追加；中段插入（压缩摘要）触发整文件重写"""
    from core.session import append_exec_messages

    path = tmp_path / "msgs.jsonl"
    state = {"count": None, "last": None}
    msgs = [{"role": "user", "content": "1"}]
    append_exec_messages(path, msgs, state)
    msgs.append({"role": "assistant", "content": "2"})
    append_exec_messages(path, msgs, state)
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2

    msgs.insert(0, {"role": "user", "content": "0"})  # 模拟压缩摘要插入中段
    append_exec_messages(path, msgs, state)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["content"] == "0"
    assert json.loads(lines[-1])["content"] == "2"


def test_list_agent_logs_falls_back_to_run_json(tmp_path):
    """index.json 缺失时列表用 run.json 兜底，执行记录不消失"""
    mgr = AgentRunManager(tmp_path)
    mgr.create(exec_id="exec_x", root_session_id="s1", role="worker", task="写代码")
    mgr.start("exec_x", epoch=1)

    logs = _exec_store(tmp_path).list_agent_logs()
    assert len(logs) == 1
    assert logs[0]["exec_id"] == "exec_x"
    assert logs[0]["task"] == "写代码"
    assert logs[0]["metadata"]["status"] == "running"


def test_agent_run_store_ignores_unreadable_run_json(tmp_path):
    exec_dir = tmp_path / "exec_x"
    exec_dir.mkdir()
    (exec_dir / "run.json").write_text(
        json.dumps({"exec_id": "exec_x", "epochs": [{"epoch": 1, "iterations": 2}]}),
        encoding="utf-8",
    )
    assert AgentRunStore(tmp_path).get("exec_x") is None
