# -*- coding: utf-8 -*-
"""bash/pwsh 写/删目标提取与路径权限门测试。

单元层：collect_shell_targets 的字面量/动态/重定向/cd 链/引号提取。
集成层：BashTool/PwshTool.execute 的区内放行、区外审批占位、已批放行、
无 store 拒绝、keyword 批准跳过路径门、working_dir 门。
"""

import os

from core.security.path_policy import OP_WRITE, PathPolicy, PathTarget
from core.security.shell_targets import collect_shell_targets
from core.tools.bash import BashTool
from core.tools.permission import META_KEY, PermissionStore, permission_decision_id
from core.tools.pwsh import PwshTool
from core.tools.result import Await, ToolResult

# ─── 单元：bash 提取 ─────────────────────────────────────────────


class TestExtractBash:
    def _t(self, command, cwd, initial_dir=None):
        return collect_shell_targets(command, "bash", cwd=cwd, initial_dir=initial_dir or cwd)

    def test_rm_literal(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("rm -rf out/x.txt", ws)
        assert len(targets) == 1
        assert targets[0].op == "delete"
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "out", "x.txt"))

    def test_mkdir_inside(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("mkdir -p build", ws)
        assert len(targets) == 1
        assert targets[0].op == "write"
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "build"))

    def test_cp_last_is_write(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("cp src.txt dest/out.txt", ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "dest", "out.txt"))

    def test_mv_mixed(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("mv a.txt b.txt", ws)
        assert [t.op for t in targets] == ["delete", "write"]

    def test_redirect_write(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("echo hi > out/f.txt", ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "out", "f.txt"))

    def test_redirect_dev_null_ignored(self, tmp_path):
        assert self._t("echo hi > /dev/null", str(tmp_path)) == []

    def test_redirect_gt_amp_file_is_write_target(self, tmp_path):
        """``>& file`` / ``>&file`` 写真实文件（stdout+stderr），不是 fd 复制。"""
        ws = str(tmp_path)
        for command in (
            "head >& out.txt",
            "head >&out.txt",
            "head 2>&1 >& out.txt",
            "cat >& out.txt",
        ):
            targets = self._t(command, ws)
            writes = [t for t in targets if t.op == "write"]
            assert [t.resolved for t in writes] == [
                os.path.realpath(os.path.join(ws, "out.txt"))
            ], command
            assert not any(t.op == "read" and t.raw == "out.txt" for t in targets), command
        # fd 复制/关闭仍不算写目标
        for command in ("head >&2", "head >&1", "head >&-", "head 2>&1"):
            assert self._t(command, ws) == [], command

    def test_cd_segment_redirect_is_write_target(self, tmp_path):
        """cd 段的写重定向先于 cd 生效（相对当前目录），不能因 cd 跳过。"""
        ws = str(tmp_path)
        targets = self._t("cd sub > out.txt && python a.py", ws)
        writes = [t for t in targets if t.op == "write"]
        assert [t.resolved for t in writes] == [
            os.path.realpath(os.path.join(ws, "out.txt"))
        ]
        assert self._t("cd sub 2>&1 && python a.py", ws) == []

    def test_dynamic_target(self, tmp_path):
        targets = self._t('rm "$DIR"/x', str(tmp_path))
        assert len(targets) == 1
        assert targets[0].dynamic is True
        assert targets[0].resolved is None

    def test_wildcard_dynamic(self, tmp_path):
        targets = self._t("rm -rf build/*", str(tmp_path))
        assert len(targets) == 1
        assert targets[0].dynamic is True

    def test_write_inside_control_words(self, tmp_path):
        """控制头之后的命令也要收目标：`if rm …` / `case … a) rm …`。

        漏收会让写/删目标整条缺失，默认策略放宽时直接落到 allow。
        """
        ws = str(tmp_path)
        for command in (
            "if rm -rf out/x; then echo ok; fi",
            "while rm -rf out/x; do echo done; done",
            "until rm -rf out/x; do echo; done",
            "elif rm -rf out/x; then echo; fi",
            "case y in a) rm -rf out/x;; esac",
            "for f in *; do rm -rf out/x; done",
            "{ rm -rf out/x; }",
            "! rm -rf out/x",
        ):
            targets = self._t(command, ws)
            deletes = [t for t in targets if t.op == "delete"]
            assert deletes, command
            assert deletes[0].resolved == os.path.realpath(
                os.path.join(ws, "out", "x")), command

    def test_sed_and_find_hidden_write_targets(self, tmp_path):
        """写行为藏在选项/脚本里的命令：路径门必须看到写目标。"""
        ws = str(tmp_path)
        outside = os.path.join(str(tmp_path.parent), "outside")
        cases = {
            f"sed -i 's/a/b/' {outside}/x.txt": os.path.join(outside, "x.txt"),
            f"sed -n '/x/w {outside}/log.txt' in.txt": os.path.join(outside, "log.txt"),
            f"sed -n '/start/,/end/w {outside}/range.txt' in.txt": os.path.join(outside, "range.txt"),
            f"sed -n '/x/{{w {outside}/group.txt}}' in.txt": os.path.join(outside, "group.txt"),
            f"find . -fprint0 {outside}/list.bin": os.path.join(outside, "list.bin"),
            f"find . -fls {outside}/meta.txt": os.path.join(outside, "meta.txt"),
        }
        for command, expected in cases.items():
            writes = [t for t in self._t(command, ws) if t.op == "write"]
            assert writes, command
            assert writes[0].resolved == os.path.realpath(expected), command
        # 纯读形态仍然无写目标
        for command in ("sed -n 1,40p a.py", "sed 's/a/b/' in.txt", "find . -name '*.py'"):
            assert self._t(command, ws) == [], command

    def test_cd_outside_then_relative(self, tmp_path):
        ws = str(tmp_path)
        outside = os.path.realpath(os.path.join(str(tmp_path.parent), "out"))
        targets = self._t(f"cd {outside} && rm x.txt", ws)
        assert len(targets) == 1
        assert targets[0].resolved == os.path.realpath(os.path.join(outside, "x.txt"))

    def test_cd_inside_then_write(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("cd sub && touch new.txt", ws)
        assert len(targets) == 1
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "sub", "new.txt"))

    def test_quoted_path_with_space(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t('rm "my dir/a file.txt"', ws)
        assert len(targets) == 1
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "my dir", "a file.txt"))

    def test_read_only_command_no_targets(self, tmp_path):
        ws = str(tmp_path)
        assert self._t("cat x.txt", ws) == []
        assert self._t("ls -la", ws) == []

    def test_comment_ignored(self, tmp_path):
        assert self._t("echo done # rm /outside/y", str(tmp_path)) == []

    def test_gitbash_drive_form(self, tmp_path):
        targets = self._t("rm /e/tmp/x.txt", str(tmp_path))
        assert len(targets) == 1
        assert targets[0].resolved.lower().startswith("e:\\tmp\\x.txt")

    def test_dd_of_write(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("dd if=in.bin of=out.bin", ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "out.bin"))

    def test_tee_writes(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("echo hi | tee out.log", ws)
        assert [t.op for t in targets] == ["write"]

    def test_cp_t_target_directory(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("cp -t dest a.txt b.txt", ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "dest"))


# ─── 单元：pwsh 提取 ─────────────────────────────────────────────


class TestExtractPwsh:
    def _t(self, command, cwd, initial_dir=None):
        return collect_shell_targets(command, "pwsh", cwd=cwd, initial_dir=initial_dir or cwd)

    def test_remove_item_path(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("Remove-Item -Path out\\x.txt -Recurse -Force", ws)
        assert [t.op for t in targets] == ["delete"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "out", "x.txt"))

    def test_new_item(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("New-Item -ItemType Directory -Path build", ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "build"))

    def test_set_content(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("Set-Content -Path out.txt -Value 'hi'", ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "out.txt"))

    def test_copy_item_destination(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("Copy-Item -Path a.txt -Destination b.txt", ws)
        assert [t.op for t in targets] == ["write"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "b.txt"))

    def test_out_file(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("Get-Process | Out-File -FilePath out.txt", ws)
        assert [t.op for t in targets] == ["write"]

    def test_windows_backslash_preserved(self, tmp_path):
        targets = self._t("Remove-Item C:\\Users\\x\\f.txt", str(tmp_path))
        assert len(targets) == 1
        assert targets[0].resolved.lower() == os.path.realpath("C:\\Users\\x\\f.txt").lower()

    def test_cd_then_remove(self, tmp_path):
        ws = str(tmp_path)
        outside = os.path.realpath(os.path.join(str(tmp_path.parent), "out"))
        targets = self._t(f"Set-Location {outside}; Remove-Item x.txt", ws)
        assert len(targets) == 1
        assert targets[0].resolved == os.path.realpath(os.path.join(outside, "x.txt"))

    def test_redirect_null_ignored(self, tmp_path):
        """``> $null`` 是丢弃输出，不是动态写目标。"""
        assert self._t("chcp 65001 > $null; tracert 223.5.5.5", str(tmp_path)) == []
        assert self._t("Get-Process 2>$null | Out-Null", str(tmp_path)) == []


# ─── 集成：BashTool.execute 路径门 ───────────────────────────────


class TestBashExecuteGate:
    def _tool(self, cwd, store=None):
        return BashTool(cwd=cwd, permission_store=store)

    def test_outside_write_placeholder(self, test_workspace, tmp_path):
        tool = self._tool(test_workspace, PermissionStore())
        outside = tmp_path / "o.txt"
        result = tool.execute(command=f"touch {outside}", timeout=5)
        assert result.conclusion == Await(kind="approval")
        assert not result.error
        # 统一占位：命令级卡片携带完整命令，越界目标在 targets 证据里
        assert result.meta[META_KEY]["kind"] == "command"
        assert result.meta[META_KEY]["command"] == f"touch {outside}"
        targets = result.meta[META_KEY]["targets"]
        assert any(not t["inside_workspace"] and t["decision_id"] for t in targets)

    def test_outside_delete_placeholder(self, test_workspace, tmp_path):
        tool = self._tool(test_workspace, PermissionStore())
        outside = tmp_path / "o.txt"
        result = tool.execute(command=f"rm {outside}", timeout=5)
        assert result.conclusion == Await(kind="approval")
        assert result.meta[META_KEY]["kind"] == "command"
        targets = result.meta[META_KEY]["targets"]
        assert any(not t["inside_workspace"] and t["decision_id"] for t in targets)

    def test_inside_write_runs(self, test_workspace, monkeypatch):
        tool = self._tool(test_workspace, PermissionStore())
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout: ToolResult("ran"))
        result = tool.execute(command="touch inside.txt", timeout=5)
        assert result.output == "ran"
        assert not result.error

    def test_approved_path_allows(self, test_workspace, tmp_path, monkeypatch):
        store = PermissionStore()
        tool = self._tool(test_workspace, store)
        outside = tmp_path / "o.txt"
        policy = PathPolicy(workspace_root=test_workspace, cwd=test_workspace, permission_store=store)
        did = policy.decision_id(PathTarget(OP_WRITE, str(outside), resolved=policy.resolve(str(outside))))
        store.approve(did, str(outside), kind="path:write")
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout: ToolResult("ran"))
        result = tool.execute(command=f"touch {outside}", timeout=5)
        assert result.output == "ran"

    def test_no_store_outside_deny(self, test_workspace, tmp_path):
        tool = self._tool(test_workspace)
        outside = tmp_path / "o.txt"
        result = tool.execute(command=f"touch {outside}", timeout=5)
        assert result.error is True

    def test_whole_command_approved_skips_path_gate(self, test_workspace, monkeypatch):
        store = PermissionStore()
        store.approve(permission_decision_id("rm -rf /tmp/x"), "rm -rf /tmp/x")
        tool = self._tool(test_workspace, store)
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout: ToolResult("ran"))
        result = tool.execute(command="rm -rf /tmp/x", timeout=5)
        assert result.output == "ran"
        assert not result.error

    def test_deny_keyword_first(self, test_workspace):
        tool = self._tool(test_workspace, PermissionStore())
        result = tool.execute(command="rm -rf /", timeout=5)
        assert result.conclusion == Await(kind="approval")
        assert "rm -rf /" in result.meta[META_KEY]["command"]

    def test_working_dir_outside_gate(self, test_workspace, tmp_path):
        tool = self._tool(test_workspace, PermissionStore())
        outside = tmp_path / "odir"
        outside.mkdir()
        result = tool.execute(command="ls", working_dir=str(outside), timeout=5)
        assert result.conclusion == Await(kind="approval")
        # working_dir 目标折叠进统一命令级占位
        assert result.meta[META_KEY]["kind"] == "command"
        targets = result.meta[META_KEY]["targets"]
        assert any(not t["inside_workspace"] and t["decision_id"] for t in targets)

    def test_working_dir_inside_runs(self, test_workspace, monkeypatch):
        tool = self._tool(test_workspace, PermissionStore())
        os.makedirs(os.path.join(test_workspace, "sub"), exist_ok=True)
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout: ToolResult("ran"))
        result = tool.execute(command="ls", working_dir="sub", timeout=5)
        assert result.output == "ran"


