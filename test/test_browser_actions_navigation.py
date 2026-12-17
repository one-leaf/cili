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


class TestEnhancedActionsNavigation(BrowserActionsTestBase):
    """滚动、悬停/拖拽/上传/表单填写、抽取、对话框动作。"""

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
        result = self._run(service, "upload", page, ref="r1", paths=["C:\\f\\a.txt"])
        assert not result.error
        assert "a.txt" in result.output
        page.locator.return_value.set_input_files.assert_called_once_with(
            ["C:\\f\\a.txt"], timeout=_ACTION_TIMEOUT_MS
        )

    def test_upload_to_non_file_input_reports_error(self):
        """CDP 对 input[type=text] 静默 no-op：必须回读 files 数量，不能报成功。"""
        from core.browser.browser_service import _ACTION_TIMEOUT_MS
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref(role="textbox", ref="e1")}
        locator = page.locator.return_value
        locator.evaluate.return_value = 0
        result = self._run(service, "upload", page, ref="r1", paths=["C:\\f\\a.txt"])
        assert result.error
        assert "did not accept the file" in result.output
        locator.set_input_files.assert_called_once_with(
            ["C:\\f\\a.txt"], timeout=_ACTION_TIMEOUT_MS
        )

    def test_upload_label_target_checks_control(self):
        """目标是 <label> 时 Playwright 把文件挂到关联 input，回读要走 el.control。"""
        from core.browser.browser_service import _ACTION_TIMEOUT_MS
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref(role="label", ref="e1")}
        locator = page.locator.return_value
        locator.evaluate.return_value = 1
        result = self._run(service, "upload", page, ref="r1", paths=["C:\\f\\a.txt"])
        assert not result.error
        js = locator.evaluate.call_args[0][0]
        assert "el.control" in js
        assert locator.evaluate.call_args[1]["timeout"] == _ACTION_TIMEOUT_MS

    def test_upload_uses_pending_file_chooser(self):
        service = self._service()
        page = MagicMock()
        chooser = MagicMock()
        service._file_choosers[0] = [chooser]
        result = self._run(service, "upload", page, paths=["C:\\f\\a.txt"])
        assert not result.error
        chooser.set_files.assert_called_once_with(["C:\\f\\a.txt"])

    def test_upload_fills_input_from_chooser_cancel(self):
        service = self._service()
        page = MagicMock()
        chooser = MagicMock()
        service._file_choosers[0] = [chooser]
        result = self._run(service, "upload", page, paths=[])
        assert "cancelled" in result.output
        chooser.set_files.assert_called_once_with([])

    def test_drop_files_and_data(self):
        from core.browser.browser_service import _ACTION_TIMEOUT_MS
        service = self._service()
        page = MagicMock()
        service._snapshot_refs[(0, 0)] = {"r1": self._ref(role="region", ref="e1")}
        result = self._run(service, "drop", page, ref="r1",
                           paths=["C:\\f\\a.txt"], data={"text/plain": "hi"})
        assert not result.error
        assert "Dropped 1 file(s) and 1 data item(s)" in result.output
        page.locator.return_value.drop.assert_called_once_with(
            {"files": ["C:\\f\\a.txt"], "data": {"text/plain": "hi"}},
            timeout=_ACTION_TIMEOUT_MS,
        )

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

