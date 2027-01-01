"""搜索工具测试"""

import shutil
import subprocess

import pytest


class TestSearchTools:
    """搜索工具测试"""

    def test_grep_tool_basic(self, tools, test_workspace):
        """测试 grep 工具 - 基本搜索"""
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="grep_test.py", content="def hello():\n    print('hello')")

        grep_tool = get_tool_by_name(tools, "grep")
        result = grep_tool.execute(pattern="hello", path=".")
        assert not result.error
        assert "grep_test.py" in result.output
        assert "hello" in result.output.lower()

    def test_grep_tool_case_insensitive(self, tools, test_workspace):
        """测试 grep 工具 - 忽略大小写"""
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="case_test.txt", content="Hello HELLO hello")

        grep_tool = get_tool_by_name(tools, "grep")
        result = grep_tool.execute(pattern="hello", path="case_test.txt", case_insensitive=True)
        assert not result.error
        # 应该找到匹配
        assert "hello" in result.output.lower()

    def test_glob_tool_basic(self, tools, test_workspace):
        """测试 glob 工具 - 基本查找"""
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="find_me.txt", content="Found me!")
        write_tool.execute(file_path="other.py", content="Not me")

        glob_tool = get_tool_by_name(tools, "glob")
        result = glob_tool.execute(pattern="*.txt", path=".")
        assert not result.error
        assert "find_me.txt" in result.output
        assert "other.py" not in result.output

    def test_glob_tool_recursive(self, tools, test_workspace):
        """测试 glob 工具 - 递归查找"""
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="level1/file1.txt", content="L1")
        write_tool.execute(file_path="level1/level2/file2.txt", content="L2")

        glob_tool = get_tool_by_name(tools, "glob")
        result = glob_tool.execute(pattern="*.txt", path=".")
        assert not result.error
        assert "file1.txt" in result.output
        assert "file2.txt" in result.output

    def test_glob_pattern_and_file_type_intersect(self, tools, test_workspace):
        """pattern + file_type 同时给出时必须取交集，不能忽略 pattern。"""
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="sub/a.md", content="a")
        write_tool.execute(file_path="sub/a.txt", content="a")
        write_tool.execute(file_path="other.md", content="b")

        glob_tool = get_tool_by_name(tools, "glob")
        result = glob_tool.execute(pattern="sub/*.md", file_type="md")
        assert not result.error
        assert "sub/a.md" in result.output
        assert "sub/a.txt" not in result.output
        assert "other.md" not in result.output

    def test_glob_explicit_dot_dir(self, tools, test_workspace):
        """显式写进 pattern 的点目录（.cili/tmp）不再被默认忽略。"""
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path=".cili/tmp/hidden.txt", content="hidden")

        glob_tool = get_tool_by_name(tools, "glob")
        result = glob_tool.execute(pattern=".cili/tmp/*.txt")
        assert not result.error
        assert "hidden.txt" in result.output

        # 未显式点名时仍按默认忽略列表跳过
        result = glob_tool.execute(pattern="**/*.txt")
        assert "hidden.txt" not in result.output

    @pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
    def test_glob_and_grep_respect_gitignore(self, tools, test_workspace):
        """git 工作区按 .gitignore 排除；显式点名忽略目录时仍可搜索。"""
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path=".gitignore", content="ignored/\n")
        write_tool.execute(file_path="visible.txt", content="needle")
        write_tool.execute(file_path="ignored/hidden.txt", content="needle")

        subprocess.run(
            ["git", "init", "-q"], cwd=test_workspace, check=True,
            capture_output=True,
        )

        glob_tool = get_tool_by_name(tools, "glob")
        result = glob_tool.execute(pattern="**/*.txt")
        assert "visible.txt" in result.output
        assert "ignored" not in result.output

        # 显式点名被忽略目录：绕过 .gitignore
        result = glob_tool.execute(pattern="ignored/*.txt")
        assert "hidden.txt" in result.output

        grep_tool = get_tool_by_name(tools, "grep")
        result = grep_tool.execute(pattern="needle", path=".")
        assert "visible.txt" in result.output
        assert "hidden.txt" not in result.output

        result = grep_tool.execute(pattern="needle", path="ignored")
        assert "hidden.txt" in result.output

    @pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
    def test_grep_respects_gitignore_in_nested_repo(self, tmp_path):
        """被外层仓库忽略的目录里，自身是 git 仓库的工作区仍按自己的 .gitignore 过滤。

        回归：is_git_ignored 用 path.parent 查外层仓库，工作区在
        workspaces/（被 .gitignore 覆盖）时整个目录被误判为忽略 → grep
        回退到无过滤的 grep -r，泄漏 ignored/ 下的文件。
        """
        from core.tools import create_tools, get_tool_by_name

        outer = tmp_path / "outer"
        outer.mkdir()
        (outer / ".gitignore").write_text("workspaces/\n")
        subprocess.run(["git", "init", "-q"], cwd=outer, check=True,
                       capture_output=True)

        ws = outer / "workspaces" / "proj"
        ws.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=ws, check=True,
                       capture_output=True)
        (ws / ".gitignore").write_text("ignored/\n")
        (ws / "visible.txt").write_text("needle")
        (ws / "ignored").mkdir()
        (ws / "ignored" / "hidden.txt").write_text("needle")

        tools = create_tools(cwd=str(ws), workspace_uuid="test-workspace")
        grep_tool = get_tool_by_name(tools, "grep")

        result = grep_tool.execute(pattern="needle", path=".")
        assert "visible.txt" in result.output
        assert "hidden.txt" not in result.output

    def test_grep_glob_with_dir_component_non_git(self, tmp_path):
        """非 git 目录下带目录成分的 glob 也要命中。

        回归：回退路径把 glob 交给 grep 的 --include，而 --include 只匹配
        basename，`**/sub/*.js` / `sub/*.js` 永不命中，静默返回空。
        """
        from core.tools import create_tools, get_tool_by_name

        (tmp_path / "sub").mkdir()
        (tmp_path / "doc").mkdir()
        (tmp_path / "sub" / "a.js").write_text("needle")
        (tmp_path / "sub" / "b.md").write_text("needle")
        (tmp_path / "doc" / "c.js").write_text("needle")
        (tmp_path / "doc" / "d.txt").write_text("needle")

        grep_tool = get_tool_by_name(
            create_tools(cwd=str(tmp_path), workspace_uuid="test-workspace"), "grep"
        )
        result = grep_tool.execute(
            pattern="needle", path=".", glob="**/{sub,doc}/*.{js,md}",
            output_mode="files_with_matches")
        assert result.error is False
        for name in ("a.js", "b.md", "c.js"):
            assert name in result.output
        assert "d.txt" not in result.output

        # 单组 + 目录成分（不走花括号展开的路径）同样命中
        result = grep_tool.execute(
            pattern="needle", path=".", glob="sub/*.js",
            output_mode="files_with_matches")
        assert "a.js" in result.output
        assert "b.md" not in result.output


