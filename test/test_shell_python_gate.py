# -*- coding: utf-8 -*-
"""bash/pwsh 管线中的 Python 调用门控测试。

覆盖：调用提取（脚本 / -c / heredoc / cd / 环境变量前缀 / 未解析形式）、
载荷隔离（heredoc 代码不触发 shell 级证据）、目标与证据合并、快速路径
（ai 不调判定器、ask 出卡、权限关闭放行）、内置技能脚本豁免、工作区技能
不豁免、青少年模式、审批元信息里的脚本源码、MPLCONFIGDIR。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from core.approval.permission_settings import PermissionConfig
from core.security.permission_policy import PermissionResolver
from core.security.shell_python import analyze_shell_python
from core.tools.bash import BashTool
from core.tools.permission import META_KEY, PermissionStore
from core.tools.result import Await, ToolResult


def _tool(workspace, store=None, cfg=None):
    cfg_dict = cfg or {
        "default_mode": "ai",
        "outside": {"read": "allow", "write": "ai", "delete": "ai", "navigate": "allow"},
    }
    policy = PermissionResolver(
        PermissionConfig.from_dict(cfg_dict), None, store,
        workspace_root=str(workspace), cwd=str(workspace),
    )
    return BashTool(
        cwd=str(workspace), workspace_uuid="test-workspace",
        permission_store=store, permission_policy=policy,
    )


def _fake_run(monkeypatch, tool):
    def fake_run_bash(command, timeout=300, stdin=None):
        return ToolResult("ran")
    monkeypatch.setattr(tool, "_run_bash", fake_run_bash)


def _inline(code: str) -> str:
    """把代码安全地包进 python -c（按需选外层引号）。"""
    quote = '"' if '"' not in code else "'"
    assert quote not in code
    return f"python -c {quote}{code}{quote}"


# ─── 提取 ────────────────────────────────────────────────────────


class TestExtract:
    def test_inline_code(self, tmp_path):
        a = analyze_shell_python("python -c \"print('hi')\"", "bash", str(tmp_path), str(tmp_path))
        assert a.pure and a.gated
        assert a.invocations[0].kind == "inline_code"
        assert a.invocations[0].code == "print('hi')"
        assert a.sanitized_command == "python -c ''"

    def test_quoted_heredoc(self, tmp_path):
        cmd = "python - <<'PY'\nopen('out.txt', 'w').write('x')\nPY"
        a = analyze_shell_python(cmd, "bash", str(tmp_path), str(tmp_path))
        assert a.pure and a.invocations[0].kind == "stdin_heredoc"
        assert "out.txt" in a.invocations[0].code
        assert [t.op for t in a.targets] == ["write"]
        assert "out.txt" not in a.sanitized_command
        assert "PY" in a.sanitized_command

    def test_unquoted_heredoc_with_expansion_unresolved(self, tmp_path):
        cmd = "python - <<EOF\nprint('$HOME')\nEOF"
        a = analyze_shell_python(cmd, "bash", str(tmp_path), str(tmp_path))
        assert a.invocations[0].kind == "unresolved"
        assert not a.pure

    def test_dynamic_script_path_unresolved(self, tmp_path):
        # 即使 cwd 下恰好存在字面名 `$SCRIPT` 的文件，也不能当作静态脚本分析
        (tmp_path / "$SCRIPT").write_text("print('literal')\n", encoding="utf-8")
        for cmd in ("python $SCRIPT", 'python "$SCRIPT"'):
            a = analyze_shell_python(cmd, "bash", str(tmp_path), str(tmp_path))
            assert a.invocations[0].kind == "unresolved"
            assert not a.pure
            assert not a.targets

    def test_cd_without_target_marks_cwd_unknown(self, tmp_path):
        (tmp_path / "script.py").write_text("open('in.txt', 'w')\n", encoding="utf-8")
        a = analyze_shell_python("cd && python script.py", "bash", str(tmp_path), str(tmp_path))
        assert a.invocations[0].kind == "unresolved"
        assert not a.pure
        assert not a.targets

    def test_non_utf8_script_unresolved(self, tmp_path):
        (tmp_path / "bad.py").write_bytes(b"# -*- coding: gbk -*-\nprint('\xd6\xd0')\n")
        a = analyze_shell_python("python bad.py", "bash", str(tmp_path), str(tmp_path))
        assert a.invocations[0].kind == "unresolved"
        assert not a.pure

    @pytest.mark.parametrize("cmd", [
        "python3 - <<'PY'\nopen('out.txt', 'w').write('x')\nPY",
        'python - <<"PY"\nopen("out.txt", "w").write("x")\nPY',
        "python <<'PY'\nopen('out.txt', 'w').write('x')\nPY",
        "python - <<-'PY'\n\topen('out.txt', 'w').write('x')\n\tPY",
    ])
    def test_heredoc_variants(self, tmp_path, cmd):
        a = analyze_shell_python(cmd, "bash", str(tmp_path), str(tmp_path))
        assert a.pure and a.invocations[0].kind == "stdin_heredoc"
        assert [t.op for t in a.targets] == ["write"]
        assert Path(a.targets[0].resolved) == (tmp_path / "out.txt").resolve()

    def test_script_file_and_cwd_tracking(self, tmp_path):
        ws = tmp_path / "ws"
        sub = ws / "sub"
        sub.mkdir(parents=True)
        (sub / "a.py").write_text("open('out.txt', 'w').write('x')\n", encoding="utf-8")
        # cd 后相对目标要按 sub 解析；前导 cd 进工作区目录是常见写法，仍算 pure
        a = analyze_shell_python("cd sub && python a.py", "bash", str(ws), str(ws))
        assert len(a.targets) == 1
        assert Path(a.targets[0].resolved) == (sub / "out.txt").resolve()
        assert a.pure
        # 链上还有别的只读命令仍算 pure；链上出现非只读命令（rm）就不是 pure
        assert analyze_shell_python("cd sub && python a.py && ls", "bash", str(ws), str(ws)).pure
        c = analyze_shell_python("cd sub && python a.py && rm -f out.txt", "bash", str(ws), str(ws))
        assert not c.pure

        b = analyze_shell_python("python sub/a.py", "bash", str(ws), str(ws))
        assert b.pure
        # 脚本里的相对路径相对进程 cwd（ws），不是脚本所在目录
        assert Path(b.targets[0].resolved) == (ws / "out.txt").resolve()
        assert [r.raw for r in b.read_targets] == ["sub/a.py"]

    def test_cd_outside_workspace_marks_cwd_outside(self, tmp_path):
        ws = tmp_path / "ws"
        sub = ws / "sub"
        sub.mkdir(parents=True)
        (sub / "a.py").write_text("print('hi')\n", encoding="utf-8")
        a = analyze_shell_python("cd /other/dir && python -c \"print(1)\"", "bash", str(ws), str(ws))
        assert a.pure and a.cwd_outside
        inside = analyze_shell_python("cd sub && python a.py", "bash", str(ws), str(ws))
        assert inside.pure and not inside.cwd_outside

    def test_readonly_segments_around_python_keep_pure(self, tmp_path):
        ws = tmp_path
        (ws / "a.py").write_text("print('hi')\n", encoding="utf-8")
        for cmd in (
            "stat a.py; python a.py",
            "ls -la && python a.py",
            "python a.py; echo done",
            "python a.py && ls",
        ):
            assert analyze_shell_python(cmd, "bash", str(ws), str(ws)).pure, cmd
        # 非只读段、写重定向、管道喂 stdin、多个 python 仍不是 pure
        for cmd in (
            "mkdir out && python a.py",
            "python a.py; touch x",
            "echo x > f && python a.py",
            "echo x | python a.py",
            "python a.py && python a.py",
        ):
            assert not analyze_shell_python(cmd, "bash", str(ws), str(ws)).pure, cmd

    def test_cd_in_subshell_or_control_not_pure(self, tmp_path):
        """管道/后台/控制结构里的 cd 不改变后续 cwd，不能按 cd 后的目录解析脚本。"""
        ws = tmp_path
        sub = ws / "sub"
        sub.mkdir()
        (ws / "a.py").write_text("print('root')\n", encoding="utf-8")
        (sub / "a.py").write_text("print('sub')\n", encoding="utf-8")
        for cmd in (
            "cd sub | cat && python a.py",
            "true | cd sub && python a.py",
            "cd sub & python a.py",
            "cd sub || python a.py",
            "if true; then cd sub; fi; python a.py",
            "then cd sub; python a.py",
            "python a.py & ls",
        ):
            a = analyze_shell_python(cmd, "bash", str(ws), str(ws))
            assert not a.pure, cmd
        # 普通 cd 链仍按 cd 后的目录解析
        ok = analyze_shell_python("cd sub && python a.py", "bash", str(ws), str(ws))
        assert ok.pure and not ok.cwd_outside
        assert ok.code_display == "# a.py\nprint('sub')\n"

    def test_pipe_to_readonly_keeps_pure(self, tmp_path):
        ws = tmp_path
        (ws / "a.py").write_text("print('hi')\n", encoding="utf-8")
        assert analyze_shell_python("python a.py | head -5", "bash", str(ws), str(ws)).pure
        assert analyze_shell_python("python a.py 2>&1 | tail -3", "bash", str(ws), str(ws)).pure
        assert analyze_shell_python("python a.py 2>/dev/null", "bash", str(ws), str(ws)).pure
        assert analyze_shell_python("python a.py | head -5 | wc -l", "bash", str(ws), str(ws)).pure
        # 管道下游不是只读命令（能执行/写文件）时不走快速路径
        assert not analyze_shell_python("python a.py | sh", "bash", str(ws), str(ws)).pure
        assert not analyze_shell_python("python a.py | tee out.txt", "bash", str(ws), str(ws)).pure
        assert not analyze_shell_python("python a.py > out.txt", "bash", str(ws), str(ws)).pure
        # 前导 cd + 尾部只读管道同时出现
        sub = ws / "sub"
        sub.mkdir()
        (sub / "a.py").write_text("print('hi')\n", encoding="utf-8")
        assert analyze_shell_python(
            "cd sub && python a.py 2>&1 | head -5", "bash", str(ws), str(ws)).pure

    def test_gt_amp_file_redirect_not_pure(self, tmp_path):
        """``>& file`` / ``>&file`` 写真实文件：管道下游不得走 pure 快速路径。"""
        ws = tmp_path
        (ws / "a.py").write_text("print('hi')\n", encoding="utf-8")
        sub = ws / "sub"
        sub.mkdir()
        (sub / "a.py").write_text("print('hi')\n", encoding="utf-8")
        for cmd in (
            "python a.py | head >& out.txt",
            "python a.py | head >&out.txt",
            "python a.py | head 2>&1 >& out.txt",
            "python a.py | head 2>&1 >&out.txt",
        ):
            assert not analyze_shell_python(cmd, "bash", str(ws), str(ws)).pure, cmd
        # fd 复制 / 丢弃设备仍算无害重定向
        for cmd in ("python a.py | head >&2", "python a.py | head >&1", "cd sub 2>&1 && python a.py"):
            assert analyze_shell_python(cmd, "bash", str(ws), str(ws)).pure, cmd
        # cd 段的重定向不算 python 段重定向（pure 不变），但写目标必须被收集
        cd_redir = analyze_shell_python("cd sub >& out.txt && python a.py", "bash", str(ws), str(ws))
        assert [t.raw for t in cd_redir.targets] == []  # 目标在 shell_targets，不在 python 分析
        from core.security.shell_targets import collect_shell_targets
        scan = cd_redir.sanitized_command
        assert [t.raw for t in collect_shell_targets(scan, "bash", str(ws), str(ws))] == ["out.txt"]

    def test_env_prefix_and_flags(self, tmp_path):
        ws = tmp_path
        (ws / "a.py").write_text("print('hi')\n", encoding="utf-8")
        cmd = "FOO=1 python -u a.py 2>err"
        a = analyze_shell_python(cmd, "bash", str(ws), str(ws))
        assert a.invocations[0].kind == "script_file"
        assert not a.pure  # 有普通重定向

        bare = analyze_shell_python("FOO=1 python -u a.py", "bash", str(ws), str(ws))
        assert bare.pure

    def test_module_and_pipe_unresolved(self, tmp_path):
        for cmd in ("python -m pytest -q", "cat x.py | python -"):
            a = analyze_shell_python(cmd, "bash", str(tmp_path), str(tmp_path))
            assert a.invocations and a.invocations[0].kind == "unresolved"
            assert not a.pure
            assert not a.targets and not a.findings

    def test_heredoc_payload_isolated_from_shell_findings(self, tmp_path):
        cmd = "python - <<'PY'\n# rm -rf /\neval('1+1')\nPY"
        a = analyze_shell_python(cmd, "bash", str(tmp_path), str(tmp_path))
        assert [f["id"] for f in a.findings] == ["python-dynamic-exec"]
        tool = BashTool(cwd=str(tmp_path))
        assert tool.collect_command_findings(a.sanitized_command) == []
        # 原始命令确实会误触发 shell 证据
        raw_ids = {f["id"] for f in tool.collect_command_findings(cmd)}
        assert "system-destructive" in raw_ids and "code-from-string" in raw_ids

    def test_pwsh_inline_code(self, tmp_path):
        a = analyze_shell_python("python -c \"eval('1')\"", "pwsh", str(tmp_path), str(tmp_path))
        assert a.pure
        assert [f["id"] for f in a.findings] == ["python-dynamic-exec"]


# ─── 权限门（bash 工具端到端） ────────────────────────────────────


class TestShellPythonGate:
    def test_inside_write_runs_without_judge(self, test_workspace, monkeypatch):
        """ai 模式：纯 python、无证据、目标在区内 → 直接放行（不出审批占位）。"""
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command="python -c \"open('in.txt', 'w')\"")
        assert result.output == "ran"
        assert not result.error
        assert result.conclusion is None

    def test_heredoc_outside_write_placeholder(self, test_workspace, tmp_path, monkeypatch):
        """python - <<'PY' 开头：载荷送 AST 分析，越界写目标出审批卡并带源码。"""
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        outside = tmp_path / "h.txt"
        cmd = f"python - <<'PY'\nopen(r'{outside}', 'w').write('x')\nPY"
        result = tool.execute(command=cmd)
        assert result.conclusion == Await(kind="approval")
        meta = result.meta[META_KEY]
        assert meta["targets"][0]["op"] == "write"
        assert "open(" in meta["script_code"]
        assert "Python 脚本内容" in meta_text(meta)

    def test_heredoc_inside_runs_without_judge(self, test_workspace, monkeypatch):
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        cmd = "python - <<'PY'\nopen('in.txt', 'w').write('x')\nPY"
        result = tool.execute(command=cmd)
        assert result.output == "ran"
        assert result.conclusion is None

    def test_outside_write_placeholder(self, test_workspace, tmp_path, monkeypatch):
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        outside = tmp_path / "o.txt"
        code = f"open(r'{outside}', 'w')"
        result = tool.execute(command=_inline(code))
        assert result.conclusion == Await(kind="approval")
        assert not result.error
        meta = result.meta[META_KEY]
        assert meta["kind"] == "command"
        assert meta["targets"][0]["op"] == "write"
        assert str(outside) in meta["targets"][0]["resolved"] or str(outside) in meta["command"] + meta["script_code"]
        assert "Python 脚本内容" in meta_text(meta)

    def test_script_file_gates_and_shows_source(self, test_workspace, tmp_path, monkeypatch):
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        outside = tmp_path / "o.txt"
        script = Path(test_workspace) / "gen.py"
        code = f'open(r"{outside}", "w").write("x")'
        script.write_text(code, encoding="utf-8")
        result = tool.execute(command="python gen.py")
        assert result.conclusion == Await(kind="approval")
        meta = result.meta[META_KEY]
        assert "gen.py" in meta["script_code"]
        assert "Python 脚本内容" in meta_text(meta)

    def test_approved_outside_path_allows(self, test_workspace, tmp_path):
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        outside = tmp_path / "o.txt"
        code = f"open(r'{outside}', 'w')"
        cmd = _inline(code)
        a = analyze_shell_python(cmd, "bash", test_workspace, test_workspace)
        target = a.targets[0]
        did = tool._gate().policy().path_decision_id(
            target.op, target.resolved, target.raw,
            code_hash=target.code_hash, target_index=target.target_index,
        )
        store.approve(did, target.raw, kind="path:write")
        import core.tools.bash as bash_mod
        original = bash_mod.BashTool._run_bash
        try:
            bash_mod.BashTool._run_bash = lambda self, command, timeout=300, stdin=None: ToolResult("ran")
            result = tool.execute(command=cmd)
        finally:
            bash_mod.BashTool._run_bash = original
        assert result.output == "ran"

    def test_no_store_outside_denied(self, test_workspace, tmp_path):
        tool = _tool(test_workspace, None)
        outside = tmp_path / "o.txt"
        result = tool.execute(command=f"python -c \"open(r'{outside}', 'w')\"")
        assert result.error is True

    def test_relative_script_path_escape_rejected(self, test_workspace, tmp_path, monkeypatch):
        outside = tmp_path / "escape.py"
        outside.write_text("print('outside')\n", encoding="utf-8")
        rel = os.path.relpath(outside, test_workspace)
        assert ".." in Path(rel).parts
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command=f'python "{rel}"')
        assert result.error is True
        assert "工作区边界" in result.output
        assert result.output != "ran"

    def test_eval_evidence_goes_judge(self, test_workspace, monkeypatch):
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command="python -c \"eval('1+1')\"")
        assert result.conclusion == Await(kind="approval")
        findings = result.meta[META_KEY]["findings"]
        assert any(f["id"] == "python-dynamic-exec" for f in findings)

    def test_ask_mode_asks_for_clean_python(self, test_workspace, monkeypatch):
        store = PermissionStore()
        cfg = {"default_mode": "ask",
               "outside": {"read": "allow", "write": "ask", "delete": "ask", "navigate": "allow"}}
        tool = _tool(test_workspace, store, cfg)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command="python -c \"print(1)\"")
        assert result.conclusion == Await(kind="approval")

    def test_cd_outside_with_outside_read_allow_runs(self, test_workspace, tmp_path, monkeypatch):
        """outside.read=allow：cd 到工作区外再跑纯 python 不走判定（与读目标越界同口径）。"""
        repo = tmp_path / "repo"
        repo.mkdir()
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        cmd = f'cd "{repo}" && python -c "print(1)"'
        result = tool.execute(command=cmd)
        assert result.output == "ran"
        assert result.conclusion is None

    def test_cd_outside_with_outside_read_ask_still_asks(self, test_workspace, tmp_path, monkeypatch):
        """outside.read=ask：cd 出工作区的纯 python 仍走常规判定（不能借快速路径绕过）。"""
        repo = tmp_path / "repo"
        repo.mkdir()
        store = PermissionStore()
        cfg = {"default_mode": "ai",
               "outside": {"read": "ask", "write": "ai", "delete": "ai", "navigate": "allow"}}
        tool = _tool(test_workspace, store, cfg)
        _fake_run(monkeypatch, tool)
        cmd = f'cd "{repo}" && python -c "print(1)"'
        result = tool.execute(command=cmd)
        assert result.conclusion == Await(kind="approval")

    def test_cd_outside_with_outside_write_ai_still_gates(self, test_workspace, tmp_path, monkeypatch):
        """工作区外 cd 的纯 python 若写越界目标，仍按写目标出审批卡（快速路径不放行）。"""
        repo = tmp_path / "repo"
        repo.mkdir()
        out = tmp_path / "o.txt"
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        cmd = f'cd "{repo}" && python -c "open(r\'{out}\', \'w\').write(\'x\')"'
        result = tool.execute(command=cmd)
        assert result.conclusion == Await(kind="approval")

    def test_readonly_segments_around_python_run(self, test_workspace, monkeypatch):
        """只读段夹着纯 python（stat ...; python）不走判定。"""
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        for cmd in (
            "ls -la; python -c \"print(1)\"",
            "python -c \"print(1)\"; echo done",
            "python -c \"print(1)\" && ls",
        ):
            result = tool.execute(command=cmd)
            assert result.output == "ran", cmd
            assert result.conclusion is None, cmd

    def test_disabled_permissions_skip_ask(self, test_workspace, monkeypatch):
        store = PermissionStore()
        cfg = {"enabled": False, "default_mode": "ask"}
        tool = _tool(test_workspace, store, cfg)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command="python -c \"print(1)\"")
        assert result.output == "ran"

    def test_background_supported(self, test_workspace, monkeypatch):
        """长任务走 bash 的 run_in_background（提取/门控仍先执行）。"""
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        started = {}

        def fake_start(command, shell="bash", kind="shell"):
            started["kind"] = kind
            started["command"] = command
            return ToolResult("bg-started")

        monkeypatch.setattr(tool, "_start_background_task", fake_start)
        result = tool.execute(command="python -c \"print(1)\"", run_in_background=True)
        assert started["kind"] == "shell"
        assert "python -c" in started["command"]
        assert "bg-started" in result.output


def meta_text(meta: dict) -> str:
    from core.approval.permission_text import build_permission_question
    return build_permission_question(meta)


# ─── 内置技能 / 青少年 / 判定器投影 ───────────────────────────────


class TestTrustedAndTeen:
    def _script(self, root, name="run.py"):
        path = Path(root) / "demo" / "scripts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def test_builtin_skill_script_skips_gate_even_in_ask(self, test_workspace, tmp_path, monkeypatch):
        builtin = tmp_path / "builtin"
        monkeypatch.setattr("core.skills_catalog.SKILLS_DIR", str(builtin))
        outside = tmp_path / "o.txt"
        script = self._script(builtin)
        script.write_text(f'open(r"{outside}", "w")', encoding="utf-8")
        store = PermissionStore()
        cfg = {"default_mode": "ask",
               "outside": {"read": "ask", "write": "ask", "delete": "ask", "navigate": "ask"}}
        tool = _tool(test_workspace, store, cfg)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command=f'python "{script}"')
        assert result.output == "ran"
        assert result.conclusion is None

    def test_builtin_skill_with_shell_substitution_not_fast_allowed(
        self, test_workspace, tmp_path, monkeypatch,
    ):
        """内置脚本 + shell 命令替换：动态参数破坏 pure，shell 证据走审批而非豁免。"""
        builtin = tmp_path / "builtin"
        monkeypatch.setattr("core.skills_catalog.SKILLS_DIR", str(builtin))
        script = self._script(builtin)
        script.write_text("print('ok')\n", encoding="utf-8")
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command=f'python "{script}" $(rm -rf /)')
        assert result.conclusion == Await(kind="approval")
        assert result.output != "ran"

    def test_workspace_skill_script_still_gated(self, test_workspace, tmp_path, monkeypatch):
        outside = tmp_path / "o.txt"
        script = self._script(Path(test_workspace) / ".cili" / "skills")
        script.write_text(f'open(r"{outside}", "w")', encoding="utf-8")
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command=f'python "{script}"')
        assert result.conclusion == Await(kind="approval")
        meta = result.meta[META_KEY]
        assert any(t["op"] == "write" for t in meta["targets"])

    def test_teen_mode_still_gates_trusted_script_outside_write(
        self, test_workspace, tmp_path, monkeypatch, isolated_teen,
    ):
        isolated_teen.enable("parent123")
        builtin = tmp_path / "builtin"
        monkeypatch.setattr("core.skills_catalog.SKILLS_DIR", str(builtin))
        outside = tmp_path / "o.txt"
        script = self._script(builtin)
        script.write_text(f'open(r"{outside}", "w")', encoding="utf-8")
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command=f'python "{script}"')
        assert result is not None
        assert result.error or result.conclusion is not None

    def test_teen_mode_blocks_script_outside_workspace_read(
        self, test_workspace, tmp_path, monkeypatch, isolated_teen,
    ):
        isolated_teen.enable("parent123")
        outside = tmp_path / "secret.py"
        outside.write_text("print('secret')\n", encoding="utf-8")
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command=f'python "{outside}"')
        assert result.conclusion == Await(kind="approval")
        assert "青少年" in result.meta[META_KEY]["reason"]
        assert result.output != "ran"

    def test_teen_mode_allows_inside_write(self, test_workspace, tmp_path, monkeypatch, isolated_teen):
        isolated_teen.enable("parent123")
        builtin = tmp_path / "builtin"
        monkeypatch.setattr("core.skills_catalog.SKILLS_DIR", str(builtin))
        script = self._script(builtin)
        script.write_text('open("in.txt", "w")', encoding="utf-8")
        store = PermissionStore()
        tool = _tool(test_workspace, store)
        _fake_run(monkeypatch, tool)
        result = tool.execute(command=f'python "{script}"')
        assert result.output == "ran"
        assert result.conclusion is None

    def test_script_code_reaches_judge_context(self, tmp_path):
        from core.security.permission_context import build_minimal_context

        permission = {
            "tool": "bash", "kind": "command", "command": "python gen.py",
            "script_code": "open('x.txt','w')", "decision_id": "d1",
        }
        ctx = build_minimal_context(permission, workspace_root=str(tmp_path), cwd=str(tmp_path))
        assert "script_code" in ctx.action_line
        assert "open('x.txt','w')" in ctx.action_line


# ─── 环境 ────────────────────────────────────────────────────────


def test_mpl_config_dir(tmp_path):
    from core.tools.shell import _VENV_DIR, _resolve_mpl_config_dir

    mpl = _resolve_mpl_config_dir(str(tmp_path))
    if os.path.isdir(_VENV_DIR):
        assert os.path.normcase(mpl) == os.path.normcase(os.path.join(_VENV_DIR, "matplotlib"))
    else:
        assert os.path.normcase(mpl) == os.path.normcase(
            os.path.join(str(tmp_path), ".cili", "tmp", "matplotlib"))


def test_old_python_rules_migrate_to_bash(tmp_path):
    """旧 approval_rules 里 python 工具的 path 规则迁到 bash；command 规则停用。"""
    import json

    from core.security.permission_rules import PermissionRules

    rules_path = tmp_path / "rules.json"
    allowed_dir = str(tmp_path / "out")
    rules_path.write_text(json.dumps({
        "version": 1,
        "rules": [
            {
                "id": "r-path", "kind": "path:write", "decision": "allow",
                "tool": "python", "enabled": True,
                "match": {"type": "prefix", "value": allowed_dir},
            },
            {
                "id": "r-cmd", "kind": "command", "decision": "allow",
                "tool": "python", "enabled": True,
                "match": {"type": "exact", "value": "print(1)"},
            },
        ],
    }), encoding="utf-8")
    rules = PermissionRules(rules_path)
    loaded = {r["id"]: r for r in rules.all_rules()}
    assert loaded["r-path"]["tool"] == "bash"
    assert rules.evaluate_path("path:write", os.path.join(allowed_dir, "a.txt"), tool="bash")[0] == "allow"
    assert loaded["r-cmd"]["enabled"] is False
