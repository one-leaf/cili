# -*- coding: utf-8 -*-
"""here-doc 正文隔离与命令替换递归证据测试。

- heredoc 正文不是 shell 代码：引号定界是纯数据，未引号定界只有命令替换会
  执行；shell 级 findings/目标扫描必须先剥掉正文，避免代码/文档文本误报；
- 命令替换（$(...) / 反引号）内是可执行命令：递归提取写/删目标、读目标与
  静态证据；单引号内是字面量，$((...)) 算术不算命令替换；
- 裁决：安全区写目标 allow 不能吞掉命令级 findings，只有显式批准才整条放行。
"""

from __future__ import annotations

from core.approval.permission_settings import PermissionConfig
from core.security.command_lexer import extract_substitutions, strip_heredoc_bodies
from core.security.path_target import OP_WRITE, PathTarget
from core.security.permission_policy import PermissionResolver
from core.tools.bash import BashTool
from core.tools.permission import META_KEY, PermissionStore, permission_decision_id
from core.tools.pwsh import PwshTool
from core.tools.result import Await, ToolResult

# ─── 词法辅助 ────────────────────────────────────────────────────


class TestLexerHelpers:
    def test_strip_heredoc_quoted_body(self):
        cmd = "cat > a.js <<'EOF'\nconst a = 1;\nshutdown();\nEOF\necho hi"
        stripped = strip_heredoc_bodies(cmd, "bash")
        assert "shutdown()" not in stripped
        assert "cat > a.js <<'EOF'" in stripped
        assert stripped.endswith("EOF\necho hi")

    def test_strip_heredoc_unquoted_and_tabs(self):
        cmd = "cat <<A <<-B\nbodyA\nA\n\tbodyB\n\tB\n"
        stripped = strip_heredoc_bodies(cmd, "bash")
        assert "bodyA" not in stripped
        assert "bodyB" not in stripped
        assert stripped.startswith("cat <<A <<-B")
        assert "A\n" in stripped and "\tB\n" in stripped

    def test_strip_heredoc_strip_tabs_exact_span(self):
        cmd = "cat <<-A\n\tbody\n\tA\necho hi"
        assert strip_heredoc_bodies(cmd, "bash") == "cat <<-A\n\tA\necho hi"

    def test_strip_heredoc_pwsh_noop(self):
        cmd = "cat <<EOF\nbody\nEOF"
        assert strip_heredoc_bodies(cmd, "pwsh") == cmd

    def test_extract_substitutions_variants(self):
        assert extract_substitutions("echo $(rm -rf /x)") == ["rm -rf /x"]
        assert extract_substitutions('echo "$(rm -rf /x)"') == ["rm -rf /x"]
        assert extract_substitutions("echo $(echo $(rm -rf /x))") == ["echo $(rm -rf /x)"]
        assert extract_substitutions("echo `rm -rf /x`") == ["rm -rf /x"]
        # 单引号内是字面量；$((...)) 是算术展开；注释不执行
        assert extract_substitutions("echo '$(rm -rf /x)'") == []
        assert extract_substitutions("echo \\$(rm -rf /x)") == []
        assert extract_substitutions("echo $((1 + 2))") == []
        assert extract_substitutions("echo hi # $(rm -rf /x)") == []
        assert extract_substitutions("echo a$(x) # $(y)") == ["x"]

    def test_extract_substitutions_heredoc_quoting(self):
        assert extract_substitutions("cat <<'EOF'\n$(rm -rf /x)\nEOF") == []
        assert extract_substitutions("cat <<EOF\n$(rm -rf /x)\nEOF") == ["rm -rf /x"]
        # 未引号定界正文里的单引号只是普通字符，不抑制展开
        assert extract_substitutions("cat <<EOF\n'$(rm -rf /x)'\nEOF") == ["rm -rf /x"]

    def test_empty_heredoc_body_no_hang(self):
        # 空正文（定界符紧接在下一行）不能卡死提取
        assert extract_substitutions("cat <<'EOF'\nEOF\n") == []
        assert strip_heredoc_bodies("cat <<'EOF'\nEOF\n", "bash") == "cat <<'EOF'\nEOF\n"

    def test_extract_substitutions_pwsh(self):
        assert extract_substitutions(
            "Write-Output $(Remove-Item x)", "pwsh") == ["Remove-Item x"]
        assert extract_substitutions("Write-Output '@(Remove-Item x)'", "pwsh") == []


