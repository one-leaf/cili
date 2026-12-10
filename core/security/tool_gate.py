"""工具动作的权限门：越界检查、路径/命令/URL 裁决、占位与拒绝文案。

这些逻辑原先住在 ``Tool`` 基类里（``_path_gate`` / ``_write_gate`` / ``_read_gate`` /
``_relative_escape_guard`` / ``_teen_*_guard`` / ``_pending_permission``）。
权限判定属于权限子系统，工具只负责声明「要碰哪些目标」；本文把判定收口到一处，
``core/tools/base.py`` 的同名方法退化为一行转发，行为与迁移前逐项一致。

依赖方向：``core.security`` 依赖 ``core.tools.result``（无依赖的叶子模块）拿
``ToolResult`` 载体。工具与安全层共享同一个结果类型是既定事实，不额外引入中间类型。
"""

from __future__ import annotations

import os

from core.fs_utils import is_path_within, normalize_bash_path
from core.permission_settings import PermissionConfig
from core.security.path_policy import PathPolicy
from core.security.path_target import OP_DELETE, OP_READ, OP_WRITE, PathTarget
from core.security.permission_policy import PermissionResolver
from core.teen_mode import guard_tool_command, guard_tool_read
from core.tools.permission import (
    META_KEY,
    denied_rule_text,
    no_channel_text,
    permission_placeholder_text,
    relative_escape_text,
)
from core.tools.result import Await, ToolResult


