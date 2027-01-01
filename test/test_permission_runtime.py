"""PermissionRuntime：审批 / 判定 / 租户策略 / 队列复核（新两阶段执行模型）。"""

from __future__ import annotations

import json
import threading
import time

from core.approval.approval_cards import (
    ABORT_TEXT,
    APPROVE_TEXT,
    DENY_TEXT,
    EXPIRED_TEXT,
)
from core.approval.approval_runtime import (
    AUTO_ALLOWED_TEXT,
    CANCELLED_TEXT,
    INTERRUPTED_TEXT,
    PermissionRuntime,
)
from core.approval.permission_settings import PermissionConfig
from core.pending import PendingHub, PendingResolution
from core.security.permission_judge import JudgeDecision
from core.security.permission_state import PermissionStore
from core.tools.call_context import ToolCallContext
from core.tools.result import ToolResult


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _ctx(hub, *, tid="tu1", ci=0, tool="bash", allow=True):
    enters: list[bool] = []

    def _enter():
        enters.append(True)
        return allow

    ctx = ToolCallContext(
        session_key=hub.session_key if hub is not None else "ws:s",
        turn_id="t1",
        call_index=ci,
        tool_use_id=tid,
        tool_name=tool,
        interface="web",
        pending_hub=hub,
        _enter_group=_enter,
    )
    ctx._test_enters = enters  # type: ignore[attr-defined]
    return ctx


def _ask_payload(did="d1", command="echo hi", **extra):
    mode = extra.pop("mode", "ask")
    payload = {
        "decision_id": did,
        "command": command,
        "tool": "bash",
        "kind": "command",
        "verdict": extra.pop("verdict", mode),
        "mode": mode,
    }
    payload.update(extra)
    return payload


def _runtime(tmp_path, *, store=None, rules=None, judge=None,
             cfg=None, **kwargs):
    return PermissionRuntime(
        store=store,
        rules=rules,
        judge=judge,
        permission_cfg=cfg or PermissionConfig(),
        session_dir=tmp_path,
        interface="web",
        **kwargs,
    )


def _start(runtime, payload, ctx):
    out: dict = {}

    def run():
        try:
            out["result"] = runtime.authorize_after_gate(payload, ctx)
        except BaseException as exc:  # noqa: BLE001
            out["exc"] = exc

    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th, out


def _audit_events(tmp_path):
    path = tmp_path / "approval_audit.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


class _Rules:
    def __init__(self):
        self.added: list[dict] = []

    def evaluate_command(self, tool, command):
        return (None, None)

    def evaluate_path(self, kind, subject, tool="*"):
        return (None, None)

    def evaluate_url(self, url, tool="browser"):
        return (None, None)

    def add_rule(self, rule):
        saved = dict(rule)
        saved.setdefault("id", f"r{len(self.added) + 1}")
        saved.setdefault("display", "echo hi")
        saved.setdefault("match", {"type": "exact", "value": "echo hi"})
        self.added.append(saved)
        return saved


class _Judge:
    def __init__(self, decision: JudgeDecision):
        self.decision = decision
        self.calls: list[tuple] = []

    def decide(self, permission, ctx=None):
        self.calls.append((permission, ctx))
        return self.decision


class _Teen:
    def __init__(self, *, enabled=True, strict=True, unlocked=False):
        self._enabled = enabled
        self._strict = strict
        self._unlocked = unlocked
        self.audits: list[tuple] = []
        self.denied: list[str] = []

    def is_enabled(self):
        return self._enabled

    def approval_strict(self):
        return self._strict

    def is_unlocked(self):
        return self._unlocked

    def audit(self, *args, **kwargs):
        self.audits.append((args, kwargs))

    def record_denied(self, kind):
        self.denied.append(kind)


