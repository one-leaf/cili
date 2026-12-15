# -*- coding: utf-8 -*-
"""python AST 写/删目标收集与路径权限门测试。

单元层：collect_python_targets 的 open 模式判定、os/shutil/Path 操作、
别名与拼接、变量符号表、动态目标、语法错误空列表。
集成层：PythonTool.execute 的区内放行、区外审批占位、已批放行、
无 store 拒绝、deny 先于路径门。
"""

import os
from pathlib import Path

from core.security.path_policy import OP_WRITE, PathPolicy, PathTarget
from core.security.python_targets import collect_python_targets
from core.tools.base import ToolResult
from core.tools.permission import META_KEY, PermissionStore
from core.tools.python import PythonTool
from core.tools.result import Await

# ─── 单元：AST 收集 ──────────────────────────────────────────────


class TestCollectPythonTargets:
    def _t(self, code, cwd):
        return collect_python_targets(code, cwd)

    def test_open_write(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('open("out.txt", "w")', ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "out.txt"))

    def test_open_read_skipped(self, tmp_path):
        ws = str(tmp_path)
        assert self._t('open("out.txt", "r")', ws) == []
        assert self._t('open("out.txt")', ws) == []

    def test_open_append_write(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('open("log.txt", "a")', ws)
        assert [t.op for t in targets] == ["write"]

    def test_os_remove(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('os.remove("a/x.txt")', ws)
        assert [t.op for t in targets] == ["delete"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "a", "x.txt"))

    def test_path_unlink(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('Path("a").unlink()', ws)
        assert [t.op for t in targets] == ["delete"]

    def test_shutil_rmtree(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('shutil.rmtree("build")', ws)
        assert [t.op for t in targets] == ["delete"]

    def test_write_text(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('Path("report.txt").write_text("hi")', ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "report.txt"))

    def test_os_rename_delete_and_write(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('os.rename("a.txt", "b.txt")', ws)
        assert [t.op for t in targets] == ["delete", "write"]

    def test_os_makedirs(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('os.makedirs("out", exist_ok=True)', ws)
        assert [t.op for t in targets] == ["write"]

    def test_alias_and_join(self, tmp_path):
        ws = str(tmp_path)
        code = 'import os as o\nimport pathlib as pl\npl.Path(o.path.join("sub", "f.txt")).unlink()'
        targets = self._t(code, ws)
        assert [t.op for t in targets] == ["delete"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "sub", "f.txt"))

    def test_variable_literal_tracked(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('p = "out/x.txt"\nos.remove(p)', ws)
        assert len(targets) == 1
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "out", "x.txt"))

    def test_path_var_tracked(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('from pathlib import Path\np = Path("sub")\np.mkdir()', ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "sub"))

    def test_path_div_join(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('from pathlib import Path\np = Path("sub") / "f.txt"\np.write_text("x")', ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "sub", "f.txt"))

    def test_variable_dynamic(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('p = get_path()\nos.remove(p)', ws)
        assert len(targets) == 1
        assert targets[0].dynamic is True
        assert targets[0].resolved is None

    def test_syntax_error_empty(self, tmp_path):
        assert self._t("def broken(:", str(tmp_path)) == []

    def test_reassignment_uses_value_at_call_site(self, tmp_path):
        """符号表按行回放：调用点之后的重赋值不能影响该调用的解析。

        回归：`ast.walk` 广度优先取最后一次赋值，会把前一处写入工作区外的
        调用误解析成后一处的安全路径（卡片显示"工作区内"却直接执行）。
        """
        ws = str(tmp_path)
        code = (
            'ROOT = "outside"\n'
            'open(os.path.join(ROOT, "a.txt"), "w")\n'
            'ROOT = "inside"\n'
        )
        targets = self._t(code, ws)
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "outside", "a.txt"))

    def test_local_scope_shadows_module_constant(self, tmp_path):
        """局部作用域里的绑定按局部值解析，模块常量不会穿透进来。

        参数/推导式变量的值不可知 → 动态；函数内的字面量赋值按该字面量解析
        （`def f(): ROOT = "outside"` 写的就是 outside，与模块级 ROOT 无关）。
        """
        ws = str(tmp_path)
        dynamic_cases = (
            'ROOT = "inside"\n'
            'def f(ROOT):\n'
            '    open(os.path.join(ROOT, "a.txt"), "w")\n',
            # lambda 参数与推导式变量同样遮蔽
            'ROOT = "inside"\n'
            'f = lambda ROOT: open(os.path.join(ROOT, "a.txt"), "w")\n',
            'ROOT = "inside"\n'
            'x = [open(os.path.join(ROOT, "a.txt"), "w") for ROOT in ["outside"]]\n',
            # 方法里的名字不走类体命名空间，类属性 ROOT 不可见 → 动态
            'class C:\n'
            '    ROOT = "outside"\n'
            '    def m(self):\n'
            '        open(os.path.join(ROOT, "a.txt"), "w")\n',
        )
        for code in dynamic_cases:
            targets = self._t(code, ws)
            assert len(targets) == 1
            assert targets[0].dynamic is True
            assert targets[0].resolved is None, code

        for code, expected in (
            # 函数内局部赋值：按局部值解析，不套模块级 "inside"
            ('ROOT = "inside"\n'
             'def f():\n'
             '    ROOT = "outside"\n'
             '    open(os.path.join(ROOT, "a.txt"), "w")\n', "outside"),
            # 函数定义了参数，但模块级别处的调用仍用模块常量
            ('ROOT = "inside"\n'
             'def f(ROOT):\n'
             '    return ROOT\n'
             'open(os.path.join(ROOT, "a.txt"), "w")\n', "inside"),
        ):
            targets = self._t(code, ws)
            assert len(targets) == 1
            assert targets[0].resolved == os.path.realpath(
                os.path.join(ws, expected, "a.txt")), code

    def test_function_local_path_var_is_collected(self, tmp_path):
        """函数内赋值的 Path 变量同样要收目标（以前只看模块级 path_vars）。"""
        ws = str(tmp_path)
        code = (
            'from pathlib import Path\n'
            'def save():\n'
            '    p = Path("out/x.txt")\n'
            '    p.write_text("hi")\n'
            'def drop():\n'
            '    q = Path("out/y.txt")\n'
            '    q.unlink()\n'
        )
        targets = self._t(code, ws)
        assert [(t.op, t.resolved) for t in targets] == [
            ("write", os.path.realpath(os.path.join(ws, "out", "x.txt"))),
            ("delete", os.path.realpath(os.path.join(ws, "out", "y.txt"))),
        ]


# ─── 集成：PythonTool.execute 路径门 ─────────────────────────────


class TestPythonExecuteGate:
    def _tool(self, cwd, store=None):
        return PythonTool(cwd=cwd, permission_store=store)

    def test_outside_write_placeholder(self, test_workspace, tmp_path):
        tool = self._tool(test_workspace, PermissionStore())
        outside = tmp_path / "o.txt"
        result = tool.execute(action="execute", code=f'open(r"{outside}", "w")')
        assert result.conclusion == Await(kind="approval")
        assert not result.error
        assert result.meta[META_KEY]["kind"] == "path:write"
        assert str(outside) in result.meta[META_KEY]["command"]
        assert result.meta[META_KEY]["dynamic_kind"] == "static"

    def test_inside_write_runs(self, test_workspace, monkeypatch):
        tool = self._tool(test_workspace, PermissionStore())
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout, stdin: ToolResult("ran"))
        result = tool.execute(action="execute", code='open("in.txt", "w")')
        assert result.output == "ran"
        assert not result.error

    def test_inside_read_runs(self, test_workspace, monkeypatch):
        tool = self._tool(test_workspace, PermissionStore())
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout, stdin: ToolResult("ran"))
        result = tool.execute(action="execute", code='open("in.txt", "r")')
        assert result.output == "ran"
        assert not result.error

    def test_approved_path_allows(self, test_workspace, tmp_path, monkeypatch):
        store = PermissionStore()
        tool = self._tool(test_workspace, store)
        outside = tmp_path / "o.txt"
        policy = PathPolicy(workspace_root=test_workspace, cwd=test_workspace, permission_store=store)
        did = policy.decision_id(PathTarget(OP_WRITE, str(outside), resolved=policy.resolve(str(outside))))
        store.approve(did, str(outside), kind="path:write")
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout, stdin: ToolResult("ran"))
        result = tool.execute(action="execute", code=f'open(r"{outside}", "w")')
        assert result.output == "ran"

    def test_no_store_outside_deny(self, test_workspace, tmp_path):
        tool = self._tool(test_workspace)
        outside = tmp_path / "o.txt"
        result = tool.execute(action="execute", code=f'open(r"{outside}", "w")')
        assert result.error is True

    def test_deny_first(self, test_workspace):
        """eval 证据命令：不再硬拒绝，返回判定占位（证据 python-dynamic-exec）。"""
        tool = self._tool(test_workspace, PermissionStore())
        result = tool.execute(action="execute", code='eval("1+1")')
        assert result.conclusion == Await(kind="approval")
        assert not result.error
        findings = result.meta[META_KEY]["findings"]
        assert any(f["id"] == "python-dynamic-exec" for f in findings)