# ─── 裁决：findings 不被安全区放行吞掉 ────────────────────────────


class TestFindingsNotSwallowed:
    def _policy(self, tmp_path, cfg=None, store=None):
        return PermissionResolver(
            PermissionConfig.from_dict(cfg or {}), None, store,
            workspace_root=str(tmp_path), cwd=str(tmp_path),
        )

    def test_safe_zone_write_without_findings_allows(self, tmp_path):
        target = PathTarget(OP_WRITE, "a.js", resolved=str(tmp_path / "a.js"))
        verdict = self._policy(tmp_path).command_verdict(
            "bash", "echo x > a.js", targets=[target], findings=[],
        )
        assert verdict.action == "allow"

    def test_safe_zone_write_with_findings_goes_to_judge(self, tmp_path):
        target = PathTarget(OP_WRITE, "a.js", resolved=str(tmp_path / "a.js"))
        findings = [{"id": "system-destructive", "evidence": "reboot"}]
        policy = self._policy(tmp_path)
        verdict = policy.command_verdict(
            "bash", "echo $(reboot) > a.js", targets=[target], findings=findings,
        )
        assert verdict.action == "ai"
        ask_policy = self._policy(tmp_path, {"default_mode": "ask"})
        verdict = ask_policy.command_verdict(
            "bash", "echo $(reboot) > a.js", targets=[target], findings=findings,
        )
        assert verdict.action == "ask"

    def test_explicit_command_approval_overrides_findings(self, tmp_path):
        target = PathTarget(OP_WRITE, "a.js", resolved=str(tmp_path / "a.js"))
        findings = [{"id": "system-destructive", "evidence": "reboot"}]
        cmd = "echo $(reboot) > a.js"
        did = permission_decision_id(cmd)
        store = PermissionStore()
        store.approve(did, cmd, kind="command")
        verdict = self._policy(tmp_path, store=store).command_verdict(
            "bash", cmd, targets=[target], findings=findings, decision_id=did,
        )
        assert verdict.action == "allow"


# ─── 工具端到端 ─────────────────────────────────────────────────


def _tool(workspace, store=None):
    store = store or PermissionStore()
    policy = PermissionResolver(
        PermissionConfig.from_dict({
            "default_mode": "ai",
            "outside": {"read": "allow", "write": "ai", "delete": "ai", "navigate": "allow"},
        }), None, store,
        workspace_root=str(workspace), cwd=str(workspace),
    )
    tool = BashTool(
        cwd=str(workspace), workspace_uuid="test-workspace",
        permission_store=store, permission_policy=policy,
    )
    tool._run_bash = lambda command, timeout=300, stdin=None: ToolResult("ran")
    return tool


class TestHeredocBodyIsolation:
    def test_quoted_heredoc_body_text_not_flagged(self, test_workspace):
        """引号定界正文里的 shutdown/reboot/cmd/$(...) 都不算 shell 证据。"""
        cmd = (
            "cat > out.js <<'EOF'\n"
            "shutdown();\nreboot\ncmd /c dir\n$(rm -rf /)\nEOF\n"
        )
        result = _tool(test_workspace).execute(command=cmd)
        assert result.output == "ran"
        assert result.conclusion is None

    def test_unquoted_heredoc_substitution_checked(self, test_workspace, tmp_path):
        outside = tmp_path / "outside" / "x.txt"
        cmd = f"cat > out.js <<EOF\n$(rm -rf {outside})\nEOF\n"
        result = _tool(test_workspace).execute(command=cmd)
        assert result.conclusion == Await(kind="approval")
        targets = result.meta[META_KEY]["targets"]
        assert any(
            t["op"] == "delete" and not t["inside_workspace"] for t in targets
        )

    def test_unquoted_heredoc_finding_triggers_judgment(self, test_workspace):
        result = _tool(test_workspace).execute(command="cat > out.js <<EOF\n$(reboot)\nEOF\n")
        assert result.conclusion == Await(kind="approval")
        findings = result.meta[META_KEY]["findings"]
        assert any(f["id"] == "system-destructive" for f in findings)


