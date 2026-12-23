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


class TestEnhancedActionsEvidence(BrowserActionsTestBase):
    """get_text、证据包、context 导出、reset 等动作。"""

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
        result = self._run(service, "upload", page, ref="r1", paths=["C:/f//a.txt"])
        assert not result.error
        assert result.output.endswith(": " + os.path.normpath("C:/f//a.txt"))
        page.locator.return_value.set_input_files.assert_called_once_with(
            ["C:/f//a.txt"], timeout=_ACTION_TIMEOUT_MS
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

    def test_context_export_selects_named_context_without_tab_index(self, tmp_path):
        """传 name 且不给 tab_index 时导出该隔离 context，而不是默认 context。"""
        service = self._service()
        target_page = self._export_page([{"name": "ctx1_cookie"}], [])
        default_page = self._export_page([{"name": "default_cookie"}], [])
        service._extra_contexts["ctx1"] = target_page.context
        service._tab_contexts[3] = target_page.context
        service._page_pool[3] = (target_page, 0.0)
        seen = {}

        def fake_execute(op_name, func, tab_index=None, timeout=None):
            seen["tab_index"] = tab_index
            return func(target_page if tab_index == 3 else default_page)

        with patch.object(service, "_execute_operation", side_effect=fake_execute):
            result = service.context_export_storage(
                str(tmp_path / "s.json"), context_name="ctx1")
        assert not result.error
        assert seen["tab_index"] == 3
        assert "Context: ctx1" in result.output
        data = json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))
        assert data["cookies"] == [{"name": "ctx1_cookie"}]

    def test_context_export_unknown_name_errors(self, tmp_path):
        service = self._service()
        result = service.context_export_storage(
            str(tmp_path / "s.json"), context_name="nope")
        assert result.error
        assert "not found" in result.output
        assert not (tmp_path / "s.json").exists()

    def test_context_export_rejects_conflicting_tab_index(self, tmp_path):
        service = self._service()
        page = self._export_page([], [])
        service._extra_contexts["ctx1"] = page.context
        service._tab_contexts[3] = page.context
        result = service.context_export_storage(
            str(tmp_path / "s.json"), tab_index=1, context_name="ctx1")
        assert result.error
        assert "does not belong" in result.output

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

    def test_download_private_url_allowed(self, tmp_path):
        """按 Playwright MCP 语义：内网/环回下载地址不再拦截，直接下载。"""
        service = self._service(tmp_path)
        page = MagicMock()
        cm, dl = self._download_cm()
        dl.url = "http://127.0.0.1:8765/f.txt"
        page.expect_download.return_value = cm
        result = self._run(service, "download", page,
                           url="http://127.0.0.1:8765/f.txt",
                           save_path=str(tmp_path / "f.txt"))
        assert not result.error
        dl.save_as.assert_called_once()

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
