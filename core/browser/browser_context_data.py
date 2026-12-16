"""BrowserService 的 browser-context-data 方法组（mixin）。

方法从 browser_service.py 机械拆出，行为不变；跨方法调用经 self。
"""

from __future__ import annotations

import json
import os
import time

from core.tools.result import (
    ToolResult,
)

from .browser_support import (
    _BODY_MAX_CHARS,
    _EVIDENCE_FILE_ORDER,
    _capture_failure_evidence,
    _cookie_host,
    _cookie_sensitive,
    _load_storage_state,
    _local_storage_init_script,
    _log_route,
    _redact_headers,
    _route_pattern,
    _status_matches,
    _storage_sensitive,
    _url_matches,
    _write_evidence_files,
)


class BrowserContextDataMixin:
    def context_new(self, name: str = "", storage_state: str | None = None) -> ToolResult:
        """新建隔离 context 并打开一个 tab；storage_state 可导入登录态。

        导入不走 Playwright 的 ``new_context(storage_state=...)``（它会自动开页
        导航每个 origin 写 localStorage，部分站点会让浏览器进程崩溃）：cookies
        用 ``add_cookies`` 立即写入，localStorage 用 init script 在首次访问对应
        origin 时按需补写。
        """
        cookies: list[dict] = []
        origins: dict[str, dict[str, str]] = {}
        if storage_state:
            try:
                cookies, origins = _load_storage_state(storage_state)
            except ValueError as e:
                return ToolResult(f"Error: invalid storage_state: {e}", error=True)

        def _do_new(page):
            browser = page.context.browser or self._browser
            if name and name in self._extra_contexts:
                return ToolResult(f"Context '{name}' already exists", error=True)
            ctx = browser.new_context()
            registered = False
            tab_index = None
            try:
                applied = 0
                if cookies:
                    try:
                        ctx.add_cookies(cookies)
                        applied = len(cookies)
                    except Exception:  # noqa: BLE001 —— 整批失败时逐条降级，跳过非法条目
                        for cookie in cookies:
                            try:
                                ctx.add_cookies([cookie])
                                applied += 1
                            except Exception:  # noqa: BLE001
                                continue
                if origins:
                    ctx.add_init_script(script=_local_storage_init_script(origins))
                if name:
                    ctx_id = name
                else:
                    n = 1
                    while f"ctx{n}" in self._extra_contexts:
                        n += 1
                    ctx_id = f"ctx{n}"
                new_page = ctx.new_page()
                tab_index = self._tabs.allocate()
                if tab_index is None:
                    # 固定池已满：淘汰一个默认 context 的 tab 释放槽位
                    victim_idx, victim_page = self._evict_lru_tab()
                    if victim_page is not None:
                        self._close_page_internal(victim_idx, victim_page)
                    tab_index = self._tabs.allocate()
                if tab_index is None:
                    try:
                        ctx.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return ToolResult("No free tab slot in the fixed pool", error=True)
                entry = self._page_pool.get(tab_index)
                if entry is not None:
                    # 空闲页槽位：关掉旧页，编号交给新 context 的页
                    self._close_page_internal(tab_index, entry[0])
                    if tab_index in self._tabs.free:
                        self._tabs.free.remove(tab_index)
                self._doc_generation[tab_index] = 0
                self._extra_contexts[ctx_id] = ctx
                registered = True
                self._tab_contexts[tab_index] = ctx
                self._touch_page(tab_index, new_page)
            except Exception:
                if registered:
                    self._extra_contexts.pop(ctx_id, None)
                if tab_index is not None:
                    self._tab_contexts.pop(tab_index, None)
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
                raise
            lines = [f"Context '{ctx_id}' created (tab {tab_index})"]
            if storage_state:
                lines.append(
                    f"Storage state: cookies {applied}/{len(cookies)}, "
                    f"localStorage origins {len(origins)} "
                    "(localStorage is seeded on first visit to each origin)"
                )
            return ToolResult(
                "\n".join(lines),
                meta={"context_id": ctx_id, "tab_index": tab_index},
            )

        return self._execute_operation("context_new", _do_new, tab_index=None)

    def context_close(self, context_id: str) -> ToolResult:
        """关闭隔离 context 及其全部 tab。"""
        def _do_close(page):
            ctx = self._extra_contexts.pop(context_id, None)
            if ctx is None:
                return ToolResult(f"Context '{context_id}' not found", error=True)
            for tab_index in [t for t, c in self._tab_contexts.items() if c is ctx]:
                entry = self._page_pool.get(tab_index)
                if entry:
                    self._close_page_internal(tab_index, entry[0])
            try:
                ctx.close()
            except Exception:
                pass
            return ToolResult(f"Context '{context_id}' closed")

        return self._execute_operation("context_close", _do_close, tab_index=None)

    def context_list(self) -> ToolResult:
        """列出默认 context 与隔离 context。"""
        def _do_list(page):
            lines = [f"default context: tab(s) "
                     f"{[t for t in self._page_pool if t not in self._tab_contexts]}"]
            for ctx_id, ctx in self._extra_contexts.items():
                tabs = [t for t, c in self._tab_contexts.items() if c is ctx]
                lines.append(f"{ctx_id}: tab(s) {tabs}")
            return ToolResult("Contexts:\n" + "\n".join(lines))

        return self._execute_operation("context_list", _do_list, tab_index=None)

    def context_export_storage(self, path: str,
                               tab_index: int | None = None) -> ToolResult:
        """导出指定标签页所属 context 的 storage state 到文件。

        不走 ``context.storage_state()``：它会为不在当前页面上的 origin 开临时页
        导航收集 localStorage，遇特定站点会让整个浏览器进程崩溃。这里改为读
        cookies + 当前打开页面的 localStorage；未打开页面的 origin 不导出。
        """
        def _do_export(page):
            context = page.context
            context_id = "default"
            for ctx_id, ctx in self._extra_contexts.items():
                if ctx is context:
                    context_id = ctx_id
                    break
            cookies = list(context.cookies() or [])
            origins: list[dict] = []
            seen: set[str] = set()
            for p in list(context.pages or []):
                try:
                    if p.is_closed():
                        continue
                    url = p.url or ""
                except Exception:  # noqa: BLE001
                    continue
                if not url.startswith(("http://", "https://")):
                    continue
                try:
                    origin = p.evaluate("location.origin")
                except Exception:  # noqa: BLE001
                    continue
                if (not isinstance(origin, str)
                        or not origin.startswith(("http://", "https://"))
                        or origin in seen):
                    continue
                seen.add(origin)
                try:
                    items = p.evaluate(
                        "() => Object.entries(localStorage).map("
                        "([name, value]) => ({name, value}))"
                    )
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(items, list):
                    continue
                entries = [
                    {"name": str(item["name"]), "value": str(item.get("value", ""))}
                    for item in items
                    if isinstance(item, dict) and "name" in item
                ]
                origins.append({"origin": origin, "localStorage": entries})
            abs_path = os.path.abspath(path)
            os.makedirs(os.path.dirname(abs_path), exist_ok=True)
            state = {"cookies": cookies, "origins": origins}
            with open(abs_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            return ToolResult(
                f"Storage state exported: {path}\n"
                f"Context: {context_id} (exported from tab {self._find_tab_index(page)})\n"
                f"Cookies: {len(cookies)} | Origins with storage: {len(origins)}\n"
                "Note: localStorage is collected only from pages currently open in "
                "this context; origins without an open page are not exported.\n"
                "Warning: the file contains live login credentials; keep it private.",
                meta={"path": path, "context_id": context_id,
                      "cookies": len(cookies), "origins": len(origins)},
            )

        return self._execute_operation("context_export", _do_export, tab_index=tab_index)

    def dialogs(self, clear: bool = False, tab_index: int | None = None) -> ToolResult:
        """返回该 tab 捕获的 JS 弹窗（alert/confirm/prompt）。弹窗已被自动关闭。"""
        def _do_dialogs(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._dialog_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No dialogs captured yet.")
            msgs = list(buf)
            if clear:
                buf.clear()
            if not msgs:
                return ToolResult("No dialogs captured.")
            lines = []
            for item in msgs:
                t, m = item[0], item[1]
                line = f"[{t}] {m}"
                if len(item) > 2:
                    line += f" (default: {item[2]!r})"
                lines.append(line)
            return ToolResult(
                f"Dialogs (tab {actual_tab}, {len(lines)}):\n" + "\n".join(lines)
            )

        return self._execute_operation("dialogs", _do_dialogs, tab_index=tab_index)

    def get_frames(self, tab_index: int | None = None) -> ToolResult:
        """列出当前页面的所有 frame（index 0 为主 frame，其余为 iframe）。"""
        def _do_get_frames(page):
            frames = page.frames
            if not frames:
                return ToolResult("No frames found")
            lines = []
            for i, f in enumerate(frames):
                name = f.name or "(unnamed)"
                url = f.url or "(no url)"
                tag = " [MAIN]" if i == 0 else ""
                lines.append(f"  frame {i}: {name}{tag}\n    URL: {url}")
            return ToolResult(f"Frames ({len(lines)}):\n\n" + "\n".join(lines))

        return self._execute_operation("get_frames", _do_get_frames, tab_index=tab_index)

    def get_cookies(self, url: str | None = None, tab_index: int | None = None) -> ToolResult:
        """返回当前站点 cookies；默认只读当前页同站，敏感值掩码。

        ``url`` 只允许当前 host 或其父域；跨站请求直接拒绝，避免把整个
        Chrome profile 的登录态交给调用方。
        """
        def _do_get_cookies(page):
            page_url = page.url or ""
            page_host = _cookie_host(page_url)
            target_url = url or page_url
            target_host = _cookie_host(target_url)
            if not target_host:
                return ToolResult(
                    "Error: no current page/site; navigate to a site first.", error=True)
            if url:
                allowed = bool(page_host) and (
                    target_host == page_host
                    or (target_host.count(".") >= 1 and page_host.endswith("." + target_host))
                )
                if not allowed:
                    return ToolResult(
                        f"Error: refusing to read cookies for {target_host}; "
                        "only the current site (or its parent domain) is allowed. "
                        "Navigate to that site first.",
                        error=True,
                    )
            ctx = page.context
            cookies = ctx.cookies(urls=[target_url])
            if not cookies:
                return ToolResult(f"No cookies found for {target_host}")
            lines = []
            masked = 0
            for c in cookies:
                name = c.get("name", "")
                value = c.get("value", "")
                if _cookie_sensitive(name, bool(c.get("httpOnly"))):
                    value = "***"
                    masked += 1
                lines.append(
                    f"  {name} = {value} "
                    f"(domain={c.get('domain')}, path={c.get('path')}, "
                    f"secure={c.get('secure')}, httpOnly={c.get('httpOnly')}, sameSite={c.get('sameSite')})"
                )
            head = f"Cookies for {target_host} ({len(cookies)}):"
            if masked:
                head += f"\nSensitive values masked: {masked}"
            return ToolResult(head + "\n" + "\n".join(lines))

        return self._execute_operation("get_cookies", _do_get_cookies, tab_index=tab_index)

    def clear_cookies(self, tab_index: int | None = None) -> ToolResult:
        """清除当前浏览器 context 的全部 cookies。"""
        def _do_clear_cookies(page):
            ctx = page.context
            ctx.clear_cookies()
            return ToolResult("All cookies cleared")

        return self._execute_operation("clear_cookies", _do_clear_cookies, tab_index=tab_index)

    def set_cookie(self, cookie: dict, tab_index: int | None = None) -> ToolResult:
        """设置一个 cookie：{name, value, domain, path, ...}（Playwright Cookie 字段）。"""
        def _do_set_cookie(page):
            ctx = page.context
            ctx.add_cookies([cookie])
            name = cookie.get("name")
            domain = cookie.get("domain")
            try:
                actual = [c for c in ctx.cookies() if c.get("name") == name]
                if actual:
                    domain = actual[-1].get("domain") or domain
            except Exception:  # noqa: BLE001
                pass
            return ToolResult(f"Cookie set: {name} (domain={domain})")

        return self._execute_operation("set_cookie", _do_set_cookie, tab_index=tab_index)

    def remove_cookie(self, name: str, domain: str | None = None,
                      path: str | None = None,
                      tab_index: int | None = None) -> ToolResult:
        """删除指定 cookie（可按 domain/path 收窄）。"""
        def _do_remove_cookie(page):
            ctx = page.context
            matched = [
                c for c in ctx.cookies()
                if c.get("name") == name
                and (not domain or c.get("domain") == domain)
                and (not path or c.get("path") == path)
            ]
            if not matched:
                return ToolResult(f"No cookie named '{name}' matched")
            ctx.clear_cookies(name=name, domain=domain or None, path=path or None)
            return ToolResult(f"Cookie removed: {name} ({len(matched)} cookie(s))")

        return self._execute_operation("remove_cookie", _do_remove_cookie,
                                       tab_index=tab_index)

    def storage_get(self, kind: str = "local", tab_index: int | None = None) -> ToolResult:
        """读取 localStorage/sessionStorage；敏感键值掩码。"""
        storage = "localStorage" if kind == "local" else "sessionStorage"

        def _do_get(page):
            data = page.evaluate(
                """(name) => {
                    const s = window[name];
                    const out = {};
                    for (let i = 0; i < s.length; i++) {
                        const k = s.key(i);
                        out[k] = s.getItem(k);
                    }
                    return out;
                }""",
                storage,
            )
            if not isinstance(data, dict) or not data:
                return ToolResult(f"{storage} is empty")
            lines = []
            masked = 0
            for key, value in data.items():
                text = str(value)
                if _storage_sensitive(str(key)):
                    text = "***"
                    masked += 1
                lines.append(f"  {key} = {text[:500]}")
            head = f"{storage} ({len(data)}):"
            if masked:
                head += f"\nSensitive values masked: {masked}"
            return ToolResult(head + "\n" + "\n".join(lines))

        return self._execute_operation("storage_get", _do_get, tab_index=tab_index)

    def storage_set(self, kind: str, key: str, value: str,
                    tab_index: int | None = None) -> ToolResult:
        """写入一个 localStorage/sessionStorage 键。"""
        storage = "localStorage" if kind == "local" else "sessionStorage"

        def _do_set(page):
            page.evaluate(
                """(a) => { window[a.storage].setItem(a.key, a.value); return true; }""",
                {"storage": storage, "key": key, "value": value},
            )
            return ToolResult(f"{storage} set: {key}")

        return self._execute_operation("storage_set", _do_set, tab_index=tab_index)

    def storage_remove(self, kind: str, key: str,
                       tab_index: int | None = None) -> ToolResult:
        """删除一个 localStorage/sessionStorage 键。"""
        storage = "localStorage" if kind == "local" else "sessionStorage"

        def _do_remove(page):
            page.evaluate(
                """(a) => { window[a.storage].removeItem(a.key); return true; }""",
                {"storage": storage, "key": key},
            )
            return ToolResult(f"{storage} removed: {key}")

        return self._execute_operation("storage_remove", _do_remove, tab_index=tab_index)

    def storage_clear(self, kind: str = "local",
                      tab_index: int | None = None) -> ToolResult:
        """清空 localStorage/sessionStorage。"""
        storage = "localStorage" if kind == "local" else "sessionStorage"

        def _do_clear(page):
            page.evaluate("(name) => { window[name].clear(); return true; }", storage)
            return ToolResult(f"{storage} cleared")

        return self._execute_operation("storage_clear", _do_clear, tab_index=tab_index)

    def api_request(self, url: str, method: str = "GET",
                    headers: dict | None = None, params: dict | None = None,
                    json_body=None, data: str | None = None,
                    timeout: int = 30000,
                    tab_index: int | None = None) -> ToolResult:
        """用 context.request 调后台接口：共享浏览器 cookie，不受页面 CORS 限制。"""
        def _do_api(page):
            kwargs: dict = {
                "method": method.upper(),
                "headers": headers or {},
                "timeout": timeout,
                "fail_on_status_code": False,
            }
            if params:
                kwargs["params"] = params
            if json_body is not None:
                kwargs["data"] = json_body
            elif data is not None:
                kwargs["data"] = data
            resp = page.context.request.fetch(url, **kwargs)
            body = resp.text()
            lines = [f"{method.upper()} {url} -> {resp.status}"]
            try:
                lines.append("Response headers: " + json.dumps(
                    _redact_headers(dict(resp.headers)), ensure_ascii=False)[:2000])
            except Exception:
                pass
            if body:
                lines.append("Response body: " + body[:_BODY_MAX_CHARS * 4])
            return ToolResult("\n".join(lines), meta={"status": resp.status})

        return self._execute_operation("api_request", _do_api, tab_index=tab_index)

    def route(self, action: str, pattern: str = "", status: int = 200,
              body: str = "", headers: dict | None = None,
              delay_ms: int = 0, offline: bool | None = None,
              tab_index: int | None = None) -> ToolResult:
        """拦截/改写/延迟/中断请求，或切换 context 离线。"""
        def _do_route(page):
            if action == "offline":
                page.context.set_offline(bool(offline))
                return ToolResult(f"Offline mode: {bool(offline)}")
            if not pattern:
                return ToolResult("Error: pattern is required", error=True)
            route_pattern = _route_pattern(pattern)
            if action == "unroute":
                page.unroute(route_pattern)
                return ToolResult(f"Route removed: {pattern}")
            actual_tab = self._find_tab_index(page) or 0
            req_buf = self._request_buffers.get(actual_tab)
            if action == "mock":
                def _mock(route):
                    _log_route(req_buf, route.request, "mock",
                               status=status, headers=headers, body=body)
                    route.fulfill(status=status, body=body, headers=headers or {})
                page.route(route_pattern, _mock)
                return ToolResult(f"Route mocked: {pattern} -> {status}")
            if action == "abort":
                def _abort(route):
                    _log_route(req_buf, route.request, "abort")
                    route.abort()
                page.route(route_pattern, _abort)
                return ToolResult(f"Route aborted: {pattern}")
            if action == "delay":
                def _delayed(route):
                    # 不能用 time.sleep：route 回调跑在 Playwright 调度线程上，
                    # 睡死会连带卡住同页其它请求的事件派发。wait_for_timeout 走
                    # 协议等待，期间驱动仍能处理其它事件。
                    try:
                        page.wait_for_timeout(max(0, delay_ms))
                    except Exception:  # noqa: BLE001
                        # 延迟期间页面被关闭（reset / 关 tab）：请求随之作废。
                        return
                    try:
                        route.continue_()
                    except Exception:  # noqa: BLE001
                        pass
                page.route(route_pattern, _delayed)
                return ToolResult(f"Route delayed {delay_ms}ms: {pattern}")
            return ToolResult(f"Error: unknown route action '{action}'", error=True)

        return self._execute_operation("route", _do_route, tab_index=tab_index)

    def emulate(self, width: int | None = None, height: int | None = None,
                color_scheme: str | None = None, offline: bool | None = None,
                tab_index: int | None = None) -> ToolResult:
        """调整视口/配色/离线状态。"""
        def _do_emulate(page):
            notes = []
            if width is not None or height is not None:
                vp = page.viewport_size or {"width": 1280, "height": 720}
                page.set_viewport_size({
                    "width": int(width or vp["width"]),
                    "height": int(height or vp["height"]),
                })
                notes.append(f"viewport={page.viewport_size}")
            if color_scheme:
                page.emulate_media(color_scheme=color_scheme)
                notes.append(f"color_scheme={color_scheme}")
            if offline is not None:
                page.context.set_offline(bool(offline))
                notes.append(f"offline={bool(offline)}")
            return ToolResult("Emulated: " + ", ".join(notes) if notes
                              else "Nothing to emulate")

        return self._execute_operation("emulate", _do_emulate, tab_index=tab_index)

    def evidence_start(self, base_dir: str, name: str = "",
                       tab_index: int | None = None) -> ToolResult:
        """开始 tracing，创建证据目录。"""
        def _do_start(page):
            stamp = time.strftime("%Y%m%d-%H%M%S")
            suffix = f"-{name}" if name else ""
            path = os.path.join(base_dir, ".cili", "browser", "evidence",
                                f"{stamp}{suffix}")
            os.makedirs(os.path.join(path, "bodies"), exist_ok=True)
            page.context.tracing.start(screenshots=True, snapshots=True, sources=True)
            self._evidence_dir = path
            sess = self._read_session()
            recorded_tab = self._find_tab_index(page)
            sess.evidence_tab = recorded_tab
            sess.evidence_tabs = {recorded_tab} if recorded_tab is not None else set()
            sess.evidence_since = time.time()
            sess.evidence_context = page.context
            return ToolResult(
                f"Evidence started: {path} (tab {recorded_tab})",
                meta={"path": path, "tab_index": recorded_tab},
            )

        return self._execute_operation("evidence_start", _do_start, tab_index=tab_index)

    def evidence_stop(self, tab_index: int | None = None) -> ToolResult:
        """停止 tracing 并导出 trace/网络/console/pageerror/report。"""
        def _do_stop(page):
            path = self._evidence_dir
            if not path:
                return ToolResult("Error: evidence not started", error=True)
            os.makedirs(path, exist_ok=True)
            trace_path = os.path.join(path, "trace.zip")
            sess = self._read_session()
            evidence_ctx = sess.evidence_context or page.context
            evidence_ctx.tracing.stop(path=trace_path)
            since = sess.evidence_since
            active_tab = self._find_tab_index(page)
            # 导出要写 body 文件，先补读缓冲里延迟的响应 body（仍在 worker 线程）。
            for t in set(sess.evidence_tabs) | ({sess.evidence_tab}
                                                if sess.evidence_tab is not None else set()):
                self._read_pending_bodies(t)
            # 缓冲覆盖开始时的 tab 与录制期间同一 context 新开的 tab；
            # start 时页面未能定位（如 mock/已关闭）则退回活跃 tab。
            recorded_tabs = set(sess.evidence_tabs)
            if not recorded_tabs:
                fallback_tab = (sess.evidence_tab if sess.evidence_tab is not None
                                else active_tab)
                recorded_tabs = {fallback_tab if fallback_tab is not None else 0}
            # 报告页：显式 stop(tab_index) 优先；否则用仍在录制范围内的活跃 tab
            # （start → navigate 新开 tab 是常见流程），最后退回开始录制时的 tab。
            report_tab = tab_index
            if report_tab is None:
                report_tab = (active_tab if active_tab in recorded_tabs
                              else sess.evidence_tab)
            if report_tab is None:
                report_tab = active_tab or 0

            # 只取录制范围内的 tab 缓冲：别的标签页流量不能混入证据包。
            def _since_dicts(buffers):
                return sorted(
                    (item for t in recorded_tabs
                     for item in list(buffers.get(t) or ())
                     if float(item.get("ts") or 0) >= since),
                    key=lambda x: float(x.get("ts") or 0),
                )

            def _since_console(buffers):
                return [
                    item for t in recorded_tabs
                    for item in list(buffers.get(t) or ())
                    if (item[2] if len(item) > 2 else 0.0) >= since
                ]

            recorded_page = self._get_page(report_tab)
            if recorded_page is not None and recorded_page.is_closed():
                recorded_page = None
            report_page = recorded_page or page
            # 报告页不是当前活跃页时，整页截图重试需要临时切前台，截完切回来。
            active_page = self._get_page()
            if active_page is not None and active_page.is_closed():
                active_page = None
            focus_restore = (active_page if active_page is not None
                             and active_page is not report_page else None)
            notes: list[str] = []
            written, missing = _write_evidence_files(
                path,
                tab=report_tab,
                requests=_since_dicts(self._request_buffers),
                console=_since_console(self._console_buffers),
                page_errors=_since_dicts(self._page_error_buffers),
                ws=_since_dicts(self._ws_buffers),
                page=report_page,
                has_trace=True,
                focus_restore_page=focus_restore,
                notes=notes,
            )
            self._evidence_dir = None
            sess.evidence_tab = None
            sess.evidence_tabs = set()
            sess.evidence_since = 0.0
            sess.evidence_context = None
            shot_note = next((n for n in notes if n.startswith("screenshots/")), None)
            files = [
                shot_note if name == "screenshots/" and shot_note else name
                for name in _EVIDENCE_FILE_ORDER if name in written
            ]
            files_note = ", ".join(files) if files else "(none)"
            missing_note = (f"\nMissing: {', '.join(missing)}" if missing else "")
            return ToolResult(
                f"Evidence saved to {path}\n"
                f"Files: {files_note}{missing_note}",
                meta={"path": path, "missing": missing},
            )

        return self._execute_operation("evidence_stop", _do_stop, tab_index=tab_index)

    def verify(self, checks: list[dict], tab_index: int | None = None,
               evidence_base: str | None = None) -> ToolResult:
        """执行断言列表；失败时可选自动留证（截图/快照/网络/console）。"""
        def _do_verify(page):
            actual_tab = self._find_tab_index(page) or 0
            lines: list[str] = []
            failed = False
            for i, check in enumerate(checks):
                kind = str(check.get("kind") or "").lower()
                target = str(check.get("target") or "")
                expected = check.get("expected")
                status = "PASS"
                actual = ""
                try:
                    if kind == "url":
                        actual = page.url or ""
                        exp = str(expected)
                        ok = (actual == exp if check.get("match") == "equals"
                              else exp in actual)
                    elif kind == "status":
                        reqs = list(self._request_buffers.get(actual_tab) or [])
                        if target:
                            reqs = [r for r in reqs if _url_matches(
                                str(r.get("url", "")), target)]
                        if not reqs:
                            raise ValueError("no matching request captured")
                        actual = str(reqs[-1].get("status"))
                        ok = _status_matches(int(reqs[-1].get("status") or 0),
                                             str(expected))
                    elif kind in ("visible", "text", "value", "count"):
                        entry = self._resolve_ref(actual_tab, target)
                        loc = self._locator_for(page, entry)
                        if kind == "visible":
                            actual = str(loc.is_visible(timeout=2000))
                            if expected is None:
                                want = True
                            elif isinstance(expected, str):
                                want = expected.strip().lower() not in (
                                    "", "false", "0", "no", "off")
                            else:
                                want = bool(expected)
                            ok = (actual == "True") is want
                        elif kind == "text":
                            actual = loc.inner_text(timeout=2000)
                            exp = str(expected)
                            ok = (actual == exp if check.get("match") == "equals"
                                  else exp in actual)
                        elif kind == "value":
                            actual = loc.input_value(timeout=2000)
                            ok = actual == str(expected)
                        else:
                            actual = str(loc.count())
                            ok = int(expected) == int(actual)
                    else:
                        raise ValueError(f"unsupported check kind '{kind}'")
                    if not ok:
                        status = "FAIL"
                except Exception as exc:  # noqa: BLE001
                    status = "INCONCLUSIVE"
                    actual = str(exc)
                    ok = False
                if not ok:
                    failed = True
                lines.append(
                    f"[{status}] {i}. {kind} target={target!r} "
                    f"expected={expected!r} actual={actual!r}"
                )
            if failed and evidence_base:
                _capture_failure_evidence(self, page, actual_tab, evidence_base)
            return ToolResult(
                f"Verification ({len(checks)} checks, "
                f"{sum(1 for line in lines if line.startswith('[PASS]'))} passed):\n"
                + "\n".join(lines),
                error=failed,
            )

        return self._execute_operation("verify", _do_verify, tab_index=tab_index)
