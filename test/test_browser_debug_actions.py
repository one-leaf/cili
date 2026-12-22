"""浏览器测试/调试能力：网络采集、异常、存储、接口、路由、断言、context。"""

from __future__ import annotations

import time
from collections import deque
from unittest.mock import MagicMock, patch

from core.browser.browser_service import (
    _capture_failed_request,
    _capture_finished_request,
    _log_route,
    _route_logged,
)


def _service(tmp_path="C:\\proj"):
    from core.browser.browser_service import BrowserService

    service = BrowserService.__new__(BrowserService)
    # 会话容器必须先建立，否则 _SESSION_ATTR_MAP 中的字段会被写成实例属性、
    # 遮蔽会话代理。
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
    service._file_choosers = {}
    service._dialog_responses = {}
    service._console_nav_mark = {}
    service._listener_pages = set()
    service._project_root = str(tmp_path)
    service._free_tab_indices = []
    service._next_tab_index = 1
    return service


def _run(service, action_name, page, **kwargs):
    def fake_execute(op_name, func, tab_index=None, timeout=None):
        return func(page)

    with patch.object(service, "_execute_operation", side_effect=fake_execute):
        return getattr(service, action_name)(**kwargs)


class TestNetworkCapture:
    def test_route_mock_and_abort_are_recorded(self):
        buf = deque()
        req = MagicMock()
        req.method = "GET"
        req.url = "https://x/fx/api"
        req.resource_type = "fetch"
        req.headers = {"accept": "*/*"}

        _log_route(buf, req, "mock", status=200,
                   headers={"content-type": "application/json"}, body='{"ok":1}')
        assert buf[-1]["route_action"] == "mock"
        assert buf[-1]["status"] == 200
        assert _route_logged(buf, req)

        _log_route(buf, req, "abort")
        assert buf[-1]["status"] == 0
        assert buf[-1]["failure"] == "route aborted"

    def test_failed_request_skips_already_logged_route(self):
        buf = deque()
        req = MagicMock()
        req.method = "GET"
        req.url = "https://x/fx/api"
        req.resource_type = "fetch"
        req.headers = {}
        _log_route(buf, req, "abort")
        _capture_failed_request(buf, req)
        assert len(buf) == 1

    def test_capture_response_skips_already_logged_mock(self):
        service = _service()
        buf = deque()
        resp = MagicMock()
        resp.request = MagicMock()
        resp.request.method = "GET"
        resp.request.url = "https://x/fx/api"
        resp.request.resource_type = "fetch"
        resp.request.headers = {}
        _log_route(buf, resp.request, "mock", status=200, body="ok")
        service._capture_response(buf, resp)
        assert len(buf) == 1

    def test_capture_response_enriches_entry(self):
        service = _service()
        buf = deque()
        prev = MagicMock()
        prev.url = "https://x/old"
        prev.redirected_from = None
        resp = MagicMock()
        resp.request.method = "POST"
        resp.request.resource_type = "xhr"
        resp.request.headers = {"h": "v"}
        resp.request.post_data = '{"a":1}'
        resp.request.timing = {"responseEnd": 12.5}
        resp.request.redirected_from = prev
        resp.url = "https://x/api"
        resp.status = 201
        resp.headers = {"content-type": "application/json", "content-length": "8"}
        resp.body.return_value = b'{"ok":1}'
        service._capture_response(buf, resp)
        entry = buf[0]
        assert entry["resource_type"] == "xhr"
        assert entry["req_body"] == '{"a":1}'
        assert entry["redirect_chain"] == ["https://x/old"]
        assert entry["timing"]["responseEnd"] == 12.5
        # body 不在事件回调里读（会堵死 CDP），只记 _resp 引用，动作期间补读
        assert "body_text" not in entry
        assert entry["_resp"] is resp
        assert entry["ts"] > 0

    def test_capture_finished_request_updates_timing(self):
        """response 事件时 responseEnd 是 -1，requestfinished 时补写完整 timing。"""
        service = _service()
        buf = deque()
        resp = MagicMock()
        req = resp.request
        req.timing = {"startTime": 0, "responseStart": 1.0, "responseEnd": -1}
        resp.url = "https://x/api"
        resp.status = 200
        resp.headers = {}
        service._capture_response(buf, resp)
        assert buf[0]["timing"]["responseEnd"] == -1
        assert buf[0]["_req"] is req
        req.timing = {"startTime": 0, "responseStart": 1.0, "responseEnd": 42.0}
        _capture_finished_request(buf, req)
        assert buf[0]["timing"]["responseEnd"] == 42.0
        assert "_req" not in buf[0]

    def test_capture_failed_request(self):
        buf = deque()
        req = MagicMock()
        req.method = "GET"
        req.url = "https://x/broken"
        req.failure = "net::ERR_CONNECTION_REFUSED"
        req.resource_type = "document"
        req.headers = {}
        req.post_data = None
        req.redirected_from = None
        _capture_failed_request(buf, req)
        assert buf[0]["status"] == 0
        assert "ERR_CONNECTION_REFUSED" in buf[0]["failure"]

    def test_requests_filters_and_summary(self):
        service = _service()
        page = MagicMock()
        service._request_buffers[0] = deque([
            {"method": "GET", "url": "https://x/a", "status": 200,
             "resource_type": "document", "ts": 1},
            {"method": "POST", "url": "https://x/api", "status": 404,
             "resource_type": "xhr", "ts": 2},
            {"method": "GET", "url": "https://x/broken", "status": 0,
             "failure": "ERR_ABORTED", "resource_type": "script", "ts": 3},
        ])
        result = _run(service, "requests", page, status="4xx")
        assert "https://x/api 404" in result.output
        assert "https://x/a 200" not in result.output
        assert "4xx:1" in result.output

        result = _run(service, "requests", page, method="post")
        assert "https://x/api 404" in result.output
        assert "https://x/a 200" not in result.output

        result = _run(service, "requests", page, resource_type="script")
        assert "https://x/broken 0" in result.output

        result = _run(service, "requests", page, failed_only=True)
        assert "ERR_ABORTED" in result.output
        assert "failed:1" in result.output

        result = _run(service, "requests", page, filter_text=r"/api$")
        assert "https://x/api 404" in result.output
        assert "https://x/a 200" not in result.output

        result = _run(service, "requests", page, filter_text="[")
        assert "No matching network requests" in result.output

    def test_requests_redacts_sensitive_headers(self):
        service = _service()
        page = MagicMock()
        service._request_buffers[0] = deque([
            {"method": "GET", "url": "https://x/a", "status": 200,
             "req_headers": {"authorization": "Bearer secret", "accept": "json"},
             "resp_headers": {"set-cookie": "sid=abc"}, "ts": 1},
        ])
        result = _run(service, "requests", page, details=True)
        assert "Bearer secret" not in result.output
        assert "sid=abc" not in result.output
        assert '"authorization": "***"' in result.output
        assert "accept" in result.output

    def test_request_detail_and_range(self):
        service = _service()
        page = MagicMock()
        service._request_buffers[0] = deque([
            {"method": "POST", "url": "https://x/a", "status": 201,
             "req_headers": {"a": "b"}, "resp_headers": {"c": "d"},
             "req_body": "payload", "body_text": "resp", "size": 4,
             "redirect_chain": ["https://x/old"]},
        ])
        result = _run(service, "request_detail", page, index=0)
        assert "Request #0" in result.output
        assert "payload" in result.output and "resp" in result.output
        assert "https://x/old" in result.output
        bad = _run(service, "request_detail", page, index=5)
        assert bad.error and "out of range" in bad.output

    def test_page_errors_output(self):
        service = _service()
        page = MagicMock()
        service._page_error_buffers[0] = deque([
            {"name": "TypeError", "message": "x is undefined",
             "stack": "TypeError: x is undefined\n    at app.js:1"},
        ])
        result = _run(service, "page_errors", page)
        assert "TypeError: x is undefined" in result.output
        assert "app.js:1" in result.output

    def test_console_since_and_three_tuple(self):
        service = _service()
        page = MagicMock()
        service._console_buffers[0] = deque([
            ("log", "old", time.time() - 100),
            ("error", "new", time.time()),
        ])
        result = _run(service, "console", page, since=10)
        assert "new" in result.output and "old" not in result.output

    def test_websocket_frames(self):
        service = _service()
        page = MagicMock()
        service._ws_buffers[0] = deque([
            {"direction": "open", "url": "wss://x/ws", "payload": ""},
            {"direction": "sent", "url": "wss://x/ws", "payload": "hello"},
            {"direction": "received", "url": "wss://y/ws", "payload": "world"},
        ])
        result = _run(service, "websocket_frames", page)
        assert "[sent] hello" in result.output
        assert "[received] world" in result.output
        sent = _run(service, "websocket_frames", page, direction="sent")
        assert "hello" in sent.output and "world" not in sent.output
        # filter 必须命中真实帧（url 记录在每一帧上）
        filtered = _run(service, "websocket_frames", page, url_filter="x/ws")
        assert "hello" in filtered.output
        assert "world" not in filtered.output


