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

from core.approval.permission_settings import PermissionConfig
from core.approval.permission_text import (
    META_KEY,
    denied_rule_text,
    no_channel_text,
    permission_decision_id,
    permission_placeholder_text,
    relative_escape_text,
)
from core.browser.browser_url_policy import check_navigate_url, hard_deny_reason
from core.fs_utils import PathDenied, is_path_within, normalize_bash_path
from core.security.path_policy import PathPolicy
from core.security.path_target import OP_DELETE, OP_READ, OP_WRITE, PathTarget
from core.security.permission_policy import PermissionResolver
from core.teen.teen_mode import guard_tool_command, guard_tool_read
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
        approval_runtime=None,
    ) -> None:
        self.tool = tool
        self.cwd = os.path.abspath(cwd)
        self.store = store
        self.rules = rules
        self._resolver = resolver
        self.approval_runtime = approval_runtime
        self._path_policy: PathPolicy | None = None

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
        """本工具工作区（= cwd）的路径权限判定器（懒构造后缓存）。"""
        if self._path_policy is None:
            self._path_policy = PathPolicy(
                workspace_root=self.cwd, cwd=self.cwd,
                permission_policy=self.policy(),
                permission_store=self.store,
                permission_rules=self.rules,
            )
        return self._path_policy

    def has_channel(self) -> bool:
        """是否有用户审批通道（共享 PermissionStore）。独立工具 fail-closed。"""
        return self.store is not None

    @staticmethod
    def _approval_result(approval: dict) -> ToolResult:
        """构造审批占位结果（await approval，附权限元数据）。"""
        return ToolResult(
            permission_placeholder_text(approval),
            conclusion=Await(kind="approval"),
            meta={META_KEY: approval},
        )

    # ── 新执行模型：准入 / 运行时出口 ─────────────────────────────

    @staticmethod
    def _current_call_ctx():
        from core.tools.call_context import current_tool_call

        return current_tool_call()

    def _runtime_ctx(self):
        """新流程（有 ToolCallContext）返回 (runtime, ctx)；旧路径返回 (None, None)。

        新流程要求权限门必须绑定了 runtime，缺失时 fail-fast。
        """
        ctx = self._current_call_ctx()
        if ctx is None:
            return None, None
        if self.approval_runtime is None:
            raise RuntimeError("权限运行时缺失：新执行流程要求工具绑定 PermissionRuntime")
        return self.approval_runtime, ctx

    def _admit(self, admit: bool = True) -> ToolResult | None:
        """取得本组执行准入（幂等）；已停止 / 结束批返回取消结果。"""
        if not admit:
            return None
        _runtime, ctx = self._runtime_ctx()
        if ctx is None:
            return None
        enter = getattr(ctx, "enter_group", None)
        if not callable(enter):
            return None
        try:
            allowed = bool(enter())
        except Exception:  # noqa: BLE001 —— 准入异常按取消处理
            allowed = False
        if not allowed:
            return ToolResult(
                "Error: 操作已取消（未执行）", error=True, meta={"outcome": "cancelled"},
            )
        return None

    def enter_admission(self) -> ToolResult | None:
        """多门工具 / 免门路径显式取得本组准入（幂等）。"""
        return self._admit(admit=True)

    def _authorize(self, approval: dict, admit: bool = True) -> ToolResult | None:
        """需要判定 / 人工确认的出口：交互式走 runtime，无上下文时返回 Await 占位。"""
        runtime, ctx = self._runtime_ctx()
        if ctx is None:
            return self._approval_result(approval)
        return runtime.authorize_after_gate(approval, ctx, admit=admit)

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
        self, raw: str, action: str, *, resolved: str | None = None, admit: bool = True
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
        gate = self.path(
            [PathTarget(OP_WRITE, raw, action, resolved=target_resolved)], admit=admit,
        )
        if gate is not None:
            return "", gate
        return target_resolved, None

    def read_intent(self, raw: str, *, admit: bool = True) -> tuple[str, ToolResult | None]:
        """构造一个读意图并解析目标：返回 ``(resolved, 门禁结果或 None)``。

        相对越界（``..``）与读侧裁决一并完成，顺序与 ``read`` 工具一致：
        先越界，再读门。返回的 resolved 供调用方继续做存在性/格式检查。
        ``~`` 不展开（保持读工具历史口径），避免静默改为读家目录。
        """
        escape = self.relative_escape(raw)
        if escape is not None:
            return "", escape
        resolved = self.path_policy().resolve(raw, expand_user=False)
        return resolved, self.read([resolved], admit=admit)

    def path(self, targets: list, *, admit: bool = True) -> ToolResult | None:
        """统一写/删路径审批门。返回 None 表示放行；否则返回拒绝/占位结果。

        - 任一目标越界且无审批通道（store 与 rules 均为 None）→ 硬拒绝（fail-closed）
        - 否则按序返回第一个未批准越界目标的权限判定结果（runtime 审批 / 无上下文占位），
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
            return self._authorize(approval, admit=admit)
        return self._admit(admit)

    def read(self, paths: list[str], *, admit: bool = True) -> ToolResult | None:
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
            return self._authorize(approval, admit=admit)
        return self._admit(admit)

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
        read_targets: list | None = None,
        cwd: str = "",
        script_code: str = "",
    ) -> dict:
        """构造判定占位 meta：证据齐全（目标 / 静态发现），供判定/审批/审计。

        ``read_targets`` 与 ``targets`` 分开传：判定器看得到「这是 grep a/*.py」
        才能区分只读探查与写操作，不必从命令文本里猜。``script_code`` 是 shell
        中 Python 调用的源码（脚本文件 / heredoc），让审批卡与判定器看得到内容。
        """
        policy = self.path_policy()
        meta = {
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
        if read_targets:
            meta["read_targets"] = [policy.target_evidence(t) for t in read_targets]
        if cwd:
            meta["cwd"] = cwd
        if script_code:
            text = script_code
            if len(text) > 2000:
                text = text[:2000] + f"\n...（共 {len(script_code)} 字符）"
            meta["script_code"] = text
        return meta

    def decision_result(self, verdict, approval: dict, *, admit: bool = True) -> ToolResult | None:
        """把一次非 allow 裁决落成工具结果。

        - 新流程（有 ToolCallContext）统一交给 PermissionRuntime 裁决；
        - 旧路径：deny 且无审批通道 → 硬拒绝；其余无通道 → 拒绝；
          有通道 → 审批/判定占位（Loop 在批后统一分派）

        调用方约定：``verdict.action == "allow"`` 时直接继续执行，不调用本方法。
        """
        runtime, ctx = self._runtime_ctx()
        if ctx is not None:
            return runtime.authorize_after_gate(approval, ctx, admit=admit)
        if not self.has_channel():
            if verdict.action == "deny":
                return ToolResult(denied_rule_text(approval, verdict.rule), error=True)
            return ToolResult(no_channel_text(approval), error=True)
        return self._approval_result(approval)

    # ── 命令 / 脚本 / URL 门 ──────────────────────────────────────

    def command_intent(
        self,
        tool_name: str,
        command: str,
        *,
        targets: list,
        findings: list,
        decision_id: str,
        reason: str = "未命中允许规则，需要权限判定",
        read_targets: list | None = None,
        script_analysis=None,
        admit: bool = True,
    ) -> ToolResult | None:
        """命令执行的三态入口：``None`` 放行，否则返回拒绝或审批占位。

        证据（``targets`` / ``findings`` / ``read_targets``）由各工具按自己的
        词法器提取——那是「解析参数」，不是「判定权限」；判定本身只发生在这里。
        """
        verdict = self.policy().command_verdict(
            tool_name, command, targets, findings, decision_id,
            read_targets=read_targets, script_analysis=script_analysis,
        )
        if verdict.action == "allow":
            return self._admit(admit)
        script_code = str(getattr(script_analysis, "code_display", "") or "")
        approval = self.pending_meta(
            command, decision_id, targets, findings,
            reason=verdict.reason or reason, mode=verdict.action, rule=verdict.rule,
            read_targets=read_targets, cwd=self.cwd, script_code=script_code,
        )
        return self.decision_result(verdict, approval, admit=admit)

    def url_intent(
        self,
        url: str,
        *,
        tool_name: str = "browser",
        kind: str = "browser:navigate",
        deny_label: str = "导航被拒绝",
        admit: bool = True,
    ) -> tuple[bool, ToolResult | None]:
        """URL 访问的三态入口：返回 ``(approved_non_public, 门禁结果)``。

        硬拒绝（scheme 白名单、云元数据端点）没有批准通道；非公网地址走
        规则/会话批准，放行时 ``approved=True`` 由调用方传给 service。
        """
        hard = hard_deny_reason(url)
        if hard:
            return False, ToolResult(f"Error: {deny_label} — {hard}", error=True)
        block_reason = check_navigate_url(url)
        if not block_reason:
            blocked = self._admit(admit)
            if blocked is not None:
                return False, blocked
            return False, None
        did = permission_decision_id(url)
        verdict = self.policy().url_verdict(url, decision_id=did, tool=tool_name)
        if verdict.action == "allow":
            blocked = self._admit(admit)
            if blocked is not None:
                return False, blocked
            return True, None
        approval = self.pending_meta(
            url, did, [], [],
            kind=kind, reason=block_reason, mode=verdict.action, rule=verdict.rule,
        )
        result = self.decision_result(verdict, approval, admit=admit)
        if result is None:
            return True, None
        return False, result

    def approval_intent(
        self,
        *,
        command: str,
        decision_id: str,
        kind: str,
        reason: str,
        summary: str | None = None,
        no_channel_text: str = "当前会话没有可用的审批通道，已拒绝。",
        dynamic_kind: str | None = None,
        scope_key: str = "",
        admit: bool = True,
    ) -> ToolResult | None:
        """「只能本会话批准、无持久规则」类动作的三态入口（邮件发信 / MCP）。

        ``None`` 表示已获会话批准或免审批，可继续；否则返回拒绝或审批占位。
        ``scope_key`` 非空时，用户选「一直允许」会放行该键（本会话内整类动作），
        而不是尝试落盘规则（MCP 等没有规则类型）。
        """
        if not self.policy().config.enabled:
            return self._admit(admit)
        store = self.store
        if store is not None and store.is_approved(decision_id):
            return self._admit(admit)
        if scope_key and store is not None and store.is_approved(scope_key):
            return self._admit(admit)
        if store is None:
            return ToolResult(no_channel_text, error=True)
        approval = self.pending_meta(
            command, decision_id, [], [], kind=kind, reason=reason, mode="ask",
        )
        if summary is not None:
            approval["summary"] = summary
        if dynamic_kind is not None:
            approval["dynamic_kind"] = dynamic_kind
        if scope_key:
            approval["scope_key"] = scope_key
        return self._authorize(approval, admit=admit)

    # ── 青少年门 ──────────────────────────────────────────────────

    def teen_command(self, command: str) -> ToolResult | None:
        """青少年模式：回退类命令硬拒（实现在 core.teen.teen_mode）。"""
        message = guard_tool_command(self.tool, command)
        return ToolResult(message, error=True) if message else None

    def teen_read(self, resolved: str) -> ToolResult | None:
        """青少年模式读侧门（实现在 core.teen.teen_mode）。"""
        message = guard_tool_read(
            resolved, is_inside=lambda p: self.path_policy().is_inside(p)
        )
        return ToolResult(message, error=True) if message else None

    def teen_workflow(self) -> ToolResult | None:
        """青少年模式：工作流增删改与运行需要家长授权（模式关闭时零差异）。"""
        from core.teen.teen_mode import get_teen_mode

        teen = get_teen_mode()
        if (teen.is_enabled()
                and (teen.policy().get("workflows") or "deny") == "deny"
                and not teen.is_unlocked()):
            return ToolResult(
                "Error: 青少年模式已开启：工作流修改与运行需要家长授权", error=True,
            )
        return None


    def teen_web_task(self) -> ToolResult | None:
        """青少年模式：网页任务（web_task 工具）整类需要家长授权。"""
        from core.teen.teen_mode import get_teen_mode

        teen = get_teen_mode()
        if (teen.is_enabled()
                and (teen.policy().get("web_tasks") or "deny") == "deny"
                and not teen.is_unlocked()):
            return ToolResult(
                "Error: 青少年模式已开启：网页任务需要家长授权", error=True,
            )
        return None


class FenceRejected(PathDenied):
    """fence 在 fs 原语内复核失败时抛出，携带原始 ``ToolResult``（文案零变化）。"""

    def __init__(self, resolved: str, result: ToolResult) -> None:
        super().__init__(resolved, result.output)
        self.result = result


class PathFence:
    """把 ``ToolGate`` 的结论包成「入口三态 + 原语复核」两层（T5.2）。

    - ``read_intent`` / ``write_intent``：**入口裁决**，返回
      ``(resolved, ToolResult | None)``，与 ``ToolGate`` 同名方法逐字同结论。
      工具用它一次性定下输入/输出路径，占位（ask）与拒绝（deny）当场返回。
    - ``__call__``：传给 fs 原语，写/读前**复核**同一结论。只有入口放行的路径
      才会走到这里（占位与拒绝已在入口返回），因此只会重复一次规则匹配。

    两者共用 ``ToolGate``，不存在第二套判定逻辑。
    """

    def __init__(
        self,
        gate: ToolGate,
        *,
        action: str = "write",
        read: bool = False,
        defer_admission: bool = False,
    ) -> None:
        self._gate = gate
        self._mode = "read" if read else "write"
        self._action = action
        # 多门工具：所有前置门都通过后再由工具显式 enter_admission() 取准入
        self._admit = not defer_admission

    @property
    def gate(self) -> ToolGate:
        return self._gate

    @staticmethod
    def _memo_record(mode: str, resolved: str) -> None:
        if not resolved:
            return
        from core.tools.call_context import current_tool_call

        ctx = current_tool_call()
        remember = getattr(ctx, "remember_path", None)
        if callable(remember):
            remember(mode, resolved)

    @staticmethod
    def _memo_hit(mode: str, resolved: str) -> bool:
        if not resolved:
            return False
        from core.tools.call_context import current_tool_call

        ctx = current_tool_call()
        check = getattr(ctx, "is_path_authorized", None)
        return bool(check(mode, resolved)) if callable(check) else False

    def read_intent(self, raw: str) -> tuple[str, ToolResult | None]:
        resolved, result = self._gate.read_intent(raw, admit=self._admit)
        if result is None:
            self._memo_record("read", resolved)
        return resolved, result

    def write_intent(
        self, raw: str, action: str, *, resolved: str | None = None
    ) -> tuple[str, ToolResult | None]:
        target, result = self._gate.write_intent(
            raw, action, resolved=resolved, admit=self._admit,
        )
        if result is not None:
            return target, result
        # 工作流定义保护与路径权限同属「写侧规则」，在这里一次判完。
        from core.workflows.guards import workflow_definition_violation

        message = workflow_definition_violation(self._gate.cwd, target)
        if message:
            return target, ToolResult(message, error=True)
        self._memo_record("write", target)
        return target, None

    def enter_admission(self) -> ToolResult | None:
        """多门工具在所有前置门通过后显式取得准入（幂等）。"""
        return self._gate.enter_admission()

    def __call__(self, resolved: str) -> None:
        """fs 原语复核：放行返回 None，拦截抛 ``FenceRejected``。

        入口已授权过的路径走调用内 memo 直接放行；仅当真实路径在授权后
        发生变化（符号链接 / 父目录替换）时对真实路径重新过门（防 TOCTOU）。
        """
        mode = self._mode
        if self._memo_hit(mode, resolved):
            real = os.path.realpath(resolved)
            if real == resolved or self._memo_hit(mode, real):
                return None
            if mode == "read":
                _, result = self._gate.read_intent(real, admit=False)
            else:
                _, result = self._gate.write_intent(
                    real, self._action, resolved=real, admit=False,
                )
            if result is not None:
                raise FenceRejected(resolved, result)
            self._memo_record(mode, real)
            return None
        if mode == "read":
            _, result = self._gate.read_intent(resolved, admit=False)
        else:
            _, result = self._gate.write_intent(
                resolved, self._action, resolved=resolved, admit=False,
            )
        if result is not None:
            raise FenceRejected(resolved, result)
