"""统一基线端到端 wire 测试（ScriptedTransport 跑完整 master 回合）。

覆盖：首请求基线落盘、工具激活后下一请求按新快照重建（无工具更新协议特征）、
项目指令/记忆/接口变化触发新基线且无 diff 注入、重启恢复激活、旧格式过滤、
压缩不改变基线、辅助请求不写基线、MCP on-demand 加载后下一请求带 schema。
"""

from __future__ import annotations

import json
import secrets
import shutil

import pytest

from core.output_sink import OutputSink
from core.session import baseline
from core.session.session import SessionStore
from test.support import ScriptedTransport, make_dgx_config, patch_llm_transport


@pytest.fixture
def wire_workspace(tmp_path):
    import core.config as config_mod
    from core.config import get_workspace_data_dir

    uuid = "wire-" + secrets.token_hex(4)
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    config_mod.upsert_workspace_entry({
        "uuid": uuid,
        "workspace_name": "Wire Test",
        "directory": str(ws_dir),
        "memory_enabled": True,
    })
    yield type("WS", (), {"uuid": uuid, "ws_dir": ws_dir, "cwd": cwd})()
    shutil.rmtree(get_workspace_data_dir(uuid), ignore_errors=True)
    shutil.rmtree(ws_dir, ignore_errors=True)
    shutil.rmtree(cwd, ignore_errors=True)


def _make_runner(ws, monkeypatch, steps, *, session=None):
    from core.session.session_runner import SessionRunner

    transport = patch_llm_transport(monkeypatch, steps)
    cfg = make_dgx_config("anthropic")
    kwargs = {}
    if session is not None:
        kwargs["initial_session"] = session
    runner = SessionRunner(
        cfg, role="master", cwd=str(ws.cwd), workspace_uuid=ws.uuid, **kwargs
    )
    return runner, transport


def _baseline_lines(session) -> list[str]:
    path = session.session_dir / "baseline.jsonl"
    if not path.exists():
        return []
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _system_text(body: dict) -> str:
    system = body.get("system")
    if isinstance(system, str):
        return system
    parts = []
    for block in system or []:
        if isinstance(block, dict):
            parts.append(str(block.get("text") or ""))
        elif isinstance(block, str):
            parts.append(block)
    return "\n\n".join(parts)


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict):
                if block.get("type") == "text":
                    parts.append(str(block.get("text") or ""))
                elif block.get("type") == "tool_result":
                    parts.append(_content_text(block.get("content")))
                elif block.get("type") == "tool_use":
                    parts.append(json.dumps(block.get("input") or {}, ensure_ascii=False))
        return "\n".join(parts)
    return str(content or "")


def _messages_text(body: dict) -> str:
    return "\n".join(
        _content_text(m.get("content")) for m in body.get("messages", [])
    )


def _first_user_text(body: dict) -> str:
    for message in body.get("messages", []):
        if message.get("role") == "user":
            return _content_text(message.get("content"))
    return ""


def _assert_no_tool_update_protocol(body: dict) -> None:
    raw = json.dumps(body, ensure_ascii=False)
    assert "tool_addition" not in raw
    assert "tool_removal" not in raw
    assert "defer_loading" not in raw
    assert "mid-conversation-tool-changes" not in raw
    for tool in body.get("tools") or []:
        assert "defer_loading" not in tool