class TestListenersRegistration:
    def test_listeners_include_file_chooser_and_nav_mark(self):
        """按 MCP 语义不再挂请求路由拦截；新增 filechooser 与 framenavigated 监听。"""
        service = _service()
        page = MagicMock()
        handlers = {}
        page.on.side_effect = lambda ev, fn: handlers.setdefault(ev, []).append(fn)
        service._ensure_listeners(page, 1)
        page.route.assert_not_called()
        assert "filechooser" in handlers
        assert "framenavigated" in handlers
        assert "requestfinished" in handlers
        # 回调接线：response 入缓冲，requestfinished 补写 timing
        resp = MagicMock()
        resp.request.timing = {"responseStart": 1.0, "responseEnd": -1}
        resp.url = "https://x/api"
        resp.status = 200
        resp.headers = {}
        handlers["response"][0](resp)
        resp.request.timing = {"responseStart": 1.0, "responseEnd": 9.0}
        handlers["requestfinished"][0](resp.request)
        entry = service._request_buffers[1][0]
        assert entry["timing"]["responseEnd"] == 9.0

    def test_dialog_response_queue_is_consumed(self):
        service = _service()
        service._dialog_buffers[1] = deque()
        service._dialog_responses[1] = [{"accept": True, "prompt_text": "ok"}]
        dlg = MagicMock()
        dlg.type = "prompt"
        dlg.message = "Name?"
        dlg.default_value = ""
        service._handle_dialog(1, dlg)
        dlg.accept.assert_called_once_with("ok")
        assert service._dialog_responses[1] == []