class ToolGate:
    """一个工具实例的权限门（cwd 即工作区根；store/rules/policy 由 runner 注入）。

    根代理与子代理共享同一套 store/rules；``policy`` 未注入时按当前 store/rules
    构造默认裁决器（独立工具场景，fail-closed 由 ``has_channel`` 体现）。
    """

    def __init__(
        self,
        *,
        tool: str,
        cwd: str,
        store=None,
        rules=None,
        resolver: PermissionResolver | None = None,
    ) -> None:
        self.tool = tool
        self.cwd = os.path.abspath(cwd)
        self.store = store
        self.rules = rules
        self._resolver = resolver

    # ── 依赖 ──────────────────────────────────────────────────────

    def policy(self) -> PermissionResolver:
        """取本次注入的裁决器；独立工具场景构造默认策略。"""
        if self._resolver is None:
            self._resolver = PermissionResolver(
                PermissionConfig(), self.rules, self.store,
                workspace_root=self.cwd, cwd=self.cwd,
            )
        return self._resolver

    def path_policy(self) -> PathPolicy:
        """本工具工作区（= cwd）的路径权限判定器。"""
        return PathPolicy(
            workspace_root=self.cwd, cwd=self.cwd,
            permission_policy=self.policy(),
            permission_store=self.store,
            permission_rules=self.rules,
        )

    def has_channel(self) -> bool:
        """是否有用户审批通道（共享 PermissionStore）。独立工具 fail-closed。"""
        return self.store is not None

    # ── 解析 ──────────────────────────────────────────────────────

    def resolve(self, path: str) -> str:
        """解析为绝对 realpath（不判越界；越界由各门判定）。"""
        path = normalize_bash_path(path)
        if not os.path.isabs(path):
            path = os.path.join(self.cwd, path)
        return os.path.realpath(path)

    # ── 路径门 ────────────────────────────────────────────────────

    def relative_escape(self, path: str) -> ToolResult | None:
        """相对路径不得用 ``..`` 跳出工作区；越界请改用绝对路径走权限审批。"""
        if not isinstance(path, str) or not path.strip():
            return None
        raw = normalize_bash_path(path)
        if os.path.isabs(raw):
            return None
        if ".." not in raw.replace("\\", "/").split("/"):
            return None
        root = os.path.realpath(self.cwd)
        resolved = os.path.realpath(os.path.join(root, raw))
        if is_path_within(resolved, root):
            return None
        return ToolResult(relative_escape_text([path]), error=True)

    def write_target(self, path: str, action: str) -> tuple[str, None] | tuple[None, ToolResult]:
        """写文件的统一门禁：越界检查 → 解析绝对路径 → 写入权限门。

        放行时返回 ``(解析后的路径, None)``；被拦截时返回 ``(None, 拦截结果)``。
        实现在 ``write_intent``，两处共用同一路径。
        """
        resolved, blocked = self.write_intent(path, action)
        if blocked is not None:
            return None, blocked
        return resolved, None

    def write_intent(
        self, raw: str, action: str, *, resolved: str | None = None
    ) -> tuple[str, ToolResult | None]:
        """构造一个写意图：越界检查 → 解析 → 写门，返回 ``(resolved, 门禁结果)``。

        ``resolved`` 已由调用方算好时直接传入（latex/office2pdf 等先解析再做
        存在性检查的工具），保持它们原有的解析口径不变；不传则按
        ``PathPolicy.resolve`` 解析（write/edit 口径）。

        存在的意义是收掉各工具手工拼的 ``PathTarget(OP_WRITE, ...)``——
        那是「工具自己调用门禁」的残留形态。
        """
        escape = self.relative_escape(raw)
        if escape is not None:
            return "", escape
        target_resolved = resolved if resolved is not None else self.path_policy().resolve(raw)
        gate = self.path([PathTarget(OP_WRITE, raw, action, resolved=target_resolved)])
        if gate is not None:
            return "", gate
        return target_resolved, None

    def read_intent(self, raw: str) -> tuple[str, ToolResult | None]:
        """构造一个读意图并解析目标：返回 ``(resolved, 门禁结果或 None)``。

        相对越界（``..``）与读侧裁决一并完成，顺序与 ``read`` 工具一致：
        先越界，再读门。返回的 resolved 供调用方继续做存在性/格式检查。
        ``~`` 不展开（保持读工具历史口径），避免静默改为读家目录。
        """
        escape = self.relative_escape(raw)
        if escape is not None:
            return "", escape
        resolved = self.path_policy().resolve(raw, expand_user=False)
        return resolved, self.read([resolved])

    def path(self, targets: list) -> ToolResult | None:
        """统一写/删路径审批门。返回 None 表示放行；否则返回拒绝/占位结果。

        - 任一目标越界且无审批通道（store 与 rules 均为 None）→ 硬拒绝（fail-closed）
        - 否则按序返回第一个未批准越界目标的审批占位符（pending 单槽，一次一卡），
          占位符携带全部目标的判定证据（供 lite 判定与审计）
        - 已批准目标（会话级或命中规则）自动放行
        """
        if not targets:
            return None
        policy = self.path_policy()
        denied = policy.any_denied(targets)
        if denied is not None:
            verb = "删除" if denied.op == OP_DELETE else "写入"
            return ToolResult(
                f"Error: {verb}目标不在工作区 {policy.workspace_root!r} 内，且无审批通道：{denied.raw}",
                error=True,
            )
        pending = policy.first_pending(targets, tool=self.tool)
        if pending is not None:
            approval = policy.permission_meta(pending, tool=self.tool)
            approval["targets"] = [policy.target_evidence(t) for t in targets]
            approval["findings"] = []
            return ToolResult(
                permission_placeholder_text(approval),
                conclusion=Await(kind="approval"),
                meta={META_KEY: approval},
            )
        return None

    def read(self, paths: list[str]) -> ToolResult | None:
        """统一读侧门：工作区外读取按 outside.read 裁决（allow/ai/ask/deny）。"""
        if not paths:
            return None
        for path in paths:
            teen_block = self.teen_read(path)
            if teen_block is not None:
                return teen_block
        targets = [PathTarget(OP_READ, p, "read", resolved=p) for p in paths]
        policy = self.path_policy()

        def _status(target: PathTarget) -> str:
            return policy.read_status(target.resolved, tool=self.tool, raw=target.raw)

        denied = next((t for t in targets if _status(t) == "deny"), None)
        if denied is not None:
            return ToolResult(
                f"Error: 读取目标不在工作区 {policy.workspace_root!r} 内，且无审批通道：{denied.raw}",
                error=True,
            )
        pending = next((t for t in targets if _status(t) == "needs_approval"), None)
        if pending is not None:
            approval = policy.permission_meta(pending, tool=self.tool)
            approval["targets"] = [policy.target_evidence(t) for t in targets]
            approval["findings"] = []
            return ToolResult(
                permission_placeholder_text(approval),
                conclusion=Await(kind="approval"),
                meta={META_KEY: approval},
            )
        return None

    def pending_meta(
        self,
        command: str,
        decision_id: str,
        targets: list,
        findings: list,
        kind: str = "command",
        reason: str = "未命中允许规则，需要权限判定",
        mode: str = "ai",
        rule: dict | None = None,
    ) -> dict:
        """构造判定占位 meta：证据齐全（目标 / 静态发现），供判定/审批/审计。"""
        policy = self.path_policy()
        return {
            "decision_id": decision_id,
            "command": command,
            "kind": kind,
            "tool": self.tool,
            "reason": reason,
            "targets": [policy.target_evidence(t) for t in targets],
            "findings": findings,
            "mode": mode,
            "verdict": mode,
            "rule": rule,
        }

    def decision_result(self, verdict, approval: dict) -> ToolResult:
        """把一次非 allow 裁决落成工具结果。

        - deny 且无审批通道 → 硬拒绝（fail-closed）
        - 其余无审批通道 → 「需要权限但无通道」拒绝
        - 有通道 → 审批/判定占位（Loop 在批后统一分派）

        调用方约定：``verdict.action == "allow"`` 时直接继续执行，不调用本方法。
        """
        if not self.has_channel():
            if verdict.action == "deny":
                return ToolResult(denied_rule_text(approval, verdict.rule), error=True)
            return ToolResult(no_channel_text(approval), error=True)
        return ToolResult(
            permission_placeholder_text(approval),
            conclusion=Await(kind="approval"),
            meta={META_KEY: approval},
        )

    # ── 青少年门 ──────────────────────────────────────────────────

    def teen_command(self, command: str) -> ToolResult | None:
        """青少年模式：回退类命令硬拒（实现在 core.teen_mode）。"""
        message = guard_tool_command(self.tool, command)
        return ToolResult(message, error=True) if message else None

    def teen_read(self, resolved: str) -> ToolResult | None:
        """青少年模式读侧门（实现在 core.teen_mode）。"""
        message = guard_tool_read(
            resolved, is_inside=lambda p: self.path_policy().is_inside(p)
        )
        return ToolResult(message, error=True) if message else None
