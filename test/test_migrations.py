"""core/migrations 测试：版本文件幂等、步骤失败中止、占位标记重写。"""

from __future__ import annotations

import json

from core.migrations import load_completed, run_pending
from core.migrations.steps import migrate_placeholder_meta


def test_run_pending_records_and_is_idempotent(tmp_path):
    calls: list[str] = []
    steps = [
        ("a", lambda: calls.append("a")),
        ("b", lambda: calls.append("b")),
    ]
    assert run_pending(steps, tmp_path) == ["a", "b"]
    assert calls == ["a", "b"]
    # 第二次：全部已记录，不重复执行
    assert run_pending(steps, tmp_path) == []
    assert calls == ["a", "b"]
    assert load_completed(tmp_path) == ["a", "b"]


def test_run_pending_stops_on_failure(tmp_path):
    def boom():
        raise RuntimeError("fail")

    steps = [("ok", lambda: None), ("bad", boom), ("never", lambda: None)]
    try:
        run_pending(steps, tmp_path)
    except RuntimeError:
        pass
    else:  # pragma: no cover - 必须抛
        raise AssertionError("step 失败应上抛")
    # 失败步骤及其后续都不记入版本文件
    assert load_completed(tmp_path) == ["ok"]


def test_migrate_placeholder_meta_rewrites_session(tmp_path):
    workspace = tmp_path / "ws"
    session_dir = workspace / "sessions" / "abc12345"
    session_dir.mkdir(parents=True)
    records = [
        {"role": "user", "content": "hi"},
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "t1", "content": "Waiting...",
            "meta": {"completed": False, "tool_name": "ask_user"},
        }]},
    ]
    jsonl = session_dir / "messages.jsonl"
    jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    # block 级 meta 的真实落点：index.json commits[].blocks
    index = session_dir / "index.json"
    index.write_text(json.dumps({
        "schema_version": 2, "next_seq": 3,
        "commits": [
            {"seq": 1, "msg_meta": {}, "blocks": {}},
            {"seq": 2, "msg_meta": {}, "blocks": {
                "t1": {"completed": False, "tool_name": "ask_user"},
            }},
        ],
    }), encoding="utf-8")
    workspaces_json = tmp_path / "workspaces.json"
    workspaces_json.write_text(json.dumps([{"uuid": "w1"}]), encoding="utf-8")

    changed = migrate_placeholder_meta(workspaces_json, lambda uuid: workspace)
    assert changed == 2  # messages.jsonl + index.json 各重写一次
    lines = [json.loads(x) for x in jsonl.read_text(encoding="utf-8").splitlines()]
    meta = lines[1]["content"][0]["meta"]
    assert meta["ask_user_completed"] is False
    assert meta["completed"] is False  # 旧键保留，双读兼容

    index_data = json.loads(index.read_text(encoding="utf-8"))
    block_meta = index_data["commits"][1]["blocks"]["t1"]
    assert block_meta["ask_user_completed"] is False
    assert block_meta["completed"] is False

    # 幂等：再次执行不再改写
    assert migrate_placeholder_meta(workspaces_json, lambda uuid: workspace) == 0


def _write_session(tmp_path, blocks, *, jsonl_blocks=None):
    """落一个最小会话目录，返回 (workspaces_json, session_dir)。"""
    workspace = tmp_path / "ws"
    session_dir = workspace / "sessions" / "abc12345"
    session_dir.mkdir(parents=True)
    (session_dir / "messages.jsonl").write_text(
        json.dumps({"role": "user", "content": jsonl_blocks or []}) + "\n",
        encoding="utf-8",
    )
    (session_dir / "index.json").write_text(json.dumps({
        "schema_version": 2, "next_seq": 2,
        "commits": [{"seq": 1, "msg_meta": {}, "blocks": blocks}],
    }), encoding="utf-8")
    workspaces_json = tmp_path / "workspaces.json"
    workspaces_json.write_text(json.dumps([{"uuid": "w1"}]), encoding="utf-8")
    return workspaces_json, session_dir


def test_meta_completed_exec_card_becomes_status(tmp_path):
    """exec 卡片：completed 表示「调用已返回」，落成 status。"""
    from core.migrations.steps import migrate_session_meta_completed

    workspaces_json, session_dir = _write_session(tmp_path, {
        "t1": {"exec_id": "exec_1", "tool_name": "agent", "completed": True},
        "t2": {"exec_id": "exec_2", "tool_name": "agent", "completed": False},
    })
    migrate_session_meta_completed(workspaces_json, lambda uuid: session_dir.parent.parent)

    blocks = json.loads((session_dir / "index.json").read_text(encoding="utf-8"))["commits"][0]["blocks"]
    assert blocks["t1"]["status"] == "completed"
    assert blocks["t2"]["status"] == "running"
    assert "completed" not in blocks["t1"]
    assert "completed" not in blocks["t2"]