class TestPwshExecuteGate:
    def test_outside_remove_placeholder(self, test_workspace, tmp_path):
        tool = PwshTool(cwd=test_workspace, permission_store=PermissionStore())
        outside = tmp_path / "o.txt"
        result = tool.execute(command=f"Remove-Item {outside}", timeout=5)
        assert result.conclusion == Await(kind="approval")
        assert result.meta[META_KEY]["kind"] == "command"
        targets = result.meta[META_KEY]["targets"]
        assert any(not t["inside_workspace"] and t["decision_id"] for t in targets)

    def test_inside_write_runs(self, test_workspace, monkeypatch):
        tool = PwshTool(cwd=test_workspace, permission_store=PermissionStore())
        monkeypatch.setattr(tool, "_run_pwsh", lambda command, timeout: ToolResult("ran"))
        result = tool.execute(command="New-Item -ItemType File out.txt", timeout=5)
        assert result.output == "ran"
        assert not result.error


# ─── 临时目录安全区：bash /tmp（usertemp 挂载）────────────────────


class TestTempZoneBash:
    def _t(self, command, cwd):
        return collect_shell_targets(command, "bash", cwd=cwd, initial_dir=cwd)

    def test_redirect_tmp_maps_to_temp(self, tmp_path):
        targets = self._t("echo hi > /tmp/out.txt", str(tmp_path))
        assert len(targets) == 1
        assert targets[0].resolved == os.path.realpath(
            os.path.join(os.environ["TEMP"], "out.txt"))

    def test_tmp_bare_target(self, tmp_path):
        targets = self._t("cp a.txt /tmp", str(tmp_path))
        assert targets[0].resolved == os.path.realpath(os.environ["TEMP"])

    def test_tmp_nested(self, tmp_path):
        targets = self._t("rm -rf /tmp/build/x", str(tmp_path))
        assert targets[0].resolved == os.path.realpath(
            os.path.join(os.environ["TEMP"], "build", "x"))

    def test_cd_tmp_then_relative(self, tmp_path):
        targets = self._t("cd /tmp && touch a.txt", str(tmp_path))
        assert targets[0].resolved == os.path.realpath(
            os.path.join(os.environ["TEMP"], "a.txt"))

    def test_tmp_delete_allowed(self, tmp_path):
        targets = self._t("rm -rf /tmp/build", str(tmp_path))
        policy = PathPolicy(workspace_root=str(tmp_path), permission_store=PermissionStore())
        assert policy.status(targets[0]) == "allow"

    def test_tmpx_not_mapped_still_gated(self, tmp_path):
        targets = self._t("echo hi > /tmpx/out.txt", str(tmp_path))
        policy = PathPolicy(workspace_root=str(tmp_path), permission_store=PermissionStore())
        assert policy.status(targets[0]) == "needs_approval"

    def test_working_dir_tmp_allowed(self, test_workspace, monkeypatch):
        tool = BashTool(cwd=test_workspace, permission_store=PermissionStore())
        monkeypatch.setattr(tool, "_run_bash", lambda command, timeout: ToolResult("ran"))
        result = tool.execute(command="ls", working_dir="/tmp", timeout=5)
        assert result.output == "ran"
        assert not result.error


