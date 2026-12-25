"""浏览器服务动作单元测试：mock page + fake _execute_operation 验证内部逻辑。"""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock, patch

import pytest

from core.tools.result import ToolResult


def _strict_evaluate_page() -> MagicMock:
    """构造 evaluate 带 Playwright 真实签名的 mock page（多传位置参数会 TypeError）。"""
    page = MagicMock()

    def _evaluate(expression, arg=None):
        return page.evaluate.return_value

    page.evaluate = MagicMock(side_effect=_evaluate)
    return page


from test.browser_actions_support import BrowserActionsTestBase


class TestEnhancedActionsPage(BrowserActionsTestBase):
    """下载、select_option、历史、console/requests 过滤、frames/cookies、请求详情。"""

    # ─── download ─────────────────────────────────────────────────

    def test_download_reports_failure_without_saving(self, tmp_path):
        """浏览器取消/失败下载：直接给出 failure 原因，不再落到 save_as ENOENT。"""
        service = self._service(tmp_path)
        page = MagicMock()
        cm, dl = self._download_cm("x.zip")
        dl.failure.return_value = "net::ERR_ABORTED"
        page.expect_download.return_value = cm
        result = self._run(service, "download", page, url="https://x/y.zip",
                           save_path="dl")
        assert result.error
        assert "net::ERR_ABORTED" in result.output
        dl.save_as.assert_not_called()

    def test_download_save_as_error_includes_failure_reason(self, tmp_path):
        """save_as ENOENT 时把 failure 信息一并回执，便于区分取消与临时文件丢失。"""
        service = self._service(tmp_path)
        page = MagicMock()
        cm, dl = self._download_cm("x.zip")
        dl.save_as.side_effect = OSError(
            "ENOENT: no such file or directory, copyfile 'tmp/uuid' -> 'out'")
        page.expect_download.return_value = cm
        result = self._run(service, "download", page, url="https://x/y.zip",
                           save_path="dl")
        assert result.error
        assert "ENOENT" in result.output
        assert "none reported" in result.output

    def test_download_by_ref(self, tmp_path):
        service = self._service(tmp_path)
        page = MagicMock()
        cm, dl = self._download_cm()
        page.expect_download.return_value = cm
        service._snapshot_refs[(0, 0)] = {"r1": self._ref()}
        result = self._run(service, "download", page, ref="r1", save_path="out.bin")
        assert not result.error
        expected = str(tmp_path / "out.bin")
        dl.save_as.assert_called_once_with(expected)
        assert "Downloaded 'file.bin'" in result.output
        # 点击触发下载
        page.locator.return_value.click.assert_called_once()

    def test_download_by_url(self, tmp_path):
        service = self._service(tmp_path)
        page = MagicMock()
        cm, dl = self._download_cm("x.zip")
        page.expect_download.return_value = cm
        result = self._run(service, "download", page, url="https://x/y.zip", save_path="dl")
        assert not result.error
        page.goto.assert_called_once()
        assert str(tmp_path / "dl") in result.output

    def test_download_by_url_ignores_download_starting(self, tmp_path):
        """直接指向下载资源时 goto 抛 Download is starting，下载事件仍应成功。"""
        service = self._service(tmp_path)
        page = MagicMock()
        cm, dl = self._download_cm("x.zip")
        page.expect_download.return_value = cm
        page.goto.side_effect = Exception("Page.goto: Download is starting")
        result = self._run(service, "download", page, url="https://x/y.zip", save_path="dl")
        assert not result.error
        dl.save_as.assert_called_once()

    def test_download_default_path_uses_suggested(self, tmp_path):
        service = self._service(tmp_path)
        page = MagicMock()
        cm, dl = self._download_cm("sug.pdf")
        page.expect_download.return_value = cm
        result = self._run(service, "download", page, url="https://x/sug.pdf")
        assert not result.error
        assert str(tmp_path / "sug.pdf") in result.output

    def test_download_requires_ref_or_url(self):
        service = self._service()
        page = MagicMock()
        result = self._run(service, "download", page)
        assert result.error

    def test_download_honors_timeout_ms(self, tmp_path):
        service = self._service(tmp_path)
        page = MagicMock()
        cm, _dl = self._download_cm("x.zip")
        page.expect_download.return_value = cm
        result = self._run(service, "download", page, url="https://x/y.zip",
                           save_path="dl", timeout_ms=4000)
        assert not result.error
        assert page.expect_download.call_args.kwargs["timeout"] == 4000

    def test_download_worker_timeout_follows_timeout_ms(self, tmp_path):
        service = self._service(tmp_path)
        page = MagicMock()
        cm, _dl = self._download_cm("x.zip")
        page.expect_download.return_value = cm
        seen = {}

        def fake_execute(op_name, func, tab_index=None, timeout=None):
            seen["timeout"] = timeout
            return func(page)

        with patch.object(service, "_execute_operation", side_effect=fake_execute):
            service.download(url="https://x/y.zip", save_path="dl", timeout_ms=90000)
        assert seen["timeout"] == 110.0

    def test_download_timeout_restores_original_url(self, tmp_path):
        service = self._service(tmp_path)
        page = MagicMock()
        page.url = "https://original.example/"
        cm, dl = self._download_cm()
        page.expect_download.return_value = cm
        cm.__exit__.side_effect = TimeoutError("Timeout 15000ms exceeded")

        def _goto(url, *args, **kwargs):
            page.url = url

        page.goto.side_effect = _goto
        result = self._run(service, "download", page,
                           url="https://target.example/file.txt", save_path="dl")
        assert result.error
        assert "没有触发下载事件" in result.output
        # 第一次去目标 URL，失败后回到原 URL
        assert [c.args[0] for c in page.goto.call_args_list] == [
            "https://target.example/file.txt", "https://original.example/",
        ]

    def test_download_stale_ref_keeps_original_error(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {}
        result = self._run(service, "download", page, ref="e99", save_path="dl")
        assert result.error
        assert "Unknown ref" in result.output
        assert "没有触发下载事件" not in result.output

    def test_download_error_omits_multiline_call_log(self, tmp_path):
        service = self._service(tmp_path)
        page = MagicMock()
        page.url = "https://original.example/"
        cm, _dl = self._download_cm()
        page.expect_download.return_value = cm
        cm.__exit__.side_effect = TimeoutError(
            "Timeout 15000ms exceeded\nCall log:\n  - waiting for download"
        )
        page.goto.side_effect = lambda url, **kwargs: setattr(page, "url", url)
        result = self._run(service, "download", page, url="https://target.example/x")
        assert result.error
        assert "Call log" not in result.output
        assert "Timeout 15000ms exceeded" in result.output

    # ─── select_option ───────────────────────────────────────────

    def test_select_option_by_value(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref(role="combobox", name="Pick")}
        result = self._run(service, "select_option", page, ref="r1", value="Two")
        assert not result.error
        page.locator.return_value.select_option.assert_called_once_with(
            value="Two", timeout=10000
        )

    def test_select_option_by_label(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref(role="combobox", name="Pick")}
        result = self._run(service, "select_option", page, ref="r1", label="Two")
        assert not result.error
        page.locator.return_value.select_option.assert_called_once_with(
            label="Two", timeout=10000
        )

    # ─── drag / history ──────────────────────────────────────────

    def test_drag_warns_when_source_not_draggable(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {
            "r1": self._ref(role="heading", name="Title"),
            "r2": self._ref(role="button", name="Target"),
        }
        page.locator.return_value.get_attribute.return_value = None
        result = self._run(service, "drag", page, ref="r1", target_ref="r2")
        assert not result.error
        assert "no draggable=true" in result.output

    def test_go_back_new_tab_about_blank_is_explicit(self):
        service = self._service()
        page = MagicMock()
        page.url = "https://example.com/"

        def _back(*args, **kwargs):
            page.url = "about:blank"
            return None

        page.go_back.side_effect = _back
        result = self._run(service, "go_back", page)
        assert "Went back to about:blank" in result.output
        assert result.meta["url"] == "about:blank"

    # ─── console / requests filters ──────────────────────────────

    def test_response_capture_appends_before_body_read(self):
        """resp.body() 阻塞/失败也不能让请求条目丢失（先入缓冲再读 body）。"""
        from collections import deque
        service = self._service()
        buf = deque()
        resp = MagicMock()
        resp.url = "http://x/api"
        resp.status = 200
        resp.headers = {"content-type": "application/json",
                        "content-length": "17"}
        resp.request.method = "GET"
        resp.request.resource_type = "fetch"
        resp.request.headers = {}
        resp.request.post_data = None
        resp.request.timing = {}
        resp.body.side_effect = RuntimeError("No resource with given identifier")
        service._capture_response(buf, resp)
        assert len(buf) == 1
        assert buf[0]["url"] == "http://x/api"
        assert buf[0]["status"] == 200

    def test_execute_operation_pumps_pending_events(self):
        """每次操作执行前统一泵一次事件队列，读缓冲不会看到空闲期的旧数据。"""
        from core.tools.result import ToolResult
        service = self._service()
        page = MagicMock()
        service._ensure_connected = lambda: None
        service._ensure_page = lambda tab_index=None: 0
        service._get_page = lambda tab_index=None: page
        with patch.object(service, "_pump_events") as pump, \
                patch.object(service, "_run_in_worker",
                             side_effect=lambda fn, timeout=None: fn()):
            result = service._execute_operation("requests", lambda p: ToolResult("ok"))
        assert result.output == "ok"
        pump.assert_called_once_with(page)

    def test_console_limit_and_type_filter(self):
        from collections import deque
        service = self._service()
        page = MagicMock()
        service._console_buffers[0] = deque([
            ("warning", "ads-1"), ("error", "real-error"), ("warning", "ads-2"),
        ])
        result = self._run(service, "console", page, limit=2)
        assert "real-error" in result.output
        assert "ads-1" not in result.output
        result = self._run(service, "console", page, console_type="warning")
        assert "ads-1" in result.output and "real-error" not in result.output

    def test_console_empty_filter_is_distinct_from_no_capture(self):
        from collections import deque
        service = self._service()
        page = MagicMock()
        service._console_buffers[0] = deque([("warning", "ads")])
        result = self._run(service, "console", page, console_type="error")
        assert "No console messages matched" in result.output
        assert "buffer has 1 message(s)" in result.output

    def test_requests_hides_extension_traffic(self):
        from collections import deque
        service = self._service()
        page = MagicMock()
        service._request_buffers[0] = deque([
            {"method": "GET", "url": "https://example.com/a", "status": 200},
            {"method": "GET", "url": "chrome-extension://abc/b.js", "status": 200},
        ])
        result = self._run(service, "requests", page)
        assert "https://example.com/a" in result.output
        assert "chrome-extension://" not in result.output
        assert "extension request(s) hidden" in result.output

    def test_requests_prints_raw_indices_for_request_detail(self):
        """隐去扩展请求后列表编号仍与 request(index) 的缓冲下标一致。"""
        from collections import deque
        service = self._service()
        page = MagicMock()
        service._request_buffers[0] = deque([
            {"method": "GET", "url": "https://example.com/a", "status": 200},
            {"method": "GET", "url": "chrome-extension://abc/b.js", "status": 200},
            {"method": "GET", "url": "https://example.com/c", "status": 200},
        ])
        result = self._run(service, "requests", page)
        lines = [line for line in result.output.splitlines() if line.startswith("[")]
        assert lines == [
            "[0] GET https://example.com/a 200",
            "[2] GET https://example.com/c 200",
        ]
        assert "raw buffer position" in result.output
        assert "request(index=n)" in result.output

    # ─── frames / cookies ─────────────────────────────────────────

    def test_get_frames(self):
        service = self._service()
        page = MagicMock()
        f0 = MagicMock()
        f0.name = ""
        f0.url = "https://main/"
        f1 = MagicMock()
        f1.name = "widget"
        f1.url = "https://main/w.html"
        page.frames = [f0, f1]
        result = self._run(service, "get_frames", page)
        assert not result.error
        assert "frame 0" in result.output and "[MAIN]" in result.output
        assert "frame 1: widget" in result.output

    def test_get_cookies(self):
        service = self._service()
        page = MagicMock()
        page.url = "https://ex.com/"
        page.context.cookies.return_value = [
            {"name": "theme", "value": "dark", "domain": ".ex.com", "path": "/",
             "secure": True, "httpOnly": False, "sameSite": "Lax"},
            {"name": "sid", "value": "abc", "domain": ".ex.com", "path": "/",
             "secure": True, "httpOnly": True, "sameSite": "Lax"},
        ]
        result = self._run(service, "get_cookies", page)
        assert "theme = dark" in result.output
        assert "sid = abc" in result.output          # MCP 语义：原值返回
        page.context.cookies.assert_called_once_with(urls=["https://ex.com/"])

    def test_get_cookies_allows_cross_site_url(self):
        service = self._service()
        page = MagicMock()
        page.url = "https://ex.com/"
        page.context.cookies.return_value = []
        result = self._run(service, "get_cookies", page, url="https://other.com/")
        assert not result.error
        page.context.cookies.assert_called_once_with(urls=["https://other.com/"])

    def test_clear_cookies_default_requires_confirm(self):
        """默认 context 是持久登录态：未确认时拒绝清空并回报数量。"""
        service = self._service()
        page = MagicMock()
        page.context.cookies.return_value = [{}, {}]
        result = self._run(service, "clear_cookies", page)
        assert result.error
        assert "refusing" in result.output
        assert "2 cookie(s)" in result.output
        page.context.clear_cookies.assert_not_called()

    def test_clear_cookies_default_with_confirm(self):
        service = self._service()
        page = MagicMock()
        page.context.cookies.return_value = [{}, {}]
        result = self._run(service, "clear_cookies", page, confirm=True)
        assert not result.error
        assert "Cleared 2 cookie(s) from the default context" in result.output
        page.context.clear_cookies.assert_called_once_with()

    def test_clear_cookies_isolated_context_needs_no_confirm(self):
        service = self._service()
        page = MagicMock()
        page.context.cookies.return_value = [{}]
        service._extra_contexts["ctx1"] = page.context
        result = self._run(service, "clear_cookies", page)
        assert not result.error
        assert "Cleared 1 cookie(s)" in result.output
        page.context.clear_cookies.assert_called_once_with()

    def test_set_cookie(self):
        service = self._service()
        page = MagicMock()
        cookie = {"name": "a", "value": "b", "domain": "ex.com"}
        result = self._run(service, "set_cookie", page, cookie=cookie)
        assert "Cookie set: a" in result.output
        page.context.add_cookies.assert_called_once_with([cookie])

    def test_remove_cookie_counts_matched_not_context_delta(self):
        service = self._service()
        page = MagicMock()
        page.context.cookies.return_value = [
            {"name": "fxck", "domain": "ex.com", "path": "/"},
            {"name": "other", "domain": "ex.com", "path": "/"},
        ]
        result = self._run(service, "remove_cookie", page, name="fxck")
        assert "fxck (1 cookie(s))" in result.output
        page.context.clear_cookies.assert_called_once_with(
            name="fxck", domain=None, path=None,
        )

    # ─── requests dict 格式 ───────────────────────────────────────

    def test_requests_summary(self):
        from collections import deque
        service = self._service()
        page = MagicMock()
        service._request_buffers[0] = deque([
            {"method": "GET", "url": "https://x/a", "status": 200},
        ])
        result = self._run(service, "requests", page)
        assert "GET https://x/a 200" in result.output

    def test_requests_details_and_body(self):
        from collections import deque
        service = self._service()
        page = MagicMock()
        service._request_buffers[0] = deque([{
            "method": "POST", "url": "https://x/b", "status": 201,
            "req_headers": {"user-agent": "u"},
            "resp_headers": {"content-type": "text/plain"},
            "body_text": "hello body",
        }])
        result = self._run(service, "requests", page, details=True, body=True)
        assert "POST https://x/b 201" in result.output
        assert "req headers" in result.output and "user-agent" in result.output
        assert "resp headers" in result.output
        assert "body: hello body" in result.output

    def test_requests_clear_empties_buffer(self):
        from collections import deque
        service = self._service()
        page = MagicMock()
        service._request_buffers[0] = deque([{"method": "GET", "url": "u", "status": 200}])
        self._run(service, "requests", page, clear=True)
        assert len(service._request_buffers[0]) == 0

    def test_capture_response_text_body_deferred(self):
        """回调里绝不读 body（会阻塞 driver 派发、堵死 CDP）：只留 _resp 引用，
        body 由 _read_pending_bodies 在 worker 线程动作里补读。"""
        from collections import deque
        service = self._service()
        buf = deque()
        resp = MagicMock()
        resp.request.method = "POST"
        resp.url = "https://x/a"
        resp.status = 200
        resp.request.headers = {"user-agent": "u"}
        resp.headers = {"content-type": "text/html; charset=utf-8", "content-length": "100"}
        resp.body.return_value = b"<p>hi</p>"
        service._capture_response(buf, resp)
        entry = buf[0]
        assert entry["method"] == "POST"
        assert entry["url"] == "https://x/a"
        assert entry["status"] == 200
        assert entry["req_headers"] == {"user-agent": "u"}
        assert "body_text" not in entry
        assert entry["_resp"] is resp
        resp.body.assert_not_called(), "事件回调里不允许读 body"

        # 模拟动作期间补读（_read_pending_bodies 从缓冲里取 _resp 并读 body）
        service._request_buffers[0] = buf
        service._read_pending_bodies(0)
        assert entry["body_text"] == "<p>hi</p>"
        assert entry["size"] == 9
        assert "_resp" not in entry

    def test_capture_response_binary_skips_body(self):
        from collections import deque

        service = self._service()
        buf = deque()
        resp = MagicMock()
        resp.request.method = "GET"
        resp.url = "u"
        resp.status = 200
        resp.request.headers = {}
        resp.headers = {"content-type": "application/octet-stream", "content-length": "100"}
        service._capture_response(buf, resp)
        assert "body_text" not in buf[0]

    def test_capture_response_large_body_skipped(self):
        from collections import deque

        from core.browser.browser_service import _BODY_CAPTURE_MAX_CHARS
        service = self._service()
        buf = deque()
        resp = MagicMock()
        resp.request.method = "GET"
        resp.url = "u"
        resp.status = 200
        resp.request.headers = {}
        resp.headers = {"content-type": "text/html",
                        "content-length": str(_BODY_CAPTURE_MAX_CHARS * 4 + 1)}
        service._capture_response(buf, resp)
        assert "body_text" not in buf[0]
        resp.body.assert_not_called()

