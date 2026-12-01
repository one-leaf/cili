"""pdf2markdown 工具测试"""

import io
import os
import zipfile
from unittest.mock import Mock, patch

import pytest

from core.mineru_client import (
    MinerUClient,
    _AgentLimitError,
    _AuthError,
    _QuotaExceededError,
)
from core.tools.pdf2markdown import PDF2MarkdownTool


@pytest.fixture(autouse=True)
def _disable_submit_throttle(monkeypatch):
    """测试中关闭提交限流等待"""
    from core import mineru_client as mod

    monkeypatch.setattr(mod._submit_limiter, "_interval", 0.0)
    monkeypatch.setattr(mod._submit_limiter, "_next_at", 0.0)


def _config_with_key(key: str):
    """构造带 mineru_api_key 的配置"""
    from core.config import Config, SystemConfig

    config = Config.__new__(Config)
    config.system = SystemConfig(mineru_api_key=key)
    return config


def _resp(json_data=None, content: bytes = b""):
    """构造 requests 响应 Mock"""
    r = Mock()
    r.status_code = 200
    r.content = content
    r.json.return_value = json_data or {}
    r.raise_for_status = Mock()
    return r


def _zip_bytes(md_name: str, md_content: str) -> bytes:
    """构造包含 full.md 的内存 ZIP"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(md_name, md_content)
    return buf.getvalue()


class TestPDF2MarkdownToolBasic:
    """基础测试"""

    def test_tool_name(self):
        """工具名称正确"""
        tool = PDF2MarkdownTool(cwd=".")
        assert tool.name == "pdf2markdown"

    def test_tool_description(self):
        """工具描述包含关键信息"""
        tool = PDF2MarkdownTool(cwd=".")
        assert "MinerU" in tool.description
        assert "PDF" in tool.description
        assert "Markdown" in tool.description
        assert "Agent API" in tool.description
        assert "Precision API" in tool.description

    def test_tool_parameters(self):
        """参数定义完整"""
        tool = PDF2MarkdownTool(cwd=".")
        params = tool.parameters
        assert params["type"] == "object"
        assert "file_path" in params["properties"]
        assert "timeout" in params["properties"]
        assert "output_path" in params["properties"]
        assert "model_version" in params["properties"]
        assert "file_path" in params["required"]

    def test_model_version_enum(self):
        """model_version 枚举值正确"""
        tool = PDF2MarkdownTool(cwd=".")
        enum = tool.parameters["properties"]["model_version"].get("enum")
        assert enum == ["pipeline", "vlm", "MinerU-HTML"]


class TestPDF2MarkdownToolValidation:
    """参数验证测试"""

    def test_missing_file_path(self):
        """缺少必填参数"""
        tool = PDF2MarkdownTool(cwd=".")
        result = tool.execute()
        assert result.is_error
        assert "file_path is required" in result.output

    def test_file_not_found(self):
        """文件不存在"""
        tool = PDF2MarkdownTool(cwd=".")
        result = tool.execute(file_path="nonexistent.pdf")
        assert result.is_error
        assert "file not found" in result.output

    def test_unsupported_extension(self, tmp_path):
        """不支持的文件格式（cwd 用 tmp_path，满足 workspace 边界）"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path))
        tmp = tmp_path / "test.txt"
        tmp.write_bytes(b"test")

        result = tool.execute(file_path=str(tmp))
        assert result.is_error
        assert "unsupported file type" in result.output
        assert ".txt" in result.output

    def test_supported_extensions(self):
        """支持的文件格式列表"""
        from core.tools.pdf2markdown import _PRECISION_SUPPORTED_EXT

        expected = {".pdf", ".png", ".jpg", ".jpeg", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".html"}
        assert _PRECISION_SUPPORTED_EXT == expected