class TestSnapshotOptions:
    def test_snapshot_depth_boxes_and_save(self, tmp_path):
        service = _service(str(tmp_path))
        page = MagicMock()
        page.aria_snapshot.return_value = "- button \"Go\" [ref=e1]"
        target = tmp_path / "snap.txt"
        result = _run(service, "snapshot", page, depth=2, boxes=True,
                      save_path=str(target))
        assert not result.error
        assert "Saved full snapshot" in result.output
        assert target.read_text(encoding="utf-8") == '- button "Go" [ref=e1]'
        page.aria_snapshot.assert_called_once_with(mode="ai", depth=2, boxes=True)

    def test_snapshot_target_scopes_to_element(self):
        service = _service()
        page = MagicMock()
        loc = page.locator.return_value
        loc.aria_snapshot.return_value = "- button \"Only\" [ref=e5]"
        service._snapshot_refs[(0, 0)] = {"e1": {"ref": "e1", "role": "main", "name": ""}}
        service._snapshot_gen[(0, 0)] = 0
        result = _run(service, "snapshot", page, target="e1")
        assert not result.error
        assert "e5" in result.meta["refs"]
        loc.aria_snapshot.assert_called_once_with(mode="ai", timeout=10000)


class TestStorageActions:
    def test_storage_get_returns_raw_values(self):
        service = _service()
        page = MagicMock()
        page.evaluate.return_value = {"auth_token": "secret", "theme": "dark"}
        result = _run(service, "storage_get", page, kind="local")
        assert "theme = dark" in result.output
        assert "auth_token = secret" in result.output

    def test_storage_set_remove_clear(self):
        service = _service()
        page = MagicMock()
        set_result = _run(service, "storage_set", page, kind="session",
                          key="k", value="v")
        assert "sessionStorage set: k" in set_result.output
        _run(service, "storage_remove", page, kind="local", key="k")
        _run(service, "storage_clear", page, kind="local")
        assert page.evaluate.call_count >= 3