def test_tool_search_activation_rebuilds_next_request_and_baseline(
    wire_workspace, monkeypatch
):
    runner, transport = _make_runner(
        wire_workspace,
        monkeypatch,
        [
            ScriptedTransport.tool_call("tool_search", {"query": "select:temp"}),
            ScriptedTransport.text("done"),
        ],
    )
    try:
        runner.set_turn_interface("web")
        runner.run("load temp tool", sink=OutputSink())
        assert len(transport.requests) == 2
        body0, body1 = transport.requests
        _assert_no_tool_update_protocol(body0)
        _assert_no_tool_update_protocol(body1)

        names0 = [t["name"] for t in body0.get("tools", [])]
        names1 = [t["name"] for t in body1.get("tools", [])]
        assert "temp" not in names0
        assert "temp" in names1
        # 静态 prompt 的 ## Tools 变化同步反映在 system 中
        sys0, sys1 = _system_text(body0), _system_text(body1)
        assert "**temp**" not in sys0.split("## Tool Rules")[0]
        assert "**temp**" in sys1

        lines = _baseline_lines(runner.session)
        assert len(lines) == 2
        rec1 = json.loads(lines[0])
        rec2 = json.loads(lines[1])
        assert "temp" not in {t["name"] for t in rec1["state"]["tools"]}
        assert "temp" in {t["name"] for t in rec2["state"]["tools"]}
        assert rec1["state"]["system"] != rec2["state"]["system"]
        assert rec1["request"] == rec2["request"]
        # 消息日志保持纯消息：activation 不写 diff/额外 system 消息
        assert all(
            not (m.get("_meta") or {}).get("dynamic_context")
            for m in runner.messages
        )
        roles = [m["role"] for m in runner.messages]
        assert roles[0] == "user"
        assert roles[-1] == "assistant"
        assert len(runner.messages) >= 3
    finally:
        runner.cleanup()


def test_project_instructions_change_rebuilds_baseline_without_diff(
    wire_workspace, monkeypatch
):
    instructions = wire_workspace.cwd / "AGENTS.md"
    instructions.write_text("RuleOne: use tabs", encoding="utf-8")
    runner, transport = _make_runner(
        wire_workspace,
        monkeypatch,
        [ScriptedTransport.text("first"), ScriptedTransport.text("second")],
    )
    try:
        runner.set_turn_interface("web")
        runner.run("first question", sink=OutputSink())
        assert len(_baseline_lines(runner.session)) == 1
        body1 = transport.requests[0]
        assert "RuleOne" in _first_user_text(body1)
        assert "RuleTwo" not in _first_user_text(body1)
        # 落盘消息仍是纯消息（项目指令不写进 messages）
        assert "RuleOne" not in _content_text(runner.messages[0]["content"])

        instructions.write_text("RuleTwo: use spaces", encoding="utf-8")
        runner.run("second question", sink=OutputSink())
        assert len(_baseline_lines(runner.session)) == 2
        body2 = transport.requests[1]
        assert "RuleTwo" in _first_user_text(body2)
        assert "RuleOne" not in _messages_text(body2)
        # 只注入一次，不出现旧 diff 消息/重复注入
        assert _messages_text(body2).count("RuleTwo") == 1
        assert all(
            not (m.get("_meta") or {}).get("dynamic_context")
            for m in runner.messages
        )
    finally:
        runner.cleanup()


def test_memory_update_rebuilds_baseline_without_diff(wire_workspace, monkeypatch):
    from core.config import get_workspace_data_dir
    from core.memory.memory_store import MemoryStore

    data_dir = get_workspace_data_dir(wire_workspace.uuid)
    memory_dir = data_dir / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    store = MemoryStore(str(memory_dir))
    store.store(type_="fact", name="m1", title="MemoryOneTitle", content="one")
    runner, transport = _make_runner(
        wire_workspace,
        monkeypatch,
        [ScriptedTransport.text("first"), ScriptedTransport.text("second")],
    )
    try:
        runner.set_turn_interface("web")
        runner.run("first", sink=OutputSink())
        sys1 = _system_text(transport.requests[0])
        assert "MemoryOneTitle" in sys1
        assert len(_baseline_lines(runner.session)) == 1

        store.store(type_="fact", name="m2", title="MemoryTwoTitle", content="two")
        runner.run("second", sink=OutputSink())
        assert len(_baseline_lines(runner.session)) == 2
        body2 = transport.requests[1]
        sys2 = _system_text(body2)
        assert "MemoryTwoTitle" in sys2
        assert sys2 != sys1
        # 记忆变化走重建后的 system，不追加 diff 提醒消息
        assert "记忆" not in "".join(
            _content_text(m.get("content"))
            for m in body2.get("messages", [])
            if m.get("role") == "user"
        ).replace("first", "").replace("second", "")
        messages_no_diff = [
            _content_text(m.get("content"))
            for m in body2.get("messages", [])
        ]
        assert all("MemoryOneTitle" not in text for text in messages_no_diff)
        lines = _baseline_lines(runner.session)
        rec1, rec2 = json.loads(lines[0]), json.loads(lines[1])
        assert rec1["state"]["system"] != rec2["state"]["system"]
    finally:
        runner.cleanup()