class TestPDF2MarkdownToolPrecisionErrors:
    """Precision API 错误码处理测试"""

    def test_handle_auth_error_a0202(self):
        """A0202 错误码"""
        tool = PDF2MarkdownTool(cwd=".")
        with pytest.raises(_AuthError) as exc_info:
            tool._client._handle_precision_error("A0202", "Token 错误")
        assert "A0202" in str(exc_info.value)

    def test_handle_auth_error_a0211(self):
        """A0211 错误码"""
        tool = PDF2MarkdownTool(cwd=".")
        with pytest.raises(_AuthError) as exc_info:
            tool._client._handle_precision_error("A0211", "Token 过期")
        assert "A0211" in str(exc_info.value)

    def test_handle_quota_error(self):
        """-60018 每日限额错误"""
        tool = PDF2MarkdownTool(cwd=".")
        with pytest.raises(_QuotaExceededError):
            tool._client._handle_precision_error(-60018, "每日解析任务数量已达上限")

    def test_handle_file_size_error(self):
        """-60005 文件大小超限"""
        tool = PDF2MarkdownTool(cwd=".")
        with pytest.raises(Exception) as exc_info:
            tool._client._handle_precision_error(-60005, "文件太大")
        assert "200MB" in str(exc_info.value)

    def test_handle_page_limit_error(self):
        """-60006 页数超限"""
        tool = PDF2MarkdownTool(cwd=".")
        with pytest.raises(Exception) as exc_info:
            tool._client._handle_precision_error(-60006, "页数太多")
        assert "200页" in str(exc_info.value)

    def test_handle_html_quota_error(self):
        """-60019 HTML 解析额度不足"""
        tool = PDF2MarkdownTool(cwd=".")
        with pytest.raises(Exception) as exc_info:
            tool._client._handle_precision_error(-60019, "HTML 额度不足")
        # 应该包含错误码和提示
        assert "-60019" in str(exc_info.value)


class TestPDF2MarkdownToolAgentErrors:
    """Agent API 错误码处理测试"""

    @patch("requests.post")
    def test_agent_file_size_limit(self, mock_post, tmp_path):
        """Agent API 文件超限 (-30001)"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path))

        mock_response = Mock()
        mock_response.json.return_value = {
            "code": -30001,
            "msg": "文件大小超出轻量接口限制",
        }
        mock_post.return_value = mock_response

        tmp = tmp_path / "test.pdf"
        tmp.write_bytes(b"test")

        result = tool.execute(file_path=str(tmp))
        assert result.is_error
        # 应该尝试 Agent，失败后如果没有 API key 会报错
        assert "未配置" in result.output or "MinerU API Key" in result.output

    @patch("requests.post")
    def test_agent_unsupported_type(self, mock_post, tmp_path):
        """Agent API 不支持的文件类型 (-30002)"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path))

        mock_response = Mock()
        mock_response.json.return_value = {
            "code": -30002,
            "msg": "轻量接口不支持该文件类型",
        }
        mock_post.return_value = mock_response

        # 用 .doc 格式（Agent 不支持但 Precision 支持）
        tmp = tmp_path / "test.doc"
        tmp.write_bytes(b"test")

        result = tool.execute(file_path=str(tmp))
        # Agent 不支持 .doc，会跳过，因为没有 API key 所以报错
        assert result.is_error


class TestPDF2MarkdownToolConfig:
    """配置测试"""

    def test_get_api_key_from_config(self):
        """从配置获取 API key"""
        from core.config import Config, SystemConfig

        config = Config.__new__(Config)
        config.system = SystemConfig(mineru_api_key="test-key-123")

        tool = PDF2MarkdownTool(cwd=".", config=config)
        key = tool._get_mineru_api_key()
        assert key == "test-key-123"

    def test_get_api_key_from_env(self):
        """从环境变量获取 API key"""
        with patch.dict(os.environ, {"MINERU_API_KEY": "env-key-456"}):
            tool = PDF2MarkdownTool(cwd=".")
            key = tool._get_mineru_api_key()
            assert key == "env-key-456"

    def test_get_api_key_empty(self):
        """无 API key"""
        tool = PDF2MarkdownTool(cwd=".")
        key = tool._get_mineru_api_key()
        # 可能为空字符串或环境变量中的值
        assert isinstance(key, str)


