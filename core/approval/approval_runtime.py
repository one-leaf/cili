"""PermissionRuntime：交互式执行模型的权限运行时（协议依赖）。

工具工作线程在准入前进入 ``authorize_after_gate``：把已有确定性裁决与
AI 判定内联完成；需要人工确认时登记到会话级 ``PendingHub`` 并原地等待。
不依赖 SessionRunner / web / 接入端，由 SessionRunner 装配并注入工具。
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, Protocol

from core.approval.approval_cards import (
    ABORT_TEXT,
    APPROVE_TEXT,
    DECISION_ABORT,
    DECISION_APPROVE,
    DECISION_DENY,
    DECISION_REMEMBER,
    DENY_TEXT,
    EXPIRED_TEXT,
    _apply_permission_side_effects,
    remember_result_text,
)
from core.approval.permission_card import (
    build_approval_ask_input,
    build_approval_payload,
    format_window,
)
from core.approval.permission_decider import (
    judge_allow_blocked_by_teen,
    judge_failure_outcome,
    record_judge_allow,
    soft_block_to_card,
    teen_denied_text,
    teen_locked,
    teen_unlocked,
    verdict_of,
)
from core.approval.permission_settings import PermissionConfig
from core.approval.permission_text import (
    denied_rule_text,
    judge_deny_text,
    judge_unavailable_text,
    no_channel_text,
)
from core.pending import (
    KIND_APPROVAL,
    AlreadyHandled,
    HandlerFailed,
    PendingHub,
    PendingInteraction,
    PendingNotFound,
    PendingResolution,
)
from core.security.permission_judge import JudgeDecision
from core.security.permission_state import append_permission_audit, audit_action_fields
from core.tools.result import ToolResult

logger = logging.getLogger(__name__)

AUTO_ALLOWED_TEXT = "该操作已被已有的会话批准或规则覆盖，自动放行。"
CANCELLED_TEXT = "操作已取消（未执行）。"
INTERRUPTED_TEXT = "会话已中断，该操作未执行。"

_DECISION_BY_OUTCOME = {
    "approved": DECISION_APPROVE,
    "remembered": DECISION_REMEMBER,
    "denied": DECISION_DENY,
    "aborted": DECISION_ABORT,
}
_OUTCOME_BY_DECISION = {
    DECISION_APPROVE: "approved",
    DECISION_REMEMBER: "remembered",
    DECISION_DENY: "denied",
    DECISION_ABORT: "aborted",
}
_AUDIT_DECISION = {
    DECISION_APPROVE: "approve",
    DECISION_DENY: "reject",
    DECISION_ABORT: "abort",
}


class PermissionStoreLike(Protocol):
    def approve(self, decision_id: str, command: str, kind: str = ...) -> None: ...
    def is_approved(self, decision_id: str) -> bool: ...


class PermissionRulesLike(Protocol):
    def evaluate_command(self, tool: str, command: str) -> tuple[str | None, dict | None]: ...
    def evaluate_path(self, kind: str, subject: str, tool: str = ...) -> tuple[str | None, dict | None]: ...
    def evaluate_url(self, url: str, tool: str = ...) -> tuple[str | None, dict | None]: ...
    def add_rule(self, rule: dict) -> dict | None: ...


class JudgeLike(Protocol):
    def decide(self, permission: dict, ctx: Any = None) -> JudgeDecision: ...


def _teen():
    try:
        from core.teen.teen_mode import get_teen_mode

        return get_teen_mode()
    except Exception:  # noqa: BLE001 —— 青少年模块异常按未开启处理
        return None


def _dangerous(path: Any) -> bool:
    if not path:
        return False
    from core.security.dangerous_paths import dangerous_path_reason

    return dangerous_path_reason(str(path)) is not None


def _outcome_text(outcome: str, permission: dict, answer_text: str | None) -> str:
    if answer_text:
        return answer_text
    if outcome == "approved":
        return APPROVE_TEXT
    if outcome == "auto_allowed":
        return AUTO_ALLOWED_TEXT
    if outcome == "denied":
        return DENY_TEXT
    if outcome == "aborted":
        return ABORT_TEXT
    if outcome == "expired":
        timeout = int(permission.get("timeout_seconds") or 0)
        return EXPIRED_TEXT.format(window=format_window(timeout))
    if outcome == "interrupted":
        return INTERRUPTED_TEXT
    return CANCELLED_TEXT


class PermissionRuntime:
    """一次会话的权限运行时（交互式会话共用）。"""

    def __init__(
        self,
        *,
        store,
        rules=None,
        judge=None,
        resolver=None,
        permission_cfg: PermissionConfig | None = None,
        session_dir=None,
        session_key: str = "",
        interface: str = "",
        judge_context_factory: Callable[[dict, Any], Any] | None = None,
        record_usage: Callable[[dict], None] | None = None,
        on_stop: Callable[[], None] | None = None,
        has_channel: bool | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.store = store
        self.rules = rules
        self.judge = judge
        self.resolver = resolver
        self.permission_cfg = permission_cfg or PermissionConfig()
        self.session_dir = session_dir
        self.session_key = session_key
        self.interface = interface
        self.judge_context_factory = judge_context_factory
        self.record_usage = record_usage
        self.on_stop = on_stop
        self._has_channel = (store is not None) if has_channel is None else bool(has_channel)
        self._clock = clock or time.time
        # 副作用 / 会话批准 / 规则写入 / 审计成对：同一把会话级锁
        self._state_lock = threading.RLock()
        # permission_judge 内部有可变统计与熔断状态，判定调用串行化
        self._judge_lock = threading.Lock()

    # ── 主入口 ────────────────────────────────────────────────────

    def _channel_for(self, call_ctx) -> bool:
        """当前调用接口是否有询问通道（pending_style=none 的接口按无通道拒绝）。"""
        if not self._has_channel:
            return False
        interface = str(
            getattr(call_ctx, "interface", "") or self.interface or ""
        )
        if not interface:
            # 无接口（cron / headless / 未绑定）没有可展示卡片的通道：失败关闭
            return False
        try:
            from core.interface_profile import get_profile, registered_profile_names

            if interface in registered_profile_names():
                profile = get_profile(interface)
                if profile is not None and profile.pending_style == "none":
                    return False
        except Exception:  # noqa: BLE001 —— 能力档案异常按原判定
            pass
        return True

    def authorize_after_gate(
        self,
        permission: dict,
        call_ctx,
        *,
        admit: bool = True,
    ) -> ToolResult | None:
        """统一权限出口：返回 None 表示放行（已按需取准入），否则返回拒绝结果。"""
        if call_ctx is None:
            raise RuntimeError("PermissionRuntime.authorize_after_gate 需要 ToolCallContext")
        permission = dict(permission or {})
        if not permission.get("tool_use_id"):
            permission["tool_use_id"] = str(getattr(call_ctx, "tool_use_id", "") or "")
        hub = getattr(call_ctx, "pending_hub", None)
        if hub is None:
            return ToolResult("Error: 待答通道不可用，已拒绝该操作。", error=True)

        teen = _teen()
        if teen_locked(teen):
            try:
                teen.audit(
                    "deny", action="permission",
                    target=str(permission.get("command") or permission.get("path") or "")[:200],
                    source="loop",
                )
                teen.record_denied("permission")
            except Exception:  # noqa: BLE001 —— 审计失败不改变拒绝
                logger.debug("[permission-runtime] 青少年审计失败", exc_info=True)
            return ToolResult(teen_denied_text(permission), error=True)

        verdict = verdict_of(permission)
        if verdict == "deny":
            self._audit_denied_rule(permission)
            return ToolResult(
                denied_rule_text(permission, permission.get("rule")),
                error=True,
                meta={"outcome": "blocked-by-permissions"},
            )
        has_channel = self._channel_for(call_ctx)
        if verdict == "ask":
            if not has_channel:
                return ToolResult(
                    no_channel_text(permission, permission.get("summary", "")),
                    error=True,
                )
            permission["summary"] = permission.get("summary") or ""
            permission["risk"] = permission.get("risk") or "medium"
            permission["reason"] = permission.get("reason") or "权限设置：人工询问"
            permission["rule_display"] = (permission.get("rule") or {}).get("display", "")
            return self._wait_for_approval(permission, call_ctx, hub, admit=admit)

        decision = self._judge(permission, call_ctx)
        unlocked = teen_unlocked(teen)
        if decision.decision == "allow":
            if judge_allow_blocked_by_teen(decision, unlocked):
                return ToolResult(
                    judge_deny_text(
                        permission, decision.summary,
                        f"青少年模式：高风险动作需家长逐次授权（risk={decision.risk}）",
                        decision.alternative,
                    ),
                    error=True,
                )
            with self._state_lock:
                record_judge_allow(self.store, permission)
            return self._allow_or_admit(call_ctx, admit=admit)
        if decision.decision == "ask" and has_channel:
            permission["summary"] = decision.summary
            permission["risk"] = decision.risk
            permission["reason"] = decision.reason
            permission["rule_display"] = ""
            return self._wait_for_approval(permission, call_ctx, hub, admit=admit)
        if soft_block_to_card(decision, has_channel):
            permission["summary"] = decision.summary or ""
            permission["risk"] = decision.risk or "high"
            permission["reason"] = decision.reason
            permission["rule_display"] = ""
            return self._wait_for_approval(permission, call_ctx, hub, admit=admit)
        if decision.source == "failure":
            return ToolResult(
                judge_unavailable_text(permission, decision.error),
                error=True,
                meta={"outcome": judge_failure_outcome(decision)},
            )
        if decision.decision == "ask":
            return ToolResult(
                no_channel_text(permission, decision.summary), error=True,
            )
        return ToolResult(
            judge_deny_text(permission, decision.summary, decision.reason, ""),
            error=True,
            meta={"outcome": "judge-blocked"},
        )

    # ── AI 判定 ───────────────────────────────────────────────────

    def _judge(self, permission: dict, call_ctx) -> JudgeDecision:
        judge = self.judge
        if judge is None:
            decision = JudgeDecision(
                decision="deny", summary="", reason="判定器缺失",
                source="failure", error="no judge", error_kind="config_error",
            )
        else:
            judge_ctx = None
            if self.judge_context_factory is not None:
                try:
                    judge_ctx = self.judge_context_factory(permission, call_ctx)
                except Exception:  # noqa: BLE001 —— 上下文构造失败退回最小上下文
                    logger.exception("[permission-runtime] 构造判定上下文失败")
            with self._judge_lock:
                if judge_ctx is not None:
                    decision = judge.decide(permission, judge_ctx)
                else:
                    decision = judge.decide(permission)
        if decision.usage and self.record_usage is not None:
            try:
                self.record_usage(decision.usage)
            except Exception:  # noqa: BLE001 —— 用量记账失败不影响判定
                logger.debug("[permission-runtime] 判定用量记账失败", exc_info=True)
        return decision

    # ── 审批登记 / 等待 ───────────────────────────────────────────

    def _wait_for_approval(
        self,
        permission: dict,
        call_ctx,
        hub: PendingHub,
        *,
        admit: bool,
    ) -> ToolResult | None:
        approval_cfg = self.permission_cfg.approval
        interface = str(getattr(call_ctx, "interface", "") or self.interface or "")
        payload = build_approval_payload(
            permission, approval_cfg, interface=interface, now=self._clock(),
        )
        card = build_approval_ask_input(permission, payload)
        request_id = f"a_{secrets.token_hex(8)}"
        cancel_check = getattr(call_ctx, "is_cancelled", None)
        if callable(cancel_check) and cancel_check():
            return ToolResult(CANCELLED_TEXT, error=True, meta={"outcome": "cancelled"})
        cancel_epoch = getattr(hub, "cancel_epoch", 0)
        item = PendingInteraction(
            request_id=request_id,
            session_key=str(
                getattr(call_ctx, "session_key", "") or self.session_key or ""
            ),
            turn_id=str(getattr(call_ctx, "turn_id", "") or ""),
            tool_use_id=str(getattr(call_ctx, "tool_use_id", "") or ""),
            tool_name=str(
                getattr(call_ctx, "tool_name", "") or permission.get("tool") or ""
            ),
            call_index=int(getattr(call_ctx, "call_index", 0) or 0),
            kind=KIND_APPROVAL,
            interface=interface,
            deadline_ts=float(payload.get("deadline_ts") or 0),
            timeout_seconds=int(payload.get("timeout_seconds") or 0),
            card=card,
            payload=payload,
        )
        asked_ok = self._append_audit("asked", {
            "source": "system",
            "level": "card",
            "request_id": request_id,
            "decision_id": permission.get("decision_id", ""),
            "tool": permission.get("tool", ""),
            "kind": permission.get("kind", "command"),
            **audit_action_fields(permission.get("command", "")),
            "deadline_ts": payload.get("deadline_ts", 0),
        })
        if not asked_ok:
            payload["audit_unpaired"] = True
        handler = self._make_handler(hub)
        try:
            hub.register(item, handler)
        except Exception as exc:  # noqa: BLE001 —— 登记失败按拒绝处理
            logger.exception("[permission-runtime] 登记审批失败")
            return ToolResult(f"Error: 登记审批失败：{exc}", error=True)
        if (
            getattr(hub, "cancel_epoch", 0) != cancel_epoch
            or (callable(cancel_check) and cancel_check())
        ):
            # 取消发生在登记前/登记瞬间：立即自行结算，避免无人唤醒
            try:
                hub.cancel(request_id, outcome="cancelled", source="cancel")
            except (AlreadyHandled, PendingNotFound):
                pass
        mark_waiting = getattr(call_ctx, "mark_waiting", None)
        if callable(mark_waiting):
            mark_waiting("waiting_approval", f"等待审批: {permission.get('tool', '')}")
        resolution = hub.wait(request_id)
        return self._finish_resolution(payload, resolution, call_ctx, admit=admit)

    def _finish_resolution(
        self,
        permission: dict,
        resolution: PendingResolution | None,
        call_ctx,
        *,
        admit: bool,
    ) -> ToolResult | None:
        if resolution is None:
            return ToolResult(INTERRUPTED_TEXT, error=True, meta={"outcome": "interrupted"})
        outcome = str(resolution.outcome or "")
        if outcome in ("approved", "remembered", "auto_allowed"):
            return self._allow_or_admit(call_ctx, admit=admit)
        text = _outcome_text(outcome, permission, resolution.answer_text)
        return ToolResult(
            text,
            error=True,
            meta={"outcome": outcome, "permission_outcome": outcome},
        )

    def _allow_or_admit(self, call_ctx, *, admit: bool) -> ToolResult | None:
        if not admit:
            return None
        enter = getattr(call_ctx, "enter_group", None)
        if not callable(enter):
            return None
        try:
            allowed = bool(enter())
        except Exception:  # noqa: BLE001 —— 准入异常按取消处理
            allowed = False
        if not allowed:
            return ToolResult(CANCELLED_TEXT, error=True, meta={"outcome": "cancelled"})
        return None

    # ── 决议 handler（副作用 / 审计 / 复核） ──────────────────────

    def _make_handler(self, hub: PendingHub):
        def handler(item: PendingInteraction, resolution: PendingResolution) -> None:
            outcome = str(resolution.outcome or "")
            decision = resolution.decision
            source = str(resolution.source or "user")
            if outcome in ("approved", "remembered", "denied", "aborted"):
                if decision not in _OUTCOME_BY_DECISION:
                    decision = _DECISION_BY_OUTCOME.get(outcome)
                if decision is not None and _OUTCOME_BY_DECISION.get(decision) != outcome:
                    outcome = _OUTCOME_BY_DECISION[decision]
                self._apply_user_decision(
                    item, resolution, outcome, decision, source, hub,
                )
                return
            if not self._audit_decided(
                item, outcome=outcome or "cancelled", source=source,
            ):
                self._mark_audit_unpaired(item)
            if outcome == "aborted":
                self._invoke_stop()
        return handler

    def _apply_user_decision(
        self,
        item: PendingInteraction,
        resolution: PendingResolution,
        outcome: str,
        decision: str | None,
        source: str,
        hub: PendingHub,
    ) -> None:
        permission = item.payload if isinstance(item.payload, dict) else {}
        if decision in (DECISION_APPROVE, DECISION_REMEMBER):
            with self._state_lock:
                persisted, rule_id, reason, saved_rules = _apply_permission_side_effects(
                    permission, decision, self.store, self.rules,
                    session=SimpleNamespace(session_dir=self.session_dir),
                )
                if decision == DECISION_REMEMBER:
                    resolution.answer_text = remember_result_text(
                        permission, persisted, saved_rules,
                    )
                else:
                    resolution.answer_text = APPROVE_TEXT
                ok = self._audit_decided(
                    item,
                    outcome=outcome,
                    source=source,
                    decision=decision,
                    persisted=persisted,
                    rule_id=rule_id,
                    reason=reason,
                )
            if not ok:
                permission["audit_unpaired"] = True
            self._recheck_queued(hub)
            return

        if decision == DECISION_DENY:
            resolution.answer_text = DENY_TEXT
            if not self._audit_decided(
                item, outcome="denied", source=source, decision=decision,
            ):
                self._mark_audit_unpaired(item)
            return
        if decision == DECISION_ABORT:
            resolution.answer_text = ABORT_TEXT
            if not self._audit_decided(
                item, outcome="aborted", source=source, decision=decision,
            ):
                self._mark_audit_unpaired(item)
            self._invoke_stop()
            return
        if not self._audit_decided(item, outcome=outcome, source=source):
            self._mark_audit_unpaired(item)

    @staticmethod
    def _mark_audit_unpaired(item: PendingInteraction) -> None:
        if isinstance(item.payload, dict):
            item.payload["audit_unpaired"] = True

    def _invoke_stop(self) -> None:
        if self.on_stop is None:
            return
        try:
            self.on_stop()
        except Exception:  # noqa: BLE001 —— 停止失败不影响已提交决议
            logger.exception("[permission-runtime] 调用停止回调失败")

    def _recheck_queued(self, hub: PendingHub) -> None:
        """用户批准 / 记住后复核同会话其它排队审批，已被新规则覆盖的自动放行。"""
        if hub is None:
            return
        for other in hub.list_items():
            if other.kind != KIND_APPROVAL or other.state != "pending":
                continue
            payload = other.payload if isinstance(other.payload, dict) else {}
            if not self._is_covered(payload):
                continue
            try:
                hub.resolve(
                    other.request_id,
                    PendingResolution(outcome="auto_allowed", source="auto"),
                    source="auto",
                )
            except (AlreadyHandled, PendingNotFound, HandlerFailed):
                continue
            except Exception:  # noqa: BLE001 —— 单条复核失败不影响其它
                logger.exception("[permission-runtime] 自动放行排队审批失败: %s", other.request_id)

    def _is_covered(self, payload: dict) -> bool:
        store = self.store
        if store is not None:
            did = str(payload.get("decision_id") or "")
            if did and store.is_approved(did):
                return True
            scope_key = str(payload.get("scope_key") or "")
            if scope_key and store.is_approved(scope_key):
                return True
        rules = self.rules
        if rules is None:
            return False
        tool = str(payload.get("tool") or "*")
        kind = str(payload.get("kind") or "command")
        if kind == "command":
            decision, _rule = rules.evaluate_command(tool, str(payload.get("command") or ""))
            if decision != "allow":
                return False
        elif kind in ("path:read", "path:write", "path:delete"):
            if not self._path_covered(payload, kind, tool):
                return False
        elif kind == "browser:navigate":
            decision, _rule = rules.evaluate_url(str(payload.get("command") or ""), tool)
            if decision != "allow":
                return False
        else:
            return False
        for target in payload.get("targets") or []:
            if not isinstance(target, dict):
                continue
            t_op = str(target.get("op") or "write")
            t_kind = "path:read" if t_op == "read" else (
                "path:delete" if t_op == "delete" else "path:write"
            )
            if not self._target_covered(target, t_kind, tool):
                return False
        return True

    def _path_covered(self, payload: dict, kind: str, tool: str) -> bool:
        targets = [t for t in (payload.get("targets") or []) if isinstance(t, dict)]
        if not targets:
            subject = str(payload.get("resolved") or payload.get("path") or payload.get("command") or "")
            if not subject:
                return False
            if kind in ("path:write", "path:delete") and _dangerous(subject):
                return False
            decision, _rule = self.rules.evaluate_path(kind, subject, tool)
            return decision == "allow"
        return all(self._target_covered(t, kind, tool) for t in targets)

    def _target_covered(self, target: dict, kind: str, tool: str) -> bool:
        store = self.store
        did = str(target.get("decision_id") or "")
        if store is not None and did and store.is_approved(did):
            return True
        if kind in ("path:write", "path:delete") and any(
            _dangerous(target.get(key))
            for key in ("resolved", "static_prefix", "raw")
        ):
            # 危险路径永不因父目录 allow 规则 / 记住规则被自动放行
            return False
        subject = str(
            target.get("resolved") or target.get("static_prefix") or target.get("raw") or ""
        )
        subject = subject.replace("\\", "/")
        if not subject or self.rules is None:
            return False
        candidates = [subject]
        resolved = str(target.get("resolved") or "")
        if resolved and resolved != subject:
            candidates.append(resolved.replace("\\", "/"))
        for candidate in candidates:
            decision, _rule = self.rules.evaluate_path(kind, candidate, tool)
            if decision == "allow":
                return True
        return False

    # ── 审计 ─────────────────────────────────────────────────────

    def _append_audit(self, event: str, data: dict) -> bool:
        ok = append_permission_audit(self.session_dir, event, data)
        if not ok:
            logger.error(
                "[permission-runtime] 审计写入失败: event=%s session_dir=%s",
                event, self.session_dir,
            )
        return ok

    def _audit_denied_rule(self, permission: dict) -> None:
        self._append_audit("denied_rule", {
            "decision_id": permission.get("decision_id", ""),
            "tool": permission.get("tool", ""),
            "kind": permission.get("kind", "command"),
            **audit_action_fields(permission.get("command", "")),
            "rule": (permission.get("rule") or {}).get("id", ""),
        })

    def _audit_decided(
        self,
        item: PendingInteraction,
        *,
        outcome: str,
        source: str,
        decision: str | None = None,
        persisted: bool = False,
        rule_id: str = "",
        reason: str = "",
    ) -> bool:
        permission = item.payload if isinstance(item.payload, dict) else {}
        if decision == DECISION_REMEMBER:
            decision_value = "persist" if persisted else "session"
        elif decision in _AUDIT_DECISION:
            decision_value = _AUDIT_DECISION[decision]
        else:
            decision_value = ""
        return self._append_audit("decided", {
            "source": source,
            "level": "card",
            "request_id": item.request_id,
            "decision_id": permission.get("decision_id", ""),
            "tool": permission.get("tool", ""),
            "kind": permission.get("kind", "command"),
            **audit_action_fields(permission.get("command", "")),
            "dynamic_kind": permission.get("dynamic_kind", ""),
            "static_prefix": permission.get("static_prefix") or "",
            "decision": decision_value,
            "outcome": outcome,
            "persisted": persisted,
            "rule_id": rule_id,
            "reason": reason,
        })


__all__ = ["PermissionRuntime"]