def test_ask_approve_registers_card_audits_and_admits(tmp_path):
    hub = PendingHub("ws:s")
    store = PermissionStore()
    runtime = _runtime(tmp_path, store=store)
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(), ctx)
    assert _wait_for(hub.has_pending)
    item = hub.list_items()[0]
    assert item.kind == "approval"
    assert item.tool_use_id == "tu1"
    assert item.timeout_seconds == 300
    assert item.deadline_ts > 0
    q = item.card["questions"][0]
    assert q["header"] == "权限确认"
    assert q["intent"]["kind"] == "approval"
    assert q["intent"]["deadline_ts"] == item.deadline_ts
    assert item.payload["created_at"]
    assert item.payload["auto_resume"] == "web"

    hub.resolve(
        item.request_id,
        PendingResolution(outcome="approved", decision="approve", source="user"),
    )
    th.join(timeout=3)
    assert out.get("exc") is None
    assert out["result"] is None
    assert store.is_approved("d1")
    assert len(ctx._test_enters) == 1

    events = _audit_events(tmp_path)
    asked = [e for e in events if e["event"] == "asked" and e.get("level") == "card"]
    decided = [e for e in events if e["event"] == "decided" and e.get("level") == "card"]
    assert len(asked) == 1 and len(decided) == 1
    assert asked[0]["request_id"] == item.request_id == decided[0]["request_id"]
    assert decided[0]["outcome"] == "approved"
    assert decided[0]["decision"] == "approve"
    assert decided[0]["source"] == "user"


def test_remember_writes_rule_and_returns_hint_text(tmp_path):
    hub = PendingHub("ws:s")
    store = PermissionStore()
    rules = _Rules()
    runtime = _runtime(tmp_path, store=store, rules=rules)
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload("d-rem"), ctx)
    assert _wait_for(hub.has_pending)
    item = hub.list_items()[0]
    hub.resolve(
        item.request_id,
        PendingResolution(outcome="remembered", decision="remember", source="user"),
    )
    th.join(timeout=3)
    assert out["result"] is None
    assert store.is_approved("d-rem")
    assert len(rules.added) == 1
    decided = [e for e in _audit_events(tmp_path) if e["event"] == "decided"][0]
    assert decided["persisted"] is True
    assert decided["rule_id"] == rules.added[0]["id"]
    assert decided["decision"] == "persist"


def test_deny_abort_expire_cancel_interrupted(tmp_path):
    # deny
    hub = PendingHub("ws:s")
    store = PermissionStore()
    runtime = _runtime(tmp_path / "deny", store=store)
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(), ctx)
    assert _wait_for(hub.has_pending)
    rid = hub.head_request_id()
    hub.resolve(rid, PendingResolution(outcome="denied", decision="deny", source="user"))
    th.join(timeout=3)
    res = out["result"]
    assert isinstance(res, ToolResult) and res.error
    assert res.output == DENY_TEXT
    assert res.meta["outcome"] == "denied"
    assert ctx._test_enters == []
    assert not store.is_approved("d1")

    # abort 触发停止回调
    hub = PendingHub("ws:s")
    stops: list[bool] = []
    runtime = _runtime(tmp_path / "abort", store=PermissionStore(), on_stop=lambda: stops.append(True))
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(), ctx)
    assert _wait_for(hub.has_pending)
    hub.resolve(
        hub.head_request_id(),
        PendingResolution(outcome="aborted", decision="abort", source="user"),
    )
    th.join(timeout=3)
    assert out["result"].output == ABORT_TEXT
    assert out["result"].meta["outcome"] == "aborted"
    assert stops == [True]
    assert ctx._test_enters == []

    # expired（看门狗路径）
    hub = PendingHub("ws:s")
    runtime = _runtime(tmp_path / "expire", store=PermissionStore())
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(), ctx)
    assert _wait_for(hub.has_pending)
    hub.expire(hub.head_request_id())
    th.join(timeout=3)
    assert out["result"].output == EXPIRED_TEXT.format(window="5 分钟")
    assert out["result"].meta["outcome"] == "expired"
    assert ctx._test_enters == []
    decided = [e for e in _audit_events(tmp_path / "expire") if e["event"] == "decided"][0]
    assert decided["outcome"] == "expired"
    assert decided["source"] == "timeout"
    assert decided["level"] == "card"

    # cancelled
    hub = PendingHub("ws:s")
    runtime = _runtime(tmp_path / "cancel", store=PermissionStore())
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(), ctx)
    assert _wait_for(hub.has_pending)
    hub.cancel(hub.head_request_id(), outcome="cancelled", source="cancel")
    th.join(timeout=3)
    assert out["result"].output == CANCELLED_TEXT
    assert out["result"].meta["outcome"] == "cancelled"

    # interrupted
    hub = PendingHub("ws:s")
    runtime = _runtime(tmp_path / "interrupt", store=PermissionStore())
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(), ctx)
    assert _wait_for(hub.has_pending)
    hub.resolve(
        hub.head_request_id(),
        PendingResolution(outcome="interrupted", source="restart"),
    )
    th.join(timeout=3)
    assert out["result"].output == INTERRUPTED_TEXT
    assert out["result"].meta["outcome"] == "interrupted"