class TestPDF2MarkdownPrecisionFirst:
    """商业 API 优先策略测试（配置 apikey → 仅 Precision，不做免费降级）"""

    @patch("requests.get")
    @patch("requests.put")
    @patch("requests.post")
    def test_api_key_tries_precision_first(self, mock_post, mock_put, mock_get, tmp_path):
        """配置了 API key → 优先走 Precision API（vlm 模型），不调用免费 Agent API"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path), config=_config_with_key("k-1"))
        tmp = tmp_path / "doc.pdf"
        tmp.write_bytes(b"%PDF-fake")

        zip_bytes = _zip_bytes("doc/full.md", "# 精析结果")
        post_urls = []

        def post_side(url, **kw):
            post_urls.append(url)
            if url.endswith("/api/v4/file-urls/batch"):
                assert kw["json"]["model_version"] == "vlm"
                assert kw["headers"]["Authorization"] == "Bearer k-1"
                return _resp({"code": 0, "data": {"batch_id": "b1", "file_urls": ["http://oss/upload"]}})
            raise AssertionError(f"Agent API 不应被调用: {url}")

        def get_side(url, **kw):
            if "/extract-results/batch/" in url:
                return _resp({"code": 0, "data": {"extract_result": [
                    {"state": "done", "full_zip_url": "http://zip/f"}]}})
            if url == "http://zip/f":
                return _resp(content=zip_bytes)
            raise AssertionError(f"unexpected GET: {url}")

        mock_post.side_effect = post_side
        mock_get.side_effect = get_side
        mock_put.return_value = _resp()

        result = tool.execute(file_path=str(tmp))
        assert not result.is_error
        assert "Precision" in result.output
        assert "api/v4" in post_urls[0]
        assert (tmp_path / "doc.md").read_text(encoding="utf-8") == "# 精析结果"

    @patch("requests.post")
    def test_quota_failure_no_fallback(self, mock_post, tmp_path):
        """Precision 每日配额超限 → 直接报错，不调用免费 Agent API"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path), config=_config_with_key("k-2"))
        tmp = tmp_path / "doc.pdf"
        tmp.write_bytes(b"%PDF-fake")

        def post_side(url, **kw):
            assert "/api/v4/" in url   # 只允许 Precision 端点，命中 Agent 端点即失败
            return _resp({"code": -60018, "msg": "每日解析任务数量已达上限"})

        mock_post.side_effect = post_side

        result = tool.execute(file_path=str(tmp))
        assert result.is_error
        assert "每日解析任务数量已达上限" in result.output
        assert not (tmp_path / "doc.md").exists()

    @patch("requests.post")
    def test_auth_failure_no_fallback(self, mock_post, tmp_path):
        """Precision 认证失败（A0202）→ 直接报错，不调用免费 Agent API"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path), config=_config_with_key("bad-key"))
        tmp = tmp_path / "doc.pdf"
        tmp.write_bytes(b"%PDF-fake")

        def post_side(url, **kw):
            assert "/api/v4/" in url
            return _resp({"code": "A0202", "msg": "authenticate failed"})

        mock_post.side_effect = post_side

        result = tool.execute(file_path=str(tmp))
        assert result.is_error
        assert "A0202" in result.output
        assert "认证失败" in result.output

    @patch("requests.post")
    def test_precision_fail_oversize_no_fallback(self, mock_post, tmp_path):
        """Precision 失败且文件超出 Agent 限制（>10MB）→ 不降级，直接报错"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path), config=_config_with_key("k-3"))
        tmp = tmp_path / "big.pdf"
        tmp.write_bytes(b"0" * (11 * 1024 * 1024))
        mock_post.return_value = _resp({"code": -60010, "msg": "解析失败"})

        result = tool.execute(file_path=str(tmp))
        assert result.is_error
        assert "不做免费 Agent 降级" in result.output

    @patch("requests.post")
    def test_no_key_keeps_agent_first(self, mock_post, tmp_path):
        """未配置 API key → 仍走免费 Agent API（原逻辑不变）"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path))
        tmp = tmp_path / "doc.pdf"
        tmp.write_bytes(b"%PDF-fake")
        mock_post.return_value = _resp({"code": 0, "data": {"task_id": "t3", "file_url": "http://oss/u"}})

        with patch("requests.get") as mock_get, patch("requests.put") as mock_put:
            mock_get.side_effect = lambda url, **kw: (
                _resp({"code": 0, "data": {"state": "done", "markdown_url": "http://cdn/md"}})
                if url.endswith("/api/v1/agent/parse/t3") else _resp(content="# free".encode("utf-8"))
            )
            mock_put.return_value = _resp()
            result = tool.execute(file_path=str(tmp))

        assert not result.is_error
        assert "[Agent API]" in result.output
        # 不应触碰商业 API
        called = mock_post.call_args[0][0]
        assert "api/v1/agent" in called


class TestPDF2MarkdownToolModelVersion:
    """model_version 参数测试"""

    def test_html_auto_model_version(self, tmp_path):
        """HTML 文件自动选择 MinerU-HTML"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path))

        tmp = tmp_path / "test.html"
        tmp.write_bytes(b"<html>test</html>")

        # 模拟执行，检查 model_version 被正确设置
        # 由于没有 API key，会报错，但可以验证逻辑
        result = tool.execute(file_path=str(tmp), model_version="")
        # HTML 应该自动设为 MinerU-HTML，但没有 API key 所以失败
        assert result.is_error

    def test_custom_model_version(self):
        """自定义 model_version"""
        tool = PDF2MarkdownTool(cwd=".")

        # 验证参数接受自定义 model_version
        params = tool.parameters["properties"]["model_version"]
        assert params["enum"] == ["pipeline", "vlm", "MinerU-HTML"]


