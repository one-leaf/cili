"""Shared base for shell command tools (bash / pwsh).

The two tools share dispatch, permission pipeline, timeout handling and background
management. Subclasses only provide shell-specific path normalization, cwd prefixing
and execution hooks.
"""

from __future__ import annotations

import os
import re
from typing import Any

from core.fs_utils import is_path_within
from core.security.command_lexer import extract_substitutions, strip_heredoc_bodies
from core.security.path_target import OP_WRITE, PathTarget
from core.security.permission_rules import is_readonly_command
from core.security.shell_targets import (
    collect_shell_read_targets,
    collect_shell_targets,
    find_relative_escapes,
)
from core.tools.background import BackgroundMixin
from core.tools.base import Tool
from core.tools.permission import (
    permission_decision_id,
    relative_escape_text,
)
from core.tools.result import ToolResult
from core.tools.shell import ShellMixin, _strip_shell_strings

# bash / pwsh 共用的静态证据模式（避免两份表逐渐漂移）
COMMON_DESTRUCTIVE_PATTERNS = [
    (re.compile(r"\bformat\s+[a-zA-Z]:", re.I), "system-destructive", "format (disk format)"),
    (re.compile(r"\bshutdown\b", re.I), "system-destructive", "shutdown"),
    (re.compile(r"\breboot\b", re.I), "system-destructive", "reboot"),
    (re.compile(r"(?<![a-zA-Z0-9_-])(?:cmd|wsl)(?:\.exe)?(?![a-zA-Z0-9_-])", re.I),
     "cross-tool-isolation", "cmd/WSL invocation (cross-tool isolation)"),
    # 管道直接进解释器：载荷是另一侧的文本，静态扫描看不到（默认策略放宽后必须留意）
    (re.compile(r"\|\s*(?:sh|bash|zsh|fish|python[0-9.]*)\b", re.I),
     "code-from-string", "piped into interpreter (load not statically visible)"),
]


