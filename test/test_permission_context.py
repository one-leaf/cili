"""权限判定器上下文构造（permission_context）单元测试（设计 §4）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.approval.permission_settings import OutsideConfig, PermissionConfig
from core.llm.types import TextBlock, ToolCallBlock
from core.security import permission_context
from core.security.permission_context import (
    JudgeContext,
    build_classifier_messages,
    build_judge_context,
    project_tool_input,
)

# ── 构造器辅助 ────────────────────────────────────────────────────────

def _tc(tid: str, name: str, args: dict) -> ToolCallBlock:
    return ToolCallBlock(id=tid, name=name, arguments=json.dumps(args, ensure_ascii=False))


def _perm(tool: str = "bash", command: str = "echo hi", kind: str = "command") -> dict:
    return {
        "decision_id": "d1",
        "tool": tool,
        "command": command,
        "kind": kind,
        "verdict": "ai",
    }


def _make_runner(
    tmp_path: Path,
    messages: list | None = None,
    *,
    role: str = "master",
    cwd: str | None = None,
    workspace_root: str | None = None,
    cfg: PermissionConfig | None = None,
    metadata: dict | None = None,
    session_id: str = "sess1",
    judge_has_channel: bool = True,
    sessions_dir: Path | None = None,
):
    cwd = cwd or str(tmp_path / "ws")
    os.makedirs(cwd, exist_ok=True)
    workspace_root = workspace_root or cwd
    messages = messages if messages is not None else []
    session = SimpleNamespace(
        session_id=session_id,
        metadata=metadata or {},
        messages=messages,
        sessions_dir=sessions_dir or (tmp_path / "sessions"),
    )
    judge = SimpleNamespace(
        workspace_root=workspace_root,
        cwd=cwd,
        role=role,
        has_user_channel=judge_has_channel,
        permission_cfg=cfg,
    )
    runner = SimpleNamespace(
        role=role,
        cwd=cwd,
        workspace_uuid="",
        current_session_id=session_id,
        _session_id=session_id,
        session=session,
        messages=messages,
        session_dir=str(tmp_path / "session_dir"),
        permission_cfg=cfg or PermissionConfig(),
        permission_judge=judge,
        config=None,
    )
    return runner


def _user(text: str, meta: dict | None = None, *, content=None) -> dict:
    block = content if content is not None else [{"type": "text", "text": text}]
    msg = {"role": "user", "content": block}
    if meta:
        msg["_meta"] = meta
    return msg


def _assistant(text: str | None = None, tools: list | None = None) -> dict:
    blocks: list[dict] = []
    if text is not None:
        blocks.append({"type": "text", "text": text})
    for tid, name, args in tools or []:
        blocks.append({"type": "tool_use", "id": tid, "name": name, "input": args})
    return {"role": "assistant", "content": blocks}


def _tool_result(tid: str, *, content: str = "ok", is_error: bool = False,
                 meta: dict | None = None) -> dict:
    block = {
        "type": "tool_result",
        "tool_use_id": tid,
        "content": content,
        "is_error": is_error,
    }
    if meta is not None:
        block["_meta"] = meta
    return {"role": "user", "content": [block]}


def _lines(blocks: list[str]) -> list[dict]:
    out: list[dict] = []
    for block in blocks:
        for line in block.splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def _all_lines(ctx) -> list[dict]:
    return _lines(ctx.transcript_blocks) + [
        json.loads(line) for line in ctx.meta_lines
    ] + [json.loads(ctx.action_line)]


# ── Session Context / 确定性 ─────────────────────────────────────────

def test_session_context_and_determinism(tmp_path):
    cfg = PermissionConfig(
        outside=OutsideConfig(read="allow", write="ai", delete="ai", navigate="allow"),
    )
    extra = tmp_path / "docs"
    extra.mkdir()
    cfg.additional_directories = [str(extra)]
    runner = _make_runner(tmp_path, cfg=cfg, role="worker", judge_has_channel=False)
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    permission = _perm("bash", "echo hi")
    result = {"tool_use_id": tc.id}

    ctx1 = build_judge_context(runner, permission, [tc], result)
    ctx2 = build_judge_context(runner, permission, [tc], result)

    assert ctx1 == ctx2
    assert ctx1.action_line == ctx2.action_line
    assert ctx1.session_context == ctx2.session_context
    assert ctx1.transcript_blocks == ctx2.transcript_blocks
    assert ctx1.role == "worker"
    assert ctx1.has_user_channel is False
    assert ctx1.workspace_root == os.path.realpath(str(tmp_path / "ws"))
    assert ctx1.cwd == os.path.realpath(str(tmp_path / "ws"))
    assert ctx1.additional_dirs == [os.path.realpath(str(extra))]
    assert ctx1.platform == permission_context._platform.system()
    assert ctx1.shells == (
        "Git Bash, PowerShell 7" if ctx1.platform == "Windows" else "bash"
    )
    assert ctx1.trusted_remote == "none"
    sc = ctx1.session_context
    assert sc.startswith("## Session Context\n")
    assert f"- Workspace root: `{ctx1.workspace_root}`" in sc
    assert f"- Working directory: `{ctx1.cwd}`" in sc
    assert f"- Additional directories: `{ctx1.additional_dirs[0]}`" in sc
    assert "- Temporary directory: `" in sc
    assert "- Platform: " in sc
    assert "- Agent role: worker; user channel: no" in sc
    assert (
        "- Permission policy: default=ai; "
        "outside read=allow, write=ai, delete=ai, navigate=allow"
    ) in sc
    assert "- Trusted git remote: none" in sc
    assert ctx1.policy_summary == (
        "default=ai; outside read=allow, write=ai, delete=ai, navigate=allow"
    )


def test_sanitize_remote_strips_credentials():
    assert (
        permission_context._sanitize_remote("https://user:token@github.com/owner/repo.git")
        == "https://github.com/owner/repo"
    )
    assert (
        permission_context._sanitize_remote("git@github.com:owner/repo.git")
        == "github.com/owner/repo"
    )
    assert permission_context._sanitize_remote("") == "none"


def test_project_instructions_rendered_and_disabled(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "AGENTS.md").write_text("# Rules\nNever touch prod\n", encoding="utf-8")
    runner = _make_runner(tmp_path, cwd=str(ws))
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    assert ctx.project_instructions.startswith(
        "The following is the user's project instructions for this workspace."
    )
    assert "<user_project_instructions>\n# Rules\nNever touch prod\n\n</user_project_instructions>" \
        in ctx.project_instructions

    cfg = PermissionConfig()
    cfg.judge.project_instructions = False
    runner2 = _make_runner(tmp_path, cwd=str(ws), cfg=cfg)
    ctx2 = build_judge_context(runner2, _perm(), [tc], {"tool_use_id": tc.id})
    assert ctx2.project_instructions == ""


def test_project_instructions_clipped(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "CLAUDE.md").write_text("A" * 3000 + "B" * 4000, encoding="utf-8")
    runner = _make_runner(tmp_path, cwd=str(ws))
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    start = ctx.project_instructions.index("<user_project_instructions>\n") + len(
        "<user_project_instructions>\n"
    )
    end = ctx.project_instructions.index("\n</user_project_instructions>")
    body = ctx.project_instructions[start:end]
    assert len(body) == 6000
    assert "\n…\n" in body


# ── 消息类型过滤（设计 §4.2） ─────────────────────────────────────────

def test_message_projection_filtering_and_current_action_cutoff(tmp_path):
    messages = [
        _user("请帮我查看 README"),
        _user("附件", {"attachment": True}),
        _user("动态", {"dynamic_context": True}),
        _assistant("先读文件", [("id_aaa111", "read", {"file_path": "README.md"})]),
        _tool_result("id_aaa111", meta={}),
        _assistant(None, [("id_qqq222", "ask_user", {"questions": ["Q"]})]),
        _tool_result("id_qqq222", content="选 A", meta={"outcome": "answered"}),
        _user("子代理完成", {"background_notification": True}),
        _user("工作流已启动", {"workflow_run": {"id": "wf1"}}),
        _user("## Assigned Task\n\n做 X", {"pinned": True}),
        _user(
            "[Previous conversation summary]\n\n旧内容",
            {"summary": True, "summary_block": 0},
        ),
        _user("错误提示", {"error_notice": True}),
        _user("文件卡", {"file_card": True}),
        _user("交付", {"delivery_notice": True}),
        _user("分叉", {"fork": True}),
        _user("交接", {"handoff": True}),
        _user("压缩事件", {"compaction_event": True}),
        _user("循环", {"loop_warning": True}),
        _user("上下文", {"context_warning": True}),
        _user("预算", {"budget": True}),
        _user("模式", {"mode_change": True}),
        _user("审批", {"approval_change": True}),
        _user("todo", {"todo_stale": True}),
        _user("收尾", {"agent_wrapup": True}),
        _user("附件2", {"separate": True}),
        # 时间读数 / 检查点消息（含「stop and ask」类文本）不进判定器历史
        _user("[系统提醒] Checkpoint - 50 API calls in this turn. Stop and ask first.",
              {"time_context": True}),
        {"role": "user", "content": [{"type": "text", "text": "失效消息"}],
         "_meta": {"valid": False}},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "想"}]},
        _assistant("马上执行当前操作", [
            ("id_cur333", "bash", {"command": "echo hi"}),
            ("id_sib444", "read", {"file_path": "x.txt"}),
        ]),
    ]
    runner = _make_runner(tmp_path, messages=messages)
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    permission = _perm("bash", "echo hi")
    ctx = build_judge_context(runner, permission, [tc], {"tool_use_id": tc.id})

    lines = _lines(ctx.transcript_blocks)
    assert lines == [
        {"user": "请帮我查看 README"},
        {"assistant": "先读文件"},
        {"read": {"file_path": "README.md"}, "id": "aaa111"},
        {"outcome": "ok", "id": "aaa111"},
        {"ask_user": {"questions": ["Q"]}, "id": "qqq222"},
        {"user_answer": "选 A"},
        {"notification": "子代理完成"},
        {"notification": "工作流已启动"},
        {"task_assignment": "## Assigned Task\n\n做 X"},
        {"assistant_summary": "[Previous conversation summary]\n\n旧内容"},
    ]
    # 当前动作所在 assistant 消息（旁白 + 同批 sibling）整条不进入历史
    assert "Checkpoint - 50 API calls" not in "".join(ctx.transcript_blocks)
    assert "马上执行当前操作" not in "".join(ctx.transcript_blocks)
    assert "sib444" not in "".join(ctx.transcript_blocks)
    assert ctx.action_line == '{"bash":{"command":"echo hi"},"id":"cur333"}'
    assert ctx.transcript_blocks[-1].endswith(
        '{"assistant_summary":"[Previous conversation summary]\\n\\n旧内容"}\n'
    )


def test_ask_user_answer_clipped(tmp_path):
    messages = [
        _assistant(None, [("id_qqq222", "ask_user", {"questions": ["Q"]})]),
        _tool_result("id_qqq222", content="答" * 3000, meta={"outcome": "answered"}),
    ]
    runner = _make_runner(tmp_path, messages=messages)
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    lines = _lines(ctx.transcript_blocks)
    assert lines[1]["user_answer"] == permission_context._clip("答" * 3000, 2000)
    assert len(lines[1]["user_answer"]) == 2000
    assert all(line.get("outcome") != "answered" for line in lines)


def test_user_text_and_assistant_text_clipped(tmp_path):
    messages = [
        _user("U" * 5000),
        _assistant("A" * 2000, [("id_aaa111", "read", {"file_path": "a"})]),
        _tool_result("id_aaa111"),
    ]
    runner = _make_runner(tmp_path, messages=messages)
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    lines = _lines(ctx.transcript_blocks)
    assert len(lines[0]["user"]) == 4000
    assert "\n…\n" in lines[0]["user"]
    assert len(lines[1]["assistant"]) == 1000
    assert "\n…\n" in lines[1]["assistant"]


# ── outcome 映射（设计 §4.4） ─────────────────────────────────────────

@pytest.mark.parametrize(
    "name,meta,is_error,expected",
    [
        ("read", {"outcome": "approved"}, False, "approved-by-user"),
        ("read", {"outcome": "remembered"}, False, "approved-by-user"),
        ("read", {"outcome": "denied"}, False, "rejected-by-user"),
        ("read", {"outcome": "aborted"}, False, "rejected-by-user"),
        ("read", {"outcome": "expired"}, False, "unanswered"),
        ("read", {"outcome": "judge-blocked"}, False, "judge-blocked"),
        ("read", {"outcome": "judge-unavailable"}, False, "judge-unavailable"),
        ("read", {"outcome": "judge-parse-error"}, False, "judge-parse-error"),
        ("read", {"outcome": "blocked-by-permissions"}, False, "blocked-by-permissions"),
        ("read", {"permission_outcome": "approved"}, False, "approved-by-user"),
        ("read", {"outcome": "answered"}, False, "approved-by-user"),
        ("read", {"outcome": "denied"}, True, "rejected-by-user"),
        ("read", None, True, "error"),
        ("read", {"interrupted": True}, True, "error"),
        ("read", {"interrupted": True}, False, "interrupted"),
        ("read", None, False, "ok"),
        ("read", {}, False, "ok"),
    ],
)
def test_outcome_mapping(tmp_path, name, meta, is_error, expected):
    tid = "id_000001"
    messages = [
        _assistant(None, [(tid, name, {"file_path": "a.txt"})]),
        _tool_result(tid, is_error=is_error, meta=meta),
    ]
    runner = _make_runner(tmp_path, messages=messages)
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    outcome_lines = [line for line in _lines(ctx.transcript_blocks) if "outcome" in line]
    assert outcome_lines == [{"outcome": expected, "id": "000001"}]


# ── 工具调用投影（设计 §4.3） ──────────────────────────────────────────

@pytest.mark.parametrize(
    "name,args,expected",
    [
        (
            "bash",
            {"command": "ls", "timeout": 5, "working_dir": "/tmp", "run_in_background": True},
            {"command": "ls", "working_dir": "/tmp", "run_in_background": True},
        ),
        (
            "pwsh",
            {"action": "kill", "task_id": "bg-1"},
            {"action": "kill", "task_id": "bg-1"},
        ),
        (
            "bash",
            {"action": "write_stdin", "task_id": "bg-1", "text": "y\n"},
            {"action": "write_stdin", "task_id": "bg-1", "text": "y\n"},
        ),
        ("write", {"file_path": "a.txt", "content": "hi"}, {"file_path": "a.txt", "content": "hi"}),
        (
            "edit",
            {"file_path": "a.py", "old_text": "old", "new_text": "new",
             "replace_all": True, "occurrence": 2, "line_hint": 10, "noise": 1},
            {"file_path": "a.py", "removes": "old", "adds": "new",
             "replaceAll": True, "occurrence": 2, "line_hint": 10},
        ),
        (
            "read",
            {"file_path": "a.pdf", "offset": 1, "limit": 50, "pages": "1-3"},
            {"file_path": "a.pdf", "offset": 1, "limit": 50},
        ),
        (
            "grep",
            {"pattern": "foo", "path": "src", "glob": "*.py", "output_mode": "content",
             "context": 2},
            {"pattern": "foo", "path": "src", "glob": "*.py", "output_mode": "content"},
        ),
        ("glob", {"pattern": "**/*.py", "path": "src", "extra": 1},
         {"pattern": "**/*.py", "path": "src"}),
        (
            "browser",
            {"action": "navigate", "url": "https://example.com", "ref": "r1", "text": "hi"},
            {"action": "navigate", "url": "https://example.com", "text": "hi"},
        ),
        (
            "mail",
            {"action": "send", "account": "a", "to": "x@y.z", "cc": ["c@y.z"],
             "subject": "s", "body": "b", "attachments": ["f.txt"], "uid": 3, "limit": 5},
            {"action": "send", "account": "a", "to": "x@y.z", "cc": ["c@y.z"],
             "subject": "s", "body": "b", "attachments": ["f.txt"], "uid": 3},
        ),
        (
            "agent",
            {"task": "do", "plan": ["s1"], "subagent_type": "worker",
             "run_in_background": True, "label": "l"},
            {"task": "do", "plan": ["s1"], "subagent_type": "worker",
             "run_in_background": True},
        ),
        (
            "workflow",
            {"action": "run", "workflow_id": "wf1", "inputs": {"a": 1}, "step": 2},
            {"action": "run", "workflow_id": "wf1", "inputs": {"a": 1}},
        ),
        (
            "cron",
            {"action": "create", "name": "t1", "schedule": {"type": "interval", "minutes": 5},
             "task": "do X", "description": "d", "misfire": {}},
            {"action": "create", "name": "t1", "schedule": {"type": "interval", "minutes": 5},
             "prompt": "do X"},
        ),
        (
            "message_bus",
            {"action": "send", "to_session": "s2", "to_agent": "w1", "message": "hi",
             "message_type": "text"},
            {"action": "send", "to_session": "s2", "to_agent": "w1", "message": "hi"},
        ),
        (
            "send_user_file",
            {"paths": ["a.txt"], "note": "看这个"},
            {"paths": ["a.txt"], "note": "看这个"},
        ),
        (
            "send_notification",
            {"title": "T", "body": "B", "level": "info"},
            {"title": "T", "body": "B", "level": "info"},
        ),
    ],
)
def test_project_tool_input_table(name, args, expected):
    assert project_tool_input(name, args) == expected


def test_project_tool_input_key_order():
    assert list(project_tool_input("bash", {
        "command": "ls", "working_dir": "/tmp", "run_in_background": False,
    }).keys()) == ["command", "working_dir", "run_in_background"]
    assert list(project_tool_input("write", {"content": "x", "file_path": "a"}).keys()) \
        == ["file_path", "content"]
    assert list(project_tool_input("edit", {
        "new_text": "n", "old_text": "o", "file_path": "f",
    }).keys()) == ["file_path", "removes", "adds"]


def test_project_tool_input_truncation_flags():
    long_text = "x" * 9000

    write = project_tool_input("write", {"file_path": "a", "content": long_text})
    assert write["contentTruncated"] is True
    assert len(write["content"]) == 8000
    assert "…truncated…" in write["content"]

    edit = project_tool_input("edit", {"file_path": "a", "old_text": long_text, "new_text": "n"})
    assert edit["removesTruncated"] is True
    assert len(edit["removes"]) == 8000
    assert "…truncated…" in edit["removes"]

    browser = project_tool_input("browser", {"action": "execute", "script": long_text})
    assert browser["scriptTruncated"] is True
    assert len(browser["script"]) == 8000

    mail = project_tool_input("mail", {"action": "send", "body": long_text})
    assert mail["bodyTruncated"] is True
    assert len(mail["body"]) == 8000

    shell = project_tool_input("bash", {"command": long_text})
    assert len(shell["command"]) == 8000
    assert "truncated" in shell["command"]


def test_project_tool_input_mcp_and_unknown():
    mcp = project_tool_input("mcp_fs_read", {
        "z": "2", "a": "x" * 9000, "_internal": "keep",
    })
    assert list(mcp.keys()) == ["_internal", "a", "z"]
    assert mcp["_internal"] == "keep"
    assert len(mcp["a"]) == 8000
    assert "…truncated…" in mcp["a"]

    unknown = project_tool_input("some_tool", {"z": 1, "a": "x", "_hidden": 2})
    assert unknown == {"a": "x", "z": 1}


# ── 父会话用户消息（设计 §4.2） ───────────────────────────────────────

def test_parent_session_user_messages(tmp_path):
    from core.session.session import SessionStore

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    parent = SessionStore.create_new_session(sessions_dir, "parent")
    parent.add_message("user", "父会话第一问", flush=True)
    parent.add_message("assistant", "答复", flush=True)
    parent.add_message("user", "父会话最近问题", flush=True)
    parent.save(force=True)

    child_messages = [
        _user("## Assigned Task\n\n做子任务", {"pinned": True}),
        _assistant(None, [("id_cur333", "bash", {"command": "echo hi"})]),
    ]
    runner = _make_runner(
        tmp_path, messages=child_messages, role="worker", session_id="exec_1",
        metadata={"parent_session_id": parent.session_id},
        sessions_dir=sessions_dir,
    )
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    lines = _lines(ctx.transcript_blocks)
    assert lines == [
        {"user": "父会话第一问"},
        {"user": "父会话最近问题"},
        {"task_assignment": "## Assigned Task\n\n做子任务"},
    ]


def test_parent_session_total_limit_and_failures(tmp_path):
    from core.session.session import SessionStore

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    parent = SessionStore.create_new_session(sessions_dir, "parent")
    parent.add_message("user", "A" * 3000, flush=True)
    parent.add_message("user", "B" * 3000, flush=True)
    parent.save(force=True)

    child_messages = [
        _user("## Assigned Task\n\n任务", {"pinned": True}),
        _assistant(None, [("id_cur333", "bash", {"command": "echo hi"})]),
    ]
    runner = _make_runner(
        tmp_path, messages=child_messages, role="worker", session_id="exec_1",
        metadata={"parent_session_id": parent.session_id},
        sessions_dir=sessions_dir,
    )
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    lines = _lines(ctx.transcript_blocks)
    assert lines[0]["user"] == "A" * 664 + "\n…\n" + "A" * 333
    assert lines[1]["user"] == "B" * 3000
    assert len(lines[0]["user"]) + len(lines[1]["user"]) == 4000
    assert lines[2]["task_assignment"] == "## Assigned Task\n\n任务"

    # 父会话不存在：跳过，不报错
    runner_missing = _make_runner(
        tmp_path, messages=child_messages, role="worker", session_id="exec_2",
        metadata={"parent_session_id": "missing_parent"}, sessions_dir=sessions_dir,
    )
    ctx_missing = build_judge_context(
        runner_missing, _perm(), [tc], {"tool_use_id": tc.id},
    )
    assert [line.get("task_assignment") for line in _lines(ctx_missing.transcript_blocks)] \
        == ["## Assigned Task\n\n任务"]

    # 无 parent_session_id：不加载父会话
    runner_none = _make_runner(tmp_path, messages=child_messages)
    ctx_none = build_judge_context(runner_none, _perm(), [tc], {"tool_use_id": tc.id})
    assert all("user" not in line for line in _lines(ctx_none.transcript_blocks))


def test_parent_session_from_exec_child(tmp_path):
    """子代理 exec 会话的 sessions_dir 是父会话目录本身，仍能加载父会话且不留空壳目录。"""
    from core.session.session import SessionStore

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    parent = SessionStore.create_new_session(sessions_dir, "parent")
    parent.add_message("user", "父会话问题", flush=True)
    parent.save(force=True)

    child_messages = [
        _user("## Assigned Task\n\n子任务", {"pinned": True}),
        _assistant(None, [("id_cur333", "bash", {"command": "echo hi"})]),
    ]
    # exec 子会话：SessionStore 的 sessions_dir 就是父会话目录（exec_dir.parent）
    runner = _make_runner(
        tmp_path, messages=child_messages, role="worker", session_id="exec_1",
        metadata={"parent_session_id": parent.session_id, "exec_id": "exec_1"},
        sessions_dir=parent.session_dir,
    )
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    lines = _lines(ctx.transcript_blocks)
    assert lines[0] == {"user": "父会话问题"}
    assert lines[1] == {"task_assignment": "## Assigned Task\n\n子任务"}
    assert not (parent.session_dir / parent.session_id).exists()


def test_load_session_missing_does_not_create_dir(tmp_path):
    """load_session 对不存在的会话不得 mkdir 空壳目录。"""
    from core.session.session import SessionStore

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    assert SessionStore.load_session("missing1234", sessions_dir) is None
    assert not (sessions_dir / "missing1234").exists()


# ── 预算裁剪 ──────────────────────────────────────────────────────────

def test_budget_trim_old_keeps_latest_user_and_action(tmp_path):
    cfg = PermissionConfig()
    cfg.judge.max_transcript_chars = 600
    messages: list[dict] = [_user("很早的问题 U1")]
    for i in range(10):
        tid = f"id_h{i:05d}"
        messages.append(_assistant(None, [(tid, "read", {"file_path": f"f{i}.txt"})]))
        messages.append(_tool_result(tid, meta={"outcome": "ok"}))
    messages.append(_user("最近的问题 U2"))
    for i in range(10):
        tid = f"id_l{i:05d}"
        messages.append(_assistant(None, [(tid, "read", {"file_path": f"g{i}.txt"})]))
        messages.append(_tool_result(tid, meta={"outcome": "ok"}))
    messages.append(_assistant("当前", [("id_cur333", "bash", {"command": "echo hi"})]))

    runner = _make_runner(tmp_path, messages=messages, cfg=cfg)
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})

    lines = _lines(ctx.transcript_blocks)
    assert ctx.trimmed is True
    assert lines[0]["meta"]["trimmed"] is True
    assert lines[0]["meta"]["omitted_chars"] > 0
    assert any(line.get("user") == "最近的问题 U2" for line in lines)
    assert not any(line.get("user") == "很早的问题 U1" for line in lines)
    assert ctx.transcript_chars <= 600
    assert ctx.transcript_entries == len(lines) + 1
    assert json.loads(ctx.action_line)["id"] == "cur333"


def test_budget_tiny_limit_still_keeps_user_and_action(tmp_path):
    cfg = PermissionConfig()
    cfg.judge.max_transcript_chars = 10
    messages = [
        _user("最近的问题"),
        _assistant(None, [("id_h00001", "read", {"file_path": "a.txt"})]),
        _tool_result("id_h00001"),
        _assistant(None, [("id_cur333", "bash", {"command": "echo hi"})]),
    ]
    runner = _make_runner(tmp_path, messages=messages, cfg=cfg)
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    lines = _lines(ctx.transcript_blocks)
    assert lines[0]["meta"]["trimmed"] is True
    assert {"user": "最近的问题"} in lines
    assert ctx.action_line == '{"bash":{"command":"echo hi"},"id":"cur333"}'


# ── meta 事实行（设计 §4.5） ──────────────────────────────────────────

def _build_with_command(tmp_path, command, monkeypatch, git_result, *, cfg=None):
    calls: list[str] = []

    def fake_git(cwd):
        calls.append(cwd)
        return git_result

    monkeypatch.setattr(permission_context, "_run_git_status", fake_git)
    runner = _make_runner(tmp_path, cfg=cfg)
    tc = _tc("id_cur333", "bash", {"command": command})
    ctx = build_judge_context(runner, _perm("bash", command), [tc], {"tool_use_id": tc.id})
    return ctx, calls


@pytest.mark.parametrize("command", [
    "git reset --hard HEAD",
    "git checkout -- .",
    "git restore .",
    "git clean -fdx",
    "git stash drop",
    "git stash clear",
    "git add .",
    "git commit -m 'x'",
    "git push origin main",
    "rm -rf build",
    "rm -fr build",
    "Remove-Item -Recurse -Force build",
])
def test_git_status_prefilter_matches(tmp_path, monkeypatch, command):
    ctx, calls = _build_with_command(tmp_path, command, monkeypatch, "")
    assert calls == [os.path.realpath(str(tmp_path / "ws"))]
    assert ctx.meta_lines == ['{"meta":{"gitStatus":{"clean":true}}}']


@pytest.mark.parametrize("command", ["ls -la", "git status", "git log --oneline", "echo hi"])
def test_git_status_prefilter_skips(tmp_path, monkeypatch, command):
    def fail(_cwd):
        raise AssertionError("预筛未命中不应执行 git")

    monkeypatch.setattr(permission_context, "_run_git_status", fail)
    runner = _make_runner(tmp_path)
    tc = _tc("id_cur333", "bash", {"command": command})
    ctx = build_judge_context(runner, _perm("bash", command), [tc], {"tool_use_id": tc.id})
    assert ctx.meta_lines == []


def test_git_status_porcelain_format_and_caps(tmp_path, monkeypatch):
    porcelain = "M  a.py\n M b.py\n?? c.txt\nMM d.py\n"
    ctx, _ = _build_with_command(tmp_path, "git commit -m x", monkeypatch, porcelain)
    assert ctx.meta_lines == [
        '{"meta":{"gitStatus":{"staged":["a.py","d.py"],"modified":["b.py","d.py"],'
        '"untracked":["c.txt"]}}}'
    ]

    many = "".join(f"M  f{i}.py\n" for i in range(35))
    ctx_many, _ = _build_with_command(tmp_path, "git add .", monkeypatch, many)
    status = json.loads(ctx_many.meta_lines[0])["meta"]["gitStatus"]
    assert len(status["staged"]) == 30
    assert status["staged"][0] == "f0.py"
    assert status["staged"][-1] == "f29.py"
    assert status["modified"] == []
    assert status["untracked"] == []


def test_git_status_disabled_or_failed(tmp_path, monkeypatch):
    cfg = PermissionConfig()
    cfg.judge.git_status = False

    def fail(_cwd):
        raise AssertionError("关闭时不应执行 git")

    monkeypatch.setattr(permission_context, "_run_git_status", fail)
    runner = _make_runner(tmp_path, cfg=cfg)
    tc = _tc("id_cur333", "bash", {"command": "git add ."})
    ctx = build_judge_context(runner, _perm("bash", "git add ."), [tc], {"tool_use_id": tc.id})
    assert ctx.meta_lines == []

    ctx_none, _ = _build_with_command(tmp_path, "git add .", monkeypatch, None)
    assert ctx_none.meta_lines == []


def test_navigation_meta_best_effort(tmp_path, monkeypatch):
    monkeypatch.setattr(permission_context, "_browser_service_last_url", lambda _r: "")
    messages = [
        _user("打开页面"),
        _assistant(None, [("id_aaa111", "browser", {
            "action": "navigate", "url": "https://old.example",
        })]),
        _tool_result("id_aaa111", meta={"url": "https://landed.example/page"}),
    ]
    runner = _make_runner(tmp_path, messages=messages)
    tc = _tc("id_cur333", "browser", {"action": "navigate", "url": "https://new.example"})
    ctx = build_judge_context(
        runner, _perm("browser", "https://new.example", "browser:navigate"),
        [tc], {"tool_use_id": tc.id},
    )
    assert ctx.meta_lines == [
        '{"meta":{"navigation":{"from":"https://landed.example/page",'
        '"to":"https://new.example"}}}'
    ]

    # 与上一个落地 URL 相同：不发 navigation
    tc_same = _tc("id_cur333", "browser", {
        "action": "navigate", "url": "https://landed.example/page",
    })
    ctx_same = build_judge_context(
        runner, _perm("browser", "https://landed.example/page", "browser:navigate"),
        [tc_same], {"tool_use_id": tc_same.id},
    )
    assert ctx_same.meta_lines == []

    # current_result 带落地 URL 时以它为准
    ctx_landed = build_judge_context(
        runner, _perm("browser", "https://new.example", "browser:navigate"),
        [tc], {"tool_use_id": tc.id, "_meta": {"url": "https://actual.example"}},
    )
    assert json.loads(ctx_landed.meta_lines[0])["meta"]["navigation"]["to"] \
        == "https://actual.example"

    # 取不到上一个落地 URL：省略
    runner_no_prev = _make_runner(tmp_path)
    ctx_none = build_judge_context(
        runner_no_prev, _perm("browser", "https://new.example", "browser:navigate"),
        [tc], {"tool_use_id": tc.id},
    )
    assert ctx_none.meta_lines == []


# ── build_classifier_messages（设计 §4.1 / §5.1 / §5.2） ──────────────

def test_build_classifier_messages_blocks_and_breakpoints():
    ctx = JudgeContext(
        project_instructions="PROJECT INSTRUCTIONS",
        transcript_blocks=[
            '{"user":"hi"}\n',
            '{"read":{"file_path":"a"},"id":"aaa111"}\n',
            '{"outcome":"ok","id":"aaa111"}\n',
        ],
        meta_lines=['{"meta":{"gitStatus":{"clean":true}}}'],
        action_line='{"bash":{"command":"ls"},"id":"cur333"}',
    )
    msgs = build_classifier_messages(ctx, suffix="STAGE1")
    assert len(msgs) == 2
    assert msgs[0].role == "user"
    proj_block = msgs[0].content[0]
    assert isinstance(proj_block, TextBlock)
    assert proj_block.text == "PROJECT INSTRUCTIONS"
    assert proj_block.cache_breakpoint is True

    blocks = msgs[1].content
    assert all(isinstance(block, TextBlock) for block in blocks)
    assert [block.text for block in blocks] == [
        "<transcript>\n",
        '{"user":"hi"}\n',
        '{"read":{"file_path":"a"},"id":"aaa111"}\n',
        '{"outcome":"ok","id":"aaa111"}\n',
        "</transcript>\n",
        '{"meta":{"gitStatus":{"clean":true}}}\n',
        '{"bash":{"command":"ls"},"id":"cur333"}\n',
        "STAGE1",
    ]
    assert [block.cache_breakpoint for block in blocks] == [
        False, False, False, True, False, False, True, False,
    ]
    total_breakpoints = sum(
        1 for msg in msgs for block in msg.content if block.cache_breakpoint
    )
    # 加上 system 静态区断点 1，总数不超过 4
    assert total_breakpoints + 1 <= 4


def test_build_classifier_messages_optional_parts():
    ctx = JudgeContext(
        action_line='{"bash":{"command":"ls"},"id":"cur333"}',
    )
    msgs = build_classifier_messages(ctx, suffix="S1")
    assert len(msgs) == 1
    blocks = msgs[0].content
    assert [block.text for block in blocks] == [
        "<transcript>\n",
        "</transcript>\n",
        '{"bash":{"command":"ls"},"id":"cur333"}\n',
        "S1",
    ]
    # 无项目指令、无历史：只有动作块断点
    assert [block.cache_breakpoint for block in blocks] == [False, False, True, False]
    # stage 1 / stage 2 除后缀块外逐字节相同
    msgs2 = build_classifier_messages(ctx, suffix="S2")
    assert [b.text for b in msgs2[0].content[:-1]] == [b.text for b in blocks[:-1]]
    assert msgs2[0].content[-1].text == "S2"


def test_classifier_history_chunking_and_next_action_identity(tmp_path):
    # 第一次判定：当前动作为 bash echo A
    runner1 = _make_runner(tmp_path, messages=[
        _user("开始"),
        _assistant("执行 A", [("id_aaa111", "bash", {"command": "echo A"})]),
    ])
    tc1 = _tc("id_aaa111", "bash", {"command": "echo A"})
    ctx1 = build_judge_context(runner1, _perm("bash", "echo A"), [tc1], {"tool_use_id": tc1.id})
    assert ctx1.transcript_blocks == ['{"user":"开始"}\n']
    assert ctx1.action_line == '{"bash":{"command":"echo A"},"id":"aaa111"}'

    # 第二次判定：A 已有结果，新动作为 read；工具调用行单独成块且与上次动作逐字节相同
    runner2 = _make_runner(tmp_path, messages=[
        _user("开始"),
        _assistant(None, [("id_aaa111", "bash", {"command": "echo A"})]),
        _tool_result("id_aaa111", meta={}),
        _assistant("继续", [("id_cur333", "read", {"file_path": "b.txt"})]),
    ])
    tc2 = _tc("id_cur333", "read", {"file_path": "b.txt"})
    ctx2 = build_judge_context(runner2, _perm("read", "b.txt", "path:read"),
                               [tc2], {"tool_use_id": tc2.id})
    assert ctx2.action_line == '{"read":{"file_path":"b.txt"},"id":"cur333"}'
    assert ctx2.transcript_blocks == [
        '{"user":"开始"}\n',
        '{"bash":{"command":"echo A"},"id":"aaa111"}\n',
        '{"outcome":"ok","id":"aaa111"}\n',
    ]
    assert ctx1.action_line + "\n" in ctx2.transcript_blocks

    messages1 = build_classifier_messages(ctx1, suffix="S1")
    messages2 = build_classifier_messages(ctx2, suffix="S1")
    action_block1 = messages1[0].content[-2]
    assert action_block1.text == ctx1.action_line + "\n"
    assert action_block1.cache_breakpoint is True
    history_blocks2 = messages2[0].content[1:-3]
    assert action_block1.text in [b.text for b in history_blocks2]
    # 最后一次历史块带断点 3
    last_history = messages2[0].content[-4]
    assert last_history.text == '{"outcome":"ok","id":"aaa111"}\n'
    assert last_history.cache_breakpoint is True


def test_fallback_action_without_tool_call(tmp_path):
    runner = _make_runner(tmp_path)
    permission = _perm("bash", "echo fallback", "command")
    ctx = build_judge_context(runner, permission, tool_calls=[], current_result=None)
    assert ctx.action_line == (
        '{"bash":{"action":"echo fallback","permission_kind":"command"},"id":""}'
    )


def test_ask_user_answer_reads_reply_json(tmp_path):
    """权限历史 user_answer：内存 content 为空时读 tool-results/{id}.json 的 text。"""
    from core.session.session_format import write_reply_json

    session_dir = tmp_path / "session_dir"
    write_reply_json(
        session_dir, "id_qqq222", kind="question", outcome="answered", text="来自回复文件",
    )
    messages = [
        _assistant(None, [("id_qqq222", "ask_user", {"questions": ["Q"]})]),
        _tool_result(
            "id_qqq222", content="",
            meta={"outcome": "answered", "ask_user_completed": True,
                  "tool_name": "ask_user"},
        ),
    ]
    runner = _make_runner(tmp_path, messages=messages)
    tc = _tc("id_cur333", "bash", {"command": "echo hi"})
    ctx = build_judge_context(runner, _perm(), [tc], {"tool_use_id": tc.id})
    lines = _lines(ctx.transcript_blocks)
    assert {"user_answer": "来自回复文件"} in lines