# ─── 临时目录安全区：pwsh $env:TEMP ──────────────────────────────


class TestTempZonePwsh:
    def _t(self, command, cwd):
        return collect_shell_targets(command, "pwsh", cwd=cwd, initial_dir=cwd)

    def test_env_temp_static(self, tmp_path):
        targets = self._t("Set-Content -Path $env:TEMP\\foo.txt -Value x", str(tmp_path))
        assert len(targets) == 1
        assert targets[0].resolved == os.path.realpath(
            os.path.join(os.environ["TEMP"], "foo.txt"))

    def test_braced_env_temp(self, tmp_path):
        targets = self._t("Set-Content -Path ${env:TEMP}\\foo.txt -Value x", str(tmp_path))
        assert targets[0].resolved == os.path.realpath(
            os.path.join(os.environ["TEMP"], "foo.txt"))

    def test_env_tmp_alias(self, tmp_path):
        targets = self._t("Out-File -FilePath $env:TMP\\out.log", str(tmp_path))
        assert targets[0].resolved == os.path.realpath(
            os.path.join(os.environ["TEMP"], "out.log"))

    def test_env_temp_bare(self, tmp_path):
        targets = self._t("Copy-Item a.txt -Destination $env:TEMP", str(tmp_path))
        assert targets[0].resolved == os.path.realpath(os.environ["TEMP"])

    def test_env_temp_with_var_stays_dynamic(self, tmp_path):
        targets = self._t("Set-Content -Path $env:TEMP\\$name.txt", str(tmp_path))
        assert targets[0].dynamic is True
        assert targets[0].resolved is None

    def test_env_temperature_prefix_not_matched(self, tmp_path):
        targets = self._t("Set-Content -Path $env:TEMPERATURE\\x.txt", str(tmp_path))
        assert targets[0].dynamic is True

    def test_env_temp_status_allow(self, tmp_path):
        targets = self._t("Set-Content -Path $env:TEMP\\foo.txt -Value x", str(tmp_path))
        policy = PathPolicy(workspace_root=str(tmp_path), permission_store=PermissionStore())
        assert policy.status(targets[0]) == "allow"