def test_interface_change_rebuilds_baseline(wire_workspace, monkeypatch):
    import core.interfaces.qq.profile  # noqa: F401 —— 注册 QQ 能力档案
    import web.profile  # noqa: F401 —— 注册 Web 能力档案

    runner, transport = _make_runner(
        wire_workspace,
        monkeypatch,
        [ScriptedTransport.text("web reply"), ScriptedTransport.text("qq reply")],
    )
    try:
        runner.set_turn_interface("web")
        runner.run("from web", sink=OutputSink())
        assert len(_baseline_lines(runner.session)) == 1

        runner.set_turn_interface("qq")
        runner.run("from qq", sink=OutputSink())
        lines = _baseline_lines(runner.session)
        assert len(lines) == 2
        rec1, rec2 = json.loads(lines[0]), json.loads(lines[1])
        assert rec1["request"]["interface"] == "web"
        assert rec2["request"]["interface"] == "qq"
        assert rec1["state"]["system"] != rec2["state"]["system"]
        body1, body2 = transport.requests
        # 接口能力段重建（不残留旧 Response Surface）
        assert _system_text(body1) != _system_text(body2)
        assert "from qq" in _messages_text(body2)
    finally:
        runner.cleanup()


def test_restart_restores_active_tool_without_research(wire_workspace, monkeypatch):
    runner, transport = _make_runner(
        wire_workspace,
        monkeypatch,
        [
            ScriptedTransport.tool_call("tool_search", {"query": "select:temp"}),
            ScriptedTransport.text("done"),
        ],
    )
    runner.set_turn_interface("web")
    runner.run("load temp", sink=OutputSink())
    session_id = runner.session.session_id
    runner.cleanup()
    assert len(_baseline_lines(runner.session)) == 2

    # 重启：新 runner 附着同一会话后再跑一轮，无需重新 tool_search
    loaded = SessionStore.load_session(session_id, runner.sessions_dir)
    assert loaded is not None
    transport2 = patch_llm_transport(
        monkeypatch, [ScriptedTransport.text("second turn")]
    )
    from core.session.session_runner import SessionRunner

    runner2 = SessionRunner(
        make_dgx_config("anthropic"), role="master",
        cwd=str(wire_workspace.cwd), workspace_uuid=wire_workspace.uuid,
        initial_session=loaded,
    )
    try:
        runner2.set_turn_interface("web")
        assert "temp" in {t.name for t in runner2._active_tools}
        runner2.run("again", sink=OutputSink())
        body = transport2.requests[0]
        assert "temp" in {t["name"] for t in body.get("tools", [])}
        # 基线无变化：恢复激活后状态与最后记录一致，不新增快照
        assert len(_baseline_lines(runner2.session)) == 2
    finally:
        runner2.cleanup()