def test_meta_completed_exec_card_status_not_overwritten(tmp_path):
    """已有 status 的卡片不被兜底值覆盖。"""
    from core.migrations.steps import migrate_session_meta_completed

    workspaces_json, session_dir = _write_session(tmp_path, {
        "t1": {"exec_id": "exec_1", "completed": True, "status": "stopped"},
    })
    migrate_session_meta_completed(workspaces_json, lambda uuid: session_dir.parent.parent)

    blocks = json.loads((session_dir / "index.json").read_text(encoding="utf-8"))["commits"][0]["blocks"]
    assert blocks["t1"]["status"] == "stopped"
    assert "completed" not in blocks["t1"]


def test_meta_completed_placeholder_becomes_ask_user_completed(tmp_path):
    """占位 tool_result：completed 是旧名，落成 ask_user_completed。"""
    from core.migrations.steps import migrate_session_meta_completed

    workspaces_json, session_dir = _write_session(tmp_path, {
        "t1": {"tool_name": "ask_user", "completed": False},
    })
    migrate_session_meta_completed(workspaces_json, lambda uuid: session_dir.parent.parent)

    meta = json.loads((session_dir / "index.json").read_text(encoding="utf-8"))["commits"][0]["blocks"]["t1"]
    assert meta["ask_user_completed"] is False
    assert "completed" not in meta


def test_meta_completed_strips_misapplied_placeholder_key(tmp_path):
    """旧迁移给 exec 卡片误加的 ask_user_completed 会让它被当成待答卡片，清掉。"""
    from core.migrations.steps import migrate_session_meta_completed

    workspaces_json, session_dir = _write_session(tmp_path, {
        "t1": {"exec_id": "exec_1", "completed": False, "ask_user_completed": False},
    })
    migrate_session_meta_completed(workspaces_json, lambda uuid: session_dir.parent.parent)

    meta = json.loads((session_dir / "index.json").read_text(encoding="utf-8"))["commits"][0]["blocks"]["t1"]
    assert "ask_user_completed" not in meta
    assert meta["status"] == "running"


def test_meta_completed_reaches_messages_jsonl(tmp_path):
    """messages.jsonl 也扫：块级 meta 两处都有。"""
    from core.migrations.steps import migrate_session_meta_completed

    workspaces_json, session_dir = _write_session(
        tmp_path, {}, jsonl_blocks=[{
            "type": "tool_result", "tool_use_id": "t1",
            "meta": {"tool_name": "ask_user", "completed": False},
        }],
    )
    migrate_session_meta_completed(workspaces_json, lambda uuid: session_dir.parent.parent)

    line = json.loads((session_dir / "messages.jsonl").read_text(encoding="utf-8").splitlines()[0])
    meta = line["content"][0]["meta"]
    assert meta["ask_user_completed"] is False
    assert "completed" not in meta


def test_meta_completed_is_idempotent(tmp_path):
    from core.migrations.steps import migrate_session_meta_completed

    workspaces_json, session_dir = _write_session(tmp_path, {
        "t1": {"exec_id": "exec_1", "completed": True},
        "t2": {"tool_name": "ask_user", "completed": False},
    })
    get_dir = lambda uuid: session_dir.parent.parent  # noqa: E731
    assert migrate_session_meta_completed(workspaces_json, get_dir) == 1  # 只有 index.json
    assert migrate_session_meta_completed(workspaces_json, get_dir) == 0