class TestSessionSearch:
    """session_search 只索引真实用户文本。"""

    def test_skips_injected_blocks(self, tmp_path, monkeypatch):
        from core.session.session import SessionStore
        from core.tools.session_search import SessionSearchTool

        sessions_dir = tmp_path / "sessions"
        sessions_dir.mkdir()
        # 旧格式会话才会把注入块下标写进 messages.jsonl 行 meta
        session = SessionStore("legacy01", sessions_dir)
        session._new_format = False
        session.name = "S"
        session.add_message("user", [
            {"type": "text", "text": "记忆 baseline：秘密A"},
            {"type": "text", "text": "<project_instructions>秘密B</project_instructions>"},
            {"type": "text", "text": "帮我重构登录模块"},
        ], meta={"injected_blocks": [0, 1], "real_input_block": 2})
        session.add_message("user", [
            {"type": "text", "text": "第一段"},
            {"type": "text", "text": "第二段：把登录按钮改成蓝色"},
        ])
        session.add_message("user", [
            {"type": "text", "text": "记忆 baseline：秘密C"},
        ], meta={"injected_blocks": [0], "real_input_block": 0})
        session.add_message("assistant", "好的")
        session.save(force=True)

        monkeypatch.setattr(
            "core.tools.session_search.get_workspace_sessions_dir",
            lambda _uuid: sessions_dir,
        )
        tool = SessionSearchTool(workspace_uuid="test-ws")
        assert "No historical messages matched" in tool.execute("秘密A").output
        assert "No historical messages matched" in tool.execute("秘密B").output
        assert "No historical messages matched" in tool.execute("秘密C").output
        assert "重构登录" in tool.execute("重构登录").output
        # 多段正文：第二段也要能搜到
        assert "登录按钮" in tool.execute("登录按钮").output
