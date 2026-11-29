"""工具结果的结构化 meta 测试。

前端结果摘要只读 meta 里的计数与耗时，不解析文本，因此这些字段属于
UI 契约；改动工具返回结构时先确保这里的断言仍然成立。
"""


class TestToolResultMeta:
    """各工具在 ToolResult.meta 里提供展示所需的确定性字段。"""

    def test_read_meta_lines(self, tools):
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="meta_read.txt", content="a\nb\nc\n")

        read_tool = get_tool_by_name(tools, "read")
        result = read_tool.execute(file_path="meta_read.txt")
        assert not result.error
        assert result.meta["lines_shown"] == 3
        assert result.meta["total_lines"] == 3

    def test_write_meta_lines(self, tools):
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        result = write_tool.execute(file_path="meta_write.txt", content="one\ntwo\n")
        assert not result.error
        assert result.meta["lines"] == 2
        assert result.meta["bytes"] == 8

    def test_edit_meta_replacements(self, tools):
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="meta_edit.txt", content="x x x")

        edit_tool = get_tool_by_name(tools, "edit")
        result = edit_tool.execute(
            file_path="meta_edit.txt", old_text="x", new_text="y", replace_all=True
        )
        assert not result.error
        assert result.meta["replacements"] == 3

    def test_grep_meta_counts(self, tools):
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="meta_grep.txt", content="needle\nother\nneedle\n")

        grep_tool = get_tool_by_name(tools, "grep")
        result = grep_tool.execute(
            pattern="needle", path="meta_grep.txt", output_mode="content"
        )
        assert not result.error
        assert result.meta["num_matches"] == 2
        assert result.meta["num_files"] == 1

    def test_grep_meta_ignores_colons_in_content(self, tools):
        """正文里的时间戳（12:34:56）不能被误判成文件分隔符。"""
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(
            file_path="meta_timestamps.log",
            content="ERROR at 12:34:56 failed\nERROR at 12:35:00 failed\n",
        )

        grep_tool = get_tool_by_name(tools, "grep")
        result = grep_tool.execute(
            pattern="ERROR", path="meta_timestamps.log", output_mode="content"
        )
        assert not result.error
        assert result.meta["num_matches"] == 2
        assert result.meta["num_files"] == 1

    def test_glob_meta_count(self, tools):
        from core.tools import get_tool_by_name

        write_tool = get_tool_by_name(tools, "write")
        write_tool.execute(file_path="globmeta_a.txt", content="a")
        write_tool.execute(file_path="globmeta_b.txt", content="b")

        glob_tool = get_tool_by_name(tools, "glob")
        result = glob_tool.execute(pattern="globmeta_*.txt", path=".")
        assert not result.error
        assert result.meta["num_files"] == 2

        limited = glob_tool.execute(pattern="globmeta_*.txt", path=".", head_limit=1)
        assert not limited.error
        assert limited.meta["num_files"] == 1
        assert limited.meta["total_files"] == 2

    def test_bash_meta_exit_code(self, tools):
        from core.tools import get_tool_by_name

        bash_tool = get_tool_by_name(tools, "bash")
        result = bash_tool.execute(command="echo meta-check")
        assert not result.error
        assert result.meta["exit_code"] == 0