def test_admission_cancelled_after_approval(tmp_path):
    hub = PendingHub("ws:s")
    runtime = _runtime(tmp_path, store=PermissionStore())
    ctx = _ctx(hub, allow=False)
    th, out = _start(runtime, _ask_payload(), ctx)
    assert _wait_for(hub.has_pending)
    hub.resolve(
        hub.head_request_id(),
        PendingResolution(outcome="approved", decision="approve", source="user"),
    )
    th.join(timeout=3)
    assert out["result"].error is True
    assert out["result"].meta["outcome"] == "cancelled"


def test_queued_recheck_auto_allows_same_decision(tmp_path):
    hub = PendingHub("ws:s")
    store = PermissionStore()
    runtime = _runtime(tmp_path, store=store)
    ctx1 = _ctx(hub, tid="tu1", ci=0)
    ctx2 = _ctx(hub, tid="tu2", ci=1)
    th1, out1 = _start(runtime, _ask_payload("d-same"), ctx1)
    th2, out2 = _start(runtime, _ask_payload("d-same"), ctx2)
    assert _wait_for(lambda: hub.snapshot()["total"] == 2)
    first = next(it for it in hub.list_items() if it.tool_use_id == "tu1")
    hub.resolve(
        first.request_id,
        PendingResolution(outcome="approved", decision="approve", source="user"),
    )
    th1.join(timeout=3)
    th2.join(timeout=3)
    assert out1["result"] is None and out2["result"] is None
    assert len(ctx1._test_enters) == 1 and len(ctx2._test_enters) == 1
    assert not hub.has_pending()
    decided = [e for e in _audit_events(tmp_path) if e["event"] == "decided"]
    by_outcome = {e["outcome"]: e for e in decided}
    assert set(by_outcome) == {"approved", "auto_allowed"}
    assert by_outcome["auto_allowed"]["source"] == "auto"
    assert by_outcome["auto_allowed"]["level"] == "card"


class _AllowAllRules:
    """任何命令 / 路径 / URL 都返回 allow，模拟父目录记忆规则覆盖全部子路径。"""

    def evaluate_command(self, tool, command):
        return ("allow", {"id": "r-cmd", "display": "allow"})

    def evaluate_path(self, kind, subject, tool="*"):
        return ("allow", {"id": "r-path", "display": "allow"})

    def evaluate_url(self, url, tool="browser"):
        return ("allow", {"id": "r-url", "display": "allow"})

    def add_rule(self, rule):
        return dict(rule, id="r-added")


