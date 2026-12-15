# -*- coding: utf-8 -*-
"""sed 脚本正文解析测试。

sed 的写（`w`/`W`）与执行（`e`、`s///e`）藏在脚本正文里，索引/选项看不出来。
按普通正则扫会把 `s/w/e/`、`s/hello/world/` 这类替换文本误判成写，也会漏掉
引号内带空格的脚本。这里按 sed 语法解析，覆盖两处调用方（只读白名单与
目标提取）共用的行为。
"""

from core.security.command_lexer import (
    _lex,
    sed_script_args,
    sed_script_effects,
    sed_script_parts,
)
from core.security.permission_rules import is_readonly_command
from core.security.shell_targets import collect_shell_targets


class TestSedScriptEffects:
    def test_w_command_writes_file(self):
        assert sed_script_effects("w out.txt") == (["out.txt"], False)
        assert sed_script_effects("/x/w C:/evil.txt") == (["C:/evil.txt"], False)
        assert sed_script_effects("1,40w out.txt") == (["out.txt"], False)
        assert sed_script_effects("w>>log.txt") == (["log.txt"], False)

    def test_address_ranges_and_groups(self):
        assert sed_script_effects("/start/,/end/w out.txt") == (["out.txt"], False)
        assert sed_script_effects("0,/re/w out.txt") == (["out.txt"], False)
        assert sed_script_effects("1,40{p; w out.txt}") == (["out.txt"], False)
        assert sed_script_effects("$w out.txt") == (["out.txt"], False)

    def test_s_command_flags(self):
        assert sed_script_effects("s/a/b/; w log.txt") == (["log.txt"], False)
        assert sed_script_effects("s/a/b/e") == ([], True)
        assert sed_script_effects("s/a/b/w out.txt") == (["out.txt"], False)

    def test_e_command_executes(self):
        assert sed_script_effects("1e cat /etc/passwd") == ([], True)

    def test_replacement_text_is_not_a_write(self):
        """`s//` 里的 w/e 是替换文本，不能算写/执行。"""
        for script in ("s/w/e/", "s/hello/world/", "s/a b/c d/", "y/abc/xyz/"):
            assert sed_script_effects(script) == ([], False), script

    def test_plain_read_commands(self):
        for script in ("1,40p", "/start/,/end/p", "/^$/d", "1~2p", "s/foo/bar/p"):
            assert sed_script_effects(script) == ([], False), script


class TestSedScriptParts:
    def test_e_flags_are_scripts(self):
        scripts, idx, files = sed_script_parts(_lex("-e 's/a/b/' -e 'w log' f", "bash"))
        assert scripts == ["s/a/b/", "w log"]
        assert idx == {1, 3}
        assert files == set()

    def test_first_operand_is_script(self):
        scripts, idx, _ = sed_script_parts(_lex("1,40p a.py", "bash"))
        assert scripts == ["1,40p"]
        assert idx == {0}

    def test_f_flag_points_at_a_file(self):
        scripts, _, files = sed_script_parts(_lex("-f script.sed a.txt", "bash"))
        # 正文在 -f 指向的文件里，静态看不到；a.txt 是待处理文件而不是脚本
        assert scripts == []
        assert files == {1}

    def test_sed_script_args_matches_parts(self):
        toks = _lex("-n '/start/,/end/w out.txt' f", "bash")
        assert sed_script_args(toks) == sed_script_parts(toks)[0]


class TestSedCallSitesAgree:
    """只读白名单与目标提取必须对同一命令给出一致的读写判断。"""

    READONLY_CASES = (
        "sed -n '1100,1160p' core/x.py",
        "sed -n '/start/,/end/p' f",
        "sed 's/hello/world/' f",
        "sed -e 's/w/e/' f",
        "sed -e 's/a\\/b/c/' f",
        "sed 'y/abc/xyz/' f",
        "sed '/^$/d' f",
        "sed -n '1~2p' f",
    )

    WRITE_CASES = {
        "sed -n '1,40p' a.py": [],
        "sed 's/a/b/' in.txt": [],
        "sed -i 's/a/b/' x.txt": [("write", "x.txt")],
        "sed 'w out.txt' a.txt": [("write", "out.txt")],
        "sed -n '/x/W /tmp/log' a.txt": [("write", "/tmp/log")],
        "sed -n '/start/,/end/w out.txt' f": [("write", "out.txt")],
        "sed -n '/x/{w C:/evil.txt}' a": [("write", "C:/evil.txt")],
        "sed 's/a/b/; w log.txt' f": [("write", "log.txt")],
        "sed -e 's/a/b/' -e 'w log.txt' in.txt": [("write", "log.txt")],
        "sed -i.bak -e 's/x/y/' -e 's/p/q/' a b": [("write", "a"), ("write", "b")],
    }

    def test_readonly_whitelist(self):
        for command in self.READONLY_CASES:
            assert is_readonly_command("bash", command), command

    def test_target_extraction(self):
        for command, expected in self.WRITE_CASES.items():
            targets = [(t.op, t.raw) for t in collect_shell_targets(command, "bash", ".", ".")]
            assert targets == expected, command

    def test_write_commands_are_not_readonly(self):
        """有 w 目标的命令一律不判只读（否则白名单会跳过路径门）。"""
        for command, expected in self.WRITE_CASES.items():
            if expected:
                assert not is_readonly_command("bash", command), command
            else:
                assert is_readonly_command("bash", command), command
