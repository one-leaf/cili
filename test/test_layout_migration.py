"""本地布局迁移：备份、旧→新路径、幂等。"""

from __future__ import annotations

import json
from pathlib import Path

import core.ws.layout_migration as lm


def _write(path: Path, text: str = "x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_migrate_data_dir_moves_runtime_and_config(tmp_path, monkeypatch):
    data = tmp_path / "ws" / ".cili"
    _write(data / "memory" / "MEMORY.md", "index")
    _write(data / "memory" / "summary.md", "summary")
    _write(data / "memory" / "journal.jsonl", json.dumps({"cursor": 1, "session_key": "s1", "key": "k"}) + "\n")
    _write(data / "workflows" / "wf1" / "workflow.json", "{}")
    _write(data / "workflows" / "wf1" / "state.json", "{}")
    _write(data / "workflows" / "wf1" / "runs" / "r1" / "run.json", "{}")
    _write(data / "cron" / "j1" / "job.json", "{}")
    _write(data / "cron" / "j1" / "state.json", "{}")
    _write(data / "tools" / "todo" / "s1.json", "{}")
    _write(data / "approval_rules.json", json.dumps({"rules": [{"id": "r-a", "kind": "command"}], "constraints": []}))
    _write(data / "sensitive_words.json", json.dumps({"enabled": True, "rules": [{"word": "x", "replacement": "y"}]}))
    _write(data / "courseware" / "quiz-results.jsonl", "{}\n")
    _write(data / "sessions" / "s1" / "index.json", "{}")
    _write(data / "sessions" / "s1" / "call_1.txt", "output")
    _write(data / "sessions" / "s1" / "attachments" / "a.png", "img")
    _write(data / "sessions" / "s1" / "goal.json", "{}")
    _write(data / "sessions" / "s1" / "index.json.legacy", "{}")
    _write(data / "tmp" / "downloads" / "d.txt", "download")

    monkeypatch.setattr(lm, "_backup", lambda p: tmp_path / "backup")

    assert lm.migrate_data_dir(data) is True

    assert (data / "runtime" / "workflows" / "wf1" / "state.json").is_file()
    assert (data / "runtime" / "workflows" / "wf1" / "runs" / "r1" / "run.json").is_file()
    assert (data / "runtime" / "cron" / "j1" / "state.json").is_file()
    assert (data / "runtime" / "todo" / "s1.json").is_file()
    assert (data / "runtime" / "memory" / "sessions" / "s1" / "journal.jsonl").is_file()
    assert (data / "cache" / "memory" / "summary.md").is_file()
    # 旧索引不迁移，留给启动期 cleanup_legacy_index 备份后删除
    assert (data / "memory" / "MEMORY.md").is_file()
    assert (data / "config" / "approval_rules" / "r-a.json").is_file()
    assert (data / "config" / "sensitive_words" / "settings.json").is_file()
    assert (data / "cache" / "tool_output" / "s1" / "call_1.txt").is_file()
    assert (data / "cache" / "tool_output" / "s1" / "attachments" / "a.png").is_file()
    assert (tmp_path / "ws" / "downloads" / "d.txt").is_file()
    assert (data / "sessions" / "s1" / "goal.json").exists() is False
    assert (data / "sessions" / "s1" / "index.json.legacy").exists() is False
    assert (data / "runtime" / ".layout-migrated").is_file()
    assert (data / "config" / "layout.json").is_file()
    assert lm.migrate_data_dir(data) is False


def test_migrate_data_dir_retries_after_partial_failure(tmp_path, monkeypatch):
    """上次迁移在写 marker 前失败（.migrated 已存在、journal 又被重新写入）时能重跑。"""
    data = tmp_path / "ws" / ".cili"
    rec = {"cursor": 1, "session_key": "s1", "key": "k1"}
    _write(data / "memory" / "journal.jsonl", json.dumps(rec) + "\n")
    _write(data / "memory" / "journal.jsonl.migrated", "already\n")
    # 上次失败前已并入 runtime 的同一条记录不应重复写入
    _write(data / "runtime" / "memory" / "sessions" / "s1" / "journal.jsonl", json.dumps(rec) + "\n")
    _write(data / "approval_rules.json", json.dumps({"rules": [], "constraints": []}))
    _write(data / "approval_rules.json.migrated", "already")
    _write(data / "sensitive_words.json", json.dumps({"enabled": False, "rules": []}))
    _write(data / "sensitive_words.json.migrated", "already")

    monkeypatch.setattr(lm, "_backup", lambda p: tmp_path / "backup")

    assert lm.migrate_data_dir(data) is True

    assert not (data / "memory" / "journal.jsonl").exists()
    assert (data / "memory" / "journal.jsonl.migrated").is_file()
    assert not (data / "approval_rules.json").exists()
    assert not (data / "sensitive_words.json").exists()
    runtime = data / "runtime" / "memory" / "sessions" / "s1" / "journal.jsonl"
    lines = [line for line in runtime.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines == [json.dumps(rec)]
    assert (data / "runtime" / ".layout-migrated").is_file()


def test_shared_layout_guard(tmp_path, monkeypatch):
    data = tmp_path / "ws" / ".cili"
    _write(data / "sessions" / "s1" / "meta.json", "{}")
    _write(data / "sessions" / "s1" / "call_1.txt", "output")
    _write(data / "sessions" / "s1" / "exec_a" / "index.json", "{}")
    _write(data / "memory" / "journal.jsonl", "{}\n")
    _write(data / "workflows" / "wf1" / "state.json", "{}")
    monkeypatch.setattr(lm, "_backup", lambda p: tmp_path / "backup")

    lm.migrate_data_dir(data)

    assert not (data / "sessions" / "s1" / "call_1.txt").exists()
    assert not (data / "memory" / "journal.jsonl").exists()
    assert not (data / "workflows" / "wf1" / "state.json").exists()
    # exec 执行索引仍允许留在共享会话目录
    assert (data / "sessions" / "s1" / "exec_a" / "index.json").is_file()
    assert (data / "runtime" / "workflows" / "wf1" / "state.json").is_file()


def test_new_format_session_files_preserved(tmp_path, monkeypatch):
    """新格式会话与 exec 子目录的 state/checkpoints/attachments/tool-results 不被误移。"""
    data = tmp_path / "ws" / ".cili"
    s_new = data / "sessions" / "new1"
    _write(s_new / "meta.json", json.dumps({"session_id": "new1"}))
    _write(s_new / "state.json", json.dumps({"version": 1, "session_id": "new1"}))
    _write(s_new / "messages.jsonl", "")
    _write(s_new / "checkpoints.jsonl", "")
    _write(s_new / "baseline.jsonl", "")
    _write(s_new / "attachments" / "a.png", "img")
    _write(s_new / "tool-results" / "t1.txt", "out")
    _write(s_new / "exec_e1" / "meta.json", json.dumps({"session_id": "exec_e1"}))
    _write(s_new / "exec_e1" / "state.json", json.dumps({"version": 1, "session_id": "exec_e1"}))
    _write(s_new / "exec_e1" / "attachments" / "b.png", "img")
    _write(s_new / "exec_e1" / "tool-results" / "t2.txt", "out")
    # 旧会话仍按旧行为收拢到 cache
    s_old = data / "sessions" / "old1"
    _write(s_old / "index.json", "{}")
    _write(s_old / "call_1.txt", "output")
    _write(s_old / "attachments" / "c.png", "img")

    monkeypatch.setattr(lm, "_backup", lambda p: tmp_path / "backup")
    assert lm.migrate_data_dir(data) is True

    assert (s_new / "state.json").is_file()
    assert (s_new / "attachments" / "a.png").is_file()
    assert (s_new / "tool-results" / "t1.txt").is_file()
    assert (s_new / "exec_e1" / "state.json").is_file()
    assert (s_new / "exec_e1" / "attachments" / "b.png").is_file()
    assert (s_new / "exec_e1" / "tool-results" / "t2.txt").is_file()
    cache = data / "cache" / "tool_output"
    assert not (cache / "new1").exists()
    assert not (cache / "e1").exists()
    assert (cache / "old1" / "call_1.txt").is_file()
    assert (cache / "old1" / "attachments" / "c.png").is_file()
