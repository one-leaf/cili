"""BrowserService 的 browser-observe 方法组（mixin）。

方法从 browser_service.py 机械拆出，行为不变；跨方法调用经 self。
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import TYPE_CHECKING

from core.security.untrusted import (
    UNTRUSTED_DATA_BEGIN,
    UNTRUSTED_DATA_END,
)
from core.tools.result import (
    ToolResult,
)

from .browser_support import (
    _ACTION_TIMEOUT_MS,
    _BODY_MAX_CHARS,
    _HISTORY_TIMEOUT_MS,
    _NAV_TIMEOUT_MS,
    _SCREENSHOT_TIMEOUT_MS,
    _SNAPSHOT_META_MAX_REFS,
    _TRUNCATE_OUTPUT_CHARS,
    _TRUNCATE_SNAPSHOT_CHARS,
    _WAIT_FOR_MAX_TIMEOUT_MS,
    _nav_worker_timeout,
    _redact_headers,
    _status_counts,
    _status_matches,
    _url_matches,
    _url_origin,
)
from .browser_url_policy import (
    check_navigate_url,
)
from .browser_worker import (
    WorkerBusy,
    WorkerRestarted,
)

if TYPE_CHECKING:
    pass


class BrowserObserveMixin:
    def navigate(self, url: str, tab_index: int | None = None,
                 approved_non_public: bool = False,
                 wait_until: str = "load",
                 timeout_ms: int = _NAV_TIMEOUT_MS,
                 reuse_tab: bool = False) -> ToolResult:
        """导航到 URL 并返回页面文本内容。

        Args:
            url: 目标 URL
            tab_index: 指定 tab 编号，None 表示创建新 tab
            approved_non_public: 用户已批准该非公网导航（由浏览器工具在批准后传入）。
                只跳过私网/环回判定；scheme 白名单与云元数据端点仍硬拒绝。
            wait_until: Playwright 的等待条件；搜索等重子资源页面可用 domcontentloaded。
            timeout_ms: 导航超时。
            reuse_tab: tab_index 为 None 时改为本会话最近使用的页（没有则借用池里的空闲页），
                而不是新建 tab（web_search 等需要复用同一会话页的场景）。

        Returns:
            ToolResult，data 包含 tab_index 字段
        """
        # A30: SSRF 防护，先于任何浏览器操作快速失败
        block_reason = check_navigate_url(url, allow_non_public=approved_non_public)
        if block_reason:
            return ToolResult(
                f"Error: 导航被拒绝 — {block_reason}", error=True
            )
        def _do_navigate(page, current_tab_index):
            page.goto(url, wait_until=wait_until, timeout=timeout_ms)
            # 等待 JavaScript 渲染和重定向
            time.sleep(1)
            title = page.title()

            # 提取页面文本内容（而非原始 HTML）
            try:
                text = page.inner_text("body")
            except Exception:
                # fallback: 如果 inner_text 失败（如页面结构异常），取 HTML
                text = page.content()
            original_len = len(text)
            truncated = original_len > _TRUNCATE_OUTPUT_CHARS
            if truncated:
                text = text[:_TRUNCATE_OUTPUT_CHARS] + "\n... (truncated)"
            length_note = (
                f"Content length: {original_len} chars "
                f"(showing first {_TRUNCATE_OUTPUT_CHARS})\n"
                if truncated else
                f"Content length: {original_len} chars\n"
            )

            return ToolResult(
                f"Navigated to {url}\n"
                f"Title: {title}\n"
                f"{length_note}"
                f"Tab index: {current_tab_index}\n\n"
                f"--- Page content ---\n{UNTRUSTED_DATA_BEGIN}{text}{UNTRUSTED_DATA_END}",
                meta={"tab_index": current_tab_index}
            )

        def _do_navigate_tab():
            error = self._ensure_connected()
            if error:
                return error
            if approved_non_public:
                origin = _url_origin(url)
                if origin:
                    self._approved_origins.add(origin)
            prev_tab = self._session_tab()
            prev_active = self._tabs.active
            # 创建新 tab、复用本会话 tab 或使用指定 tab
            if tab_index is not None:
                actual_tab_index = self._ensure_page(tab_index)
            elif reuse_tab:
                actual_tab_index = self._ensure_page(None)
            else:
                actual_tab_index = self._open_new_page()
            page = self._get_page(actual_tab_index)
            if not page:
                return ToolResult("Browser navigate failed: could not open tab", error=True)
            try:
                return _do_navigate(page, actual_tab_index)
            except Exception:
                # 本次新建的 tab 导航失败时关掉并从池中移除，避免留下
                # about:blank 墓碑并被设为活跃 tab；同时把本会话当前 tab
                # 与全局 active 恢复回调用前，避免后续动作静默落到空白页。
                if tab_index is None and not reuse_tab:
                    try:
                        self._close_page_internal(actual_tab_index, page)
                    except Exception:  # noqa: BLE001
                        pass
                    self._restore_failed_navigate_tab(prev_tab, prev_active, actual_tab_index)
                raise

        blocked = self._recovery_block_result("navigate")
        if blocked is not None:
            return blocked
        try:
            return self._run_in_worker(_do_navigate_tab, timeout=_nav_worker_timeout(timeout_ms))
        except WorkerRestarted as e:
            return self._recovery_block_result("navigate", e) or ToolResult(
                f"Browser navigate did not run: {e}", error=True)
        except WorkerBusy as e:
            return ToolResult(
                f"Browser navigate did not run: {e}. "
                "The browser is busy with other operations; retry shortly.",
                error=True)
        except TimeoutError as e:
            # worker 超时后不能再跨线程关页（违反 Playwright 单线程约束），
            # 新建的 tab 可能残留，如实告知并让用户显式 list/close。
            leftover = (
                "\nIf tab_index was omitted, a new tab may have been left open; "
                "call browser_tabs(action=\"list\") to check."
                if tab_index is None and not reuse_tab else ""
            )
            return ToolResult(
                f"Browser navigate timed out ({e}).\n"
                "The page may be blocked by a native dialog (print preview, "
                "certificate/permission prompt) or a frozen renderer.\n"
                "Recovery was started automatically; if the next call still fails, "
                "close the blocking dialog and retry, or call browser(action=\"reset\")."
                + leftover,
                error=True,
            )
        except Exception as e:
            msg = str(e)
            if "ERR_HTTP_RESPONSE_CODE_FAILURE" in msg:
                return ToolResult(
                    f"Browser navigate failed: {url} returned an HTTP error status "
                    f"with no response body (success responses without a body work). "
                    f"Retry with wait_until='commit', or call browser_api to read the "
                    f"status. Error: {msg}",
                    error=True,
                )
            return ToolResult(f"Browser navigate failed with worker error: {msg}", error=True)

    def screenshot(self, path: str, tab_index: int | None = None,
                   image_url: str | None = None) -> ToolResult:
        """截取当前页面的截图。

        Args:
            path: 截图保存路径
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            image_url: 前端可访问的图片 URL；缺省按文件名拼 ``/api/files/``
        """
        def _do_screenshot(page):
            if not os.path.isabs(path):
                abs_path = os.path.join(self._project_root, path)
            else:
                abs_path = path
            try:
                page.screenshot(
                    path=abs_path, full_page=True, timeout=_SCREENSHOT_TIMEOUT_MS
                )
            except Exception:  # noqa: BLE001 —— 长页/无合成帧时回退可视区域
                page.screenshot(
                    path=abs_path, full_page=False, timeout=_SCREENSHOT_TIMEOUT_MS
                )
            url = image_url or f"/api/files/{os.path.basename(abs_path)}"
            markdown_link = f"![Screenshot]({url})"
            return ToolResult(f"Screenshot saved to {abs_path}\n\n{markdown_link}")

        return self._execute_operation(f"screenshot({path})", _do_screenshot, tab_index=tab_index)

    def save_pdf(self, path: str, tab_index: int | None = None) -> ToolResult:
        """将当前页面保存为 PDF 文件。

        注意：PDF 导出仅对非 headless Chrome 且支持打印的页面有效。

        Args:
            path: PDF 保存路径
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        def _do_save_pdf(page):
            if not os.path.isabs(path):
                abs_path = os.path.join(self._project_root, path)
            else:
                abs_path = path
            page.pdf(path=abs_path, format="A4", print_background=True)
            return ToolResult(f"PDF saved to {abs_path}")

        return self._execute_operation(f"save_pdf({path})", _do_save_pdf, tab_index=tab_index)

    def execute_script(self, script: str, tab_index: int | None = None) -> ToolResult:
        """在页面上执行 JavaScript 代码。

        Args:
            script: JavaScript 代码
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        def _do_execute(page):
            try:
                exec_result = page.evaluate(script)
            except Exception as exc:
                if "Illegal return statement" in str(exc):
                    return ToolResult(
                        "Error: top-level `return` is not allowed in browser.execute. "
                        "请用表达式，或用 IIFE 包裹：(() => { ... })()",
                        error=True,
                    )
                raise
            result_str = json.dumps(exec_result, ensure_ascii=False, indent=2)
            if len(result_str) > _TRUNCATE_OUTPUT_CHARS:
                result_str = result_str[:_TRUNCATE_OUTPUT_CHARS] + "\n... (truncated)"
            return ToolResult(f"JavaScript result:\n{result_str}")

        return self._execute_operation("execute_script", _do_execute, tab_index=tab_index)

    def wait_for(self, selector: str, timeout: int = _ACTION_TIMEOUT_MS, tab_index: int | None = None) -> ToolResult:
        """等待 CSS 选择器出现。

        Args:
            selector: CSS 选择器
            timeout: 超时时间（毫秒）。会钳制在 ``_WAIT_FOR_MAX_TIMEOUT_MS`` 以内——
                等待时间超过 worker 预算时，调用方会先超时丢结果，而工作线程
                仍被占住（后续操作全部排队超时）。
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        effective_ms = max(100, min(int(timeout), _WAIT_FOR_MAX_TIMEOUT_MS))

        def _do_wait(page):
            page.wait_for_selector(selector, timeout=effective_ms)
            return ToolResult(f"Element '{selector}' found")

        return self._execute_operation(
            f"wait_for({selector})", _do_wait, tab_index=tab_index,
            timeout=effective_ms / 1000 + 15,
        )

    def get_text(self, tab_index: int | None = None, selector: str | None = None,
                 limit: int | None = None) -> ToolResult:
        """获取页面文本。

        Args:
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            selector: CSS 选择器；给出时只返回该元素的文本，元素不存在即报错
            limit: 最多返回多少字符；None 表示默认上限
        """
        sel = str(selector or "").strip()
        max_chars = _TRUNCATE_SNAPSHOT_CHARS if limit is None else max(1, int(limit))

        def _do_get_text(page):
            if sel:
                locator = page.locator(sel).first
                if locator.count() == 0:
                    return ToolResult(f"Error: selector not found: {sel}", error=True)
                text = locator.inner_text()
                label = f"Text of '{sel}'"
            else:
                text = page.inner_text("body")
                label = "Page text"
            original_len = len(text)
            if original_len > max_chars:
                text = text[:max_chars] + (
                    f"\n... (showing first {max_chars} of {original_len} chars; "
                    "raise limit for more)")
            return ToolResult(f"{label} ({original_len} chars):\n{text}")

        return self._execute_operation("get_text", _do_get_text, tab_index=tab_index)

    def get_links(self, limit: int = 100,
                  tab_index: int | None = None) -> ToolResult:
        """获取页面上的链接（按 limit 截断并报告原始总数）。

        Args:
            limit: 最多返回多少条
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        effective_limit = max(1, int(limit))

        def _do_get_links(page):
            data = page.evaluate("""
                (limit) => {
                    const all = Array.from(document.querySelectorAll('a[href]'))
                        .map(a => ({text: a.textContent?.trim() || '', href: a.href}))
                        .filter(l => l.href && !l.href.startsWith('javascript:'));
                    return {total: all.length, links: all.slice(0, limit)};
                }
            """, effective_limit)
            links = data.get("links") or []
            total = int(data.get("total") or 0)
            if not links:
                return ToolResult("No links found on page")
            lines = [f"- [{it['text'][:50]}]({it['href']})" for it in links]
            shown = (f"Found {total} links (showing {len(links)}; "
                     f"increase limit to see more):"
                     if total > len(links)
                     else f"Found {total} links:")
            return ToolResult(shown + "\n\n" + "\n".join(lines))

        return self._execute_operation("get_links", _do_get_links, tab_index=tab_index)

    def snapshot(self, tab_index: int | None = None, frame: int | None = None,
                 depth: int | None = None, boxes: bool = False,
                 save_path: str | None = None) -> ToolResult:
        """获取页面 AI accessibility snapshot 与原生 ref。

        返回的树中带 [ref=eN]（iframe 内 fNeM）的元素可用 click/fill/type/press
        定位；ref 在页面导航前保持稳定。frame 参数仅做范围校验，快照是 page-wide。
        depth 限制树深度（1–20），boxes 附带元素坐标；save_path 保存完整快照。
        """
        def _do_snapshot(page):
            actual_tab = self._find_tab_index(page) or 0
            lines, ref_map = self._build_snapshot(page, actual_tab, frame,
                                                  depth=depth, boxes=boxes)
            if not lines:
                return ToolResult("Snapshot empty: no accessible elements found", error=True)
            body = "\n".join(line for _indent, line in lines)
            if save_path:
                try:
                    os.makedirs(os.path.dirname(os.path.abspath(save_path)),
                                exist_ok=True)
                    with open(save_path, "w", encoding="utf-8") as f:
                        f.write(body)
                except OSError as exc:
                    return ToolResult(f"Error: cannot save snapshot: {exc}", error=True)
            if len(body) > _TRUNCATE_SNAPSHOT_CHARS:
                body = body[:_TRUNCATE_SNAPSHOT_CHARS] + "\n... (truncated)"
            visible_refs = {
                ref: entry for ref, entry in ref_map.items()
                if f"[ref={ref}]" in body
            }
            meta_refs = dict(list(visible_refs.items())[:_SNAPSHOT_META_MAX_REFS])
            fdesc = "" if frame is None else ", page-wide (iframe refs prefixed fN)"
            saved = f"Saved full snapshot to {save_path}\n" if save_path else ""
            return ToolResult(
                saved +
                f"Accessibility snapshot (tab {actual_tab}{fdesc}, {len(ref_map)} refs):\n"
                f"---\n{UNTRUSTED_DATA_BEGIN}{body}{UNTRUSTED_DATA_END}\n---\n"
                "Use a ref from this snapshot to interact: click / fill / type / press. "
                "fill and type need a textbox/combobox ref or a contenteditable element. "
                "Refs are Playwright aria-refs; they stay valid until the page navigates.",
                meta={"refs": meta_refs},
            )

        return self._execute_operation("snapshot", _do_snapshot, tab_index=tab_index)

    def find(self, pattern: str, tab_index: int | None = None, frame: int | None = None) -> ToolResult:
        """在页面 accessibility snapshot 中搜索匹配 role 或 name 的元素。

        Args:
            pattern: 正则表达式或子串（大小写不敏感），匹配 role 或 name
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            frame: 指定 frame 索引（见 get_frames），None 表示主 frame
        """
        def _do_find(page):
            actual_tab = self._find_tab_index(page) or 0
            lines, ref_map = self._build_snapshot(page, actual_tab, frame)
            try:
                rx = re.compile(pattern, re.IGNORECASE)
            except re.error:
                rx = None

            matches: list[int] = []
            for i, (_indent, line) in enumerate(lines):
                if "[ref=" not in line:
                    continue
                if rx:
                    if rx.search(line):
                        matches.append(i)
                elif pattern.lower() in line.lower():
                    matches.append(i)

            if not matches:
                return ToolResult(
                    f"No element matches '{pattern}' in tab {actual_tab} "
                    f"({len(ref_map)} refs). Try the 'snapshot' action."
                )

            out_lines = []
            for idx in matches:
                start = max(0, idx - 1)
                end = min(len(lines), idx + 2)
                if out_lines:
                    out_lines.append("  ...")
                for j in range(start, end):
                    marker = ">" if j == idx else " "
                    out_lines.append(f"{marker} {lines[j][1]}")
            snippet = "\n".join(out_lines)
            visible_refs = {
                ref: entry for ref, entry in ref_map.items()
                if f"[ref={ref}]" in snippet
            }
            meta_refs = dict(list(visible_refs.items())[:_SNAPSHOT_META_MAX_REFS])
            return ToolResult(
                f"Found {len(matches)} element(s) matching '{pattern}' (tab {actual_tab}; "
                "refs refreshed, page navigation invalidates them):\n"
                f"{UNTRUSTED_DATA_BEGIN}{snippet}{UNTRUSTED_DATA_END}",
                meta={"refs": meta_refs},
            )

        return self._execute_operation("find", _do_find, tab_index=tab_index)

    def go_back(self, tab_index: int | None = None) -> ToolResult:
        """返回上一页。"""
        def _do_go_back(page):
            before = page.url
            try:
                resp = page.go_back(wait_until="commit", timeout=_HISTORY_TIMEOUT_MS)
            except Exception as e:  # noqa: BLE001 —— bfcache 回退可能不触发 load
                if "Timeout" in str(e) and page.url != before:
                    return ToolResult(f"Navigated back to {page.url}")
                raise
            if resp is not None:
                return ToolResult(f"Navigated back to {resp.url}")
            if page.url != before:
                if page.url == "about:blank":
                    return ToolResult(
                        f"Went back to about:blank (this tab has no earlier page); "
                        f"forward returns to {before}.",
                        meta={"url": page.url, "previous_url": before},
                    )
                return ToolResult(f"Navigated back to {page.url}")
            return ToolResult("No history to go back to")

        return self._execute_operation("go_back", _do_go_back, tab_index=tab_index)

    def go_forward(self, tab_index: int | None = None) -> ToolResult:
        """前进到下一页。"""
        def _do_go_forward(page):
            before = page.url
            try:
                resp = page.go_forward(wait_until="commit", timeout=_HISTORY_TIMEOUT_MS)
            except Exception as e:  # noqa: BLE001
                if "Timeout" in str(e) and page.url != before:
                    return ToolResult(f"Navigated forward to {page.url}")
                raise
            if resp is not None:
                return ToolResult(f"Navigated forward to {resp.url}")
            if page.url != before:
                return ToolResult(f"Navigated forward to {page.url}")
            return ToolResult("No forward history")

        return self._execute_operation("go_forward", _do_go_forward, tab_index=tab_index)

    def reload(self, tab_index: int | None = None) -> ToolResult:
        """重新加载当前页面。"""
        def _do_reload(page):
            page.reload(wait_until="load", timeout=_HISTORY_TIMEOUT_MS)
            return ToolResult(f"Reloaded page: {page.url}")

        return self._execute_operation("reload", _do_reload, tab_index=tab_index)

    def console(self, clear: bool = False, tab_index: int | None = None,
                limit: int = 20, console_type: str = "",
                since: float | None = None) -> ToolResult:
        """返回该 tab 捕获的浏览器 console 消息（自挂载以来累积）。

        limit 默认 20，避免广告/统计警告把上下文塞满；console_type 可按
        error/warning/info/log/debug 过滤；since 只保留最近 N 秒。
        """
        def _do_console(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._console_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No console messages captured yet.")
            raw = list(buf)
            buffered = len(raw)
            if clear:
                buf.clear()
            now = time.time()
            msgs = []
            for item in raw:
                t, m = item[0], item[1]
                ts = item[2] if len(item) > 2 else None
                if since is not None and ts is not None and now - ts > since:
                    continue
                msgs.append((t, m))
            if console_type:
                msgs = [(t, m) for t, m in msgs if t == console_type]
                if not msgs:
                    return ToolResult(
                        f"No console messages of type '{console_type}' "
                        f"(buffer has {buffered} message(s))."
                    )
            if not msgs:
                return ToolResult("No console messages captured.")
            limit_n = max(1, min(int(limit or 20), 200))
            total = len(msgs)
            msgs = msgs[-limit_n:]
            lines = [f"[{t}] {m}" for t, m in msgs]
            more = "" if total <= len(lines) else f" (showing last {len(lines)} of {total})"
            return ToolResult(
                f"Console messages (tab {actual_tab}, {len(lines)}{more}):\n"
                + "\n".join(lines)
            )

        return self._execute_operation("console", _do_console, tab_index=tab_index)

    def page_errors(self, clear: bool = False, tab_index: int | None = None,
                    limit: int = 20) -> ToolResult:
        """返回未捕获异常（pageerror），带堆栈。"""
        def _do_errors(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._page_error_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No page errors captured yet.")
            errors = list(buf)
            if clear:
                buf.clear()
            if not errors:
                return ToolResult("No page errors captured.")
            limit_n = max(1, min(int(limit or 20), 100))
            total = len(errors)
            errors = errors[-limit_n:]
            lines = []
            for i, err in enumerate(errors):
                head = f"[{i}] {err.get('name') or 'Error'}: {err.get('message', '')}"
                stack = (err.get("stack") or "").strip()
                if stack:
                    head += "\n" + "\n".join(stack.splitlines()[:20])
                lines.append(head)
            more = "" if total <= len(lines) else f" (showing last {len(lines)} of {total})"
            return ToolResult(
                f"Page errors (tab {actual_tab}, {len(lines)}{more}):\n"
                + "\n".join(lines)
            )

        return self._execute_operation("page_errors", _do_errors, tab_index=tab_index)

    def websocket_frames(self, clear: bool = False, tab_index: int | None = None,
                         limit: int = 100, direction: str = "",
                         url_filter: str = "") -> ToolResult:
        """返回 WebSocket 连接与收发帧。"""
        def _do_ws(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._ws_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No WebSocket frames captured yet.")
            frames = list(buf)
            if clear:
                buf.clear()
            if direction:
                frames = [f for f in frames if f.get("direction") == direction]
            if url_filter:
                frames = [f for f in frames if url_filter in str(f.get("url", ""))]
            if not frames:
                return ToolResult("No matching WebSocket frames.")
            limit_n = max(1, min(int(limit or 100), 500))
            total = len(frames)
            frames = frames[-limit_n:]
            lines = []
            for f in frames:
                d = f.get("direction", "")
                payload = str(f.get("payload") or "")
                lines.append(f"[{d}] {payload}" if payload else f"[{d}] {f.get('url', '')}")
            more = "" if total <= len(lines) else f" (showing last {len(lines)} of {total})"
            return ToolResult(
                f"WebSocket frames (tab {actual_tab}, {len(lines)}{more}):\n"
                + "\n".join(lines)
            )

        return self._execute_operation("websocket", _do_ws, tab_index=tab_index)

    def request_detail(self, index: int = -1, tab_index: int | None = None) -> ToolResult:
        """返回单条网络请求的完整详情（按列表下标，负数从末尾算）。"""
        def _do_detail(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._request_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No network requests captured yet.")
            reqs = list(buf)
            try:
                item = reqs[index]
            except IndexError:
                return ToolResult(
                    f"Request index {index} out of range (0..{len(reqs) - 1})",
                    error=True,
                )
            lines = [f"Request #{index if index >= 0 else len(reqs) + index}: "
                     f"{item.get('method')} {item.get('url')} {item.get('status')}"]
            if item.get("route_action"):
                lines.append(f"Route action: {item['route_action']}")
            if item.get("failure"):
                lines.append(f"Failure: {item['failure']}")
            if item.get("resource_type"):
                lines.append(f"Resource type: {item['resource_type']}")
            if item.get("redirect_chain"):
                lines.append("Redirect chain: " + " -> ".join(item["redirect_chain"]))
            if item.get("req_headers"):
                lines.append("Request headers: " + json.dumps(
                    _redact_headers(item["req_headers"]), ensure_ascii=False)[:2000])
            if item.get("resp_headers"):
                lines.append("Response headers: " + json.dumps(
                    _redact_headers(item["resp_headers"]), ensure_ascii=False)[:2000])
            if item.get("req_body"):
                lines.append("Request body: " + str(item["req_body"])[:2000])
            if item.get("body_text"):
                lines.append("Response body: " + str(item["body_text"])[:_BODY_MAX_CHARS])
            if item.get("timing"):
                lines.append("Timing: "
                             + json.dumps(item["timing"], ensure_ascii=False)[:1000])
            if item.get("size"):
                lines.append(f"Size: {item['size']} bytes")
            return ToolResult("\n".join(lines))

        return self._execute_operation("request_detail", _do_detail, tab_index=tab_index)

    def requests(self, clear: bool = False, details: bool = False, body: bool = False,
                 tab_index: int | None = None, include_extensions: bool = False,
                 filter_text: str = "", status: str = "", method: str = "",
                 resource_type: str = "", failed_only: bool = False,
                 limit: int = 200, since: float | None = None) -> ToolResult:
        """返回该 tab 捕获的网络请求，支持筛选与聚合。

        Args:
            clear: 读取后清空缓冲
            details: True 时展开请求/响应头（默认仅 方法 URL 状态码）
            body: True 时展开捕获到的响应 body（受 content-type/length 阈值限制）
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            filter_text: URL 正则（非法正则回退为子串）
            status: 状态筛选，如 "4xx"、"500"、"200-299"、"failed"
            method: HTTP 方法精确匹配（不区分大小写）
            resource_type: document/script/xhr/fetch/image/...
            failed_only: 只保留 requestfailed 条目
            limit: 最多返回末尾 N 条
            since: 只保留最近 N 秒
        """
        def _do_requests(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._request_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No network requests captured yet.")
            reqs = list(buf)
            if clear:
                buf.clear()
            hidden_ext = 0
            if not include_extensions:
                kept = []
                for r in reqs:
                    if str(r.get("url", "")).startswith("chrome-extension://"):
                        hidden_ext += 1
                    else:
                        kept.append(r)
                reqs = kept
            if since is not None:
                cutoff = time.time() - since
                reqs = [r for r in reqs if float(r.get("ts") or 0) >= cutoff]
            if filter_text:
                reqs = [r for r in reqs if _url_matches(r.get("url", ""), filter_text)]
            if method:
                reqs = [r for r in reqs if str(r.get("method", "")).upper() == method.upper()]
            if resource_type:
                reqs = [r for r in reqs
                        if str(r.get("resource_type", "")).lower() == resource_type.lower()]
            if failed_only:
                reqs = [r for r in reqs if r.get("failure") or r.get("status") == 0]
            if status:
                reqs = [r for r in reqs if _status_matches(int(r.get("status") or 0), status)]
            if not reqs:
                return ToolResult("No matching network requests.")
            total = len(reqs)
            counts = _status_counts(reqs)
            limit_n = max(1, min(int(limit or 200), 1000))
            reqs = reqs[-limit_n:]
            head = (
                f"Network requests (tab {actual_tab}, {len(reqs)} shown / {total} "
                f"matched) — 2xx:{counts['2xx']} 3xx:{counts['3xx']} "
                f"4xx:{counts['4xx']} 5xx:{counts['5xx']} failed:{counts['failed']}"
            )
            lines = []
            for r in reqs:
                line = f"{r['method']} {r['url']} {r['status']}"
                if r.get("route_action"):
                    line += f" [route:{r['route_action']}]"
                if r.get("failure"):
                    line += f" ({r['failure']})"
                if details:
                    if r.get("resource_type"):
                        line += f"\n  type: {r['resource_type']}"
                    if r.get("req_headers"):
                        line += "\n  req headers: " + json.dumps(
                            _redact_headers(r["req_headers"]), ensure_ascii=False)[:800]
                    if r.get("resp_headers"):
                        line += "\n  resp headers: " + json.dumps(
                            _redact_headers(r["resp_headers"]), ensure_ascii=False)[:800]
                    if r.get("req_body"):
                        line += "\n  req body: " + str(r["req_body"])[:_BODY_MAX_CHARS]
                if body and r.get("body_text"):
                    line += "\n  body: " + r["body_text"][:_BODY_MAX_CHARS]
                lines.append(line)
            suffix = f" ({hidden_ext} extension request(s) hidden)" if hidden_ext else ""
            return ToolResult(head + suffix + ":\n" + "\n".join(lines))

        return self._execute_operation("requests", _do_requests, tab_index=tab_index)