def test_queued_recheck_never_auto_allows_dangerous_path(tmp_path):
    """危险路径不得被其它审批「记住」落盘的父目录规则自动放行。"""
    store = PermissionStore()
    runtime = _runtime(tmp_path, store=store, rules=_AllowAllRules())
    hook = str(tmp_path / ".git" / "hooks" / "a")
    safe = {
        "decision_id": "d-safe", "tool": "write", "kind": "path:write",
        "command": "safe.txt",
        "targets": [{
            "op": "write", "raw": "safe.txt",
            "resolved": str(tmp_path / "safe.txt"), "decision_id": "dt-safe",
        }],
    }
    dangerous = {
        "decision_id": "d-git", "tool": "write", "kind": "path:write",
        "command": ".git/hooks/a",
        "targets": [{
            "op": "write", "raw": ".git/hooks/a",
            "resolved": hook, "decision_id": "dt-git",
        }],
    }
    dangerous_command = {
        "decision_id": "d-cmd", "tool": "bash", "kind": "command",
        "command": "echo x > .git/hooks/a",
        "targets": [{
            "op": "write", "raw": ".git/hooks/a",
            "resolved": hook, "decision_id": "dt-cmd",
        }],
    }
    dangerous_no_targets = {
        "decision_id": "d-path", "tool": "write", "kind": "path:write",
        "command": hook, "resolved": hook,
    }
    assert runtime._is_covered(safe) is True
    assert runtime._is_covered(dangerous) is False
    assert runtime._is_covered(dangerous_command) is False
    assert runtime._is_covered(dangerous_no_targets) is False

    # 同一危险目标被用户显式批准过时，仍按会话批准复用
    store.approve("dt-git", ".git/hooks/a", kind="path:write")
    assert runtime._is_covered(dangerous) is True


def test_ai_allow_serialized_records_usage_and_admits(tmp_path):
    hub = PendingHub("ws:s")
    store = PermissionStore()
    judge = _Judge(
        JudgeDecision(
            decision="allow", risk="low", source="judge",
            usage={"input_tokens": 5, "output_tokens": 2, "api_calls": 1, "model": "m"},
        )
    )
    usages: list[dict] = []
    seen_ctx: list = []

    def factory(permission, call_ctx):
        seen_ctx.append(call_ctx)
        return object()

    runtime = _runtime(
        tmp_path, store=store, judge=judge, record_usage=usages.append,
        judge_context_factory=factory,
    )
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload("d-ai", mode="ai"), ctx)
    th.join(timeout=3)
    assert out["result"] is None
    assert store.is_approved("d-ai")
    assert len(usages) == 1 and usages[0]["input_tokens"] == 5
    assert seen_ctx == [ctx]
    assert judge.calls and judge.calls[0][1] is not None
    assert not hub.has_pending()
    assert len(ctx._test_enters) == 1


