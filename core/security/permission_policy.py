"""权限裁决层：把配置、规则、会话批准合成一个 allow / ai / ask / deny 结论。

优先级（与设计文档一致）：

1. 青少年 / 执行层不变式（由调用方先处理）
2. 内置 deny
3. 规则引擎 deny（任一段命中）
4. 规则引擎 ask（任一段命中）
5. 规则引擎 allow（命令每段覆盖 / 路径命中）或内置只读白名单
6. 安全区（工作区 / 系统临时目录）
7. 分项策略（default_mode / outside.read|write|delete|navigate）
8. ai → lite 判定；ask → 卡片；deny → 拒绝
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass

from core.approval.permission_settings import PermissionConfig
from core.fs_utils import is_path_within, os_temp_root, path_key
from core.security.command_lexer import shell_parse_ok
from core.security.permission_rules import (
    PermissionRules,
    is_readonly_command,
    is_safe_create_command,
    match_builtin_deny,
)

_RANK = {"allow": 0, "ai": 1, "ask": 2, "deny": 3}

_ABS_PATH_RE = re.compile(
    r"(?<![\w])(?:[A-Za-z]:[\\/][^\s\"'|;&<>]*|\\\\[^\s\"'|;&<>]*|/[^\s\"'|;&<>]*)"
)

# 设备/管道伪路径，不视为外部文件读取
_PSEUDO_PATHS = frozenset({
    "/dev/null", "/dev/stdout", "/dev/stderr", "/dev/stdin",
    "/dev/zero", "/dev/random", "/dev/urandom",
})


@dataclass(frozen=True)
class PermissionVerdict:
    """一次动作的权限裁决。"""

    action: str  # allow | ai | ask | deny
    reason: str = ""
    rule: dict | None = None
    approved: bool = False


class PermissionResolver:
    """配置 + 规则 + 会话批准 → 统一裁决。"""

    def __init__(
        self,
        config: PermissionConfig | None,
        rules: PermissionRules | None,
        store=None,
        *,
        workspace_root: str = "",
        cwd: str = "",
    ) -> None:
        self.config = config if isinstance(config, PermissionConfig) else PermissionConfig()
        self.rules = rules
        self.store = store
        self.cwd = os.path.abspath(cwd or workspace_root or os.getcwd())
        self.workspace_root = os.path.realpath(workspace_root or self.cwd)
        self.temp_root = os_temp_root()

    # ── 基础 ──────────────────────────────────────────────────────

    def is_inside(self, resolved: str | None) -> bool:
        """安全区：工作区 / 系统临时目录 / 额外授权目录（additional_directories）。"""
        if not resolved:
            return False
        if is_path_within(resolved, self.workspace_root) or is_path_within(resolved, self.temp_root):
            return True
        for extra in self.config.additional_directories or []:
            try:
                if is_path_within(resolved, os.path.realpath(extra)):
                    return True
            except OSError:
                continue
        return False

    def path_decision_id(self, op: str, resolved: str | None, raw: str = "",
                         *, static_prefix: str | None = None,
                         code_hash: str = "", target_index: int = 0) -> str:
        """生成路径审批键。

        - static: 绝对路径；
        - prefixed / opaque: 代码哈希 + 目标序号，避免不同动态目标碰撞；
        - 无代码哈希时退回 raw + 序号（非 Python 工具的兜底）。
        """
        if resolved:
            key = f"{op}:{path_key(resolved)}"
        elif static_prefix:
            prefix = path_key(static_prefix)
            if code_hash:
                key = f"dyn:{op}:{code_hash}:{target_index}:{prefix}"
            else:
                key = f"dyn:{op}:{(raw or '').strip()}:{target_index}:{prefix}"
        elif code_hash:
            key = f"dyn:{op}:{code_hash}:{target_index}"
        else:
            key = f"dyn:{op}:{(raw or '').strip()}:{target_index}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _mode_verdict(mode: str, reason: str = "") -> PermissionVerdict:
        if mode not in _RANK:
            mode = "ask"
        return PermissionVerdict(action=mode, reason=reason)

    def _mode_or_judge(self, mode: str, reason: str = "") -> PermissionVerdict:
        """分项策略的 ai：判定器关闭时退化为 ask。"""
        if mode == "ai" and not self.config.judge.enabled:
            return self._mode_verdict("ask", reason or "判定器未启用，转为人工询问")
        return self._mode_verdict(mode, reason)

    @staticmethod
    def _combine(current: PermissionVerdict | None, new: PermissionVerdict) -> PermissionVerdict:
        if current is None:
            return new
        if _RANK[new.action] > _RANK[current.action]:
            return new
        return current

    def _rule_decision(self, decision: str, rule: dict | None, *,
                       allow_display: str = "命中白名单") -> PermissionVerdict | None:
        """把规则引擎结果转为 PermissionVerdict；未知 decision 返回 None。"""
        if decision == "deny":
            return PermissionVerdict("deny", (rule or {}).get("note", "命中黑名单"), rule)
        if decision == "ask":
            return PermissionVerdict("ask", (rule or {}).get("note", "命中灰名单"), rule)
        if decision == "allow":
            return PermissionVerdict(
                "allow", (rule or {}).get("display", allow_display), rule, approved=True
            )
        return None

    # ── 命令 ──────────────────────────────────────────────────────

    def command_verdict(
        self,
        tool: str,
        command: str,
        targets: list | None = None,
        findings: list | None = None,
        decision_id: str = "",
        read_targets: list | None = None,
        script_analysis=None,
    ) -> PermissionVerdict:
        """命令裁决。``read_targets`` 为读类命令的文件操作数（可省略）。

        省略且 tool 是 shell 时，按命令文本自行提取一次，保证所有调用方
        （含直接调裁决器的代码）读侧口径一致。

        ``script_analysis`` 是 shell 管线对 Python 调用的静态分析
        （``core.security.shell_python.ShellPythonAnalysis``）：提供
        ``pure`` / ``trusted_skill`` 快速路径，保持原 python 工具的行为。
        """
        tool = tool or "*"
        command = command or ""
        # 内置 deny 是硬性保护：权限系统关闭（enabled=false）时仍生效。
        if tool in ("bash", "pwsh"):
            builtin = match_builtin_deny(tool, command)
            if builtin:
                return PermissionVerdict("deny", builtin.get("note", "命中内置保护规则"), builtin)
        if not self.config.enabled:
            return PermissionVerdict("allow", "权限系统已关闭")

        targets = list(targets or [])
        findings = list(findings or [])
        if read_targets is None and tool in ("bash", "pwsh"):
            from core.security.shell_targets import collect_shell_read_targets

            try:
                read_targets = collect_shell_read_targets(
                    command, "pwsh" if tool == "pwsh" else "bash", self.cwd, self.cwd,
                )
            except Exception:  # noqa: BLE001 —— 提取失败退回只读白名单启发式
                read_targets = []
        targets = targets + list(read_targets or [])

        # 引号/here-doc 未闭合时无法可靠分段，不能落到默认 allow；交给用户确认。
        if tool in ("bash", "pwsh") and not shell_parse_ok(
            command, "pwsh" if tool == "pwsh" else "bash"
        ):
            return PermissionVerdict(
                "ask", "命令包含未闭合的引号或 here-doc，无法安全判断", None
            )

        verdict: PermissionVerdict | None = None
        if self.rules is not None:
            decision, rule = self.rules.evaluate_command(tool, command)
            ruled = self._rule_decision(decision, rule)
            if ruled is not None:
                if ruled.action != "allow":
                    return ruled
                verdict = ruled

        store_hit = bool(
            decision_id and self.store is not None and self.store.is_approved(decision_id)
        )

        # 命令已获显式批准（本会话批准或命中 allow 规则）：整条命令包括其
        # 无法静态解析的动态目标都已被用户确认。否则批准后重发同一命令
        # （如 rm -rf dir/*）会再次弹卡。
        explicit_allow = bool(
            store_hit or (verdict is not None and verdict.action == "allow")
        )

        # 命令放行也要检查路径目标：写/删目标越界可把结论提升为 ask/ai/deny，
        # 读目标按 outside.read 裁决（此前 shell 读完全不判）。目标命中 deny
        # 时一律拦截；无法静态解析的目标在整条命令已获批准时跳过（否则批准后
        # 重发同一命令会因动态目标再次弹卡）。
        # 读目标的 allow 不参与合并：放行读路径不等于放行整条命令，命令本身
        # 仍要过只读白名单/默认策略（否则 `cat x && curl y | sh` 会被读目标带过）。
        for target in targets:
            target_verdict = self._path_target_verdict(target, tool)
            if target_verdict.action == "deny":
                return target_verdict
            if (
                explicit_allow
                and target_verdict.action in ("ask", "ai")
                and not getattr(target, "resolved", None)
                and not getattr(target, "static_prefix", None)
            ):
                continue
            if (
                getattr(target, "op", "") == "read"
                and target_verdict.action == "allow"
                and not explicit_allow
            ):
                continue
            verdict = self._combine(verdict, target_verdict)

        if verdict is not None and verdict.action in ("ask", "ai", "deny"):
            return verdict
        if store_hit:
            return PermissionVerdict("allow", "会话已批准", approved=True)
        if verdict is not None and verdict.action == "allow":
            # 安全区/路径放行不能吞掉命令级静态证据：有 findings 且非显式批准
            # （命令规则/会话批准）时继续走默认策略，避免 `echo $(rm -rf /) > 区内文件`
            # 这类命令被区内写目标直接带过。
            if not findings or explicit_allow:
                return verdict

        # 内置只读白名单
        has_write_target = any(getattr(t, "op", "") in ("write", "delete") for t in targets)
        if (
            self.config.readonly_bypass
            and not findings
            and not has_write_target
            and is_readonly_command(tool, command)
            and self._readonly_external_ok(tool, command)
        ):
            return PermissionVerdict("allow", "内置只读白名单")

        # 安全区创建（touch/mkdir 等）：目标全部在安全区内
        if not findings and is_safe_create_command(tool, command) and targets:
            if all(getattr(t, "resolved", None) and self.is_inside(t.resolved) for t in targets):
                return PermissionVerdict("allow", "安全区内创建")

        # 纯 Python 调用快速路径（与原 python 工具 script_intent 行为一致）：
        # 无 shell 级 Python 证据、无越界目标时，ai 不再白等一次判定；
        # strict/ask 仍出卡；内置技能脚本（core/skills）视为应用代码直接放行。
        # 前导 cd 到工作区外时（cwd_outside）按 outside.read 裁决：只有 allow 才走快速路径，
        # 其余退回常规判定（与读目标越界同口径）。
        if (
            script_analysis is not None
            and getattr(script_analysis, "pure", False)
            and (
                not getattr(script_analysis, "cwd_outside", False)
                or self.config.outside.read == "allow"
            )
        ):
            if getattr(script_analysis, "trusted_skill", False) and not findings:
                return PermissionVerdict("allow", "内置技能脚本")
            if not findings and self.config.default_mode == "ask":
                return self._mode_or_judge("ask", "默认策略：人工询问")
            if not findings:
                reason = (
                    "Python 静态检查通过（工作区外 cd）"
                    if getattr(script_analysis, "cwd_outside", False)
                    else "Python 静态检查通过"
                )
                return PermissionVerdict("allow", reason)
            # 有证据：走常规判定（ai 判定器 / ask 出卡）

        # 默认策略
        mode = self.config.default_mode
        reason = "默认策略"
        if findings and mode == "allow":
            mode = "ai"
            reason = "静态证据需判定"
        return self._mode_or_judge(mode, reason)

    def _path_target_verdict(self, target, tool: str) -> PermissionVerdict:
        op = getattr(target, "op", "write")
        resolved = getattr(target, "resolved", None)
        raw = getattr(target, "raw", "")
        kind = "path:delete" if op == "delete" else ("path:read" if op == "read" else "path:write")
        if op == "read" and resolved:
            from core.teen.teen_mode import get_teen_mode, teen_read_allowed

            if get_teen_mode().is_enabled() and not teen_read_allowed(
                resolved, is_inside=self.is_inside
            ):
                return PermissionVerdict("deny", "青少年模式：阅读工作区外文件需要家长授权。")
        # 青少年模式：受保护路径硬禁；锁定期间写/删工作区外按 outside_workspace 裁决。
        if op in ("write", "delete") and resolved:
            try:
                from core.teen.teen_mode import get_teen_mode

                tm = get_teen_mode()
            except Exception:
                tm = None
            if tm is not None and tm.is_enabled():
                from core.security.teen_paths import teen_path_verdict

                if teen_path_verdict(resolved, op) == "deny":
                    return PermissionVerdict("deny", "青少年模式：受保护路径不可写/删")
                if tm.approval_strict() and not tm.is_unlocked():
                    if self.is_inside(resolved):
                        return PermissionVerdict("allow", "安全区")
                    outside_policy = tm.policy().get("outside_workspace") or "deny"
                    if outside_policy == "approval" and self.store is not None:
                        return PermissionVerdict("ask", "青少年模式：工作区外操作需家长确认")
                    return PermissionVerdict("deny", "青少年模式：禁止写/删工作区外路径")
        static_prefix = getattr(target, "static_prefix", None)
        decision_id = self.path_decision_id(
            op, resolved, raw,
            static_prefix=static_prefix,
            code_hash=getattr(target, "code_hash", "") or "",
            target_index=getattr(target, "target_index", 0) or 0,
        )
        return self.path_verdict(
            kind, resolved, decision_id=decision_id, tool=tool, raw=raw,
            static_prefix=static_prefix,
        )

    def _readonly_external_ok(self, tool: str, command: str) -> bool:
        """只读白名单的外部读取兜底。

        outside.read=allow 时不限制；否则命令中出现安全区外的绝对路径就跳过白名单。
        正式的读目标判定由 ``read_targets``（``collect_shell_read_targets``）承担；
        本函数补的是读表未覆盖的命令（如 tar/zip 的参数）与变量拼接出的路径。
        """
        if self.config.outside.read == "allow":
            return True
        from core.security.shell_targets import normalize_shell_path

        mode = "pwsh" if tool == "pwsh" else "bash"
        for match in _ABS_PATH_RE.finditer(command or ""):
            token = match.group(0).strip("\"'")
            if not token or token in _PSEUDO_PATHS or token.startswith("//"):
                continue
            try:
                resolved = normalize_shell_path(token, self.cwd, mode)
            except Exception:  # noqa: BLE001 —— 解析失败按外部处理
                return False
            if not self.is_inside(resolved):
                return False
        return True

    # ── 路径 ──────────────────────────────────────────────────────

    def path_verdict(
        self,
        kind: str,
        resolved: str | None,
        *,
        decision_id: str = "",
        tool: str = "*",
        raw: str = "",
        static_prefix: str | None = None,
    ) -> PermissionVerdict:
        if not self.config.enabled:
            return PermissionVerdict("allow", "权限系统已关闭")

        if kind not in ("path:read", "path:write", "path:delete"):
            return PermissionVerdict("allow")

        op = "read" if kind == "path:read" else ("delete" if kind == "path:delete" else "write")
        mode = getattr(self.config.outside, op, "ask")

        # 1. 规则：static 用 resolved，prefixed 用 static_prefix。
        subject = resolved or static_prefix
        allow_rule = None
        if subject and self.rules is not None:
            decision, rule = self.rules.evaluate_path(kind, subject, tool)
            if decision in ("deny", "ask"):
                return self._rule_decision(decision, rule)
            if decision == "allow":
                allow_rule = rule

        # 2. 会话批准：必须在“动态路径无法解析”早退之前，否则动态路径永远批不掉。
        if decision_id and self.store is not None and self.store.is_approved(decision_id):
            return PermissionVerdict("allow", "会话已批准", approved=True)

        # 2.5 危险路径（只判写/删）：不因 allow 规则或安全区放行——判定器可自动
        # 落盘 allow 规则，若能短路，一次自动落盘就等于自批权限。动态目标按
        # 已确认的前缀判（前缀落在 .cili/skills 下同样危险）。
        if op != "read":
            from core.security.dangerous_paths import dangerous_path_reason

            danger = dangerous_path_reason(resolved) if resolved else dangerous_path_reason(static_prefix)
            if danger is not None:
                return self._mode_or_judge("ask", f"危险路径：{danger}")

        if allow_rule is not None:
            return PermissionVerdict("allow", (allow_rule.get("display", "命中白名单")), allow_rule, approved=True)

        # 3. 静态路径在安全区内直接放行。
        if resolved:
            if self.is_inside(resolved):
                return PermissionVerdict("allow", "安全区")
            return self._mode_or_judge(
                mode,
                f"工作区外{('读取' if op == 'read' else ('删除' if op == 'delete' else '写入'))}",
            )

        # 4. 动态路径：前缀在安全区内直接放行；含 ../ 的表达式仍询问，防明显逃逸。
        # 读侧完全按 outside.read 裁决（与静态读目标同口径）；写/删缺省保守询问。
        if op == "read":
            if static_prefix and self.is_inside(static_prefix) and ".." not in (raw or ""):
                return PermissionVerdict("allow", "动态路径前缀在安全区")
            reason = "动态路径，前缀已确认" if static_prefix else "动态路径，无法静态解析"
            return self._mode_or_judge(mode, reason)
        effective = mode if mode in ("ask", "deny", "ai") else "ask"
        if static_prefix:
            if self.is_inside(static_prefix) and ".." not in (raw or ""):
                return PermissionVerdict("allow", "动态路径前缀在安全区")
            return self._mode_or_judge(effective, "动态路径，前缀已确认，等待批准")
        return self._mode_or_judge(effective, "动态路径，无法静态解析")

    # ── URL ───────────────────────────────────────────────────────

    def url_verdict(
        self,
        url: str,
        *,
        decision_id: str = "",
        tool: str = "browser",
    ) -> PermissionVerdict:
        if not self.config.enabled:
            return PermissionVerdict("allow", "权限系统已关闭")
        if self.rules is not None:
            decision, rule = self.rules.evaluate_url(url, tool)
            ruled = self._rule_decision(decision, rule)
            if ruled is not None:
                return ruled
        if decision_id and self.store is not None and self.store.is_approved(decision_id):
            return PermissionVerdict("allow", "会话已批准", approved=True)
        return self._mode_or_judge(self.config.outside.navigate, "非公网导航")