class ShellToolBase(ShellMixin, BackgroundMixin, Tool):
    """Common implementation for bash/pwsh command tools."""

    shell_kind = "bash"
    _FINDING_PATTERNS: list = []
    _action_label = "shell command"
    _command_param_desc = (
        "The shell command to execute (action='run'). Do NOT include 'timeout' in the command "
        "— use the timeout parameter instead."
    )
    _working_dir_desc = "Override the working directory for this command. Defaults to the agent's cwd."

    DEFAULT_TIMEOUT = 120
    MAX_TIMEOUT = 600

    def __init__(self, cwd: str = ".", workspace_uuid: str = "", session=None,
                 permission_store=None, permission_rules=None, permission_policy=None,
                 **kwargs):
        super().__init__(
            cwd, workspace_uuid, session,
            permission_store=permission_store, permission_rules=permission_rules,
            permission_policy=permission_policy,
            **kwargs,
        )
        self.description = self._build_description()

    def _build_description(self) -> str:
        raise NotImplementedError

    @property
    def parameters(self) -> dict[str, Any]:
        """Dynamic parameters schema shared by bash/pwsh."""
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["run", "read", "kill", "write_stdin", "list"],
                    "description": (
                        "Operation to perform. Defaults to 'run' if omitted. "
                        f"'run': execute a {self._action_label}. "
                        "'read': read background task output (requires task_id). "
                        "'kill': terminate a background task (requires task_id). "
                        "'write_stdin': send input to a background task (requires task_id + text). "
                        "'list': list all background tasks."
                    ),
                },
                "command": {
                    "type": "string",
                    "description": self._command_param_desc,
                },
                "description": {
                    "type": "string",
                    "description": (
                        "action='run' only. Optional short description of what the command does, shown as "
                        "the tool card title in the UI. Write it in Chinese (zh-CN), concise (about 5-15 "
                        "characters), describing the action in plain words (e.g. '运行测试套件'); do not "
                        "echo the command itself."
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "description": "Timeout in seconds (default: 120, max: 600). Set this as a SEPARATE parameter, do not embed in command.",
                },
                "working_dir": {
                    "type": "string",
                    "description": self._working_dir_desc,
                },
                "run_in_background": {
                    "type": "boolean",
                    "description": (
                        "action='run' only. If true, run the command in background and return immediately "
                        "with a task_id. When it finishes you are notified automatically with the output tail and "
                        "exit code — do not poll with sleep or repeated read calls."
                    ),
                },
                "task_id": {
                    "type": "string",
                    "description": (
                        "Background task ID (e.g. 'bg-1'). Required for action='read'/'kill'/'write_stdin'."
                    ),
                },
                "text": {
                    "type": "string",
                    "description": "Text to send to stdin. Required for action='write_stdin' (e.g. 'y\\n').",
                },
            },
            "required": [],  # All parameters are optional; execute() validates
        }

    def _resolve_working_dir(self, working_dir: str) -> str:
        raise NotImplementedError

    def _apply_cwd_prefix(self, command: str, initial_dir: str) -> str:
        raise NotImplementedError

    def _run_foreground(self, command: str, timeout: int) -> ToolResult:
        raise NotImplementedError

    def _run_background(self, command: str) -> ToolResult:
        raise NotImplementedError

    @classmethod
    def collect_command_findings(cls, command: str) -> list[dict]:
        """静态证据提取（原 deny/ask 黑名单转为判定证据，设计 §3.3.2）。

        返回全部命中项（不截断首个）：id 对应 constraints 条目，evidence 为人读描述。
        String literals are stripped first so that string data does not trigger
        findings; subexpressions that execute as code are preserved.
        """
        code = _strip_shell_strings(command, cls.shell_kind)
        findings: list[dict] = []
        for pattern, constraint_id, label in cls._FINDING_PATTERNS:
            if pattern.search(code):
                findings.append({"id": constraint_id, "evidence": label})
        return findings

    def _collect_substitution_evidence(self, command: str, initial_dir: str,
                                       _depth: int = 0, _seen: set | None = None):
        """命令替换（``$(...)`` / 反引号）内部也是可执行命令：递归提取证据。"""
        if _depth >= 8:
            return [], [], []
        from core.security.shell_python import analyze_shell_python

        mode = self.shell_kind
        seen = _seen if _seen is not None else set()
        targets: list[PathTarget] = []
        read_targets: list[PathTarget] = []
        findings: list[dict] = []
        for sub in extract_substitutions(command, mode):
            if not sub.strip():
                continue
            sub_py = analyze_shell_python(sub, mode, self.cwd, initial_dir)
            scan = strip_heredoc_bodies(sub_py.sanitized_command or sub, mode)
            targets.extend(collect_shell_targets(
                scan, mode, cwd=self.cwd, initial_dir=initial_dir))
            targets.extend(sub_py.targets)
            read_targets.extend(collect_shell_read_targets(
                scan, mode, cwd=self.cwd, initial_dir=initial_dir))
            read_targets.extend(sub_py.read_targets)
            for finding in self.collect_command_findings(scan) + list(sub_py.findings):
                key = (finding.get("id"), finding.get("evidence"))
                if key not in seen:
                    seen.add(key)
                    findings.append(finding)
            t2, r2, f2 = self._collect_substitution_evidence(
                sub, initial_dir, _depth + 1, seen)
            targets.extend(t2)
            read_targets.extend(r2)
            findings.extend(f2)
        return targets, read_targets, findings

    def execute(
        self,
        action: str | None = None,
        command: str | None = None,
        timeout: int | None = None,
        working_dir: str | None = None,
        run_in_background: bool | None = None,
        task_id: str | None = None,
        text: str | None = None,
        description: str | None = None,
    ) -> ToolResult:
        """Execute a shell command or manage background tasks."""
        effective_action = action or "run"

        if effective_action != "run":
            blocked = self._gate().enter_admission()
            if blocked is not None:
                return blocked

        bg_result = self._dispatch_background_action(effective_action, task_id, text)
        if bg_result is not None:
            return bg_result

        if not command:
            return ToolResult("Error: command is required", error=True)

        # 青少年模式：回退类命令硬拒（开启且未解锁时）
        teen_block = self._gate().teen_command(command)
        if teen_block is not None:
            return teen_block

        initial_dir = self.cwd
        working_targets: list[PathTarget] = []
        did = permission_decision_id(command)

        # Apply working_dir override：目标折叠进统一权限占位（一次授权覆盖命令+越界目录）
        if working_dir:
            resolved = self._resolve_working_dir(working_dir)
            if not os.path.isdir(resolved):
                return ToolResult(f"Error: working_dir does not exist: {resolved}", error=True)
            initial_dir = resolved
            working_targets = [PathTarget(OP_WRITE, working_dir, "working_dir", resolved=resolved)]

        from core.security.shell_python import analyze_shell_python

        py = analyze_shell_python(command, self.shell_kind, self.cwd, initial_dir)
        scan_command = strip_heredoc_bodies(py.sanitized_command or command, self.shell_kind)

        # 与旧 python 工具 read fence 对齐：脚本路径用相对 `..` 跳出工作区时硬拒。
        root = os.path.realpath(self.cwd)
        for inv in py.invocations:
            raw_script = inv.script_raw
            resolved_script = inv.script_path
            if not raw_script or not resolved_script or os.path.isabs(raw_script):
                continue
            if ".." not in raw_script.replace("\\", "/").split("/"):
                continue
            if not is_path_within(resolved_script, root):
                return ToolResult(relative_escape_text([raw_script]), error=True)

        if is_readonly_command(self.name, scan_command):
            escapes = find_relative_escapes(
                scan_command, self.shell_kind, cwd=self.cwd, initial_dir=initial_dir)
            if escapes:
                return ToolResult(relative_escape_text(escapes), error=True)

        targets = collect_shell_targets(
            scan_command, self.shell_kind, cwd=self.cwd, initial_dir=initial_dir,
        ) + working_targets + list(py.targets)
        read_targets = collect_shell_read_targets(
            scan_command, self.shell_kind, cwd=self.cwd, initial_dir=initial_dir,
        ) + list(py.read_targets)
        findings = self.collect_command_findings(scan_command) + list(py.findings)
        sub_targets, sub_reads, sub_findings = self._collect_substitution_evidence(
            command, initial_dir,
        )
        targets += sub_targets
        read_targets += sub_reads
        seen_findings: set = set()
        merged_findings: list[dict] = []
        for finding in findings + sub_findings:
            key = (finding.get("id"), finding.get("evidence"))
            if key in seen_findings:
                continue
            seen_findings.add(key)
            merged_findings.append(finding)
        findings = merged_findings
        gate = self._gate().command_intent(
            self.name, command, targets=targets, findings=findings, decision_id=did,
            read_targets=read_targets, script_analysis=py,
        )
        if gate:
            return gate

        if working_dir:
            command = self._apply_cwd_prefix(command, initial_dir)

        timeout = timeout if timeout is not None else self.DEFAULT_TIMEOUT
        timeout = min(timeout, self.MAX_TIMEOUT)
        if timeout <= 0:
            return ToolResult("Error: timeout must be a positive integer", error=True)

        if run_in_background:
            return self._run_background(command)
        return self._run_foreground(command, timeout)