def test_judge_ask_soft_block_hard_block_and_failure(tmp_path, monkeypatch):
    # ask -> 人工卡
    hub = PendingHub("ws:s")
    judge = _Judge(JudgeDecision(decision="ask", risk="medium", summary="s", reason="r", source="judge"))
    runtime = _runtime(tmp_path / "ask", store=PermissionStore(), judge=judge)
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(mode="ai"), ctx)
    assert _wait_for(hub.has_pending)
    hub.cancel(hub.head_request_id(), outcome="cancelled", source="cancel")
    th.join(timeout=3)
    assert out["result"].meta["outcome"] == "cancelled"

    # soft block -> 人工卡
    hub = PendingHub("ws:s")
    soft = JudgeDecision(
        decision="deny", risk="high", summary="s", reason="r",
        source="judge", category="other",
    )
    runtime = _runtime(tmp_path / "soft", store=PermissionStore(), judge=_Judge(soft))
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(mode="ai"), ctx)
    assert _wait_for(hub.has_pending)
    item = hub.list_items()[0]
    assert item.kind == "approval"
    assert item.payload["reason"] == "r"
    hub.cancel(item.request_id, outcome="cancelled", source="cancel")
    th.join(timeout=3)

    # hard block -> 直接拒绝，不弹卡
    from core.security.judge_prompt import HARD_RULE_SLUGS

    hard_slug = next(iter(HARD_RULE_SLUGS))
    hub = PendingHub("ws:s")
    hard = JudgeDecision(
        decision="deny", risk="high", summary="s", reason="r",
        source="judge", category=hard_slug,
    )
    runtime = _runtime(tmp_path / "hard", store=PermissionStore(), judge=_Judge(hard))
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(mode="ai"), ctx)
    th.join(timeout=3)
    assert out["result"].error
    assert out["result"].meta["outcome"] == "judge-blocked"
    assert not hub.has_pending()
    assert ctx._test_enters == []

    # failure -> judge-unavailable / parse-error
    hub = PendingHub("ws:s")
    fail = JudgeDecision(
        decision="deny", risk="high", summary="", reason="",
        source="failure", error="boom", error_kind="parse_error",
    )
    runtime = _runtime(tmp_path / "fail", store=PermissionStore(), judge=_Judge(fail))
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(mode="ai"), ctx)
    th.join(timeout=3)
    assert "自动判定暂不可用" in out["result"].output
    assert out["result"].meta["outcome"] == "judge-parse-error"

    # teen unlocked + high risk allow -> 拒绝
    from core.approval import approval_runtime as ar_module

    teen = _Teen(enabled=True, strict=False, unlocked=True)
    monkeypatch.setattr(ar_module, "_teen", lambda: teen)
    hub = PendingHub("ws:s")
    allow_high = JudgeDecision(decision="allow", risk="high", source="judge")
    runtime = _runtime(tmp_path / "teen", store=PermissionStore(), judge=_Judge(allow_high))
    ctx = _ctx(hub)
    th, out = _start(runtime, _ask_payload(mode="ai"), ctx)
    th.join(timeout=3)
    assert "青少年模式" in out["result"].output
    assert ctx._test_enters == []


def test_deny_verdict_ask_without_channel_and_teen_locked(tmp_path, monkeypatch):
    # rule deny：审计 denied_rule
    hub = PendingHub("ws:s")
    store = PermissionStore()
    runtime = _runtime(tmp_path / "deny", store=store)
    ctx = _ctx(hub)
    payload = _ask_payload(mode="deny")
    payload["rule"] = {"id": "r-deny", "display": "rm -rf", "note": "禁止删除"}
    res = runtime.authorize_after_gate(payload, ctx)
    assert res.error and "权限黑名单拒绝" in res.output
    assert res.meta["outcome"] == "blocked-by-permissions"
    assert not hub.has_pending()
    events = _audit_events(tmp_path / "deny")
    assert events[-1]["event"] == "denied_rule"
    assert events[-1]["rule"] == "r-deny"

    # 无通道 ask：不弹卡不判定
    hub = PendingHub("ws:s")
    runtime = _runtime(tmp_path / "nochan", store=PermissionStore(), has_channel=False)
    ctx = _ctx(hub)
    res = runtime.authorize_after_gate(_ask_payload(), ctx)
    assert res.error and "无询问通道" in res.output
    assert not hub.has_pending()
    assert ctx._test_enters == []

    # 青少年严格审批未解锁：一律拒绝
    from core.approval import approval_runtime as ar_module

    teen = _Teen(enabled=True, strict=True, unlocked=False)
    monkeypatch.setattr(ar_module, "_teen", lambda: teen)
    hub = PendingHub("ws:s")
    runtime = _runtime(tmp_path / "teenlock", store=PermissionStore())
    ctx = _ctx(hub)
    res = runtime.authorize_after_gate(_ask_payload(), ctx)
    assert res.error and "青少年模式" in res.output
    assert not hub.has_pending()
    assert teen.denied == ["permission"]
    assert len(teen.audits) == 1


def test_auto_allowed_text_constant():
    assert "自动放行" in AUTO_ALLOWED_TEXT
    assert APPROVE_TEXT