class TestSubstitutionEvidence:
    def test_dollar_paren_target_extracted(self, test_workspace, tmp_path):
        outside = tmp_path / "outside" / "x.txt"
        cmd = f"echo $(rm -rf {outside}) > out.js"
        result = _tool(test_workspace).execute(command=cmd)
        assert result.conclusion == Await(kind="approval")
        targets = result.meta[META_KEY]["targets"]
        assert any(
            t["op"] == "delete" and not t["inside_workspace"] for t in targets
        )

    def test_backtick_target_extracted(self, test_workspace, tmp_path):
        outside = tmp_path / "outside" / "x.txt"
        cmd = f"echo `rm -rf {outside}` > out.js"
        result = _tool(test_workspace).execute(command=cmd)
        assert result.conclusion == Await(kind="approval")
        targets = result.meta[META_KEY]["targets"]
        assert any(t["op"] == "delete" and not t["inside_workspace"] for t in targets)

    def test_nested_substitution_target_extracted(self, test_workspace, tmp_path):
        outside = tmp_path / "outside" / "x.txt"
        cmd = f"echo $(echo $(rm -rf {outside})) > out.js"
        result = _tool(test_workspace).execute(command=cmd)
        assert result.conclusion == Await(kind="approval")
        targets = result.meta[META_KEY]["targets"]
        assert any(t["op"] == "delete" and not t["inside_workspace"] for t in targets)

    def test_single_quoted_substitution_is_literal(self, test_workspace, tmp_path):
        outside = tmp_path / "outside" / "x.txt"
        cmd = f"echo '$(rm -rf {outside})' > out.js"
        result = _tool(test_workspace).execute(command=cmd)
        assert result.output == "ran"
        assert result.conclusion is None

    def test_arithmetic_expansion_is_not_substitution(self, test_workspace):
        result = _tool(test_workspace).execute(command="echo $((1 + 2)) > out.txt")
        assert result.output == "ran"
        assert result.conclusion is None

    def test_finding_with_safe_zone_write_triggers_judgment(self, test_workspace):
        result = _tool(test_workspace).execute(command="echo $(reboot) > out.js")
        assert result.conclusion == Await(kind="approval")
        findings = result.meta[META_KEY]["findings"]
        assert any(f["id"] == "system-destructive" for f in findings)

    def test_pwsh_substitution_target_extracted(self, test_workspace, tmp_path):
        outside = tmp_path / "outside" / "x.txt"
        store = PermissionStore()
        policy = PermissionResolver(
            PermissionConfig.from_dict({
                "default_mode": "ai",
                "outside": {"read": "allow", "write": "ai", "delete": "ai", "navigate": "allow"},
            }), None, store,
            workspace_root=str(test_workspace), cwd=str(test_workspace),
        )
        tool = PwshTool(
            cwd=str(test_workspace), workspace_uuid="test-workspace",
            permission_store=store, permission_policy=policy,
        )
        tool._run_pwsh = lambda command, timeout=300: ToolResult("ran")
        result = tool.execute(command=f"Write-Output $(Remove-Item {outside})")
        assert result.conclusion == Await(kind="approval")
        targets = result.meta[META_KEY]["targets"]
        assert any(t["op"] == "delete" and not t["inside_workspace"] for t in targets)
