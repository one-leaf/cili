"""路径权限判定：工作区/临时目录内放行，外部按权限策略裁决。

- ``PathPolicy`` 委托 ``PermissionResolver`` 做规则/会话批准/分项策略裁决；
- 青少年模式受保护路径硬 deny，strict 未解锁时挂起普通放行通道；
- 读取通过 ``read_status`` 使用 ``outside.read``（含 ``ai`` 路径元数据）。
"""

from __future__ import annotations

import logging
import os

from core.approval.permission_settings import PermissionConfig
from core.fs_utils import (  # noqa: F401 —— is_path_within 供既有测试导入
    is_path_within,
    normalize_bash_path,
    os_temp_root,
)
from core.security.path_target import OP_DELETE, OP_READ, OP_WRITE, PathTarget  # noqa: F401 —— 兼容旧导入
from core.security.permission_policy import PermissionResolver
from core.security.teen_paths import teen_path_verdict

logger = logging.getLogger(__name__)


class PathPolicy:
    """基于路径前缀的读/写/删权限判定。"""

    def __init__(
        self,
        workspace_root: str,
        cwd: str | None = None,
        *,
        permission_policy: PermissionResolver | None = None,
        permission_store=None,
        permission_rules=None,
    ):
        self.cwd = os.path.abspath(cwd or workspace_root)
        self.workspace_root = os.path.realpath(workspace_root)
        self.temp_root = os_temp_root()
        store = permission_store
        rules = permission_rules
        if rules is not None and not hasattr(rules, "evaluate_path"):
            rules = None
        self.permission_policy = permission_policy or PermissionResolver(
            PermissionConfig(), rules, store,
            workspace_root=self.workspace_root, cwd=self.cwd,
        )

    # ── 解析 ─────────────────────────────────────────────────────

    def resolve(self, path: str, *, expand_user: bool = True) -> str:
        """解析为绝对 realpath。

        ``expand_user=False`` 保持读工具的历史口径：``~`` 不展开成家目录，
        而是当作相对路径拼到 cwd 下。读门用它，避免 ``read("~/x")`` 在
        ``outside.read=allow`` 时静默读到工作区外的家目录文件。
        """
        path = normalize_bash_path(path)
        p = os.path.expanduser(path) if expand_user else path
        if not os.path.isabs(p):
            p = os.path.join(self.cwd, p)
        return os.path.realpath(p)

    def is_inside(self, resolved: str) -> bool:
        """安全区判定（委托 ``PermissionResolver``，两者曾是逐字重复的两份）。"""
        return self.permission_policy.is_inside(resolved)

    def decision_id(self, target: PathTarget) -> str:
        return self.permission_policy.path_decision_id(
            target.op, target.resolved, target.raw,
            static_prefix=target.static_prefix,
            code_hash=target.code_hash,
            target_index=target.target_index,
        )

    # ── 状态 ─────────────────────────────────────────────────────

    def _verdict_to_status(self, verdict, *, has_channel: bool) -> str:
        if verdict.action == "allow":
            return "approved" if verdict.approved else "allow"
        if verdict.action == "deny":
            return "deny"
        # ask / ai：无审批通道时 fail-closed
        return "needs_approval" if has_channel else "deny"

    def _has_channel(self) -> bool:
        return self.permission_policy.store is not None

    def status(self, target: PathTarget, tool: str = "*") -> str:
        """allow（区内）| approved（规则/会话已批）| needs_approval | deny。"""
        if target.resolved is not None and teen_path_verdict(target.resolved, target.op) == "deny":
            return "deny"

        from core.teen.teen_mode import get_teen_mode

        tm = get_teen_mode()
        teen_locked = tm.is_enabled() and tm.approval_strict() and not tm.is_unlocked()
        if teen_locked:
            if target.resolved is not None and self.is_inside(target.resolved):
                return "allow"
            outside_policy = (tm.policy().get("outside_workspace") or "deny")
            if outside_policy == "approval" and self._has_channel():
                return "needs_approval"
            return "deny"

        suspicious = self._suspicious_verdict(target, self.decision_id(target))
        if suspicious is not None:
            return self._verdict_to_status(suspicious, has_channel=self._has_channel())

        kind = "path:delete" if target.op == OP_DELETE else "path:write"
        verdict = self.permission_policy.path_verdict(
            kind, target.resolved,
            decision_id=self.decision_id(target), tool=tool, raw=target.raw,
            static_prefix=target.static_prefix,
        )
        return self._verdict_to_status(verdict, has_channel=self._has_channel())

    def read_status(self, resolved: str | None, tool: str = "*", raw: str = "") -> str:
        """读取状态：allow / approved / needs_approval / deny。"""
        from core.teen.teen_mode import teen_read_allowed

        if resolved is not None and not teen_read_allowed(
            resolved, is_inside=self.is_inside
        ):
            return "deny"

        target = PathTarget(OP_READ, raw or (resolved or ""), "read", resolved=resolved)
        suspicious = self._suspicious_verdict(target, self.decision_id(target))
        if suspicious is not None:
            return self._verdict_to_status(suspicious, has_channel=self._has_channel())
        verdict = self.permission_policy.path_verdict(
            "path:read", resolved, decision_id=self.decision_id(target), tool=tool, raw=target.raw,
            static_prefix=target.static_prefix,
        )
        return self._verdict_to_status(verdict, has_channel=self._has_channel())

    def _suspicious_verdict(self, target: PathTarget, decision_id: str = ""):
        """Windows 路径异常 → ask（不给 allow 规则短路的机会）。

        ``C:\\ws\\.cili\\settings.json:.`` 这类写法在字符串层面不等于规范路径，
        但内核会解析到同一个文件。命中即要求人工确认；用户已就这个
        ``decision_id`` 批准过则放行（说明看到的正是这段原文）。

        只检查用户可读的原文；原文含 shell 变量（``$env:TEMP\\x``）时改看已解析
        路径，避免把 ``$env:TEMP`` 里的冒号误判成备用数据流。
        """
        if not self.permission_policy.config.enabled:
            return None
        from core.security.path_targets_win import suspicious_path_reason

        raw = target.raw or ""
        subject = target.resolved if ("$" in raw or "`" in raw) else (raw or target.resolved)
        reason = suspicious_path_reason(subject or "")
        if reason is None:
            return None
        store = self.permission_policy.store
        if decision_id and store is not None and store.is_approved(decision_id):
            return None
        from core.security.permission_policy import PermissionVerdict

        return PermissionVerdict("ask", f"路径包含 Windows 异常写法（{reason}）")

    def any_denied(self, targets: list[PathTarget], tool: str = "*") -> PathTarget | None:
        for t in targets:
            if self.status(t, tool=tool) == "deny":
                return t
        return None

    def first_pending(self, targets: list[PathTarget], tool: str = "*") -> PathTarget | None:
        for t in targets:
            if self.status(t, tool=tool) == "needs_approval":
                return t
        return None

    # ── 证据 / 审批 meta ─────────────────────────────────────────

    def target_evidence(self, target: PathTarget) -> dict:
        return {
            "op": target.op,
            "raw": target.raw,
            "resolved": target.resolved,
            "static_prefix": target.static_prefix,
            "dynamic_kind": target.dynamic_kind,
            "display": target.display,
            "source": target.source,
            "suggested_rule": target.suggested_rule,
            "inside_workspace": bool(target.resolved and self.is_inside(target.resolved)),
            "decision_id": self.decision_id(target),
        }

    def permission_meta(self, target: PathTarget, tool: str = "*") -> dict:
        """构造与命令审批同构的 meta（含 display / dynamic_kind / suggested_rule）。"""
        kind = {
            OP_READ: "path:read",
            OP_DELETE: "path:delete",
        }.get(target.op, "path:write")
        action = {"path:read": "读取", "path:delete": "删除"}.get(kind, "写入")
        display = target.display or target.resolved or target.raw

        if target.dynamic_kind == "opaque":
            reason = f"{target.op_name or action}目标无法静态解析（变量/通配符）"
            if target.raw:
                where = f"{target.op_name}()" if target.op_name else "表达式"
                where += f" 传入 {target.raw}"
                if target.source:
                    where += f"（脚本 {target.source}）"
                reason += f"：{where}"
        elif target.dynamic_kind == "prefixed":
            reason = f"{target.op_name or action}目标为动态路径，前缀 {target.static_prefix} 已确认"
        else:
            reason = f"{target.op_name or action}目标不在工作区 {self.workspace_root!r} 内"

        decision_id = self.decision_id(target)
        # 异常路径与 status/read_status 同口径：不因 allow 规则/安全区短路，
        # 载荷直接带 ask，走人工确认卡而非判定器。
        suspicious = self._suspicious_verdict(target, decision_id)
        verdict = suspicious or self.permission_policy.path_verdict(
            kind, target.resolved,
            decision_id=decision_id, tool=tool, raw=target.raw,
            static_prefix=target.static_prefix,
        )
        if suspicious is not None:
            reason = suspicious.reason
        elif verdict.reason.startswith("危险路径"):
            # 工作区内的敏感文件也要出卡：说明为什么区内仍然询问
            reason = verdict.reason
        return {
            "decision_id": decision_id,
            "command": display,
            "path": display,
            "display": display,
            "dynamic_kind": target.dynamic_kind,
            "static_prefix": target.static_prefix,
            "source": target.source,
            "cwd": self.cwd,
            "target_index": target.target_index,
            "suggested_rule": target.suggested_rule,
            "kind": kind,
            "reason": reason,
            "mode": verdict.action,
            "verdict": verdict.action,
            "rule": verdict.rule,
            "tool": tool,
        }
