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


class TestEnhancedActions:
    """新增服务动作单元测试：patch _execute_operation 直接执行内部 func(mock page)。

    每个方法经 _execute_operation(name, func, tab_index) 分发；这里用 fake 版本
    直接调用 func(page)，验证内部逻辑与 Playwright 调用参数。
    """

    @staticmethod
    def _service(tmp_path="C:\\proj"):
        from core.browser.browser_service import BrowserService
        service = BrowserService.__new__(BrowserService)
        # 会话容器必须先建立，否则 _SESSION_ATTR_MAP 中的字段会被写成
        # 实例属性、遮蔽会话代理。
        import threading
        service._session_local = threading.local()
        service._default_session_key = "default"
        service._sessions = {}
        service._sessions_lock = threading.Lock()
        service._snapshot_refs = {}
        service._snapshot_gen = {}
        service._doc_generation = {0: 0}
        service._page_pool = {}
        service._active_tab_index = 0
        service._dialog_buffers = {}
        service._request_buffers = {}
        service._console_buffers = {}
        service._page_error_buffers = {}
        service._ws_buffers = {}
        service._tab_contexts = {}
        service._extra_contexts = {}
        service._evidence_dir = None
        service._approved_origins = set()
        service._listener_pages = set()
        service._project_root = str(tmp_path)
        service._free_tab_indices = []
        service._next_tab_index = 1
        return service

    @staticmethod
    def _run(service, method, page, **kwargs):

        def fake_execute(op_name, func, tab_index=None, timeout=None):
            return func(page)

        with patch.object(service, "_execute_operation", side_effect=fake_execute):
            return getattr(service, method)(**kwargs)

    @staticmethod
    def _ref(role="button", name="Go", ref="e1", index=None):
        # index 仅为兼容旧测试调用；原生 ref 不再需要 nth
        return {"ref": ref, "role": role, "name": name}


    # ─── scroll ──────────────────────────────────────────────────

    def test_scroll_down_evaluate(self):
        service = self._service()
        page = MagicMock()
        result = self._run(service, "scroll", page, direction="down", amount=300)
        assert not result.error
        assert "Scrolled down by 300px" in result.output
        page.evaluate.assert_called_once_with("window.scrollBy(0, 300)")

    def test_scroll_up_negative(self):
        service = self._service()
        page = MagicMock()
        self._run(service, "scroll", page, direction="up", amount=500)
        page.evaluate.assert_called_once_with("window.scrollBy(0, -500)")

    def test_scroll_top_bottom(self):
        service = self._service()
        page = MagicMock()
        self._run(service, "scroll", page, direction="top")
        page.evaluate.assert_called_once_with("window.scrollTo(0, 0)")
        page.reset_mock()
        self._run(service, "scroll", page, direction="bottom")
        page.evaluate.assert_called_once_with("window.scrollTo(0, document.body.scrollHeight)")

    def test_scroll_to_element(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref()}
        result = self._run(service, "scroll", page, direction="to_element", ref="r1")
        assert not result.error
        assert "into view" in result.output
        page.locator.return_value.scroll_into_view_if_needed.assert_called_once()

    def test_scroll_to_element_missing_ref(self):
        service = self._service()
        page = MagicMock()
        result = self._run(service, "scroll", page, direction="to_element")
        assert result.error

    def test_scroll_unknown_direction(self):
        service = self._service()
        page = MagicMock()
        result = self._run(service, "scroll", page, direction="sideways")
        assert result.error

    # ─── hover / drag / upload / fill_form ─────────────────────────

    def test_hover(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref()}
        result = self._run(service, "hover", page, ref="r1")
        assert not result.error
        assert "Hovered [r1]" in result.output
        page.locator.return_value.hover.assert_called_once()

    def test_drag(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {
            "r1": self._ref(ref="e1"),
            "r2": self._ref(name="Drop", ref="e2"),
        }
        result = self._run(service, "drag", page, ref="r1", target_ref="r2")
        assert not result.error
        assert "Dragged [r1]" in result.output
        # 源/目标各自解析一次 aria-ref locator
        assert page.locator.call_count == 2
        page.locator.assert_any_call("aria-ref=e1")
        page.locator.assert_any_call("aria-ref=e2")
        page.locator.return_value.drag_to.assert_called_once()

    def test_upload(self):
        from core.browser.browser_service import _ACTION_TIMEOUT_MS
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref()}
        result = self._run(service, "upload", page, ref="r1", path="C:\\f\\a.txt")
        assert not result.error
        assert "a.txt" in result.output
        page.locator.return_value.set_input_files.assert_called_once_with(
            "C:\\f\\a.txt", timeout=_ACTION_TIMEOUT_MS
        )

    def test_upload_to_non_file_input_reports_error(self):
        """CDP 对 input[type=text] 静默 no-op：必须回读 files 数量，不能报成功。"""
        from core.browser.browser_service import _ACTION_TIMEOUT_MS
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref(role="textbox", ref="e1")}
        locator = page.locator.return_value
        locator.evaluate.return_value = 0
        result = self._run(service, "upload", page, ref="r1", path="C:\\f\\a.txt")
        assert result.error
        assert "did not accept the file" in result.output
        locator.set_input_files.assert_called_once_with(
            "C:\\f\\a.txt", timeout=_ACTION_TIMEOUT_MS
        )

    def test_upload_label_target_checks_control(self):
        """目标是 <label> 时 Playwright 把文件挂到关联 input，回读要走 el.control。"""
        from core.browser.browser_service import _ACTION_TIMEOUT_MS
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref(role="label", ref="e1")}
        locator = page.locator.return_value
        locator.evaluate.return_value = 1
        result = self._run(service, "upload", page, ref="r1", path="C:\\f\\a.txt")
        assert not result.error
        js = locator.evaluate.call_args[0][0]
        assert "el.control" in js
        assert locator.evaluate.call_args[1]["timeout"] == _ACTION_TIMEOUT_MS

    def test_fill_form(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {
            "r1": self._ref(role="textbox", ref="e1"),
            "r2": self._ref(role="textbox", name="Name", ref="e2"),
        }
        result = self._run(service, "fill_form", page, fields=[
            {"ref": "r1", "value": "x"}, {"ref": "r2", "value": "y"},
        ])
        assert not result.error
        assert "Fill form (2 fields)" in result.output
        assert page.locator.return_value.fill.call_count == 2
        page.locator.assert_any_call("aria-ref=e1")
        page.locator.assert_any_call("aria-ref=e2")

    def test_fill_accepts_css_selector_for_input(self):
        """fill 的 target 契约是 ref 或 CSS 选择器；选择器指向 INPUT 应放行。"""
        service = self._service()
        page = MagicMock()
        page.locator.return_value.evaluate.return_value = True
        result = self._run(service, "fill", page, ref="#kw", text="hello")
        assert not result.error
        page.locator.return_value.fill.assert_called_once()

    def test_get_links_respects_limit_and_reports_total(self):
        service = self._service()
        page = MagicMock()
        all_links = [{"text": "a", "href": "https://x/a"},
                     {"text": "b", "href": "https://x/b"}]
        page.evaluate.side_effect = lambda _js, limit: {
            "total": 5, "links": all_links[:limit],
        }
        result = self._run(service, "get_links", page, limit=2)
        assert "Found 5 links (showing 2" in result.output
        page.evaluate.assert_called_once()
        assert page.evaluate.call_args.args[1] == 2

        zero = self._run(service, "get_links", page, limit=0)
        assert "Found 5 links (showing 1" in zero.output
        assert page.evaluate.call_args.args[1] == 1

    def test_type_into_contenteditable_text_node(self):
        """AX 树里表现为 text 的 div[contenteditable] 也要能输入。"""
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {
            "e9": {"ref": "e9", "role": "text", "name": "BBB"}}
        service._snapshot_gen[(0, 0)] = 0
        loc = page.locator.return_value
        loc.evaluate.return_value = True
        result = self._run(service, "type", page, ref="e9", text="hello")
        assert not result.error
        loc.press_sequentially.assert_called_once()

    def test_value_error_reports_without_browser_diagnostics(self):
        """未知 ref 等参数错误只回错误本身，不附带「关标签页/重启浏览器」诊断。"""
        service = self._service()
        page = MagicMock()
        page.url = "about:blank"
        service._ensure_connected = lambda: None
        service._ensure_page = lambda tab_index=None: 0
        service._get_page = lambda tab_index=None: page
        service._run_in_worker = lambda func, timeout=None: func()

        def raise_unknown(_page):
            raise ValueError(
                "Unknown ref 'r99' for tab 0. Run the 'snapshot' action first to get fresh refs.")

        result = service._execute_operation("click", raise_unknown)
        assert result.error
        assert "Unknown ref 'r99'" in result.output
        assert "Close unnecessary tabs" not in result.output

    def test_type_non_editable_text_node_rejected(self):
        from core.browser.browser_service import RefNotActionable
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {
            "e9": {"ref": "e9", "role": "text", "name": "BBB"}}
        service._snapshot_gen[(0, 0)] = 0
        page.locator.return_value.evaluate.return_value = False
        with pytest.raises(RefNotActionable, match="text element"):
            self._run(service, "type", page, ref="e9", text="hello")

    def test_fill_form_skips_missing_value(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref()}
        result = self._run(service, "fill_form", page, fields=[{"ref": "r1"}, {"value": "no-ref"}])
        assert "skipped" in result.output
        page.locator.return_value.fill.assert_not_called()

    def test_fill_form_validates_all_fields_before_writing(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref(role="textbox")}
        result = self._run(service, "fill_form", page, fields=[
            {"ref": "r1", "value": "x"},
            {"ref": "e99", "value": "y"},
        ])
        assert result.error
        assert "aborted before writing" in result.output
        page.locator.return_value.fill.assert_not_called()

    def test_fill_form_reports_partial_writes(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {
            "r1": self._ref(role="textbox", ref="e1"),
            "r2": self._ref(role="textbox", ref="e2"),
        }
        page.locator.return_value.fill.side_effect = [None, RuntimeError("bad value")]
        result = self._run(service, "fill_form", page, fields=[
            {"ref": "r1", "value": "x"},
            {"ref": "r2", "value": "y"},
        ])
        assert result.error
        assert "Fields filled before failure: [r1]" in result.output

    def test_type_clears_existing_value_first(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref(role="textbox", ref="e1")}
        loc = page.locator.return_value
        result = self._run(service, "type", page, ref="r1", text="abc")
        assert not result.error
        loc.fill.assert_called_once_with("", timeout=10000)
        loc.press_sequentially.assert_called_once_with("abc", delay=20)

    # ─── extract / extract_table ──────────────────────────────────

    def test_extract(self):
        service = self._service()
        page = _strict_evaluate_page()
        page.evaluate.return_value = ["a", "b"]
        result = self._run(service, "extract", page, selector=".item", attribute="text", limit=5)
        assert not result.error
        assert "Extracted 2 element(s)" in result.output
        assert "1. a" in result.output
        # evaluate 只收 1 个 arg：JS 函数 + 打包好的参数对象
        assert page.evaluate.call_args.args[1] == {"sel": ".item", "attr": "text", "limit": 5}

    def test_extract_no_match(self):
        service = self._service()
        page = _strict_evaluate_page()
        page.evaluate.return_value = []
        result = self._run(service, "extract", page, selector=".nope")
        assert not result.error
        assert "No elements match" in result.output

    def test_extract_error(self):
        service = self._service()
        page = _strict_evaluate_page()
        page.evaluate.side_effect = RuntimeError("boom")
        result = self._run(service, "extract", page, selector=".item")
        assert result.error

    def test_extract_table(self):
        service = self._service()
        page = _strict_evaluate_page()
        page.evaluate.return_value = [["Name", "Age"], ["Alice", "30"]]
        result = self._run(service, "extract_table", page, index=0)
        assert not result.error
        assert "| Name | Age |" in result.output
        assert "| Alice | 30 |" in result.output
        assert "1 data rows" in result.output

    def test_extract_table_no_rows(self):
        service = self._service()
        page = _strict_evaluate_page()
        page.evaluate.return_value = []
        result = self._run(service, "extract_table", page)
        assert not result.error
        assert "No <table> elements" in result.output

    # ─── dialogs ──────────────────────────────────────────────────

    def test_dialogs_list_and_clear(self):
        from collections import deque
        service = self._service()
        page = MagicMock()
        service._dialog_buffers[0] = deque([("alert", "hello"), ("confirm", "go?")])
        result = self._run(service, "dialogs", page)
        assert "[alert] hello" in result.output
        assert len(service._dialog_buffers[0]) == 2  # 未 clear 不清空
        self._run(service, "dialogs", page, clear=True)
        assert len(service._dialog_buffers[0]) == 0

    def test_dialogs_none(self):
        service = self._service()
        page = MagicMock()
        result = self._run(service, "dialogs", page)
        assert "No dialogs captured yet." in result.output

    def test_handle_dialog_dismisses(self):
        from collections import deque
        service = self._service()
        service._dialog_buffers[0] = deque()
        dlg = MagicMock()
        dlg.type = "alert"
        dlg.message = "Hi"
        service._handle_dialog(0, dlg)
        assert service._dialog_buffers[0][0] == ("alert", "Hi")
        dlg.dismiss.assert_called_once()
        dlg.accept.assert_not_called()

    def test_handle_dialog_records_prompt_default(self):
        from collections import deque
        service = self._service()
        service._dialog_buffers[0] = deque()
        dlg = MagicMock()
        dlg.type = "prompt"
        dlg.message = "Name?"
        dlg.default_value = "alice"
        service._handle_dialog(0, dlg)
        assert service._dialog_buffers[0][0] == ("prompt", "Name?", "alice")

        page = MagicMock()
        out = self._run(service, "dialogs", page)
        assert "default: 'alice'" in out.output

    # ─── download ─────────────────────────────────────────────────

    def _download_cm(self, filename="file.bin"):
        dl = MagicMock()
        dl.suggested_filename = filename
        dl.failure.return_value = None
        cm = MagicMock()
        cm.__enter__.return_value.value = dl
        return cm, dl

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
        assert "No console messages of type 'error'" in result.output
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
        assert "sid = ***" in result.output          # httpOnly 会话值必须掩码
        assert "Sensitive values masked: 1" in result.output
        page.context.cookies.assert_called_once_with(urls=["https://ex.com/"])

    def test_get_cookies_rejects_cross_site(self):
        service = self._service()
        page = MagicMock()
        page.url = "https://ex.com/"
        result = self._run(service, "get_cookies", page, url="https://other.com/")
        assert result.error
        assert "refusing" in result.output

    def test_clear_cookies(self):
        service = self._service()
        page = MagicMock()
        result = self._run(service, "clear_cookies", page)
        assert "All cookies cleared" in result.output
        page.context.clear_cookies.assert_called_once()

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

    # ─── frame 解析 / ref 双键 / tab 清理 ─────────────────────────

    def test_resolve_frame(self):
        service = self._service()
        page = MagicMock()
        f0, f1 = MagicMock(), MagicMock()
        page.frames = [f0, f1]
        assert service._resolve_frame(page, None) is page
        assert service._resolve_frame(page, 0) is f0
        assert service._resolve_frame(page, 1) is f1

    def test_resolve_frame_out_of_range(self):
        service = self._service()
        page = MagicMock()
        page.frames = [MagicMock()]
        with pytest.raises(ValueError):
            service._resolve_frame(page, 5)

    def test_ref_key_is_page_wide(self):
        """原生 ref 已含 frame 前缀，键统一按 (tab, 0) 存。"""
        service = self._service()
        assert service._ref_key(2, None) == (2, 0)
        assert service._ref_key(2, 0) == (2, 0)
        assert service._ref_key(2, 1) == (2, 0)

    def test_snapshot_rejects_out_of_range_frame(self):
        service = self._service()
        page = MagicMock()
        page.frames = [MagicMock()]
        with pytest.raises(ValueError, match="out of range"):
            service._build_snapshot(page, 0, 5)

    def test_document_load_bumps_generation(self):
        """只有新文档 domcontentloaded 推进代际；SPA 同文档导航不触发。"""
        service = self._service()
        page = MagicMock()
        handlers = {}
        page.on.side_effect = lambda ev, fn: handlers.setdefault(ev, []).append(fn)
        service._ensure_listeners(page, 0)
        assert "framenavigated" not in handlers
        assert "domcontentloaded" in handlers
        handlers["domcontentloaded"][0]()
        assert service._doc_generation[0] == 1

    def test_resolve_ref_accepts_aria_ref_prefix(self):
        service = self._service()
        service._snapshot_refs[(0, 0)] = {"e1": self._ref(ref="e1")}
        service._snapshot_gen[(0, 0)] = 0
        assert service._resolve_ref(0, "aria-ref=e1")["ref"] == "e1"

    def test_non_ref_target_falls_back_to_selector(self):
        """target 契约：非 eN/fNeM 形态按 CSS/role 选择器处理。"""
        service = self._service()
        entry = service._resolve_ref(0, "#submit")
        assert entry["selector"] == "#submit"
        assert entry["ref"] is None

    def test_click_with_selector_target(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {}
        result = self._run(service, "click", page, ref="#submit")
        assert not result.error
        page.locator.assert_called_once_with("#submit")
        page.locator.return_value.click.assert_called_once()

    def test_select_option_with_selector_target(self):
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {}
        page.locator.return_value.evaluate.return_value = True
        result = self._run(service, "select_option", page, ref="#pick", value="Two")
        assert not result.error
        page.locator.return_value.select_option.assert_called_once()

    def test_snapshot_wraps_untrusted_and_filters_meta(self):
        from core.tools.base import UNTRUSTED_DATA_BEGIN, UNTRUSTED_DATA_END

        service = self._service()
        page = MagicMock()
        page.aria_snapshot.return_value = (
            '- button "A" [ref=e1]\n'
            '- button "B" [ref=e2]'
        )
        result = self._run(service, "snapshot", page)
        assert UNTRUSTED_DATA_BEGIN in result.output
        assert UNTRUSTED_DATA_END in result.output
        assert set(result.meta["refs"]) == {"e1", "e2"}

    def test_attach_page_state_counts_only_new_console(self):
        from collections import deque

        from core.tools.result import ToolResult

        service = self._service()
        page = MagicMock()
        page.url = "https://example.com/"
        page.title.return_value = "Example"
        service._console_buffers[0] = deque([("error", "old")])
        result = ToolResult("done")
        out = service._attach_page_state(result, page, console_since=1)
        assert "Console: 0 errors, 0 warnings" in out.output
        service._console_buffers[0].append(("warning", "new"))
        out = service._attach_page_state(result, page, console_since=1)
        assert "Console: 0 errors, 1 warnings" in out.output

    def test_snapshot_records_refs_and_generation(self):
        """原生 AI 快照：主 frame 与 iframe ref 都进同一张表，并记录代际。"""
        service = self._service()
        page = MagicMock()
        page.aria_snapshot.return_value = (
            '- button "Main" [ref=e1]\n'
            "  - iframe [ref=e2]:\n"
            '    - button "InFrame" [ref=f1e2]'
        )
        service._doc_generation[0] = 3
        service._build_snapshot(page, 0, None)
        assert service._resolve_ref(0, "e1")["name"] == "Main"
        assert service._resolve_ref(0, "f1e2")["name"] == "InFrame"
        assert service._snapshot_gen[(0, 0)] == 3

    def test_stale_ref_rejected_after_navigation(self):
        """导航后代际推进，旧快照的 ref 必须明确报错而不是静默复用。"""
        service = self._service()
        page = MagicMock()
        page.aria_snapshot.return_value = '- button "Main" [ref=e1]'
        service._build_snapshot(page, 0, None)
        service._doc_generation[0] = 1
        with pytest.raises(ValueError, match="before a page navigation"):
            service._resolve_ref(0, "e1")

    def test_close_page_cleans_per_tab_state(self):
        from collections import deque
        service = self._service()
        page = MagicMock()
        page.is_closed.return_value = True
        service._snapshot_refs = {(1, 0): {"r1": self._ref()}, (1, 2): {}, (0, 0): {}}
        service._console_buffers = {1: deque(), 0: deque()}
        service._request_buffers = {1: deque(), 0: deque()}
        service._dialog_buffers = {1: deque(), 0: deque()}
        service._page_pool = {1: (page, 0.0)}
        service._listener_pages = {id(page)}
        service._active_tab_index = 1
        service._close_page_internal(1, page)
        assert all(k[0] != 1 for k in service._snapshot_refs)
        assert 1 not in service._dialog_buffers
        assert 1 not in service._console_buffers
        assert 1 not in service._request_buffers
        assert service._active_tab_index is None

    def test_close_active_tab_falls_back_to_recent_page(self):
        service = self._service()
        old = MagicMock()
        recent = MagicMock()
        service._page_pool = {1: (old, 10.0), 2: (recent, 20.0)}
        service._active_tab_index = 1
        service._close_page_internal(1, old)
        assert service._active_tab_index == 2

    def test_closed_tab_index_is_reused(self):
        """关闭的 tab 编号归还并复用于新 tab（编号不再只增不减）。"""
        service = self._service()
        page = MagicMock()
        page.is_closed.return_value = True
        service._page_pool = {3: (page, 0.0)}
        service._listener_pages = {id(page)}
        service._active_tab_index = 3
        service._close_page_internal(3, page)
        assert 3 in service._free_tab_indices

        service._context = MagicMock()
        service._context.new_page.return_value = MagicMock()
        service._touch_page = MagicMock()
        assert service._open_new_page() == 3
        assert service._free_tab_indices == []

    # ─── navigate SSRF 预检 / skip 参数 ───────────────────────────

    def test_navigate_private_rejects_without_skip(self):
        service = self._service()
        service._run_in_worker = MagicMock(return_value=ToolResult("should not run"))
        result = service.navigate("http://127.0.0.1:8885/tcmp-war/")
        assert result.error
        service._run_in_worker.assert_not_called()

    def test_navigate_public_ok(self):
        service = self._service()
        service._run_in_worker = MagicMock(return_value=ToolResult("navigated"))
        result = service.navigate("https://example.com")
        assert result.output == "navigated"
        service._run_in_worker.assert_called_once()

    def test_navigate_approved_non_public_allows_private(self):
        """已批准的非公网导航：跳过私网判定并真正执行。"""
        service = self._service()
        service._run_in_worker = MagicMock(return_value=ToolResult("navigated"))
        result = service.navigate("http://127.0.0.1:8885/tcmp-war/", approved_non_public=True)
        assert result.output == "navigated"
        service._run_in_worker.assert_called_once()

    def test_navigate_failure_restores_session_tab_and_active(self):
        """offline 等导航失败回收新建 tab 后，会话当前 tab 与 active 回到调用前的页。"""
        service = self._service()
        prev, other, blank = MagicMock(), MagicMock(), MagicMock()
        for p in (prev, other, blank):
            p.is_closed.return_value = False
        blank.goto.side_effect = RuntimeError("net::ERR_INTERNET_DISCONNECTED")
        service._page_pool = {1: (prev, 10.0), 2: (blank, 0.0), 3: (other, 50.0)}
        service._free_tab_indices = [2]
        service._remember_session_tab(1)
        service._ensure_connected = MagicMock(return_value=None)
        service._ensure_listeners = MagicMock()
        service._run_in_worker = lambda func, timeout=None: func()

        result = service.navigate("https://example.com")

        assert result.error
        assert 2 not in service._page_pool
        assert service._session_tab() == 1
        assert service._active_tab_index == 1

    def test_navigate_approved_still_blocks_hard_deny(self):
        """回归：用户批准不得连带绕过 scheme 白名单与云元数据端点。

        此前 skip_ssrf=True 跳过的是整段校验（含 scheme），批准一个
        file:///... 即可让 Playwright 读本地文件。
        """
        service = self._service()
        service._run_in_worker = MagicMock(return_value=ToolResult("navigated"))
        for url in ("file:///etc/passwd", "http://169.254.169.254/latest/meta-data/"):
            result = service.navigate(url, approved_non_public=True)
            assert result.error
        service._run_in_worker.assert_not_called()

    # ─── get_text selector ───────────────────────────────────────

    def test_get_text_with_selector_returns_element_text(self):
        """selector 给出时只返回该元素文本，不再返回整页。"""
        service = self._service()
        page = MagicMock()
        page.locator.return_value.first.count.return_value = 1
        page.locator.return_value.first.inner_text.return_value = "H1 TEXT"
        result = self._run(service, "get_text", page, selector="h1")
        assert not result.error
        assert result.output == "Text of 'h1' (7 chars):\nH1 TEXT"
        page.locator.assert_called_once_with("h1")

    def test_get_text_selector_not_found_errors(self):
        """选择器命中不到元素时报错，而不是悄悄返回整页。"""
        service = self._service()
        page = MagicMock()
        page.locator.return_value.first.count.return_value = 0
        result = self._run(service, "get_text", page, selector="#does-not-exist")
        assert result.error
        assert "selector not found" in result.output

    def test_get_text_without_selector_reads_body(self):
        """不传 selector（或传空白）时保持整页行为。"""
        service = self._service()
        page = MagicMock()
        page.inner_text.return_value = "WHOLE PAGE"
        result = self._run(service, "get_text", page)
        assert result.output == "Page text (10 chars):\nWHOLE PAGE"
        page.inner_text.assert_called_once_with("body")

        blank = self._run(service, "get_text", page, selector="   ")
        assert blank.output == "Page text (10 chars):\nWHOLE PAGE"

    def test_get_text_limit_truncates_chars(self):
        """text 提取的 limit 是字符上限，而不是被忽略。"""
        service = self._service()
        page = MagicMock()
        page.inner_text.return_value = "x" * 300
        result = self._run(service, "get_text", page, limit=100)
        assert not result.error
        assert result.output == (
            "Page text (300 chars):\n" + "x" * 100
            + "\n... (showing first 100 of 300 chars; raise limit for more)")

    def test_upload_receipt_normalizes_path(self):
        """上传回执用规范路径（/ 与重复分隔符归一），实际传给 Playwright 的仍是原值。"""
        from core.browser.browser_service import _ACTION_TIMEOUT_MS
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref()}
        result = self._run(service, "upload", page, ref="r1", path="C:/f//a.txt")
        assert not result.error
        assert result.output.endswith(": " + os.path.normpath("C:/f//a.txt"))
        page.locator.return_value.set_input_files.assert_called_once_with(
            "C:/f//a.txt", timeout=_ACTION_TIMEOUT_MS
        )

    def test_evidence_report_omits_trace_without_tracing(self, tmp_path):
        """失败留证没有 tracing，report.md 不应声称存在 trace.zip。"""
        from core.browser.browser_service import _write_evidence_files
        page = MagicMock()
        page.url = "https://example.com"
        page.title.return_value = "Example"
        _write_evidence_files(str(tmp_path), tab=0, requests=[], console=[],
                              page_errors=[], ws=[], page=page)
        report = (tmp_path / "report.md").read_text(encoding="utf-8")
        assert "trace.zip" not in report
        assert "network.har" in report

    def test_evidence_report_lists_trace_when_tracing(self, tmp_path):
        """evidence_stop 导出了 trace.zip，report.md 才列出它。"""
        from core.browser.browser_service import _write_evidence_files
        page = MagicMock()
        page.url = "https://example.com"
        page.title.return_value = "Example"
        _write_evidence_files(str(tmp_path), tab=0, requests=[], console=[],
                              page_errors=[], ws=[], page=page, has_trace=True)
        report = (tmp_path / "report.md").read_text(encoding="utf-8")
        assert "trace.zip" in report

    def test_evidence_stop_filters_other_tab_buffers(self, tmp_path):
        """证据包只包含被录标签页的请求与 console，不能混入其他 tab。"""
        import json
        service = self._service()
        service._evidence_dir = str(tmp_path)
        sess = service._read_session()
        sess.evidence_tab = 1
        sess.evidence_since = 0.0
        service._request_buffers = {
            0: [{"ts": 1.0, "url": "http://x/tab0", "method": "GET"}],
            1: [{"ts": 2.0, "url": "http://x/tab1", "method": "GET"}],
        }
        service._console_buffers = {
            0: [("log", "from-tab0", 1.0)],
            1: [("log", "from-tab1", 2.0)],
        }
        page = MagicMock()
        page.aria_snapshot.return_value = "tree"
        result = self._run(service, "evidence_stop", page, tab_index=1)
        assert not result.error
        har = json.loads((tmp_path / "network.har").read_text(encoding="utf-8"))
        assert [e["request"]["url"] for e in har["log"]["entries"]] == ["http://x/tab1"]
        console = (tmp_path / "console.log").read_text(encoding="utf-8")
        assert "from-tab1" in console
        assert "from-tab0" not in console

    def test_evidence_report_reports_missing_screenshot(self, tmp_path):
        """截图失败必须写进报告，不能静默留一个空目录。"""
        from core.browser.browser_service import _write_evidence_files
        page = MagicMock()
        page.url = "https://example.com"
        page.title.return_value = "Example"
        page.aria_snapshot.return_value = "tree"
        page.screenshot.side_effect = RuntimeError("background tab")
        _write_evidence_files(str(tmp_path), tab=0, requests=[], console=[],
                              page_errors=[], ws=[], page=page)
        report = (tmp_path / "report.md").read_text(encoding="utf-8")
        assert "## 缺失" in report
        assert "screenshots（RuntimeError: background tab）" in report
        assert "- `screenshots/`" not in report
        assert "- `snapshots/`" in report

    def test_evidence_screenshot_falls_back_to_viewport(self, tmp_path):
        """整页截图卡住时回退可视区域，仍应产出截图而不是记缺失。"""
        from pathlib import Path

        from core.browser.browser_service import _write_evidence_files
        page = MagicMock()
        page.url = "https://example.com"
        page.title.return_value = "Example"
        page.aria_snapshot.return_value = "tree"
        calls = []

        def _shot(path=None, **kw):
            calls.append(kw.get("full_page"))
            if kw.get("full_page"):
                raise TimeoutError("Page.screenshot: Timeout 10000ms exceeded")
            Path(path).write_bytes(b"png")

        page.screenshot.side_effect = _shot
        notes = []
        written, missing = _write_evidence_files(
            str(tmp_path), tab=0, requests=[], console=[], page_errors=[],
            ws=[], page=page, notes=notes)
        # 整页 → 整页重试 → 可视区兜底
        assert calls == [True, True, False]
        assert "screenshots/" in written
        assert not any("screenshots" in item for item in missing)
        assert notes and notes[0].startswith("screenshots/（可视区回退")
        report = (tmp_path / "report.md").read_text(encoding="utf-8")
        assert "可视区回退" in report

    def test_evidence_screenshot_retries_full_page_in_foreground(self, tmp_path):
        """后台页连续整页超时后切前台重试，成功后把原页面切回来。"""
        from pathlib import Path

        from core.browser.browser_service import _write_evidence_files
        page = MagicMock()
        page.url = "https://example.com"
        page.title.return_value = "Example"
        page.aria_snapshot.return_value = "tree"
        restore = MagicMock()
        calls = []

        def _shot(path=None, **kw):
            calls.append(kw.get("full_page"))
            if kw.get("full_page") and calls.count(True) < 3:
                raise TimeoutError("Page.screenshot: Timeout 10000ms exceeded")
            Path(path).write_bytes(b"png")

        page.screenshot.side_effect = _shot
        written, missing = _write_evidence_files(
            str(tmp_path), tab=0, requests=[], console=[], page_errors=[],
            ws=[], page=page, focus_restore_page=restore)
        assert calls == [True, True, True]
        page.bring_to_front.assert_called_once()
        restore.bring_to_front.assert_called_once()
        assert "screenshots/" in written
        assert not missing
        assert "可视区回退" not in (tmp_path / "report.md").read_text(encoding="utf-8")

    def test_evidence_stop_files_receipt_lists_only_written(self, tmp_path):
        """回执 Files 只列实际产物；缺失的截图不能同时出现在 Files 里。"""
        service = self._service()
        service._evidence_dir = str(tmp_path)
        sess = service._read_session()
        sess.evidence_tab = 1
        sess.evidence_since = 0.0
        page = MagicMock()
        page.aria_snapshot.return_value = "tree"
        page.screenshot.side_effect = TimeoutError(
            "Page.screenshot: Timeout 10000ms exceeded")
        result = self._run(service, "evidence_stop", page, tab_index=1)
        assert not result.error
        files_line = next(ln for ln in result.output.splitlines()
                          if ln.startswith("Files:"))
        assert "screenshots/" not in files_line
        assert "network.har" in files_line
        assert "Missing: screenshots" in result.output

    def test_evidence_har_skips_extension_requests(self, tmp_path):
        """证据包 HAR 与请求计数不含 chrome-extension:// 流量。"""
        import json
        service = self._service()
        service._evidence_dir = str(tmp_path)
        sess = service._read_session()
        sess.evidence_tab = 1
        sess.evidence_since = 0.0
        service._request_buffers = {1: [
            {"ts": 1.0, "url": "http://x/page", "method": "GET"},
            {"ts": 2.0, "url": "chrome-extension://abc/background.js",
             "method": "GET"},
        ]}
        page = MagicMock()
        page.aria_snapshot.return_value = "tree"
        result = self._run(service, "evidence_stop", page, tab_index=1)
        assert not result.error
        har = json.loads((tmp_path / "network.har").read_text(encoding="utf-8"))
        assert [e["request"]["url"] for e in har["log"]["entries"]] == ["http://x/page"]
        report = (tmp_path / "report.md").read_text(encoding="utf-8")
        assert "网络请求：1" in report
        assert "已隐藏扩展请求 1" in report

    @staticmethod
    def _export_page(cookies, open_pages):
        """构造手动导出用的 mock page；open_pages: [(url, origin, {k: v}), ...]。"""
        page = MagicMock()
        context = page.context
        context.cookies.return_value = list(cookies)
        fake_pages = []
        for url, origin, entries in open_pages:
            p = MagicMock()
            p.is_closed.return_value = False
            p.url = url

            def _evaluate(expr, _origin=origin, _entries=entries):
                if expr == "location.origin":
                    return _origin
                return [{"name": k, "value": v} for k, v in _entries.items()]

            p.evaluate = MagicMock(side_effect=_evaluate)
            fake_pages.append(p)
        context.pages = fake_pages
        return page

    def test_context_export_receipt_wording(self, tmp_path):
        """回执写「导出所用 tab」，不给模型造成 tab 是活跃页的误解。"""
        service = self._service()
        page = self._export_page([], [])
        result = self._run(service, "context_export_storage", page,
                           path=str(tmp_path / "state.json"), tab_index=0)
        assert not result.error
        assert "exported from tab" in result.output
        assert "active tab" not in result.output

    def test_context_export_receipt_reports_context_and_counts(self, tmp_path):
        """导出回执要写明 context、cookie/origin 数量，并提示凭证风险。"""
        service = self._service()
        page = self._export_page(
            [{}, {}],
            [("https://x/page", "https://x", {"k": "v"})],
        )
        path = str(tmp_path / "state.json")
        result = self._run(service, "context_export_storage", page,
                           path=path, tab_index=0)
        assert not result.error
        assert "Context: default" in result.output
        assert "Cookies: 2" in result.output
        assert "Origins with storage: 1" in result.output
        assert "login credentials" in result.output
        assert result.meta["cookies"] == 2
        assert result.meta["origins"] == 1
        # 不走 Playwright storage_state（它内部会导航 origin，可能拖死浏览器）
        page.context.storage_state.assert_not_called()
        data = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
        assert data["cookies"] == [{}, {}]
        assert data["origins"] == [
            {"origin": "https://x", "localStorage": [{"name": "k", "value": "v"}]}
        ]

    def test_context_export_skips_non_http_and_failing_pages(self, tmp_path):
        """非 http(s) 页面与 evaluate 失败的页面跳过，其余 origin 仍导出。"""
        service = self._service()
        page = self._export_page([], [
            ("chrome-error://chromewebdata/", "chrome-error://chromewebdata", {}),
            ("https://x/page", "https://x", {"a": "1"}),
        ])
        bad = MagicMock()
        bad.is_closed.return_value = False
        bad.url = "https://y/"
        bad.evaluate.side_effect = RuntimeError("boom")
        real_pages = list(page.context.pages)
        page.context.pages = real_pages[:1] + [bad] + real_pages[1:]
        path = str(tmp_path / "s.json")
        result = self._run(service, "context_export_storage", page,
                           path=path, tab_index=0)
        assert not result.error
        data = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
        assert [o["origin"] for o in data["origins"]] == ["https://x"]

    def test_context_export_names_extra_context(self, tmp_path):
        service = self._service()
        page = self._export_page([], [])
        service._extra_contexts["ctx1"] = page.context
        result = self._run(service, "context_export_storage", page,
                           path=str(tmp_path / "s.json"), tab_index=0)
        assert "Context: ctx1" in result.output

    def test_context_new_storage_state_does_not_pass_to_playwright(self, tmp_path):
        """导入不经 new_context(storage_state=)：cookies 直接写，localStorage 走 init script。"""
        state = {
            "cookies": [{"name": "c1", "value": "v", "domain": "x"},
                        {"name": "c2", "value": "v2", "domain": "y"}],
            "origins": [{"origin": "https://ntp.msn.cn",
                         "localStorage": [{"name": "k", "value": "v"}]}],
        }
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        service = self._service()
        page = MagicMock()
        ctx = MagicMock()
        ctx.new_page.return_value = MagicMock()
        page.context.browser.new_context.return_value = ctx

        result = self._run(service, "context_new", page, name="imp",
                           storage_state=str(state_path))

        assert not result.error
        page.context.browser.new_context.assert_called_once_with()
        ctx.add_cookies.assert_called_once_with(state["cookies"])
        ctx.add_init_script.assert_called_once()
        script = ctx.add_init_script.call_args.kwargs["script"]
        assert "https://ntp.msn.cn" in script
        assert "localStorage.setItem" in script
        assert "cookies 2/2" in result.output
        assert "localStorage origins 1" in result.output

    def test_context_new_invalid_storage_state_fails_before_browser(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        service = self._service()
        page = MagicMock()
        result = self._run(service, "context_new", page, name="imp",
                           storage_state=str(bad))
        assert result.error
        assert "invalid storage_state" in result.output
        page.context.browser.new_context.assert_not_called()

    def test_context_new_storage_state_cookie_fallback_per_entry(self, tmp_path):
        """整批 add_cookies 失败时逐条降级，跳过非法条目并回报数量。"""
        state = {"cookies": [{"name": "a"}, {"name": "b"}], "origins": []}
        state_path = tmp_path / "state.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        service = self._service()
        page = MagicMock()
        ctx = MagicMock()
        ctx.new_page.return_value = MagicMock()
        ctx.add_cookies.side_effect = [RuntimeError("bad batch"), None,
                                       RuntimeError("bad single")]
        page.context.browser.new_context.return_value = ctx

        result = self._run(service, "context_new", page, name="imp",
                           storage_state=str(state_path))

        assert not result.error
        assert "cookies 1/2" in result.output

    def test_download_private_url_blocked_without_approval(self, tmp_path):
        service = self._service(tmp_path)
        page = MagicMock()
        cm, dl = self._download_cm()
        dl.url = "http://127.0.0.1:8765/f.txt"
        page.expect_download.return_value = cm
        result = self._run(service, "download", page,
                           url="http://127.0.0.1:8765/f.txt",
                           save_path=str(tmp_path / "f.txt"))
        assert result.error
        assert "download URL blocked" in result.output
        dl.save_as.assert_not_called()

    def test_download_private_url_allowed_when_origin_approved(self, tmp_path):
        """navigate 已批准过同一 origin 时，ref/URL 下载不再被硬拒。"""
        service = self._service(tmp_path)
        service._approved_origins.add("http://127.0.0.1:8765")
        page = MagicMock()
        cm, dl = self._download_cm()
        dl.url = "http://127.0.0.1:8765/f.txt"
        page.expect_download.return_value = cm
        result = self._run(service, "download", page,
                           url="http://127.0.0.1:8765/f.txt",
                           save_path=str(tmp_path / "f.txt"))
        assert not result.error
        dl.save_as.assert_called_once()

    def test_download_private_url_approved_non_public(self, tmp_path):
        service = self._service(tmp_path)
        page = MagicMock()
        cm, dl = self._download_cm()
        dl.url = "http://127.0.0.1:8765/f.txt"
        page.expect_download.return_value = cm
        result = self._run(service, "download", page,
                           url="http://127.0.0.1:8765/f.txt",
                           save_path=str(tmp_path / "f.txt"),
                           approved_non_public=True)
        assert not result.error
        assert "http://127.0.0.1:8765" in service._approved_origins

    def test_auto_recover_kills_chrome(self):
        """自动恢复必须杀 Chrome：只换代 worker 的话，新线程仍连回卡死的 CDP。"""
        import threading
        service = self._service()
        service._recovery_lock = threading.Lock()
        service._recovering_sessions = set()
        service._recovering = False
        service._recovery_serial = threading.Lock()
        kill = MagicMock(return_value=True)
        restart = MagicMock()
        with patch.object(service, "_kill_chrome_internal", kill), \
                patch.object(service, "_restart_worker", restart):
            service._recover("worker task timeout (60s)", "s1")
        kill.assert_called_once()
        restart.assert_called_once()
        assert service._recovering is False
        assert "s1" not in service._recovering_sessions
        assert service._session_for("s1").recoveries == 1

    def test_auto_recover_without_kill_still_restarts_shared_worker(self):
        """连杀不到 Chrome（外部附着）也要换代共享 worker；所有会话共用它。"""
        import threading
        service = self._service()
        service._recovery_lock = threading.Lock()
        service._recovering_sessions = set()
        service._recovering = False
        service._recovery_serial = threading.Lock()
        other = service._session_for("s2")
        restart = MagicMock()
        with patch.object(service, "_kill_chrome_internal", MagicMock(return_value=False)), \
                patch.object(service, "_restart_worker", restart), \
                patch.object(service, "_restart_session_worker") as restart_one:
            service._recover("worker task timeout (60s)", "s1")
        # 超时自愈时 worker 正卡死，不再投递 stop（会白等），直接换代
        restart.assert_called_once_with(stop_playwright=False)
        restart_one.assert_not_called()
        assert service._session_for("s2") is other

    def test_release_session_timeout_does_not_recover(self):
        """释放会话时的清理超时不能触发全局自愈（会杀掉别的会话的 Chrome）。"""
        import threading
        import time
        service = self._service()
        service._ops_lock = threading.Lock()
        service._active_ops = 0
        service._last_activity_ts = 0.0
        schedule = MagicMock()
        with patch.object(service, "_schedule_recovery", schedule):
            with pytest.raises(TimeoutError):
                service._run_in_worker(time.sleep, 0.5, timeout=0.05,
                                       session_key="s1", recover=False)
        schedule.assert_not_called()

    def test_reset_refuses_while_recovering_and_force_preempts(self):
        import threading
        import time
        service = self._service()
        service._recovery_lock = threading.Lock()
        service._recovering = True
        service._last_recovery_ts = time.time() - 3
        kill = MagicMock()
        with patch.object(service, "_kill_chrome_internal", kill), \
                patch.object(service, "_restart_worker", MagicMock()):
            refused = service.reset()
            assert refused.error
            assert "force=true" in refused.output
            kill.assert_not_called()
            forced = service.reset(force=True)
        assert not forced.error
        kill.assert_called_once()
        assert service._recovering is False

    def test_evidence_records_new_tabs_in_same_context(self):
        """录制期间同一 context 新开的 tab 纳入证据范围，其他 context 不纳入。"""
        service = self._service()
        sess = service._read_session()
        ctx = MagicMock()
        sess.evidence_context = ctx
        sess.evidence_since = 1.0
        sess.evidence_tabs = {0}
        page = MagicMock()
        page.context = ctx
        service._add_evidence_tab(1, page)
        assert sess.evidence_tabs == {0, 1}

        other = MagicMock()  # 别的 context（隔离 context）不纳入
        service._add_evidence_tab(2, other)
        assert 2 not in sess.evidence_tabs

        sess.evidence_since = 0.0  # 未在录制中也就不纳入
        service._add_evidence_tab(3, page)
        assert 3 not in sess.evidence_tabs