def test_legacy_session_messages_filtered_in_wire_request(wire_workspace, monkeypatch):
    from core.session.session_runner import SessionRunner

    session = SessionStore.create_new_session(wire_workspace.cwd / "legacy-sessions", "L")
    session.add_message("system", "OLD_ENV_BASELINE", meta={"dynamic_context": True})
    session.add_message(
        "user",
        [
            {"type": "text", "text": "OLD_INJECTED_BLOCK"},
            {"type": "text", "text": "hello real input"},
        ],
        meta={"injected_blocks": [0]},
    )
    session.add_message("assistant", "old answer")
    transport = patch_llm_transport(
        monkeypatch, [ScriptedTransport.text("new answer")]
    )
    runner = SessionRunner(
        make_dgx_config("anthropic"), role="master",
        cwd=str(wire_workspace.cwd), workspace_uuid=wire_workspace.uuid,
        initial_session=session,
    )
    try:
        runner.set_turn_interface("web")
        runner.run("follow up", sink=OutputSink())
        body = transport.requests[0]
        text = _messages_text(body)
        assert "OLD_INJECTED_BLOCK" not in text
        assert "OLD_ENV_BASELINE" not in text
        assert "hello real input" in text
        assert "follow up" in text
        # 追加基线快照仅一条；旧消息过滤只作用于请求视图
        assert len(_baseline_lines(session)) == 1
        assert "OLD_INJECTED_BLOCK" in _content_text(session.messages[1]["content"])
    finally:
        runner.cleanup()


def test_compaction_keeps_baseline_and_injects_user_blocks_into_summary_request(
    wire_workspace, monkeypatch
):
    (wire_workspace.cwd / "AGENTS.md").write_text("RuleComp: keep", encoding="utf-8")
    valid_summary = (
        "## Original User Requests\n- old user message\n\n"
        "## Current Goal\n- SUMMARY\n\n"
        "## Success Criteria\n- done\n\n"
        "## Next Steps\n- after"
    )
    runner, transport = _make_runner(
        wire_workspace,
        monkeypatch,
        [ScriptedTransport.text(valid_summary), ScriptedTransport.text("after")],
    )
    try:
        runner.set_turn_interface("web")
        runner.add_message("user", "old user message " + "甲" * 200)
        runner.add_message("assistant", "old answer " + "乙" * 200)
        runner.add_message("user", "newer user")
        runner.add_message("assistant", "newer answer")
        record = runner.ensure_baseline_record()
        lines_before = _baseline_lines(runner.session)
        assert len(lines_before) == 1
        assert "RuleComp" in record["state"]["user_blocks"][0]["text"]

        # 执行全量压缩（摘要请求走基线 system/tools）
        runner.executor._perform_full_compact(
            keep_user_messages=1, keep_tokens=0, split_idx=2, record=record,
        )
        assert len(_baseline_lines(runner.session)) == 1  # 压缩不动基线
        summary_msg = runner.messages[0]
        assert isinstance(summary_msg["content"], str)
        assert summary_msg["content"].startswith("[Previous conversation summary]")
        assert "SUMMARY" in summary_msg["content"]
        assert summary_msg["_meta"].get("summary") is True

        # 摘要请求 system/tools 来自基线记录
        summary_body = transport.requests[0]
        rec_names = {t["name"] for t in record["state"]["tools"]}
        req_names = {t["name"] for t in summary_body.get("tools", [])}
        assert req_names == rec_names
        assert _system_text(summary_body) == "\n\n".join(
            x for x in record["state"]["system"] if x != "__CILI_DYNAMIC_BOUNDARY__"
        )

        # 压缩后的下一主请求：首条 user 为摘要 + 基线 user_blocks 虚拟注入
        runner.run("next after compact", sink=OutputSink())
        assert len(_baseline_lines(runner.session)) == 1
        body = transport.requests[1]
        first = _first_user_text(body)
        assert "RuleComp" in first
        assert "SUMMARY" in first
        assert first.count("RuleComp") == 1
        assert "next after compact" in _messages_text(body)
    finally:
        runner.cleanup()