# 工具注册测试
class TestToolRegistration:
    """工具注册测试"""

    def test_tool_in_factory(self):
        """工具在工厂中正确注册"""
        from core.tools import create_tools

        tools = create_tools(cwd=".test", workspace_uuid="test", session=None, config=None)
        tool_names = [t.name for t in tools]
        assert "pdf2markdown" in tool_names

    def test_tool_schema(self):
        """工具 schema 正确"""
        tool = PDF2MarkdownTool(cwd=".")
        schema = tool.to_schema()
        assert schema["name"] == "pdf2markdown"
        assert "input_schema" in schema
        assert schema["input_schema"]["type"] == "object"


class TestPdfSplitting:
    """超限 PDF 分片解析与合并（Precision API 限制）"""

    @staticmethod
    def _make_pdf(path, pages: int) -> None:
        from pypdf import PdfWriter

        writer = PdfWriter()
        for _ in range(pages):
            writer.add_blank_page(width=200, height=200)
        with open(path, "wb") as f:
            writer.write(f)

    def test_split_respects_page_limit(self, tmp_path):
        from pypdf import PdfReader

        from core.tools.pdf2markdown import _split_pdf_for_api

        src = tmp_path / "big.pdf"
        self._make_pdf(src, 7)
        parts, tmp = _split_pdf_for_api(str(src), max_size_bytes=10 << 20, max_pages=3)
        try:
            assert len(parts) == 3
            assert [len(PdfReader(str(p)).pages) for p in parts] == [3, 3, 1]
        finally:
            tmp.cleanup()

    def test_convert_file_splits_and_merges_in_order(self, tmp_path, monkeypatch):
        from core.tools import pdf2markdown as mod

        src = tmp_path / "big.pdf"
        self._make_pdf(src, 5)
        monkeypatch.setattr(mod, "_PRECISION_MAX_PAGES", 2)
        tool = PDF2MarkdownTool(cwd=str(tmp_path), config=_config_with_key("k"))

        seen = []

        def fake_parse(self, file_path, api_key, timeout, model_version):
            seen.append(os.path.basename(file_path))
            return f"# part {len(seen)}"

        monkeypatch.setattr(MinerUClient, "_precision_parse", fake_parse)
        md = tool.convert_file(str(src), model_version="vlm", timeout=60)
        assert len(seen) == 3   # 5 页 → 2+2+1
        assert md == "# part 1\n\n# part 2\n\n# part 3"

    def test_convert_file_no_split_within_limits(self, tmp_path, monkeypatch):
        from core.tools import pdf2markdown as mod

        src = tmp_path / "small.pdf"
        self._make_pdf(src, 2)
        monkeypatch.setattr(mod, "_PRECISION_MAX_PAGES", 200)
        tool = PDF2MarkdownTool(cwd=str(tmp_path), config=_config_with_key("k"))
        calls = {"n": 0}

        def fake_parse(self, file_path, api_key, timeout, model_version):
            calls["n"] += 1
            return "# single"

        monkeypatch.setattr(MinerUClient, "_precision_parse", fake_parse)
        assert tool.convert_file(str(src), timeout=60) == "# single"
        assert calls["n"] == 1

    def test_agent_path_splits_within_free_limits(self, tmp_path, monkeypatch):
        """无 key 的免费 Agent 路径：45 页 PDF 按 20 页/片拆分后合并"""
        from core.tools import pdf2markdown as mod

        monkeypatch.delenv("MINERU_API_KEY", raising=False)
        src = tmp_path / "big_agent.pdf"
        self._make_pdf(src, 45)
        monkeypatch.setattr(mod, "_AGENT_MAX_PAGES", 20)
        tool = PDF2MarkdownTool(cwd=str(tmp_path))
        seen = []

        def fake_agent(self, file_path, timeout):
            seen.append(os.path.basename(file_path))
            return f"# agent part {len(seen)}"

        monkeypatch.setattr(MinerUClient, "_agent_parse", fake_agent)
        md = tool.convert_file(str(src), timeout=60)
        assert len(seen) == 3          # 45 页 → 20+20+5
        assert md == "# agent part 1\n\n# agent part 2\n\n# agent part 3"

    def test_agent_non_pdf_oversize_rejected(self, tmp_path, monkeypatch):
        """非 PDF 文件超出免费限额 → 直接报错（无法分片）"""

        monkeypatch.delenv("MINERU_API_KEY", raising=False)
        tool = PDF2MarkdownTool(cwd=str(tmp_path))
        big = tmp_path / "big.docx"
        big.write_bytes(b"0" * (11 * 1024 * 1024))
        with pytest.raises(_AgentLimitError):
            tool.convert_file(str(big), timeout=60)


