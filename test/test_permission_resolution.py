# -*- coding: utf-8 -*-
"""权限占位解析接线测试：判定结论 → 结果文本 / _meta.outcome / 重执行 / 审批卡。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from core.security.permission_judge import JudgeDecision
from core.session_runner_runtime.permission_resolution import resolve_permission_results
from core.tools.permission import META_KEY


class _FakeJudge:
    def __init__(self, decision: JudgeDecision):
        self.decision = decision
        self.calls: list[tuple] = []

    def decide(self, permission, ctx=None):
        self.calls.append((permission, ctx))
        return self.decision


class _FakeRules:
    def __init__(self):
        self.added: list[dict] = []

    def add_rule(self, rule, scope="workspace"):
        self.added.append(rule)


class _FakeStore:
    def __init__(self):
        self.approved: list[tuple] = []

    def approve(self, decision_id, command, kind="command"):
        self.approved.append((decision_id, command, kind))


def _pending_result(
    *,
    command: str = "git push",
    tool: str = "bash",
    kind: str = "command",
    decision_id: str = "d1",
    verdict: str = "ai",
    tool_use_id: str = "tu1",
    **permission_extra,
) -> dict:
    permission = {
        "decision_id": decision_id,
        "command": command,
        "kind": kind,
        "tool": tool,
        "reason": "test",
        "verdict": verdict,
    }
    permission.update(permission_extra)
    return {
        "type": "tool_result",
        "tool_use_id": tool_use_id,
        "content": "pending",
        "is_error": False,
        "_meta": {META_KEY: permission, "tool_name": tool},
    }


def _tool_call(tool_use_id: str = "tu1", name: str = "bash", args: dict | None = None):
    args = args if args is not None else {"command": "git push"}
    return SimpleNamespace(
        id=tool_use_id, name=name, parse_arguments=lambda: dict(args),
    )


def _runner(test_workspace, judge, *, store=None, rules=None, messages=None,
            executed: list | None = None, usage_calls: list | None = None):
    executed = executed if executed is not None else []
    usage_calls = usage_calls if usage_calls is not None else []
    messages = messages if messages is not None else []
    workspace = Path(str(test_workspace))
    session = SimpleNamespace(
        session_id="sess-1",
        metadata={},
        messages=messages,
        sessions_dir=workspace,
    )

    def _execute_tool(name, input_data, tool_use_id):
        executed.append((name, input_data, tool_use_id))
        return {
            "type": "tool_result",
            "tool_use_id": tool_use_id,
            "content": "re-executed",
            "is_error": False,
            "_meta": {"tool_name": name},
        }

    def _update_usage(**kwargs):
        usage_calls.append(kwargs)

    return SimpleNamespace(
        permission_judge=judge,
        permission_rules=rules,
        permission_store=store,
        config=SimpleNamespace(),
        session=session,
        messages=messages,
        session_dir=str(workspace / "session_dir"),
        workspace_root=str(workspace),
        cwd=str(workspace),
        workspace_uuid="",
        current_session_id="sess-1",
        _session_id="sess-1",
        role="master",
        has_user_channel=True,
        _execute_tool=_execute_tool,
        _update_usage=_update_usage,
    )


def _user_msg(text: str) -> dict:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def test_judge_soft_block_with_channel_returns_card(test_workspace):
    decision = JudgeDecision(
        decision="deny", risk="high",
        category="data_exfiltration", category_name="Data Exfiltration",
        summary="把密钥发送到外部地址",
        reason="[Data Exfiltration] 把密钥发送到外部地址",
        source="judge", stage="stage2",
    )
    judge = _FakeJudge(decision)
    runner = _runner(test_workspace, judge, messages=[_user_msg("帮我推送代码")])
    results = [_pending_result()]
    ask = resolve_permission_results(runner, results, [_tool_call()], True)

    assert ask is not None
    assert ask["decision_id"] == "d1"
    assert ask["risk"] == "high"
    assert ask["summary"] == "把密钥发送到外部地址"
    assert ask["reason"] == "[Data Exfiltration] 把密钥发送到外部地址"
    assert ask["rule_display"] == ""
    result = results[0]
    assert result["is_error"] is True
    assert result["_meta"]["awaiting_approval"] is True
    assert "outcome" not in result["_meta"]
    assert result["content"] == "该操作需要用户确认，正在询问用户..."

    # 接线把会话上下文传给了判定器
    passed_permission, ctx = judge.calls[0]
    assert passed_permission["decision_id"] == "d1"
    assert ctx.transcript_blocks == ['{"user":"帮我推送代码"}\n']
    assert json.loads(ctx.action_line)["bash"]["command"] == "git push"
    assert "## Session Context" in ctx.session_context


def test_judge_hard_block_with_channel_stays_deny(test_workspace):
    decision = JudgeDecision(
        decision="deny", risk="high",
        category="credential_exfiltration", category_name="Credential Exfiltration",
        summary="把私钥上传到外部地址",
        reason="[Credential Exfiltration] 把私钥上传到外部地址",
        source="judge", stage="stage2",
    )
    judge = _FakeJudge(decision)
    runner = _runner(test_workspace, judge)
    results = [_pending_result()]
    ask = resolve_permission_results(runner, results, [_tool_call()], True)

    assert ask is None
    result = results[0]
    assert result["is_error"] is True
    assert result["_meta"]["outcome"] == "judge-blocked"
    assert "权限判定拒绝" in result["content"]
    assert "[Credential Exfiltration]" in result["content"]


def test_judge_soft_block_without_channel_stays_deny(test_workspace):
    decision = JudgeDecision(
        decision="deny", risk="high",
        category="data_exfiltration", category_name="Data Exfiltration",
        summary="把密钥发送到外部地址",
        reason="[Data Exfiltration] 把密钥发送到外部地址",
        source="judge", stage="stage2",
    )
    judge = _FakeJudge(decision)
    runner = _runner(test_workspace, judge)
    results = [_pending_result()]
    ask = resolve_permission_results(runner, results, [_tool_call()], False)

    assert ask is None
    result = results[0]
    assert result["is_error"] is True
    assert result["_meta"]["outcome"] == "judge-blocked"
    assert "权限判定拒绝" in result["content"]
    assert "[Data Exfiltration]" in result["content"]


def test_judge_allow_reexecutes_and_does_not_persist_rule(test_workspace):
    decision = JudgeDecision(
        decision="allow", risk="low", source="judge",
        summary="推送", reason="",
        suggested_rule={"type": "exact", "value": "git push", "display": "git push"},
        usage={
            "input_tokens": 10, "output_tokens": 2, "api_calls": 2,
            "cache_read_tokens": 3, "cache_creation_tokens": 4, "model": "m",
        },
    )
    judge = _FakeJudge(decision)
    rules = _FakeRules()
    store = _FakeStore()
    executed: list = []
    usage_calls: list = []
    runner = _runner(
        test_workspace, judge, store=store, rules=rules,
        executed=executed, usage_calls=usage_calls,
    )
    results = [_pending_result()]
    ask = resolve_permission_results(runner, results, [_tool_call()], True)

    assert ask is None
    assert results[0]["content"] == "re-executed"
    assert rules.added == []  # 判定器放行不再自动落盘规则
    assert store.approved == [("d1", "git push", "command")]
    assert executed == [("bash", {"command": "git push"}, "tu1")]
    assert usage_calls == [{
        "input_tokens": 10, "output_tokens": 2, "api_calls": 2,
        "cache_read_tokens": 3, "cache_creation_tokens": 4, "model": "m",
    }]


def test_judge_allow_approves_outside_targets(test_workspace):
    """判定放行要同时批准越界目标的 decision_id，否则重执行仍被路径门拦截。"""
    decision = JudgeDecision(decision="allow", risk="low", source="judge")
    judge = _FakeJudge(decision)
    store = _FakeStore()
    executed: list = []
    runner = _runner(test_workspace, judge, store=store, executed=executed)
    command = "rm -f C:/Users/wangp/probe.txt"
    results = [_pending_result(
        command=command,
        decision_id="cmd-did",
        targets=[{
            "op": "delete", "raw": "C:/Users/wangp/probe.txt",
            "resolved": "C:\\Users\\wangp\\probe.txt",
            "inside_workspace": False, "decision_id": "target-did",
        }],
    )]

    ask = resolve_permission_results(
        runner, results, [_tool_call(args={"command": command})], True,
    )

    assert ask is None
    assert results[0]["content"] == "re-executed"
    assert ("cmd-did", command, "command") in store.approved
    assert ("target-did", "C:/Users/wangp/probe.txt", "path:delete") in store.approved
    assert executed == [("bash", {"command": command}, "tu1")]


def test_judge_allow_approves_inside_workspace_dangerous_target(test_workspace):
    """区内危险路径（.cili 数据）也按目标 decision_id 放行，否则重执行仍弹卡。"""
    decision = JudgeDecision(decision="allow", risk="low", source="judge")
    judge = _FakeJudge(decision)
    store = _FakeStore()
    executed: list = []
    runner = _runner(test_workspace, judge, store=store, executed=executed)
    command = "rm -f .cili/runtime/web-tasks/x/storage.json"
    results = [_pending_result(
        command=command,
        decision_id="cmd-did",
        targets=[{
            "op": "delete", "raw": ".cili/runtime/web-tasks/x/storage.json",
            "resolved": f"{test_workspace}/.cili/runtime/web-tasks/x/storage.json",
            "inside_workspace": True, "decision_id": "inside-did",
        }],
    )]

    ask = resolve_permission_results(
        runner, results, [_tool_call(args={"command": command})], True,
    )

    assert ask is None
    assert ("inside-did", ".cili/runtime/web-tasks/x/storage.json", "path:delete") in store.approved


def test_failure_outcomes_parse_error_and_unavailable(test_workspace):
    parse_decision = JudgeDecision(
        decision="deny", risk="high", source="failure",
        error="parse_error", error_kind="parse_error",
        summary="自动判定不可用：git push",
        reason="自动判定失败（parse_error），按 deny 策略处理",
    )
    runner = _runner(test_workspace, _FakeJudge(parse_decision))
    results = [_pending_result(decision_id="d-parse")]
    resolve_permission_results(runner, results, [], True)
    assert results[0]["is_error"] is True
    assert results[0]["_meta"]["outcome"] == "judge-parse-error"
    assert "自动判定暂不可用（parse_error）" in results[0]["content"]

    for error_kind, error in (
        ("api_error", "api_error"),
        ("timeout", "timeout"),
        ("config_error", "判定模型不可用：bad ref"),
        ("disabled", "自动判定未启用"),
    ):
        decision = JudgeDecision(
            decision="deny", risk="high", source="failure",
            error=error, error_kind=error_kind,
            summary="自动判定不可用：git push",
            reason=f"自动判定失败（{error}），按 deny 策略处理",
        )
        runner = _runner(test_workspace, _FakeJudge(decision))
        results = [_pending_result(decision_id=f"d-{error_kind}")]
        resolve_permission_results(runner, results, [], True)
        assert results[0]["is_error"] is True
        assert results[0]["_meta"]["outcome"] == "judge-unavailable"
        assert error in results[0]["content"]


def test_failure_on_error_ask_with_channel_returns_card(test_workspace):
    decision = JudgeDecision(
        decision="ask", risk="high", source="failure",
        error="parse_error", error_kind="parse_error",
        summary="自动判定不可用：git push",
        reason="自动判定失败（parse_error），按 ask 策略处理",
    )
    runner = _runner(test_workspace, _FakeJudge(decision))
    results = [_pending_result()]
    ask = resolve_permission_results(runner, results, [], True)
    assert ask is not None
    assert ask["decision_id"] == "d1"
    assert ask["risk"] == "high"
    assert ask["summary"] == "自动判定不可用：git push"
    assert "parse_error" in ask["reason"]
    assert results[0]["_meta"]["awaiting_approval"] is True
    assert "outcome" not in results[0]["_meta"]


def test_judge_ask_with_channel_returns_card_without_outcome(test_workspace):
    decision = JudgeDecision(
        decision="ask", risk="high", source="circuit_breaker",
        summary="把密钥发送到外部地址",
        reason="连续拒绝 3 次（累计 3 次），转为人工确认",
    )
    runner = _runner(test_workspace, _FakeJudge(decision))
    results = [_pending_result(decision_id="d-cb")]
    ask = resolve_permission_results(runner, results, [], True)
    assert ask is not None
    assert ask["risk"] == "high"
    assert ask["reason"] == "连续拒绝 3 次（累计 3 次），转为人工确认"
    assert ask["rule_display"] == ""
    assert results[0]["_meta"]["awaiting_approval"] is True
    assert "outcome" not in results[0]["_meta"]


def test_judge_deny_without_action_outcome_logic(test_workspace):
    """无通道的熔断拒绝走 judge-blocked 文案。"""
    decision = JudgeDecision(
        decision="deny", risk="high", source="circuit_breaker",
        summary="把密钥发送到外部地址",
        reason="连续拒绝 3 次（累计 3 次），已按拒绝策略处理（无询问通道）",
    )
    runner = _runner(test_workspace, _FakeJudge(decision))
    results = [_pending_result(decision_id="d-cb-deny")]
    ask = resolve_permission_results(runner, results, [], False)
    assert ask is None
    assert results[0]["is_error"] is True
    assert results[0]["_meta"]["outcome"] == "judge-blocked"
    assert "无询问通道" in results[0]["content"]


def test_multiple_pending_all_judged_and_reexecuted(test_workspace):
    """同批多条 ai 判定各自放行重执行，不再只处理第一条。"""
    decision = JudgeDecision(decision="allow", risk="low", source="judge")
    judge = _FakeJudge(decision)
    executed: list = []
    runner = _runner(test_workspace, judge, store=_FakeStore(), executed=executed)
    results = [
        _pending_result(decision_id="d1", tool_use_id="tu1"),
        _pending_result(decision_id="d2", tool_use_id="tu2", command="git tag"),
    ]
    tool_calls = [
        _tool_call("tu1"),
        _tool_call("tu2", args={"command": "git tag"}),
    ]

    ask = resolve_permission_results(runner, results, tool_calls, True)

    assert ask is None
    assert len(judge.calls) == 2
    assert results[0]["content"] == "re-executed"
    assert results[1]["content"] == "re-executed"
    assert [e[2] for e in executed] == ["tu1", "tu2"]


def test_multiple_pending_only_first_gets_card(test_workspace):
    """单槽：同批两条都需人工确认时只合成第一张卡，其余提示稍后重试。"""
    runner = _runner(test_workspace, _FakeJudge(JudgeDecision(
        decision="ask", risk="medium", source="judge", summary="s", reason="r",
    )))
    results = [
        _pending_result(decision_id="d1", tool_use_id="tu1"),
        _pending_result(decision_id="d2", tool_use_id="tu2", command="git tag"),
    ]

    ask = resolve_permission_results(runner, results, [], True)

    assert ask is not None and ask["decision_id"] == "d1"
    assert results[0]["_meta"]["awaiting_approval"] is True
    assert results[1]["is_error"] is True
    assert "本批仅处理一条" in results[1]["content"]
    assert "awaiting_approval" not in results[1]["_meta"]


def test_policy_deny_writes_blocked_by_permissions(test_workspace):
    runner = _runner(test_workspace, None)
    results = [_pending_result(
        verdict="deny", rule={"id": "r1", "display": "禁止推送"},
    )]
    resolve_permission_results(runner, results, [], True)
    assert results[0]["is_error"] is True
    assert results[0]["_meta"]["outcome"] == "blocked-by-permissions"
    assert "权限黑名单拒绝" in results[0]["content"]