# ─── 单元：读目标提取 ───────────────────────────────────────────


class TestExtractReadTargets:
    def _t(self, command, cwd, initial_dir=None):
        from core.security.shell_targets import collect_shell_read_targets

        return collect_shell_read_targets(command, "bash", cwd=cwd, initial_dir=initial_dir or cwd)

    def test_cat_paths(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("cat a.txt b.txt", ws)
        assert [t.op for t in targets] == ["read", "read"]
        assert targets[0].resolved == os.path.realpath(os.path.join(ws, "a.txt"))

    def test_head_is_read(self, tmp_path):
        targets = self._t("head -n 5 out.log", str(tmp_path))
        assert len(targets) == 1 and targets[0].op == "read"

    def test_echo_is_not_read(self, tmp_path):
        """echo 的参数是字面文本，不是路径——不能收集。"""
        assert self._t("echo hello", str(tmp_path)) == []

    def test_grep_skips_pattern(self, tmp_path):
        targets = self._t("grep -rn foo src/a.py", str(tmp_path))
        assert len(targets) == 1
        assert targets[0].resolved.endswith(os.path.join("src", "a.py"))

    def test_rg_skips_pattern(self, tmp_path):
        targets = self._t("rg 'def main' app.py", str(tmp_path))
        assert len(targets) == 1
        assert targets[0].resolved.endswith("app.py")

    def test_sed_skips_script(self, tmp_path):
        targets = self._t("sed 's/a/b/' input.txt", str(tmp_path))
        assert len(targets) == 1
        assert targets[0].resolved.endswith("input.txt")

    def test_sed_inplace_is_not_read(self, tmp_path):
        """sed -i 是原地写，读表不收集（写侧也不收，交给默认策略）。"""
        assert self._t("sed -i 's/a/b/' input.txt", str(tmp_path)) == []

    def test_find_only_root(self, tmp_path):
        targets = self._t("find src -name '*.py'", str(tmp_path))
        assert len(targets) == 1
        assert targets[0].resolved == os.path.realpath(os.path.join(str(tmp_path), "src"))

    def test_follows_cd(self, tmp_path):
        targets = self._t("cd sub && cat a.txt", str(tmp_path))
        assert targets[0].resolved == os.path.realpath(os.path.join(str(tmp_path), "sub", "a.txt"))

    def test_dynamic_stays_dynamic(self, tmp_path):
        targets = self._t("cat $HOME/.ssh/id_rsa", str(tmp_path))
        assert targets[0].dynamic is True
        assert targets[0].resolved is None

    def test_pwsh_get_content(self, tmp_path):
        from core.security.shell_targets import collect_shell_read_targets

        targets = collect_shell_read_targets("Get-Content a.txt", "pwsh", str(tmp_path), str(tmp_path))
        assert len(targets) == 1 and targets[0].op == "read"


class TestReadTargetPolicy:
    """命令裁决里读目标按 outside.read 生效（此前 shell 读完全不判）。"""

    def _policy(self, tmp_path, outside_read="ask"):
        from core.approval.permission_settings import PermissionConfig
        from core.security.permission_policy import PermissionResolver

        return PermissionResolver(
            PermissionConfig.from_dict({"default_mode": "allow", "outside": {"read": outside_read}}),
            None, PermissionStore(),
            workspace_root=str(tmp_path), cwd=str(tmp_path),
        )

    def test_outside_read_asks(self, tmp_path):
        policy = self._policy(tmp_path)
        assert policy.command_verdict("bash", "cat /etc/passwd").action == "ask"

    def test_outside_read_deny(self, tmp_path):
        policy = self._policy(tmp_path, outside_read="deny")
        assert policy.command_verdict("bash", "cat /etc/passwd").action == "deny"

    def test_inside_read_allowed(self, tmp_path):
        policy = self._policy(tmp_path)
        assert policy.command_verdict("bash", "cat inside.txt").action == "allow"

    def test_outside_read_allow(self, tmp_path):
        policy = self._policy(tmp_path, outside_read="allow")
        assert policy.command_verdict("bash", "cat /etc/passwd").action == "allow"

    def test_glob_read_inside_workspace_allowed(self, tmp_path):
        """区内通配符读目标按前缀在安全区放行（此前一律「动态路径」出卡）。"""
        policy = self._policy(tmp_path, outside_read="ask")
        assert policy.command_verdict("bash", "ls -la *.md").action == "allow"

    def test_glob_read_outside_follows_policy(self, tmp_path):
        """区外通配符读目标按 outside.read 裁决，不再无条件出卡。"""
        assert self._policy(tmp_path, "ask").command_verdict(
            "bash", "ls /var/log/*.log").action == "ask"
        assert self._policy(tmp_path, "allow").command_verdict(
            "bash", "ls /var/log/*.log").action == "allow"

    def test_dynamic_read_follows_outside_read(self, tmp_path):
        """变量拼出的读路径同样按 outside.read（allow 时放行）。"""
        assert self._policy(tmp_path, "allow").command_verdict(
            "bash", "cat $HOME/x").action == "allow"

    def test_approved_command_with_dynamic_read_does_not_reprompt(self, tmp_path):
        """整条命令已批准时，动态读目标不再弹卡（与写/删同口径）。"""
        from core.security.permission_rules import PermissionRules

        rules_path = tmp_path / "r.json"
        rules_path.write_text(
            '{"version":1,"rules":[{"id":"r1","enabled":true,"decision":"allow",'
            '"source":"user","tool":"bash","kind":"command",'
            '"match":{"type":"exact","value":"cat $HOME/x"}}],"constraints":[]}',
            encoding="utf-8",
        )
        from core.approval.permission_settings import PermissionConfig
        from core.security.permission_policy import PermissionResolver

        policy = PermissionResolver(
            PermissionConfig.from_dict({"default_mode": "ai", "outside": {"read": "ask"}}),
            PermissionRules(rules_path), PermissionStore(),
            workspace_root=str(tmp_path), cwd=str(tmp_path),
        )
        assert policy.command_verdict("bash", "cat $HOME/x").action == "allow"


class TestReadTargetOptions:
    def _t(self, command, cwd):
        from core.security.shell_targets import collect_shell_read_targets

        return collect_shell_read_targets(command, "bash", cwd=cwd, initial_dir=cwd)

    def test_grep_with_value_flags(self, tmp_path):
        targets = self._t("grep -A 3 -B 1 -n foo a.txt", str(tmp_path))
        assert [os.path.basename(t.resolved) for t in targets] == ["a.txt"]

    def test_grep_pattern_via_dash_e(self, tmp_path):
        targets = self._t("grep -e 'foo bar' a.txt b.txt", str(tmp_path))
        assert [os.path.basename(t.resolved) for t in targets] == ["a.txt", "b.txt"]

    def test_sed_script_via_dash_e(self, tmp_path):
        targets = self._t("sed -e 's/a/b/' input.txt", str(tmp_path))
        assert [os.path.basename(t.resolved) for t in targets] == ["input.txt"]

    def test_sort_key_option(self, tmp_path):
        targets = self._t("sort -k 2 data.txt", str(tmp_path))
        assert [os.path.basename(t.resolved) for t in targets] == ["data.txt"]

    def test_redirect_discard_is_readonly(self):
        from core.security.permission_rules import is_readonly_command

        assert is_readonly_command("bash", "ls -la 2>/dev/null")
        assert not is_readonly_command("bash", "ls -la > out.txt")

    def test_fd_dup_redirect_is_readonly(self):
        """``2>&1`` / ``>&2`` 是 fd 复制，不写文件，不能把只读命令判成非只读。"""
        from core.security.permission_rules import is_readonly_command

        assert is_readonly_command("bash", "ls 2>&1")
        assert is_readonly_command("bash", "ls 2>&1 | head")
        assert is_readonly_command("bash", "echo x >&2")
        assert is_readonly_command("bash", "ls >&1")
        assert is_readonly_command("bash", "ls >&-")

    def test_gt_amp_file_is_not_readonly(self):
        """``>& file`` 写真实文件：只读白名单不得放行。"""
        from core.security.permission_rules import is_readonly_command

        for command in (
            "ls >& out.txt",
            "ls >&out.txt",
            "ls 2>&1 >& out.txt",
            "echo hi >& out.txt",
        ):
            assert not is_readonly_command("bash", command), command

    def test_combined_redirect_target_collected(self, tmp_path):
        """``&>`` / ``&>>`` 合并重定向的写目标不能丢。"""
        from core.security.permission_rules import is_readonly_command
        from core.security.shell_targets import collect_shell_targets

        for command in ("echo hi &> out.txt", "echo hi &>> out.txt"):
            targets = collect_shell_targets(command, "bash", str(tmp_path), str(tmp_path))
            assert [t.raw for t in targets] == ["out.txt"]
            assert not is_readonly_command("bash", command)

    def test_combined_redirect_amp_not_read(self, tmp_path):
        """``cat x &> out.txt`` 的 ``&`` 是重定向记号，不是读目标。"""
        assert [t.raw for t in self._t("cat x &> out.txt", str(tmp_path))] == ["x"]

    def test_background_amp_still_splits(self, tmp_path):
        from core.security.command_lexer import _split_segments

        assert _split_segments("echo a & echo b", "bash") == ["echo a", "echo b"]

    def test_fd_dup_not_write_target(self, tmp_path):
        """``rm x 2>&1`` 的 ``2``/``&1`` 不是删目标（pytest 同源噪声）。"""
        from core.security.shell_targets import collect_shell_targets

        for command in ("rm x 2>&1", "cp a b 2>&1", "mv a b 2>&1"):
            targets = collect_shell_targets(command, "bash", str(tmp_path), str(tmp_path))
            assert all(t.raw not in ("2", "&1") for t in targets)

    def test_fd_dup_not_write_target_pwsh(self, tmp_path):
        from core.security.shell_targets import collect_shell_targets

        for command in ("Remove-Item x 2>&1", "Copy-Item a b 2>&1"):
            targets = collect_shell_targets(command, "pwsh", str(tmp_path), str(tmp_path))
            assert all(t.raw not in ("2", "&1") for t in targets)

    def test_redirect_fd_and_target_not_read(self, tmp_path):
        """``2>/dev/null`` 的 fd 与重定向目标是重定向记号，不是读目标。"""
        from core.security.shell_targets import collect_shell_read_targets

        assert self._t("ls -la 2>/dev/null", str(tmp_path)) == []
        assert self._t("cat > out.txt", str(tmp_path)) == []
        pwsh_read = collect_shell_read_targets(
            "Get-Content x 2>&1", "pwsh", str(tmp_path), str(tmp_path))
        assert [t.raw for t in pwsh_read] == ["x"]

    def test_glob_operand_keeps_static_prefix(self, tmp_path):
        ws = str(tmp_path)
        targets = self._t("ls *.md", ws)
        assert targets[0].resolved is None
        assert targets[0].static_prefix == os.path.realpath(ws)

    def test_glob_in_subdir_prefix(self, tmp_path):
        targets = self._t("grep -n x core/browser/*.py", str(tmp_path))
        assert targets[0].static_prefix == os.path.realpath(
            os.path.join(str(tmp_path), "core", "browser"))

    def test_glob_prefix_skipped_when_dynamic_var(self, tmp_path):
        """变量/命令替换无法静态确认，仍为 opaque。"""
        targets = self._t("cat $HOME/*.md", str(tmp_path))
        assert targets[0].static_prefix is None