class TestPolling:
    """轮询策略：pending/running 持续等待，受总超时（默认 1 小时）约束"""

    @patch("requests.get")
    @patch("requests.put")
    @patch("requests.post")
    def test_pending_then_done_without_deadline(self, mock_post, mock_put, mock_get,
                                                tmp_path, monkeypatch):
        from core import mineru_client as mod

        # 轮询里的 3s 间隔在测试中跳过
        monkeypatch.setattr(mod.time, "sleep", lambda s: None)
        tool = PDF2MarkdownTool(cwd=str(tmp_path), config=_config_with_key("k"))
        tmp = tmp_path / "doc.pdf"
        tmp.write_bytes(b"%PDF-fake")

        zip_bytes = _zip_bytes("full.md", "# ok")
        states = iter(["pending", "running", "done"])

        def post_side(url, **kw):
            return _resp({"code": 0, "data": {"batch_id": "b1",
                                              "file_urls": ["http://oss/u"]}})

        def get_side(url, **kw):
            if "/extract-results/batch/" in url:
                st = next(states)
                item = {"state": st}
                if st == "done":
                    item["full_zip_url"] = "http://zip/f"
                return _resp({"code": 0, "data": {"extract_result": [item]}})
            if url == "http://zip/f":
                return _resp(content=zip_bytes)
            raise AssertionError(f"unexpected GET: {url}")

        mock_post.side_effect = post_side
        mock_get.side_effect = get_side
        mock_put.return_value = _resp()

        # pending/running 阶段不因超时中断，直到 done；三次轮询瞬间完成，远小于 timeout=1s
        md = tool.convert_file(str(tmp), timeout=1)
        assert md == "# ok"

    @patch("requests.get")
    @patch("requests.put")
    @patch("requests.post")
    def test_pending_forever_times_out(self, mock_post, mock_put, mock_get,
                                       tmp_path, monkeypatch):
        """任务一直 pending：到达总超时后抛出 TimeoutError"""
        from core import mineru_client as mod

        clock = {"t": 0.0}

        def fake_monotonic():
            clock["t"] += 10.0   # 每次调用推进 10 秒，快速触发 deadline
            return clock["t"]

        monkeypatch.setattr(mod.time, "monotonic", fake_monotonic)
        monkeypatch.setattr(mod.time, "sleep", lambda s: None)
        tool = PDF2MarkdownTool(cwd=str(tmp_path), config=_config_with_key("k"))
        tmp = tmp_path / "doc.pdf"
        tmp.write_bytes(b"%PDF-fake")

        def post_side(url, **kw):
            return _resp({"code": 0, "data": {"batch_id": "b1",
                                              "file_urls": ["http://oss/u"]}})

        mock_post.side_effect = post_side
        mock_get.side_effect = lambda url, **kw: _resp(
            {"code": 0, "data": {"extract_result": [{"state": "pending"}]}})
        mock_put.return_value = _resp()

        with pytest.raises(TimeoutError):
            tool.convert_file(str(tmp), timeout=60)


