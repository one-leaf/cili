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


class TestEnhancedActionsRefs(BrowserActionsTestBase):
    """frame 解析/ref 双键/tab 清理、navigate SSRF 预检。"""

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