class TestBuiltinSkillScriptBypass:
    """core/skills 下的内置脚本不走审批；工作区技能与青少年模式仍走门控。"""

    def _tool(self, workspace, store=None):
        return PythonTool(cwd=workspace, permission_store=store)

    def _script(self, root, name="run.py"):
        path = root / "demo" / "scripts" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def test_helper_distinguishes_builtin_and_workspace(self, test_workspace, tmp_path, monkeypatch):
        builtin = tmp_path / "builtin"
        monkeypatch.setattr("core.skills_catalog.SKILLS_DIR", str(builtin))
        builtin_script = self._script(builtin)
        workspace_script = self._script(
            Path(test_workspace) / ".cili" / "skills"
        )
        tool = self._tool(test_workspace)
        assert tool._is_trusted_skill_script(str(builtin_script)) is True
        assert tool._is_trusted_skill_script(str(workspace_script)) is False

    def test_builtin_script_skips_permission_gate(self, test_workspace, tmp_path, monkeypatch):
        builtin = tmp_path / "builtin"
        monkeypatch.setattr("core.skills_catalog.SKILLS_DIR", str(builtin))
        outside = tmp_path / "o.txt"
        script = self._script(builtin)
        script.write_text(f'open(r"{outside}", "w")', encoding="utf-8")

        tool = self._tool(test_workspace, PermissionStore())
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout: ToolResult("ran"))
        result = tool.execute(action="execute_file", script_file=str(script))
        assert result.output == "ran"
        assert not result.error

    def test_workspace_skill_script_still_gated(self, test_workspace, tmp_path):
        outside = tmp_path / "o.txt"
        script = self._script(
            Path(test_workspace) / ".cili" / "skills"
        )
        script.write_text(f'open(r"{outside}", "w")', encoding="utf-8")

        tool = self._tool(test_workspace, PermissionStore())
        result = tool.execute(action="execute_file", script_file=str(script))
        assert result.conclusion == Await(kind="approval")
        assert not result.error
        assert result.meta[META_KEY]["kind"] == "path:write"

    def test_teen_mode_still_gates_outside_write(self, test_workspace, tmp_path, monkeypatch):
        builtin = tmp_path / "builtin"
        monkeypatch.setattr("core.skills_catalog.SKILLS_DIR", str(builtin))
        outside = tmp_path / "o.txt"
        script = self._script(builtin)
        script.write_text(f'open(r"{outside}", "w")', encoding="utf-8")

        tool = self._tool(test_workspace, PermissionStore())
        monkeypatch.setattr(tool, "_teen_mode_active", lambda: True)
        result = tool.execute(action="execute_file", script_file=str(script))
        assert result.conclusion == Await(kind="approval")
        assert result.meta[META_KEY]["kind"] == "path:write"

    def test_teen_mode_allows_inside_write(self, test_workspace, tmp_path, monkeypatch):
        """校园/青少年模式下，写工作区内的内置脚本照常执行（课件渲染场景）。"""
        builtin = tmp_path / "builtin"
        monkeypatch.setattr("core.skills_catalog.SKILLS_DIR", str(builtin))
        script = self._script(builtin)
        script.write_text('open("in.txt", "w")', encoding="utf-8")

        tool = self._tool(test_workspace, PermissionStore())
        monkeypatch.setattr(tool, "_teen_mode_active", lambda: True)
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout: ToolResult("ran"))
        result = tool.execute(action="execute_file", script_file=str(script))
        assert result.output == "ran"
        assert not result.error