class TestApiRouteEmulate:
    def test_api_request_uses_context_request(self):
        service = _service()
        page = MagicMock()
        resp = MagicMock(status=200)
        resp.headers = {"content-type": "application/json"}
        resp.text.return_value = '{"ok":1}'
        page.context.request.fetch.return_value = resp
        result = _run(service, "api_request", page, url="https://x/api",
                      method="POST", json_body={"a": 1})
        assert "POST https://x/api -> 200" in result.output
        assert '{"ok":1}' in result.output
        kwargs = page.context.request.fetch.call_args.kwargs
        assert kwargs["method"] == "POST"
        assert kwargs["data"] == {"a": 1}

    def test_route_mock_and_offline(self):
        service = _service()
        page = MagicMock()
        result = _run(service, "route", page, action="mock",
                      pattern="**/api/*", status=503, body="down")
        assert "Route mocked" in result.output
        handler = page.route.call_args.args[1]
        route = MagicMock()
        handler(route)
        route.fulfill.assert_called_once_with(status=503, body="down", headers={})
        _run(service, "route", page, action="offline", offline=True)
        page.context.set_offline.assert_called_once_with(True)

    def test_route_pattern_covers_query_without_trailing_star(self):
        """pattern 不以 * 收尾且不含 ? 时自动补 *：带 query 的 URL 也能命中。"""
        service = _service()
        page = MagicMock()
        _run(service, "route", page, action="mock",
             pattern="**/mock2.json", status=200, body="{}")
        assert page.route.call_args.args[0] == "**/mock2.json*"

        _run(service, "route", page, action="unroute", pattern="**/mock2.json")
        assert page.unroute.call_args.args[0] == "**/mock2.json*"

        _run(service, "route", page, action="mock",
             pattern="**/mock2.json?zz=1", status=200, body="{}")
        assert page.route.call_args.args[0] == "**/mock2.json?zz=1"

    def test_route_delay_continues(self):
        service = _service()
        page = MagicMock()
        _run(service, "route", page, action="delay", pattern="**/api/*",
             delay_ms=50)
        handler = page.route.call_args.args[1]
        route = MagicMock()
        handler(route)
        # 延迟必须走 wait_for_timeout（不阻塞驱动线程），不能 time.sleep
        page.wait_for_timeout.assert_called_once_with(50)
        route.continue_.assert_called_once_with()

    def test_route_delay_ignores_closed_page(self):
        """延迟期间页面被关闭：不再 continue，也不抛异常。"""
        service = _service()
        page = MagicMock()
        page.wait_for_timeout.side_effect = RuntimeError("closed")
        _run(service, "route", page, action="delay", pattern="**/api/*",
             delay_ms=50)
        handler = page.route.call_args.args[1]
        route = MagicMock()
        handler(route)
        route.continue_.assert_not_called()

    def test_resize_emulate_media_and_offline(self):
        service = _service()
        page = MagicMock()
        page.viewport_size = {"width": 800, "height": 600}
        result = _run(service, "resize", page, width=800, height=600)
        assert "800" in result.output
        page.set_viewport_size.assert_called_once_with({"width": 800, "height": 600})
        result = _run(service, "emulate_media", page, color_scheme="dark",
                      reduced_motion="reduce", media="print")
        assert "color_scheme=dark" in result.output
        page.emulate_media.assert_called_once_with(
            color_scheme="dark", reduced_motion="reduce", media="print")
        _run(service, "set_offline", page, offline=True)
        page.context.set_offline.assert_called_once_with(True)


class TestVerify:
    def test_verify_pass_and_fail(self):
        service = _service()
        page = MagicMock()
        page.url = "https://x/done"
        loc = page.locator.return_value
        loc.is_visible.return_value = True
        loc.inner_text.return_value = "Hello world"
        loc.input_value.return_value = "abc"
        loc.count.return_value = 3
        checks = [
            {"kind": "visible", "target": "#ok"},
            {"kind": "text", "target": "#msg", "expected": "Hello"},
            {"kind": "value", "target": "#input", "expected": "abc"},
            {"kind": "count", "target": ".item", "expected": 3},
            {"kind": "url", "expected": "https://x/done"},
        ]
        result = _run(service, "verify", page, checks=checks)
        assert not result.error
        assert result.output.count("[PASS]") == 5

        bad = _run(service, "verify", page, checks=[
            {"kind": "text", "target": "#msg", "expected": "nope"},
        ])
        assert bad.error
        assert "[FAIL]" in bad.output

    def test_verify_status_against_network_buffer(self):
        service = _service()
        page = MagicMock()
        service._request_buffers[0] = deque([
            {"method": "POST", "url": "https://x/api/save", "status": 500, "ts": 1},
        ])
        result = _run(service, "verify", page, checks=[
            {"kind": "status", "target": r"/api/save$", "expected": "5xx"},
        ])
        assert not result.error

    def test_verify_url_contains_and_equals(self):
        service = _service()
        page = MagicMock()
        page.url = "https://example.com/path"
        result = _run(service, "verify", page, checks=[
            {"kind": "url", "expected": "example.com", "match": "contains"},
        ])
        assert not result.error
        bad = _run(service, "verify", page, checks=[
            {"kind": "url", "expected": "example.com", "match": "equals"},
        ])
        assert bad.error
        assert "[FAIL]" in bad.output

    def test_verify_visible_string_false_is_not_truthy(self):
        service = _service()
        page = MagicMock()
        page.locator.return_value.is_visible.return_value = True
        result = _run(service, "verify", page, checks=[
            {"kind": "visible", "target": "#error", "expected": "false"},
        ])
        assert result.error
        assert "[FAIL]" in result.output

    def test_verify_unknown_kind_is_inconclusive(self):
        service = _service()
        page = MagicMock()
        result = _run(service, "verify", page, checks=[
            {"kind": "nonsense", "target": "#x"},
        ])
        assert result.error
        assert "[INCONCLUSIVE]" in result.output


