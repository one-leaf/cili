"""BrowserService 的 browser-page-ops 方法组（mixin）。

方法从 browser_service.py 机械拆出，行为不变；跨方法调用经 self。
"""

from __future__ import annotations

import time
from collections import (
    deque,
)
from typing import TYPE_CHECKING

from core.tools.result import (
    ToolResult,
)

from .browser_snapshot import (
    extract_ref_map,
    is_ref,
    normalize_ref,
    ref_locator,
    split_snapshot,
    take_snapshot,
)
from .browser_support import (
    _ACTION_TIMEOUT_MS,
    _BODY_CAPTURE_MAX_CHARS,
    _BODY_MAX_CHARS,
    _BODY_READ_OPS,
    _DIALOG_BEHAVIOR,
    _STATEFUL_OPS,
    BUFFER_MAXLEN,
    TAB_IDLE_TIMEOUT,
    WS_BUFFER_MAXLEN,
    RefNotActionable,
    _capture_failed_request,
    _capture_finished_request,
    _int_or_zero,
    _on_ws_frame,
    _redirect_chain,
    _route_logged,
    _status_counts,
    logger,
)
from .browser_worker import (
    WorkerBusy,
    WorkerRestarted,
)

if TYPE_CHECKING:
    pass


class BrowserPageOpsMixin:
    def _ensure_listeners(self, page, tab_index: int) -> None:
        """为 page 挂上 console / response / dialog 监听器（幂等）。

        监听器回调在 Playwright driver 线程运行，deque.append 是原子的，无锁安全。
        """
        if id(page) in self._listener_pages:
            return
        self._listener_pages.add(id(page))
        console_buf: deque = deque(maxlen=BUFFER_MAXLEN)
        request_buf: deque = deque(maxlen=BUFFER_MAXLEN)
        dialog_buf: deque = deque(maxlen=BUFFER_MAXLEN)
        error_buf: deque = deque(maxlen=BUFFER_MAXLEN)
        ws_buf: deque = deque(maxlen=WS_BUFFER_MAXLEN)
        self._console_buffers[tab_index] = console_buf
        self._request_buffers[tab_index] = request_buf
        self._dialog_buffers[tab_index] = dialog_buf
        self._page_error_buffers[tab_index] = error_buf
        self._ws_buffers[tab_index] = ws_buf
        self._file_choosers[tab_index] = []
        self._console_nav_mark[tab_index] = 0

        def _on_document_loaded():
            # 只在新文档提交时推进代际。framenavigated 对 SPA 的
            # pushState/replaceState/hash 变化也会触发，误推进会让同一份快照的
            # ref 在每次输入后失效；domcontentloaded 只在真正加载新文档时触发。
            try:
                self._doc_generation[tab_index] = (
                    self._doc_generation.get(tab_index, 0) + 1
                )
            except Exception:
                pass

        def _on_frame_navigated(frame):
            # MCP console 语义：默认只看最近一次导航之后的消息
            try:
                if frame == page.main_frame:
                    self._console_nav_mark[tab_index] = len(console_buf)
            except Exception:
                pass

        def _on_console(msg):
            try:
                text = msg.text
                loc = getattr(msg, "location", None) or {}
                url = str(loc.get("url") or "")
                line = loc.get("lineNumber")
                if url:
                    text = f"{text} ({url}:{line if line is not None else 0})"
                console_buf.append((msg.type, text, time.time()))
            except Exception:
                pass

        def _on_file_chooser(chooser):
            try:
                self._file_choosers.setdefault(tab_index, []).append(chooser)
            except Exception:
                pass

        def _on_page_error(err):
            try:
                error_buf.append({
                    "message": str(getattr(err, "message", err) or ""),
                    "name": str(getattr(err, "name", "") or ""),
                    "stack": str(getattr(err, "stack", "") or ""),
                    "ts": time.time(),
                })
            except Exception:
                pass

        def _on_websocket(ws):
            try:
                ws_buf.append({"direction": "open", "url": ws.url,
                               "payload": "", "ts": time.time()})
                ws.on("framesent", lambda payload: _on_ws_frame(
                    ws_buf, "sent", payload, ws.url))
                ws.on("framereceived", lambda payload: _on_ws_frame(
                    ws_buf, "received", payload, ws.url))
                ws.on("close", lambda _ws: ws_buf.append({
                    "direction": "close", "url": ws.url, "payload": "",
                    "ts": time.time(),
                }))
            except Exception:
                pass

        try:
            page.on("console", _on_console)
            page.on("pageerror", _on_page_error)
            page.on("response", lambda resp: self._capture_response(request_buf, resp))
            page.on("requestfinished", lambda req: _capture_finished_request(request_buf, req))
            page.on("requestfailed", lambda req: _capture_failed_request(request_buf, req))
            page.on("websocket", _on_websocket)
            page.on("dialog", lambda dlg: self._handle_dialog(tab_index, dlg))
            page.on("domcontentloaded", _on_document_loaded)
            page.on("framenavigated", _on_frame_navigated)
            page.on("filechooser", _on_file_chooser)
        except Exception:
            pass

    def _read_pending_bodies(self, tab_index: int) -> None:
        """补读缓冲里尚未读 body 的响应（仅在 worker 线程调用）。

        ``resp.body()`` 是同步协议往返，在 response 事件回调里调用会阻塞 driver
        的事件派发；页面响应一多就把 CDP 通道堵死，之后任何连接都超时。所以
        回调只记下 ``_resp`` 引用，读取推迟到真正要展示 body 的动作里，此时已
        离开回调上下文，读 body 不会阻塞派发。
        """
        buf = self._request_buffers.get(tab_index)
        if not buf:
            return
        for entry in list(buf):
            resp = entry.get("_resp")
            if resp is None:
                continue
            entry.pop("_resp", None)
            try:
                body = resp.body()
            except Exception:  # noqa: BLE001 —— 响应已被清理/连接已换代
                continue
            try:
                if len(body) <= _BODY_CAPTURE_MAX_CHARS:
                    entry["body_text"] = body.decode("utf-8", errors="replace")
                    entry["size"] = len(body)
            except Exception:  # noqa: BLE001
                pass

    def _capture_response(self, buf: deque, resp) -> None:
        """捕获响应详情为 dict（driver 线程回调，绝不调 page 方法，全部 try/except 包裹）。

        body 仅对文本类 content-type 且 content-length 在阈值内才读取，避免大响应拖慢页面。
        完整 body（capture 上限内）写入证据目录，内联只保留展示上限。
        """
        try:
            req = resp.request
            if _route_logged(buf, req):
                return
            entry: dict = {
                "method": req.method,
                "url": resp.url,
                "status": resp.status,
                "ts": time.time(),
            }
            try:
                entry["resource_type"] = req.resource_type
            except Exception:
                pass
            try:
                entry["req_headers"] = dict(req.headers)
            except Exception:
                pass
            try:
                entry["resp_headers"] = dict(resp.headers)
            except Exception:
                pass
            try:
                entry["req_body"] = (req.post_data or "")[:_BODY_MAX_CHARS]
            except Exception:
                pass
            try:
                entry["timing"] = dict(req.timing)
            except Exception:
                pass
            # response 事件时 responseEnd 还是 -1，留引用等 requestfinished 补写。
            entry["_req"] = req
            try:
                entry["redirect_chain"] = _redirect_chain(req)
            except Exception:
                pass
            entry.setdefault("size", _int_or_zero(resp.headers.get("content-length")))
            # 记下「这个响应值得读 body」，body 本身延迟到动作里读（见 _read_pending_bodies）。
            # 绝不能在这里调 resp.body()：response 事件在 driver 线程派发，读 body 会
            # 触发一轮协议往返并阻塞事件派发；页面响应一多就把 CDP 通道堵死，之后
            # 任何连接都 20s 超时（实测一次本地页导航即可让 Chrome 不可用）。
            try:
                ct = (resp.headers.get("content-type") or "").lower()
                cl = resp.headers.get("content-length")
                if ("text/" in ct or "json" in ct or "xml" in ct) \
                        and (cl is None or not cl.isdigit()
                             or int(cl) <= _BODY_CAPTURE_MAX_CHARS * 4):
                    entry["_resp"] = resp
            except Exception:
                pass
            buf.append(entry)
        except Exception:
            pass

    def _handle_dialog(self, tab_index: int, dlg) -> None:
        """记录弹窗并响应（driver 线程回调，只调 dialog 方法不调 page，防死锁）。

        优先消费 browser_handle_dialog 预置的响应；否则按默认策略自动关闭。
        """
        try:
            buf = self._dialog_buffers.get(tab_index)
            if buf is not None:
                item = (dlg.type, (dlg.message or "")[:500])
                if dlg.type == "prompt":
                    item += ((getattr(dlg, "default_value", "") or "")[:500],)
                buf.append(item)
        except Exception:
            pass
        response = None
        try:
            queue = self._dialog_responses.get(tab_index)
            if queue:
                response = queue.pop(0)
        except Exception:
            response = None
        try:
            if response is not None:
                if response.get("accept"):
                    prompt_text = response.get("prompt_text")
                    if dlg.type == "prompt" and prompt_text is not None:
                        dlg.accept(str(prompt_text))
                    else:
                        dlg.accept()
                else:
                    dlg.dismiss()
            elif _DIALOG_BEHAVIOR == "accept":
                dlg.accept()
            else:
                dlg.dismiss()
        except Exception:
            pass

    def _find_tab_index(self, page) -> int | None:
        """根据 page 对象反查它在 tab 池中的 index。"""
        for idx, (pool_page, _ts) in self._page_pool.items():
            if pool_page is page:
                return idx
        session_tab = self._session_tab()
        if session_tab is not None:
            return session_tab
        return self._active_tab_index

    def _resolve_frame(self, page, frame: int | None = None):
        """解析 frame 上下文：None/0 → 主 frame；否则 page.frames[i]（越界报错）。

        Page 与 Frame 提供相同定位接口（get_by_role/get_by_text/locator/evaluate），
        返回的 base 可直接用于这些调用。
        """
        if frame is None:
            return page
        frames = page.frames
        if not (0 <= frame < len(frames)):
            raise ValueError(
                f"Frame index {frame} out of range (0-{len(frames)-1}). "
                f"Run 'get_frames' to list frames."
            )
        return frames[frame]

    def _ref_key(self, tab_index: int, frame: int | None = None) -> tuple[int, int | None]:
        """ref 映射键：原生 ref 已含 frame 前缀，统一按 (tab, 0) 存。

        frame 参数保留但不再参与键：快照是 page-wide 的，iframe ref 形如 f1e2。
        """
        return (tab_index, 0)

    def _resolve_ref(self, tab_index: int, ref: str, frame: int | None = None) -> dict:
        """把 ref 解析为定位条目；未知/跨代际 ref 明确报错。"""
        ref = normalize_ref(ref)
        key = self._ref_key(tab_index, frame)
        ref_map = self._snapshot_refs.get(key) or {}
        entry = ref_map.get(ref)
        if not entry:
            # 非 ref 形态按 CSS/role 选择器处理（target 契约）；ref-like 但不在
            # 当前快照里的仍然报错，避免模型拿旧代际/拼错的 eN 静默点空。
            if not is_ref(ref):
                return {"ref": None, "selector": ref, "role": "selector", "name": ref}
            fdesc = "" if frame is None else f" (frame {frame})"
            raise ValueError(
                f"Unknown ref '{ref}' for tab {tab_index}{fdesc}. "
                f"Run the 'snapshot' action first to get fresh refs."
            )
        issued = self._snapshot_gen.get(key)
        current = self._doc_generation.get(tab_index, 0)
        if issued is not None and issued != current:
            raise ValueError(
                f"Ref '{ref}' is from before a page navigation (snapshot generation "
                f"{issued}, current {current}). Run the 'snapshot' action again."
            )
        return entry

    def _locator_for(self, base, entry: dict):
        """按 target 定位：ref 走 aria-ref，非 ref 走 CSS/role 选择器。"""
        if entry.get("selector"):
            page = base.page if type(base).__name__ == "Frame" else base
            return page.locator(entry["selector"])
        ref = entry.get("ref")
        if not ref:
            raise ValueError(
                "Ref is missing its aria-ref handle; run the 'snapshot' action again."
            )
        return ref_locator(base, ref)

    def _build_snapshot(self, page, tab_index: int, frame: int | None = None,
                        depth: int | None = None,
                        boxes: bool = False,
                        target: str | None = None) -> tuple[list[tuple[str, str]], dict]:
        """生成页面或目标元素的 AI 快照并记录该 tab 的 ref 映射与文档代际。

        frame 参数仅做范围校验；target 给出时只快照该元素子树，否则快照整页
        （iframe 内容内联为 fNeM ref）。
        """
        if target:
            base = self._resolve_frame(page, frame)
            entry = self._resolve_ref(tab_index, target, frame)
            loc = self._locator_for(base, entry)
            snap_kwargs: dict = {"mode": "ai", "timeout": _ACTION_TIMEOUT_MS}
            if depth is not None:
                snap_kwargs["depth"] = depth
            if boxes:
                snap_kwargs["boxes"] = True
            yaml_text = loc.aria_snapshot(**snap_kwargs)
        else:
            if frame is not None:
                self._resolve_frame(page, frame)
            yaml_text = take_snapshot(page, depth=depth, boxes=boxes)
        ref_map = extract_ref_map(yaml_text)
        key = self._ref_key(tab_index, frame)
        self._snapshot_refs[key] = ref_map
        self._snapshot_gen[key] = self._doc_generation.get(tab_index, 0)
        return split_snapshot(yaml_text), ref_map

    def _touch_page(self, tab_index: int, page) -> None:
        """更新 page 的最后活动时间，设为当前会话的 tab。

        同时把该 tab 切到前台，方便用户直接看到 LLM 正在操作的页面。
        内部辅助 tab（aux_tabs，如 web_search 的页）不改写 session_tabs。
        """
        self._tabs.touch(tab_index, page, time.time())
        if tab_index not in self._read_session().aux_tabs:
            self._remember_session_tab(tab_index)
        try:
            page.bring_to_front()
        except Exception:  # noqa: BLE001 —— 前台激活失败不影响操作本身
            pass
        try:
            sess = self._read_session()
            sess.last_url = page.url or ""
            sess.tab_urls[tab_index] = sess.last_url
        except Exception:
            pass
        self._ensure_listeners(page, tab_index)

    def _touch_aux_page(self, tab_index: int, page) -> None:
        """标记并触碰内部辅助 tab（不写入 session_tabs，不抢会话当前页）。"""
        self._read_session().aux_tabs.add(tab_index)
        self._touch_page(tab_index, page)

    def _cleanup_expired_tabs(self) -> None:
        """回收超过 TAB_IDLE_TIMEOUT 无活动的 tab。

        默认 context 的旧 tab 原地重置为 about:blank 并标记空闲（固定池不缩小）；
        隔离 context 的 tab 仍然关闭移除。活跃（最近使用）的 tab 保留。
        """
        tabs_to_close = self._tabs.expired(time.time(), TAB_IDLE_TIMEOUT)
        sess = self._read_session()
        for tab_index, page in tabs_to_close:
            if tab_index in self._tab_contexts:
                self._close_page_internal(tab_index, page)
                continue
            try:
                alive = not page.is_closed()
            except Exception:
                alive = False
            if not alive:
                self._close_page_internal(tab_index, page)
                continue
            self._reset_tab_page(tab_index, page)
            for key, mapped in list(sess.session_tabs.items()):
                if mapped == tab_index:
                    sess.session_tabs.pop(key, None)
            if tab_index == self._tabs.active:
                self._tabs.active = None
            self._tabs.mark_free(tab_index)

        if tabs_to_close:
            logger.debug(f"[BrowserService] Recycled {len(tabs_to_close)} idle tab(s), "
                        f"{len(self._page_pool)} in pool")

    def _restore_failed_navigate_tab(self, prev_tab: int | None,
                                     prev_active: int | None,
                                     failed_tab: int) -> None:
        """新建 tab 导航失败并被回收后，把会话当前 tab 与全局 active 指回调用前的页。"""
        sess = self._read_session()
        key = self._current_session_key()
        if prev_tab is not None and self._get_page(prev_tab) is not None:
            sess.session_tabs[key] = prev_tab
        elif sess.session_tabs.get(key) == failed_tab:
            sess.session_tabs.pop(key, None)
        if prev_active is not None:
            prev_page = self._get_page(prev_active)
            if prev_page is not None:
                self._tabs.active = prev_active
                try:
                    prev_page.bring_to_front()
                except Exception:  # noqa: BLE001
                    pass

    def _close_page_internal(self, tab_index: int, page) -> None:
        """关闭单个 page 并从池中移除（index 归还给空闲列表复用）。"""
        was_active = self._tabs.active == tab_index
        self._tabs.release(tab_index)
        # 关掉的如果是活跃页，把 active 指回最近使用的存活页；否则下一次
        # 无 tab_index 的动作会新建 about:blank。优先选已借用的页，避免
        # 让空闲/预建 about:blank 页（时间戳可能更新）抢走回退位置。
        if self._tabs.active is None and self._tabs.pages:
            self._tabs.active = max(
                self._tabs.pages,
                key=lambda idx: (
                    idx not in self._tabs.free,
                    self._tabs.pages[idx][1],
                ),
            )
        # 会话 tab 指针不能继续指向已关闭的槽位：关闭活跃 tab 时迁到回退页，
        # 其它会话/非活跃映射清理掉，避免下一次默认动作借到空白空闲页。
        fallback = self._tabs.active if was_active else None
        try:
            sess = self._read_session()
        except Exception:
            sess = None
        if sess is not None:
            current_key = self._current_session_key()
            for key, mapped in list(sess.session_tabs.items()):
                if mapped != tab_index:
                    continue
                if key == current_key and fallback is not None and fallback != tab_index:
                    sess.session_tabs[key] = fallback
                else:
                    sess.session_tabs.pop(key, None)
            sess.aux_tabs.discard(tab_index)
        self._listener_pages.discard(id(page))
        self._snapshot_refs = {k: v for k, v in self._snapshot_refs.items() if k[0] != tab_index}
        self._snapshot_gen = {k: v for k, v in self._snapshot_gen.items() if k[0] != tab_index}
        self._doc_generation.pop(tab_index, None)
        self._console_buffers.pop(tab_index, None)
        self._request_buffers.pop(tab_index, None)
        self._dialog_buffers.pop(tab_index, None)
        self._page_error_buffers.pop(tab_index, None)
        self._ws_buffers.pop(tab_index, None)
        self._file_choosers.pop(tab_index, None)
        self._dialog_responses.pop(tab_index, None)
        self._console_nav_mark.pop(tab_index, None)
        self._tab_contexts.pop(tab_index, None)
        try:
            self._read_session().tab_urls.pop(tab_index, None)
        except Exception:
            pass
        try:
            if not page.is_closed():
                page.close()
        except Exception as e:
            logger.debug(f"[BrowserService] Error closing page: {e}")

    def _execute_operation(self, operation_name: str, func, tab_index: int | None = None,
                           timeout: float | None = None) -> ToolResult:
        """执行浏览器操作的通用包装。

        提供统一的错误处理和详细错误信息。

        Args:
            operation_name: 操作名称（用于错误消息）
            func: 实际操作函数（接收 page 参数）
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        def _do_operation():
            error = self._ensure_connected()
            if error:
                return error

            actual_tab_index = self._ensure_page(tab_index)
            page = self._get_page(actual_tab_index)
            if not page:
                return ToolResult(f"Browser {operation_name} failed: no valid page", error=True)

            # 同步 API 的事件回调只在协议调用在飞时派发；进操作前先泵一次，
            # 读缓冲的操作才能看到空闲期到达的网络/console/dialog 事件。
            self._pump_events(page)

            # 走到这里已在 worker 线程（非事件回调），此时读响应 body 安全。
            # 只给真正要展示 body 的读取类动作补读，别的动作不花这部分开销。
            if operation_name in _BODY_READ_OPS:
                self._read_pending_bodies(actual_tab_index)

            try:
                gen_before = self._doc_generation.get(actual_tab_index, 0)
                console_before = len(self._console_buffers.get(actual_tab_index) or ())
                result = func(page)
                if operation_name in _STATEFUL_OPS and not getattr(result, "is_error", False):
                    navigated = self._doc_generation.get(actual_tab_index, 0) != gen_before
                    return self._attach_page_state(
                        result, page, navigated=navigated, console_since=console_before,
                    )
                return result
            except RefNotActionable as e:
                self._read_session().last_error = f"{operation_name}: {e}"
                return ToolResult(f"Browser {operation_name} failed: {e}", error=True)
            except ValueError as e:
                # 参数类错误（未知 ref / frame 越界）：消息本身已给出下一步，
                # 不要再附带「关标签页/重启浏览器」这类无关诊断。
                self._read_session().last_error = f"{operation_name}: {e}"
                return ToolResult(f"Browser {operation_name} failed: {e}", error=True)
            except Exception as e:
                self._read_session().last_error = (
                    f"{operation_name}: {type(e).__name__}: {e}")
                error_type = type(e).__name__
                error_msg = str(e)

                # 收集诊断信息
                page_info = "unknown"
                try:
                    page_info = f"url={page.url}, closed={page.is_closed()}"
                except Exception:
                    page_info = "error getting page info"

                browser_info = "unknown"
                if self._browser:
                    try:
                        browser_info = f"connected={self._browser.is_connected()}"
                    except Exception:
                        browser_info = "error getting browser info"

                chrome_info = "unknown"
                if self._chrome_process:
                    chrome_info = f"pid={self._chrome_process.pid}, alive={self._chrome_process.poll() is None}"
                elif self._browser is not None:
                    try:
                        connected = self._browser.is_connected()
                    except Exception:  # noqa: BLE001
                        connected = False
                    chrome_info = (
                        "external attach (CDP connected, process not owned by cili)"
                        if connected else "no process"
                    )
                else:
                    chrome_info = "no process"

                stuck = (isinstance(e, TimeoutError) or "timeout" in error_type.lower()
                         or "closed" in error_msg.lower())
                suggestion = (
                    "Close unnecessary tabs or restart the browser, then retry."
                    if stuck else
                    "Check the action arguments and the current page state, then retry."
                )
                return ToolResult(
                    f"Browser {operation_name} failed.\n"
                    f"Error type: {error_type}\n"
                    f"Error message: {error_msg}\n\n"
                    f"Diagnostics:\n"
                    f"  Tab: {actual_tab_index}, Page: {page_info}\n"
                    f"  Browser: {browser_info}\n"
                    f"  Chrome: {chrome_info}\n"
                    f"  Tab pool: {len(self._page_pool)} page(s)\n"
                    f"  Port listening: {self._is_port_listening(self._cdp_port)}\n\n"
                    f"Suggestion: {suggestion}",
                    error=True,
                )

        key = self._current_session_key()
        started = time.monotonic()
        outcome = "ok"
        blocked = self._recovery_block_result(operation_name)
        if blocked is not None:
            self._log_browser_action(key, operation_name, started, "recovering", blocked)
            return blocked
        try:
            result = self._run_in_worker(_do_operation, timeout=timeout)
            if getattr(result, "is_error", False):
                outcome = "error"
            elif getattr(result, "conclusion", None) is not None:
                outcome = "pending"
            self._log_browser_action(key, operation_name, started, outcome, result)
            return result
        except WorkerRestarted as e:
            blocked = self._recovery_block_result(operation_name, e) or ToolResult(
                f"Browser {operation_name} did not run: {e}", error=True)
            self._log_browser_action(key, operation_name, started, "recovering", blocked)
            return blocked
        except WorkerBusy as e:
            busy = ToolResult(
                f"Browser {operation_name} did not run: {e}. "
                "The browser is busy with other operations; retry shortly.",
                error=True)
            self._log_browser_action(key, operation_name, started, "busy", busy)
            return busy
        except TimeoutError as e:
            self._log_browser_action(key, operation_name, started, "timeout")
            # _run_in_worker 已在超时处触发自愈（杀 Chrome → 换代重建 worker）
            return ToolResult(
                f"Browser {operation_name} timed out ({e}).\n"
                "The page may be blocked by a native dialog (print preview, "
                "certificate/permission prompt) or a frozen renderer.\n"
                "Recovery was started automatically; if the next call still fails, "
                "close the blocking dialog and retry, or call browser_debug(action=\"reset\").",
                error=True,
            )
        except Exception as e:
            self._log_browser_action(key, operation_name, started, "exception")
            return ToolResult(f"Browser {operation_name} failed with worker error: {e}", error=True)

    @staticmethod
    def _pump_events(page) -> None:
        """派发空闲期积压的 Playwright 事件（网络/console/pageerror/dialog 回调）。

        同步 API 的事件回调只在有协议调用在飞时派发；worker 空闲期间到达的
        事件会排队，直接读缓冲会漏掉刚发生的请求与日志。读缓冲前先泵一次。
        """
        try:
            # 0ms 只发一次空协议调用；给驱动 20ms 把刚到达的 response/console
            # 事件派发完，避免「请求刚完成就调 requests()」仍读不到。
            page.wait_for_timeout(20)
        except Exception:  # noqa: BLE001 —— 泵失败不阻断读取
            pass

    def _log_browser_action(self, session_key: str, action: str, started: float,
                            outcome: str, result=None) -> None:
        try:
            sess = self._session_for(session_key)
            tab = sess.tabs.active
            detail = ""
            if outcome in ("error", "exception", "timeout", "recovering") and result is not None:
                detail = (getattr(result, "output", "") or "").splitlines()[0][:200]
            logger.info(
                "[BrowserAction] session=%s tab=%s action=%s duration_ms=%d "
                "outcome=%s error=%s",
                session_key, tab, action, int((time.monotonic() - started) * 1000),
                outcome, detail,
            )
        except Exception:
            pass

    def _attach_page_state(self, result: ToolResult, page, *, navigated: bool = False,
                           console_since: int = 0) -> ToolResult:
        """动作成功后追加页面状态，避免模型下一步拿旧 ref 盲操作。"""
        try:
            actual_tab = self._find_tab_index(page)
            if actual_tab is not None:
                try:
                    self._read_session().tab_urls[actual_tab] = page.url or ""
                except Exception:
                    pass
            console = list(self._console_buffers.get(actual_tab) or [])[console_since:]
            errors = sum(1 for item in console if item[0] == "error")
            warnings = sum(1 for item in console if item[0] == "warning")
            network = list(self._request_buffers.get(actual_tab) or [])
            counts = _status_counts(network)
            page_errors = len(self._page_error_buffers.get(actual_tab) or [])
            suffix = (
                "\n\n### Page\n"
                f"- URL: {page.url}\n"
                f"- Title: {page.title()}\n"
                f"- Network: {len(network)} req (2xx:{counts['2xx']} "
                f"4xx:{counts['4xx']} 5xx:{counts['5xx']} failed:{counts['failed']})\n"
                f"- Console: {errors} errors, {warnings} warnings / "
                f"PageError: {page_errors}"
            )
            if navigated:
                suffix += "\n- Navigation: page changed; run snapshot before reusing refs."
        except Exception:  # noqa: BLE001 —— 状态附加失败不影响动作结果
            return result
        return ToolResult(
            output=(result.output or "") + suffix,
            meta=result.meta,
        )
