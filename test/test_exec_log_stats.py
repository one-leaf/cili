"""Exec log stats / epoch merge tests."""

import json
from types import SimpleNamespace

from core.agent_run import AgentRunStore
from core.agent_stats import AgentStats
from core.session.session import ExecLogStore


def _exec_store(tmp_path):
    return ExecLogStore(SimpleNamespace(session_dir=tmp_path, session_id="s1"))


def test_agent_stats_add_and_roundtrip():
    total = AgentStats(1, 2, 3) + AgentStats(2, 3, 4)
    assert total.to_dict() == {
        "iterations": 3,
        "message_count": 5,
        "tool_call_count": 7,
    }
    assert AgentStats.from_dict({"iterations": "5", "message_count": None}) == AgentStats(5, 0, 0)
    assert AgentStats.from_dict(None) == AgentStats()


def _write_new_exec(tmp_path, exec_id="exec_x", status="completed", stats=None):
    exec_dir = tmp_path / exec_id
    exec_dir.mkdir(exist_ok=True)
    (exec_dir / "meta.json").write_text(json.dumps({"metadata": {
        "exec_id": exec_id,
        "task": "task",
        "summary": "done",
        "status": status,
        "stats": stats or {},
    }}), encoding="utf-8")
    (exec_dir / "messages.jsonl").write_text(
        json.dumps({"role": "assistant", "content": "a1"}) + "\n", encoding="utf-8",
    )
    return exec_dir


def test_load_execution_new_format(tmp_path):
    """新格式：meta.json 状态/统计 + messages.jsonl 历史。"""
    _write_new_exec(tmp_path, stats={"iterations": 3, "message_count": 1, "tool_call_count": 4})

    payload = _exec_store(tmp_path).load_execution("exec_x")

    assert payload["status"] == "completed"
    assert payload["summary"] == "done"
    assert payload["stats"]["iterations"] == 3
    assert [m["content"] for m in payload["messages"]] == ["a1"]


def test_legacy_exec_is_deprecated(tmp_path):
    """旧格式（run.json / epochs / 无 exec_id）不解析，按已作废返回。"""
    exec_dir = tmp_path / "exec_x"
    (exec_dir / "epochs").mkdir(parents=True)
    (exec_dir / "run.json").write_text(
        json.dumps({"exec_id": "exec_x", "epochs": [{"epoch": 1}]}), encoding="utf-8",
    )
    (exec_dir / "index.json").write_text(json.dumps({
        "exec_id": "exec_x", "task": "t",
        "metadata": {"status": "running", "stats": {"iterations": 2}},
        "messages": [{"role": "assistant", "content": "a1"}],
    }), encoding="utf-8")

    payload = _exec_store(tmp_path).load_execution("exec_x")
    assert payload["status"] == "deprecated"
    assert payload["messages"] == []
    assert payload["stats"] == {}
    assert _exec_store(tmp_path).load_agent_log("exec_x")["metadata"]["status"] == "deprecated"


def test_missing_exec_dir_returns_none(tmp_path):
    assert _exec_store(tmp_path).load_execution("exec_missing") is None
    assert _exec_store(tmp_path).load_agent_log("exec_missing") is None


def test_append_exec_messages_appends_and_rewrites_on_insert(tmp_path):
    """追加游标：尾部增长只追加；中段插入（压缩摘要）触发整文件重写"""
    from core.session.session import append_exec_messages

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


def test_list_agent_logs_marks_legacy_deprecated(tmp_path):
    """旧格式不解析，列表里保留「已作废」条目。"""
    exec_dir = tmp_path / "exec_x"
    exec_dir.mkdir()
    (exec_dir / "index.json").write_text(
        json.dumps({"exec_id": "exec_x", "task": "写代码"}), encoding="utf-8",
    )

    logs = _exec_store(tmp_path).list_agent_logs()
    assert logs == [{
        "exec_id": "exec_x", "task": "", "summary": "",
        "metadata": {"status": "deprecated"},
    }]


def test_list_agent_logs_new_format(tmp_path):
    _write_new_exec(tmp_path)
    logs = _exec_store(tmp_path).list_agent_logs()
    assert logs[0]["task"] == "task"
    assert logs[0]["metadata"]["status"] == "completed"


def test_agent_run_store_ignores_unreadable_run_json(tmp_path):
    exec_dir = tmp_path / "exec_x"
    exec_dir.mkdir()
    (exec_dir / "run.json").write_text(
        json.dumps({"exec_id": "exec_x", "epochs": [{"epoch": 1, "iterations": 2}]}),
        encoding="utf-8",
    )
    assert AgentRunStore(tmp_path).get("exec_x") is None