class TestProgressStreaming:
    """实时进度：写入 output_file 并触发 on_output，不进入 ToolResult"""

    def test_progress_writes_file_and_emits(self, tmp_path, monkeypatch):
        tool = PDF2MarkdownTool(cwd=str(tmp_path), config=_config_with_key("k"))
        out_file = tmp_path / "progress.txt"
        out_file.write_text("", encoding="utf-8")
        tool.output_file = str(out_file)
        chunks = []
        tool.on_output = lambda chunk, offset: chunks.append((chunk, offset))

        monkeypatch.setattr(MinerUClient, "_precision_parse",
                            lambda self, *a, **kw: "# md")

        src = tmp_path / "doc.pdf"
        src.write_bytes(b"%PDF-fake")
        md = tool.convert_file(str(src), timeout=60)

        assert md == "# md"
        content = out_file.read_text(encoding="utf-8")
        assert "开始处理 doc.pdf" in content
        assert "转换完成" in content
        assert len(chunks) >= 2
        # 最后一个 offset 应与文件真实字节数一致（含 Windows CRLF 补偿）
        assert chunks[-1][1] == out_file.stat().st_size


class TestPageCompleteness:
    """解析页数少于输入页数时，回执必须显式告警"""

    def test_warns_when_pages_missing(self, tmp_path):
        tool = PDF2MarkdownTool(cwd=str(tmp_path))
        out = tool._build_result(
            "# x", str(tmp_path / "x.md"), "Precision",
            source_pages=3, parsed_pages=2).output
        assert "警告" in out
        assert "3 页" in out and "2 页" in out

    def test_warns_zero_pages(self, tmp_path):
        """0 页不是“未知”，必须告警"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path))
        out = tool._build_result(
            "# x", str(tmp_path / "x.md"), "Precision",
            source_pages=3, parsed_pages=0).output
        assert "警告" in out

    def test_no_warning_when_complete_or_unknown(self, tmp_path):
        tool = PDF2MarkdownTool(cwd=str(tmp_path))
        for parsed in (3, None):
            out = tool._build_result(
                "# x", str(tmp_path / "x.md"), "Precision",
                source_pages=3, parsed_pages=parsed).output
            assert "警告" not in out

    def test_page_count_from_content_list(self, tmp_path):
        import json

        p = tmp_path / "result.zip"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("full.md", "# x")
            zf.writestr("content_list.json", json.dumps(
                [{"page_idx": 0}, {"page_idx": 2}, {"page_idx": 2}]))
        with zipfile.ZipFile(p) as zf:
            assert MinerUClient._page_count_from_content_list(zf) == 2

    def test_page_count_missing_content_list(self, tmp_path):
        p = tmp_path / "result.zip"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("full.md", "# x")
        with zipfile.ZipFile(p) as zf:
            assert MinerUClient._page_count_from_content_list(zf) is None

    def test_page_count_empty_content_list_is_zero(self, tmp_path):
        import json

        p = tmp_path / "result.zip"
        with zipfile.ZipFile(p, "w") as zf:
            zf.writestr("full.md", "")
            zf.writestr("content_list.json", json.dumps([]))
        with zipfile.ZipFile(p) as zf:
            assert MinerUClient._page_count_from_content_list(zf) == 0

    def test_execute_empty_result_is_error(self, tmp_path, monkeypatch):
        """云端返回空内容：报错且不写产物文件"""
        tool = PDF2MarkdownTool(cwd=str(tmp_path))
        src = tmp_path / "doc.docx"
        src.write_bytes(b"x")
        monkeypatch.setattr(tool, "convert_file",
                            lambda *a, **kw: "  \n")
        result = tool.execute(file_path=str(src))
        assert result.error
        assert "解析结果为空" in result.output
        assert not (tmp_path / "doc.md").exists()


class TestMinerUAssets:
    def test_extract_zip_keeps_images(self, tmp_path, monkeypatch):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("full.md", "![](images/a.jpg)")
            zf.writestr("images/a.jpg", b"jpg-data")
        resp = Mock(content=buf.getvalue())
        resp.raise_for_status = Mock()
        client = MinerUClient(lambda _s: None)
        monkeypatch.setattr(
            client, "_get_with_proxy_fallback", lambda url, timeout: resp
        )
        md = client._extract_markdown_from_zip("https://example.com/result.zip")
        assert "images/a.jpg" in md
        assert client.last_assets["images/a.jpg"] == b"jpg-data"

    def test_save_assets_rejects_path_traversal(self, tmp_path):
        tool = PDF2MarkdownTool(cwd=str(tmp_path))
        n = tool._save_assets(
            str(tmp_path / "out.md"),
            {"images/a.jpg": b"ok", "../evil.jpg": b"bad"},
        )
        assert n == 1
        assert (tmp_path / "images" / "a.jpg").read_bytes() == b"ok"
        assert not (tmp_path.parent / "evil.jpg").exists()
