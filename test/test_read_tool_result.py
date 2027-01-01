"""Tests for read_tool_result tool."""

from pathlib import Path
from unittest.mock import MagicMock


class TestReadToolResult:
    """read_tool_result tool tests."""

    def test_reads_compacted_result(self, test_workspace):
        """Should read tool result file from session directory."""
        from core.tools.read_tool_result import ReadToolResultTool

        # Create mock session manager
        test_workspace = Path(test_workspace)
        session_dir = test_workspace / "sessions" / "abc123"
        session_dir.mkdir(parents=True, exist_ok=True)

        # Create a test tool result file
        tool_use_id = "toolu_test123"
        result_file = session_dir / f"{tool_use_id}.txt"
        result_file.write_text("Original tool output content", encoding="utf-8")

        mock_sm = MagicMock()
        mock_sm.session_dir = session_dir

        tool = ReadToolResultTool(cwd=str(test_workspace), session=mock_sm)
        result = tool.execute(tool_use_id=tool_use_id)

        assert not result.is_error
        assert "Original tool output content" in result.output

    def test_file_not_found(self, test_workspace):
        """Should return error when file doesn't exist."""
        from core.tools.read_tool_result import ReadToolResultTool

        test_workspace = Path(test_workspace)
        session_dir = test_workspace / "sessions" / "abc123"
        session_dir.mkdir(parents=True, exist_ok=True)

        mock_sm = MagicMock()
        mock_sm.session_dir = session_dir

        tool = ReadToolResultTool(cwd=str(test_workspace), session=mock_sm)
        result = tool.execute(tool_use_id="nonexistent_id")

        assert result.is_error
        assert "not found" in result.output.lower()

    def test_searches_exec_directories(self, test_workspace):
        """Should search exec_* subdirectories for Agent results."""
        from core.tools.read_tool_result import ReadToolResultTool

        test_workspace = Path(test_workspace)
        session_dir = test_workspace / "sessions" / "abc123"
        exec_dir = session_dir / "exec_001"
        exec_dir.mkdir(parents=True)

        # Create file in exec directory
        tool_use_id = "toolu_agent123"
        result_file = exec_dir / f"{tool_use_id}.txt"
        result_file.write_text("Agent tool output", encoding="utf-8")

        mock_sm = MagicMock()
        mock_sm.session_dir = session_dir

        tool = ReadToolResultTool(cwd=str(test_workspace), session=mock_sm)
        result = tool.execute(tool_use_id=tool_use_id)

        assert not result.is_error
        assert "Agent tool output" in result.output

    def test_empty_output(self, test_workspace):
        """Should handle empty file gracefully."""
        from core.tools.read_tool_result import ReadToolResultTool

        test_workspace = Path(test_workspace)
        session_dir = test_workspace / "sessions" / "abc123"
        session_dir.mkdir(parents=True, exist_ok=True)

        tool_use_id = "toolu_empty"
        result_file = session_dir / f"{tool_use_id}.txt"
        result_file.write_text("", encoding="utf-8")

        mock_sm = MagicMock()
        mock_sm.session_dir = session_dir

        tool = ReadToolResultTool(cwd=str(test_workspace), session=mock_sm)
        result = tool.execute(tool_use_id=tool_use_id)

        assert not result.is_error
        assert "empty" in result.output.lower()

    def test_no_session_manager(self, test_workspace):
        """Should return error when session_manager is not available."""
        from core.tools.read_tool_result import ReadToolResultTool

        test_workspace = Path(test_workspace)
        tool = ReadToolResultTool(cwd=str(test_workspace), session=None)
        result = tool.execute(tool_use_id="toolu_test")

        assert result.is_error
        assert "not available" in result.output.lower()

    def test_offset_limit_pagination(self, test_workspace):
        """offset/limit 应返回指定字符区间并给出下一段 offset。"""
        from core.tools.read_tool_result import ReadToolResultTool

        test_workspace = Path(test_workspace)
        session_dir = test_workspace / "sessions" / "abc123"
        session_dir.mkdir(parents=True, exist_ok=True)
        content = "0123456789" * 10  # 100 chars
        tool_use_id = "toolu_page"
        (session_dir / f"{tool_use_id}.txt").write_text(content, encoding="utf-8")

        mock_sm = MagicMock()
        mock_sm.session_dir = session_dir
        tool = ReadToolResultTool(cwd=str(test_workspace), session=mock_sm)

        result = tool.execute(tool_use_id=tool_use_id, offset=10, limit=20)
        assert not result.is_error
        assert "chars 10-30 of 100" in result.output
        assert content[10:30] in result.output
        assert "offset=30" in result.output

    def test_byte_budget_keeps_output_inline(self, test_workspace):
        """中文大结果按字节预算切片，整段输出不超过 9000 字节。"""
        from core.tools.read_tool_result import ReadToolResultTool

        test_workspace = Path(test_workspace)
        session_dir = test_workspace / "sessions" / "abc123"
        session_dir.mkdir(parents=True, exist_ok=True)
        tool_use_id = "toolu_cjk"
        (session_dir / f"{tool_use_id}.txt").write_text("中" * 4000, encoding="utf-8")

        mock_sm = MagicMock()
        mock_sm.session_dir = session_dir
        tool = ReadToolResultTool(cwd=str(test_workspace), session=mock_sm)

        result = tool.execute(tool_use_id=tool_use_id, offset=0, limit=4000)
        assert not result.is_error
        assert "byte-trimmed" in result.output
        assert len(result.output.encode("utf-8")) <= 9000
        # 必须保留分页指引，否则模型无法继续读
        assert "继续读取请调用" in result.output

    def test_offset_beyond_end(self, test_workspace):
        """offset 越过末尾时返回错误并给出总长度。"""
        from core.tools.read_tool_result import ReadToolResultTool

        test_workspace = Path(test_workspace)
        session_dir = test_workspace / "sessions" / "abc123"
        session_dir.mkdir(parents=True, exist_ok=True)
        tool_use_id = "toolu_short"
        (session_dir / f"{tool_use_id}.txt").write_text("abc", encoding="utf-8")

        mock_sm = MagicMock()
        mock_sm.session_dir = session_dir
        tool = ReadToolResultTool(cwd=str(test_workspace), session=mock_sm)

        result = tool.execute(tool_use_id=tool_use_id, offset=10)
        assert result.is_error
        assert "3 characters" in result.output