class TestContextAndEvidence:
    def test_context_new_close_list(self):
        service = _service()
        page = MagicMock()
        ctx = MagicMock()
        page.context.browser.new_context.return_value = ctx
        new_page = MagicMock()
        ctx.new_page.return_value = new_page
        result = _run(service, "context_new", page, name="c1")
        assert not result.error
        assert "Context 'c1' created" in result.output
        assert service._extra_contexts["c1"] is ctx
        listed = _run(service, "context_list", page)
        assert "c1" in listed.output
        closed = _run(service, "context_close", page, context_id="c1")
        assert not closed.error
        assert "c1" not in service._extra_contexts
        ctx.close.assert_called_once()

    def test_context_ids_do_not_collide_after_close(self):
        service = _service()
        page = MagicMock()
        ctxs = [MagicMock(), MagicMock(), MagicMock()]
        for ctx in ctxs:
            ctx.new_page.return_value = MagicMock()
        page.context.browser.new_context.side_effect = ctxs
        first = _run(service, "context_new", page)
        second = _run(service, "context_new", page)
        assert first.meta["context_id"] == "ctx1"
        assert second.meta["context_id"] == "ctx2"
        _run(service, "context_close", page, context_id="ctx1")
        third = _run(service, "context_new", page)
        assert third.meta["context_id"] == "ctx1"  # 复用空出的编号，不覆盖 ctx2
        assert "ctx2" in service._extra_contexts

    def test_evidence_start_creates_dir_and_tracing(self, tmp_path):
        service = _service(str(tmp_path))
        page = MagicMock()
        result = _run(service, "evidence_start", page, base_dir=str(tmp_path),
                      name="run")
        assert not result.error
        assert service._evidence_dir
        page.context.tracing.start.assert_called_once()
        assert "Evidence started" in result.output

    def test_evidence_stop_filters_since_start_and_scope(self, tmp_path):
        """证据只含录制范围内的 tab，且只保留录制开始后的条目。"""
        from collections import deque

        service = _service(str(tmp_path))
        page = MagicMock()
        page.url = "https://x/app"
        page.title.return_value = "App"
        _run(service, "evidence_start", page, base_dir=str(tmp_path), name="run")

        old_ts = service._sessions["default"].evidence_since - 100
        new_ts = service._sessions["default"].evidence_since + 1
        # 被录 tab（活跃页 0）：开始前的旧请求应剔除，开始后的保留
        service._request_buffers[0] = deque([
            {"url": "https://x/old", "status": 200, "ts": old_ts},
            {"url": "https://x/new", "status": 500, "ts": new_ts},
        ])
        service._console_buffers[0] = deque([
            ("log", "old", old_ts),
            ("error", "boom", new_ts),
        ])
        # 录制范围外的 tab：即便在开始之后也不得混入
        service._request_buffers[1] = deque([
            {"url": "https://x/other-tab", "status": 200, "ts": new_ts},
        ])
        service._console_buffers[1] = deque([("error", "other-tab", new_ts)])

        result = _run(service, "evidence_stop", page)
        assert not result.error
        report = (tmp_path / ".cili" / "browser" / "evidence").glob(
            "*/report.md").__next__().read_text(encoding="utf-8")
        assert "网络请求：1" in report
        assert "Console：1 条" in report
        har = (tmp_path / ".cili" / "browser" / "evidence").glob(
            "*/network.har").__next__().read_text(encoding="utf-8")
        assert "https://x/new" in har
        assert "other-tab" not in har