def test_suggest_and_title_reuse_baseline_without_writing(
    wire_workspace, monkeypatch
):
    from core.session.session_title import generate_title
    from core.suggest_service import generate_suggestions

    runner, transport = _make_runner(
        wire_workspace,
        monkeypatch,
        [
            ScriptedTransport.text("main reply"),
            ScriptedTransport.text(
                json.dumps(
                    {"suggestions": [
                        "帮我了解一下这个工作区的内容",
                        "根据项目说明给出上手建议",
                        "列出现有文件并总结主要模块",
                    ]},
                    ensure_ascii=False,
                )
            ),
            ScriptedTransport.text("测试标题"),
        ],
    )
    try:
        runner.set_turn_interface("web")
        runner.run("main question", sink=OutputSink())
        lines_before = _baseline_lines(runner.session)
        assert len(lines_before) == 1
        record = json.loads(lines_before[0])

        result = generate_suggestions(runner)
        assert result["source"] == "context"
        assert result["route"] == "prefixed"
        assert len(_baseline_lines(runner.session)) == 1
        suggest_body = transport.requests[1]
        assert {t["name"] for t in suggest_body.get("tools", [])} == {
            t["name"] for t in record["state"]["tools"]
        }
        assert _system_text(suggest_body) == "\n\n".join(
            x for x in record["state"]["system"] if x != "__CILI_DYNAMIC_BOUNDARY__"
        )

        title = generate_title(runner)
        assert title == "测试标题"
        assert len(_baseline_lines(runner.session)) == 1
        title_body = transport.requests[2]
        assert {t["name"] for t in title_body.get("tools", [])} == {
            t["name"] for t in record["state"]["tools"]
        }
        assert _system_text(title_body) == "\n\n".join(
            x for x in record["state"]["system"] if x != "__CILI_DYNAMIC_BOUNDARY__"
        )
        # 两条辅助请求都不写会话消息
        assert all(
            not (m.get("_meta") or {}).get("dynamic_context")
            for m in runner.messages
        )
    finally:
        runner.cleanup()


def test_mcp_on_demand_loader_updates_next_request_tools(
    wire_workspace, monkeypatch
):
    import core.mcp.mcp_client as mcp_client
    import core.mcp.mcp_store as mcp_store
    from core.config import MCPConfig
    from test.test_mcp_on_demand import FakeMCPProvider, make_wrapper

    provider = FakeMCPProvider(workspace=wire_workspace.uuid)
    provider.on_demand = {
        "srv": [make_wrapper(provider, "srv", "read_info", desc="read info tool")]
    }
    monkeypatch.setattr(mcp_client, "get_provider", lambda: provider)
    monkeypatch.setattr(
        mcp_store, "load_mcp_servers",
        lambda ws: {"srv": MCPConfig(url="http://o/mcp", tool_loading="on-demand")},
    )
    runner, transport = _make_runner(
        wire_workspace,
        monkeypatch,
        [
            ScriptedTransport.tool_call(
                "mcp_srv_load_tools", {"tools": ["read_info"]}
            ),
            ScriptedTransport.text("loaded done"),
        ],
    )
    try:
        runner.set_turn_interface("web")
        runner.run("load and use mcp", sink=OutputSink())
        assert len(transport.requests) == 2
        body0, body1 = transport.requests
        names0 = {t["name"] for t in body0.get("tools", [])}
        names1 = {t["name"] for t in body1.get("tools", [])}
        assert "mcp_srv_load_tools" in names0
        assert "mcp_srv_read_info" not in names0
        assert "mcp_srv_read_info" in names1
        # 目录在动态区（基线 system 中位于 DYNAMIC_BOUNDARY 之后），加载前后不变
        lines = _baseline_lines(runner.session)
        assert len(lines) == 2
        rec1, rec2 = json.loads(lines[0]), json.loads(lines[1])
        sys1, sys2 = rec1["state"]["system"], rec2["state"]["system"]
        boundary = sys1.index("__CILI_DYNAMIC_BOUNDARY__")
        assert any("## MCP Servers" in p for p in sys1[boundary + 1:])
        assert sys2[-1] == sys1[-1]  # mcp_catalog 不变
        assert "mcp_srv_read_info" in {t["name"] for t in rec2["state"]["tools"]}
        assert not any(
            "mcp_srv_read_info" in p for p in sys1[:boundary]
        )
        _assert_no_tool_update_protocol(body0)
        _assert_no_tool_update_protocol(body1)
    finally:
        runner.cleanup()