def test_migrate_session_meta_key_rewrites_legacy_key(tmp_path):
    from core.migrations.steps import migrate_session_meta_key

    workspace = tmp_path / "ws"
    session_dir = workspace / "sessions" / "abc12345"
    session_dir.mkdir(parents=True)
    records = [
        {"seq": 0, "id": "m0", "role": "user", "content": "hi",
         "_meta": {"time_context": True}},
        {"seq": 1, "id": "m1", "role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "t1", "content": "ok",
            "_meta": {"tool_name": "bash", "ask_user_completed": False},
        }]},
        {"seq": 2, "id": "m2", "role": "assistant", "content": [{
            "type": "tool_use", "id": "t2", "name": "bash",
            "input": {"_meta": "keep"},
        }]},
    ]
    jsonl = session_dir / "messages.jsonl"
    jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    workspaces_json = tmp_path / "workspaces.json"
    workspaces_json.write_text(json.dumps([{"uuid": "w1"}]), encoding="utf-8")
    exec_dir = session_dir / "exec_abc12345"
    exec_dir.mkdir()
    (exec_dir / "messages.jsonl").write_text(
        json.dumps({"seq": 0, "id": "e0", "role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "t3", "content": "ok",
            "_meta": {"tool_name": "read"},
        }]}) + "\n",
        encoding="utf-8",
    )
    get_dir = lambda uuid: workspace  # noqa: E731

    assert migrate_session_meta_key(workspaces_json, get_dir) == 2
    lines = [json.loads(x) for x in jsonl.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["meta"] == {"time_context": True}
    assert "_meta" not in lines[0]
    assert lines[1]["content"][0]["meta"] == {
        "tool_name": "bash", "ask_user_completed": False,
    }
    assert "_meta" not in lines[1]["content"][0]
    # tool_use input 不递归改名
    assert lines[2]["content"][0]["input"]["_meta"] == "keep"
    exec_line = json.loads(
        (exec_dir / "messages.jsonl").read_text(encoding="utf-8").splitlines()[0]
    )
    assert exec_line["content"][0]["meta"] == {"tool_name": "read"}
    assert "_meta" not in exec_line["content"][0]
    # 幂等
    assert migrate_session_meta_key(workspaces_json, get_dir) == 0


def test_migrate_provider_interface_type(tmp_path):
    from core.migrations.steps import migrate_provider_interface_type

    path = tmp_path / "setting.json"
    path.write_text(json.dumps({
        "providers": {
            "p1": {"interface_type": "openai", "models": {}},
            "p2": {"protocol": "anthropic", "models": {}},
        },
    }), encoding="utf-8")

    assert migrate_provider_interface_type(path) is True
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["providers"]["p1"]["protocol"] == "openai"
    assert "interface_type" not in raw["providers"]["p1"]
    assert raw["providers"]["p2"]["protocol"] == "anthropic"
    # 幂等
    assert migrate_provider_interface_type(path) is False


def test_migrate_chatgpt_oauth_naming(tmp_path):
    from core.migrations.steps import migrate_chatgpt_oauth_naming

    path = tmp_path / "setting.json"
    path.write_text(json.dumps({
        "providers": {
            "chatgpt-siwc": {
                "backend": "chatgpt-siwc",
                "credential": "siwc:abc123",
                "models": {},
            },
        },
        "agents": {"master": {"model": "chatgpt-siwc/default"}},
    }), encoding="utf-8")

    assert migrate_chatgpt_oauth_naming(path) is True
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert "chatgpt-siwc" not in raw["providers"]
    entry = raw["providers"]["chatgpt-oauth"]
    assert entry["backend"] == "chatgpt-oauth"
    assert entry["credential"] == "chatgpt-oauth:abc123"
    assert raw["agents"]["master"]["model"] == "chatgpt-oauth/default"
    assert migrate_chatgpt_oauth_naming(path) is False


def test_migrate_chatgpt_oauth_merges_models_when_target_exists(tmp_path):
    from core.migrations.steps import migrate_chatgpt_oauth_naming

    path = tmp_path / "setting.json"
    path.write_text(json.dumps({
        "providers": {
            "chatgpt-siwc": {"credential": "siwc:a", "models": {"old": {}}},
            "chatgpt-oauth": {"credential": "chatgpt-oauth:b", "models": {"new": {}}},
        },
    }), encoding="utf-8")

    assert migrate_chatgpt_oauth_naming(path) is True
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert "chatgpt-siwc" not in raw["providers"]
    target = raw["providers"]["chatgpt-oauth"]
    # 已有的新配置优先；旧模型并入而不是静默丢失
    assert target["credential"] == "chatgpt-oauth:b"
    assert set(target["models"]) == {"old", "new"}


def test_migrate_tui_channel(tmp_path):
    from core.migrations.steps import migrate_tui_channel

    workspace = tmp_path / "ws"
    session_dir = workspace / "sessions" / "abc12345"
    session_dir.mkdir(parents=True)
    (session_dir / "meta.json").write_text(json.dumps({
        "session_id": "abc12345",
        "metadata": {"channel": "tui", "channel_account": "", "channel_chat": ""},
    }), encoding="utf-8")
    workspaces_json = tmp_path / "workspaces.json"
    workspaces_json.write_text(json.dumps([{"uuid": "w1"}]), encoding="utf-8")

    assert migrate_tui_channel(workspaces_json, lambda uuid: workspace) == 1
    meta = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["metadata"]["channel"] == "cli"
    assert migrate_tui_channel(workspaces_json, lambda uuid: workspace) == 0


def test_migrate_cli_channel_to_web(tmp_path):
    from core.migrations.steps import migrate_cli_channel_to_web

    workspace = tmp_path / "ws"
    session_dir = workspace / "sessions" / "abc12345"
    session_dir.mkdir(parents=True)
    (session_dir / "meta.json").write_text(json.dumps({
        "session_id": "abc12345",
        "metadata": {
            "channel": "cli", "interface": "cli",
            "channel_account": "", "channel_chat": "",
        },
    }), encoding="utf-8")
    workspaces_json = tmp_path / "workspaces.json"
    workspaces_json.write_text(json.dumps([{"uuid": "w1"}]), encoding="utf-8")

    assert migrate_cli_channel_to_web(workspaces_json, lambda uuid: workspace) == 1
    meta = json.loads((session_dir / "meta.json").read_text(encoding="utf-8"))
    assert meta["metadata"]["channel"] == "web"
    assert meta["metadata"]["interface"] == "web"
    assert migrate_cli_channel_to_web(workspaces_json, lambda uuid: workspace) == 0


def test_migrate_chatgpt_oauth_handles_null_models(tmp_path):
    from core.migrations.steps import migrate_chatgpt_oauth_naming

    path = tmp_path / "setting.json"
    path.write_text(json.dumps({
        "providers": {
            "chatgpt-siwc": {"models": {"old": {}}},
            "chatgpt-oauth": {"models": None},
        },
    }), encoding="utf-8")

    assert migrate_chatgpt_oauth_naming(path) is True
    target = json.loads(path.read_text(encoding="utf-8"))["providers"]["chatgpt-oauth"]
    assert target["models"] == {"old": {}}


def test_migrate_legacy_file_urls(tmp_path):
    from core.migrations.steps import migrate_legacy_file_urls

    workspace = tmp_path / "ws"
    session_dir = workspace / "sessions" / "abc12345"
    session_dir.mkdir(parents=True)
    jsonl = session_dir / "messages.jsonl"
    jsonl.write_text(json.dumps({
        "role": "assistant",
        "content": "见 [图](/api/workspace/files/uploads/a.png) 与 /api/workspace/img/b.png",
    }, ensure_ascii=False) + "\n", encoding="utf-8")
    workspaces_json = tmp_path / "workspaces.json"
    workspaces_json.write_text(json.dumps([{"uuid": "w1"}]), encoding="utf-8")

    assert migrate_legacy_file_urls(workspaces_json, lambda uuid: workspace) == 1
    text = jsonl.read_text(encoding="utf-8")
    assert "/api/workspaces/w1/files/uploads/a.png" in text
    assert "/api/workspaces/w1/files/img/b.png" in text
    assert migrate_legacy_file_urls(workspaces_json, lambda uuid: workspace) == 0


def test_migrate_legacy_file_urls_skips_undecodable(tmp_path):
    from core.migrations.steps import migrate_legacy_file_urls

    workspace = tmp_path / "ws"
    session_dir = workspace / "sessions" / "abc12345"
    session_dir.mkdir(parents=True)
    (session_dir / "messages.jsonl").write_bytes(b"\xff\xfe/api/workspace/x\n")
    workspaces_json = tmp_path / "workspaces.json"
    workspaces_json.write_text(json.dumps([{"uuid": "w1"}]), encoding="utf-8")

    # 不可解码文件被跳过（告警），不抛异常
    assert migrate_legacy_file_urls(workspaces_json, lambda uuid: workspace) == 0


def test_run_pending_backs_up_config_files(tmp_path):
    from core.migrations import run_pending

    (tmp_path / "setting.json").write_text('{"providers": {}}', encoding="utf-8")
    (tmp_path / "workspaces.json").write_text("[]", encoding="utf-8")

    run_pending([("s1", lambda: None)], tmp_path)

    backups = list((tmp_path / "backup" / "migrations").iterdir())
    assert len(backups) == 1
    assert (backups[0] / "setting.json").read_text(encoding="utf-8") == '{"providers": {}}'
    assert (backups[0] / "workspaces.json").exists()
    # 已完成后再跑不产生新备份
    assert run_pending([("s1", lambda: None)], tmp_path) == []
    assert len(list((tmp_path / "backup" / "migrations").iterdir())) == 1