class TestReadToolResultNewFormat:
    def test_reads_tool_results_dir_by_id(self, tmp_path):
        from core.session.session_format import derive_tool_result_path
        from core.tools.read_tool_result import ReadToolResultTool

        session_dir = tmp_path / "sessions" / "abc"
        result_path = derive_tool_result_path(session_dir, "toolu_new", "txt")
        result_path.parent.mkdir(parents=True)
        result_path.write_text("new format result", encoding="utf-8")
        mock_sm = MagicMock()
        mock_sm.session_dir = session_dir

        tool = ReadToolResultTool(cwd=str(tmp_path), session=mock_sm)
        result = tool.execute(tool_use_id="toolu_new")

        assert not result.is_error
        assert "new format result" in result.output

    def test_arbitrary_id_reads_deterministic_file(self, tmp_path):
        from core.session.session_format import derive_tool_result_path, safe_filename
        from core.tools.read_tool_result import ReadToolResultTool

        session_dir = tmp_path / "sessions" / "abc"
        bad_id = "../../weird id"
        result_path = derive_tool_result_path(session_dir, bad_id, "txt")
        assert result_path.parent == session_dir / "tool-results"
        assert result_path.name == f"{safe_filename(bad_id)}.txt"
        result_path.parent.mkdir(parents=True)
        result_path.write_text("deterministic content", encoding="utf-8")
        mock_sm = MagicMock()
        mock_sm.session_dir = session_dir

        tool = ReadToolResultTool(cwd=str(tmp_path), session=mock_sm)
        result = tool.execute(tool_use_id=bad_id)

        assert not result.is_error
        assert "deterministic content" in result.output