def _offline_runner_config():
    from core.config import AgentConfig, Config, ModelSpec, ProviderConfig, SystemConfig

    return Config(
        providers={"test": ProviderConfig(
            protocol="anthropic",
            api_key="test-key",
            base_url="http://localhost:9999",
            models={"test": ModelSpec(
                name="test-model", max_output_tokens=4096,
                max_context_tokens=256000,
            )},
        )},
        agents={"master": AgentConfig(model="test/test")},
        system=SystemConfig(),
    )


def test_session_runner_binds_runtime_for_interactive(tmp_path):
    import shutil

    import core.config as config_mod
    from core.session.session_runner import SessionRunner

    ws = tmp_path / "ws"
    ws.mkdir()
    uuid = "ws-runtime"
    config_mod.upsert_workspace_entry({
        "uuid": uuid, "workspace_name": "rt", "directory": str(ws),
    })
    runner = SessionRunner(
        _offline_runner_config(), role="master",
        cwd=str(ws), workspace_uuid=uuid,
    )
    try:
        assert runner.approval_runtime is not None
        gated = [t for t in runner.tools if getattr(t, "permission_gated", False)]
        assert gated
        assert all(t.approval_runtime is runner.approval_runtime for t in gated)
    finally:
        runner.cleanup()
        config_mod.remove_workspace_entry(uuid)
        shutil.rmtree(ws / ".cili", ignore_errors=True)


def test_interactive_worker_runner_has_no_user_channel(tmp_path):
    """工作流步骤用 worker/lite + interactive：即使接口已声明，也不得产生审批卡。"""
    import shutil

    import core.config as config_mod
    from core.session.session_runner import SessionRunner

    ws = tmp_path / "ws-worker"
    ws.mkdir()
    uuid = "ws-worker-interactive"
    config_mod.upsert_workspace_entry({
        "uuid": uuid, "workspace_name": "worker-int", "directory": str(ws),
    })
    runner = SessionRunner(
        _offline_runner_config(), role="worker",
        cwd=str(ws), workspace_uuid=uuid, run_mode="interactive",
    )
    try:
        assert runner.approval_runtime is not None
        assert runner.approval_runtime._has_channel is False
        hub = PendingHub("ws:s")
        ctx = _ctx(hub)
        ctx.pending_hub = runner.pending_hub
        res = runner.approval_runtime.authorize_after_gate(_ask_payload(), ctx)
        assert res is not None and res.error
        assert "无询问通道" in res.output
        assert not runner.pending_hub.has_pending()
    finally:
        runner.cleanup()
        config_mod.remove_workspace_entry(uuid)
        shutil.rmtree(ws / ".cili", ignore_errors=True)


def test_empty_interface_fails_closed_without_pending(tmp_path):
    hub = PendingHub("ws:s")
    runtime = PermissionRuntime(
        store=PermissionStore(), permission_cfg=PermissionConfig(),
        session_dir=tmp_path, interface="",
    )
    ctx = _ctx(hub)
    ctx.interface = ""
    res = runtime.authorize_after_gate(_ask_payload(), ctx)
    assert res is not None and res.error
    assert "无询问通道" in res.output
    assert not hub.has_pending()


def test_cancel_all_racing_registration_does_not_hang(tmp_path):
    hub = PendingHub("ws:race")
    runtime = _runtime(tmp_path, store=PermissionStore())
    ctx = _ctx(hub)
    orig_register = hub.register

    def _cancel_then_register(item, handler=None):
        # 取消先发生、登记后发生：登记后必须自结算，否则 wait 永久阻塞
        hub.cancel_all(outcome="cancelled", source="cancel")
        return orig_register(item, handler)

    hub.register = _cancel_then_register
    th, out = _start(runtime, _ask_payload(), ctx)
    th.join(timeout=3)
    assert not th.is_alive()
    res = out.get("result")
    assert isinstance(res, ToolResult)
    assert res.error and res.meta.get("outcome") == "cancelled"
    assert not hub.has_pending()
