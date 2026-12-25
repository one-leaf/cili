"""BrowserService 的 browser-observe 方法组（mixin）。

方法从 browser_service.py 机械拆出，行为不变；跨方法调用经 self。
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import TYPE_CHECKING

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
)
from .browser_worker import (
    WorkerBusy,
    WorkerRestarted,
)

if TYPE_CHECKING:
    pass


_CONSOLE_LEVEL_RANK = {
    "debug": 0, "log": 1, "info": 2, "warning": 3, "warn": 3,
    "error": 4, "assert": 4,
}


def _console_type_rank(msg_type: str) -> int:
    return _CONSOLE_LEVEL_RANK.get(str(msg_type or "").lower(), 2)


def _console_level_rank(level: str) -> int:
    level = str(level or "info").lower()
    if level == "all":
        return 0
    return _CONSOLE_LEVEL_RANK.get(level, 2)


class BrowserObserveMixin:
    def navigate(self, url: str, tab_index: int | None = None,
                 wait_until: str = "load",
                 timeout_ms: int = _NAV_TIMEOUT_MS,
                 reuse_tab: bool = False) -> ToolResult:
        """导航到 URL 并返回页面文本内容。

        Args:
            url: 目标 URL
            tab_index: 指定 tab 编号，None 表示创建新 tab
            wait_until: Playwright 的等待条件；搜索等重子资源页面可用 domcontentloaded。
            timeout_ms: 导航超时。
            reuse_tab: tab_index 为 None 时改为轮询借用页池的空闲 tab（记为辅助 tab，
                不占用会话当前浏览页），而不是新建 tab（browser_web_search 等场景）。

        Returns:
            ToolResult，data 包含 tab_index 字段
        """
        # 浏览器工具按 Playwright MCP 语义：不再做 URL/SSRF 预检。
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
                f"--- Page content ---\n{text}",
                meta={"tab_index": current_tab_index}
            )

        def _do_navigate_tab():
            error = self._ensure_connected()
            if error:
                return error
            prev_tab = self._session_tab()
            prev_active = self._tabs.active
            # 创建新 tab、轮询借用辅助 tab 或使用指定 tab
            if tab_index is not None:
                # 显式指定 tab 视为接管：从辅助 tab 恢复为会话页
                self._read_session().aux_tabs.discard(tab_index)
                actual_tab_index = self._ensure_page(tab_index)
            elif reuse_tab:
                actual_tab_index = self._ensure_aux_tab()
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
                "close the blocking dialog and retry, or call "
                "browser_debug(action=\"reset\")."
                + leftover,
                error=True,
            )
        except Exception as e:
            msg = str(e)
            if "ERR_HTTP_RESPONSE_CODE_FAILURE" in msg:
                return ToolResult(
                    f"Browser navigate failed: {url} returned an HTTP error status "
                    f"with no response body (success responses without a body work). "
                    f"Retry with wait_until='commit', or call browser_debug(action='api') "
                    f"to read the status. Error: {msg}",
                    error=True,
                )
            return ToolResult(f"Browser navigate failed with worker error: {msg}", error=True)

    @staticmethod
    def _with_image_block(text: str, abs_path: str, meta: dict | None = None) -> ToolResult:
        """在文本结果上附带图片块（与 read 工具图片分支同口径）。"""
        try:
            from core.llm.types import TextBlock
            from core.media.image_read import MEDIA_TYPES, image_bytes_to_result

            ext = os.path.splitext(abs_path)[1].lower()
            media_type = MEDIA_TYPES.get(ext, "image/png")
            with open(abs_path, "rb") as f:
                raw = f.read()
            rendered = image_bytes_to_result(abs_path, raw, media_type)
            if not rendered.is_error:
                return ToolResult(blocks=[TextBlock(text=text), *rendered.blocks],
                                  meta=meta)
        except Exception:  # noqa: BLE001 —— 图片归一化失败时退回纯文本结果
            pass
        return ToolResult(text, meta=meta)

    def screenshot(self, path: str | None = None, tab_index: int | None = None,
                   image_url: str | None = None, target: str | None = None,
                   frame: int | None = None, full_page: bool = False,
                   image_type: str | None = None, scale: str = "css",
                   omit_background: bool = False) -> ToolResult:
        """截取页面或指定元素的截图，保存到文件并返回图片块。

        Args:
            path: 截图保存路径；None 时保存到工作区 ``page-{时间戳}.{ext}``
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            image_url: 前端可访问的图片 URL；缺省按文件名拼 ``/api/files/``
            target: 元素 ref/选择器；给出时只截取该元素
            frame: 指定 frame 索引（见 get_frames），None 表示主 frame
            full_page: 截取整页（元素截图忽略）
            image_type: png / jpeg / webp；缺省按文件名后缀推断，否则 png
            scale: css（默认）或 device
            omit_background: 透明背景（png/webp）
        """
        def _do_screenshot(page):
            actual_tab = self._find_tab_index(page) or 0
            ext = (image_type or "").lower()
            if ext == "jpeg":
                ext = "jpg"
            if not path:
                stamp = time.strftime("%Y%m%d-%H%M%S")
                abs_path = os.path.join(self._project_root,
                                        f"page-{stamp}.{ext or 'png'}")
            elif os.path.isabs(path):
                abs_path = path
            else:
                abs_path = os.path.join(self._project_root, path)
            os.makedirs(os.path.dirname(os.path.abspath(abs_path)), exist_ok=True)
            shot_type = image_type
            if shot_type is None:
                file_ext = os.path.splitext(abs_path)[1].lower().lstrip(".")
                if file_ext in ("png", "jpeg", "jpg", "webp"):
                    shot_type = "jpeg" if file_ext in ("jpg", "jpeg") else file_ext
            kwargs: dict = {"path": abs_path, "timeout": _SCREENSHOT_TIMEOUT_MS}
            if shot_type:
                kwargs["type"] = shot_type
            if scale:
                kwargs["scale"] = scale
            if omit_background:
                kwargs["omit_background"] = True
            if target:
                entry = self._resolve_ref(actual_tab, target, frame)
                base = self._resolve_frame(page, frame)
                loc = self._locator_for(base, entry)
                loc.screenshot(**kwargs)
            else:
                try:
                    page.screenshot(full_page=bool(full_page), **kwargs)
                except Exception:
                    if not full_page:
                        raise
                    # 长页/无合成帧时回退可视区域
                    page.screenshot(full_page=False, **kwargs)
            url = image_url or f"/api/files/{os.path.basename(abs_path)}"
            markdown_link = f"![Screenshot]({url})"
            text = f"Screenshot saved to {abs_path}\n\n{markdown_link}"
            return self._with_image_block(
                text, abs_path,
                {"file": abs_path, "image_url": url, "tab_index": actual_tab},
            )

        return self._execute_operation(f"screenshot({path or target or 'page'})",
                                       _do_screenshot, tab_index=tab_index)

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
            os.makedirs(os.path.dirname(os.path.abspath(abs_path)), exist_ok=True)
            page.pdf(path=abs_path, format="A4", print_background=True)
            return ToolResult(f"PDF saved to {abs_path}",
                              meta={"file": abs_path})

        return self._execute_operation(f"save_pdf({path})", _do_save_pdf, tab_index=tab_index)

    def execute_script(self, script: str, tab_index: int | None = None,
                       target: str | None = None, frame: int | None = None,
                       fmt: str | None = None,
                       save_path: str | None = None) -> ToolResult:
        """在页面上执行 JavaScript 表达式/函数。

        Args:
            script: JavaScript 表达式或函数；target 给出时函数接收元素 ``(el) => ...``
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            target: 元素 ref/选择器
            frame: 指定 frame 索引（见 get_frames），None 表示主 frame
            fmt: json / string / default 结果格式
            save_path: 结果保存文件；给出时写入文件而不是内联返回
        """
        def _do_execute(page):
            actual_tab = self._find_tab_index(page) or 0
            try:
                if target:
                    entry = self._resolve_ref(actual_tab, target, frame)
                    base = self._resolve_frame(page, frame)
                    loc = self._locator_for(base, entry)
                    exec_result = loc.evaluate(script)
                else:
                    exec_result = page.evaluate(script)
            except Exception as exc:
                if "Illegal return statement" in str(exc):
                    return ToolResult(
                        "Error: top-level `return` is not allowed in browser_evaluate. "
                        "Use an expression or wrap the function: () => { ... }",
                        error=True,
                    )
                raise
            if fmt == "string":
                result_str = (exec_result if isinstance(exec_result, str)
                              else str(exec_result))
            else:
                try:
                    result_str = json.dumps(exec_result, ensure_ascii=False, indent=2)
                except (TypeError, ValueError):
                    result_str = str(exec_result)
            if save_path:
                abs_path = (save_path if os.path.isabs(save_path)
                            else os.path.join(self._project_root, save_path))
                os.makedirs(os.path.dirname(os.path.abspath(abs_path)), exist_ok=True)
                with open(abs_path, "w", encoding="utf-8") as f:
                    f.write(result_str)
                return ToolResult(
                    f"Evaluation result saved to {abs_path}",
                    meta={"file": abs_path, "tab_index": actual_tab},
                )
            if len(result_str) > _TRUNCATE_OUTPUT_CHARS:
                result_str = result_str[:_TRUNCATE_OUTPUT_CHARS] + "\n... (truncated)"
            return ToolResult(f"JavaScript result:\n{result_str}")

        return self._execute_operation("execute_script", _do_execute, tab_index=tab_index)

    def run_code(self, code: str, tab_index: int | None = None) -> ToolResult:
        """在工作线程中执行使用 Playwright Python API 的代码片段。

        可直接使用 ``page`` / ``context`` / ``browser``；表达式结果或 ``result``
        变量作为返回值。属于 RCE 等价能力（browser_run_code_unsafe）。
        """
        def _do_run(page):
            import traceback

            ns = {
                "page": page,
                "context": page.context,
                "browser": page.context.browser or self._browser,
                "tab_index": self._find_tab_index(page),
                "__name__": "__browser_code__",
            }
            try:
                try:
                    value = eval(compile(code, "<browser_run_code_unsafe>", "eval"), ns)
                except SyntaxError:
                    exec(compile(code, "<browser_run_code_unsafe>", "exec"), ns)
                    value = ns.get("result")
            except Exception as exc:  # noqa: BLE001
                tb = traceback.format_exc(limit=5)
                return ToolResult(
                    f"Browser code failed: {type(exc).__name__}: {exc}\n{tb[-2000:]}",
                    error=True,
                )
            if value is None:
                return ToolResult("Code executed (no result).")
            if isinstance(value, str):
                out = value
            else:
                try:
                    out = json.dumps(value, ensure_ascii=False, indent=2, default=str)
                except (TypeError, ValueError):
                    out = repr(value)
            if len(out) > _TRUNCATE_OUTPUT_CHARS:
                out = out[:_TRUNCATE_OUTPUT_CHARS] + "\n... (truncated)"
            return ToolResult(f"Code result:\n{out}")

        return self._execute_operation("run_code", _do_run, tab_index=tab_index)

    def wait_for(self, selector: str | None = None, timeout: int = _ACTION_TIMEOUT_MS,
                 tab_index: int | None = None, text: str | None = None,
                 text_gone: str | None = None,
                 time_s: float | None = None) -> ToolResult:
        """等待元素出现、文本出现/消失，或等待指定时间。

        Args:
            selector: CSS 选择器（cili 扩展）
            timeout: 超时时间（毫秒）。会钳制在 ``_WAIT_FOR_MAX_TIMEOUT_MS`` 以内——
                等待时间超过 worker 预算时，调用方会先超时丢结果，而工作线程
                仍被占住（后续操作全部排队超时）。
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            text: 等待页面出现该文本
            text_gone: 等待页面不再包含该文本（与 text 同时给出时等先发生者）
            time_s: 等待秒数（≤30）；与 text/text_gone 同时给出时作为其超时
        """
        has_text = text is not None or text_gone is not None
        if has_text or selector:
            raw_timeout = timeout
            if time_s is not None:
                try:
                    raw_timeout = int(min(float(time_s), 30.0) * 1000)
                except (TypeError, ValueError):
                    return ToolResult("Error: 'time' must be a number of seconds", error=True)
            effective_ms = max(100, min(int(raw_timeout), _WAIT_FOR_MAX_TIMEOUT_MS))

            def _do_wait(page):
                parts = []
                if selector:
                    page.wait_for_selector(selector, timeout=effective_ms)
                    parts.append(f"element '{selector}' found")
                if has_text:
                    if text is None and text_gone is not None:
                        # 先看文本此刻在不在页面里：本来就不在时立即返回并说明，
                        # 避免回执写成 "disappeared" 误导模型（可能页面没加载完/看错了 tab）。
                        present = page.evaluate(
                            """(t) => {
                                const body = (document.body && document.body.innerText) || '';
                                return body.includes(t);
                            }""",
                            text_gone,
                        )
                        if not present:
                            parts.append(
                                f"text {text_gone!r} was not present on the page "
                                "(nothing to wait for)"
                            )
                            return ToolResult("Waited until " + ", ".join(parts))
                    page.wait_for_function(
                        """(args) => {
                            const body = (document.body && document.body.innerText) || '';
                            if (args.text !== null && args.text_gone !== null)
                                return body.includes(args.text) || !body.includes(args.text_gone);
                            if (args.text !== null) return body.includes(args.text);
                            return !body.includes(args.text_gone);
                        }""",
                        arg={"text": text, "text_gone": text_gone},
                        timeout=effective_ms,
                    )
                    if text is not None:
                        parts.append(f"text {text!r} appeared")
                    if text_gone is not None:
                        parts.append(f"text {text_gone!r} disappeared")
                return ToolResult("Waited until " + ", ".join(parts))

            return self._execute_operation(
                "wait_for", _do_wait, tab_index=tab_index,
                timeout=effective_ms / 1000 + 15,
            )
        if time_s is None:
            return ToolResult(
                "Error: wait_for requires selector, text, textGone, or time", error=True)
        try:
            seconds = max(0.0, min(float(time_s), 30.0))
        except (TypeError, ValueError):
            return ToolResult("Error: 'time' must be a number of seconds", error=True)

        def _do_sleep(page):
            if seconds > 0:
                page.wait_for_timeout(int(seconds * 1000))
            return ToolResult(f"Waited {seconds:g}s",
                              meta={"tab_index": self._find_tab_index(page) or 0})

        return self._execute_operation(
            "wait_for", _do_sleep, tab_index=tab_index, timeout=seconds + 15,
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
                 save_path: str | None = None,
                 target: str | None = None) -> ToolResult:
        """获取页面（或指定元素）的 AI accessibility snapshot 与原生 ref。

        返回的树中带 [ref=eN]（iframe 内 fNeM）的元素可用 click/fill/type/press
        定位；ref 在页面导航前保持稳定。frame 参数仅做范围校验，快照是 page-wide。
        target 给出时只返回该元素子树；depth 限制树深度（1–20），boxes 附带
        元素坐标；save_path 保存完整快照。
        """
        def _do_snapshot(page):
            actual_tab = self._find_tab_index(page) or 0
            lines, ref_map = self._build_snapshot(page, actual_tab, frame,
                                                  depth=depth, boxes=boxes,
                                                  target=target)
            if not lines:
                return ToolResult("Snapshot empty: no accessible elements found", error=True)
            body = "\n".join(line for _indent, line in lines)
            saved_to = None
            if save_path:
                try:
                    abs_path = (save_path if os.path.isabs(save_path)
                                else os.path.join(self._project_root, save_path))
                    os.makedirs(os.path.dirname(os.path.abspath(abs_path)),
                                exist_ok=True)
                    with open(abs_path, "w", encoding="utf-8") as f:
                        f.write(body)
                    saved_to = abs_path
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
            tdesc = f", target={target}" if target else ""
            saved = f"Saved full snapshot to {saved_to}\n" if saved_to else ""
            return ToolResult(
                saved +
                f"Accessibility snapshot (tab {actual_tab}{fdesc}{tdesc}, {len(ref_map)} refs):\n"
                f"---\n{body}\n---\n"
                "Use a ref from this snapshot to interact: click / fill / type / press. "
                "fill and type need a textbox/combobox ref or a contenteditable element. "
                "Refs are Playwright aria-refs; they stay valid until the page navigates.",
                meta={"refs": meta_refs},
            )

        return self._execute_operation("snapshot", _do_snapshot, tab_index=tab_index)

    def find(self, pattern: str, tab_index: int | None = None, frame: int | None = None,
             max_results: int | None = None, save_path: str | None = None,
             ignore_case: bool = True) -> ToolResult:
        """在页面 accessibility snapshot 中搜索匹配 role 或 name 的元素。

        Args:
            pattern: 正则表达式或子串，匹配快照行（role / name）
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            frame: 指定 frame 索引（见 get_frames），None 表示主 frame
            max_results: 最多返回多少个匹配项
            save_path: 结果保存文件；给出时写入文件而不是内联返回
            ignore_case: 正则是否忽略大小写
        """
        def _do_find(page):
            actual_tab = self._find_tab_index(page) or 0
            lines, ref_map = self._build_snapshot(page, actual_tab, frame)
            try:
                rx = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
            except re.error:
                rx = None

            matches: list[int] = []
            for i, (_indent, line) in enumerate(lines):
                # 不只看带 [ref=] 的行：<option> 等无 ref 节点也应在快照里可搜到。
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
            total = len(matches)
            if max_results is not None:
                try:
                    limit_n = max(1, int(max_results))
                except (TypeError, ValueError):
                    limit_n = total
                matches = matches[:limit_n]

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
            shown = (f" (showing {len(matches)} of {total})"
                     if len(matches) < total else "")
            header = (
                f"Found {total} element(s) matching '{pattern}'{shown} "
                f"(tab {actual_tab}; refs refreshed, page navigation invalidates them):\n"
            )
            if save_path:
                try:
                    abs_path = (save_path if os.path.isabs(save_path)
                                else os.path.join(self._project_root, save_path))
                    os.makedirs(os.path.dirname(os.path.abspath(abs_path)),
                                exist_ok=True)
                    with open(abs_path, "w", encoding="utf-8") as f:
                        f.write(header + snippet)
                except OSError as exc:
                    return ToolResult(f"Error: cannot save find results: {exc}", error=True)
                return ToolResult(
                    f"Find results saved to {abs_path} ({total} match(es), "
                    f"tab {actual_tab}):\n{snippet}",
                    meta={"refs": meta_refs},
                )
            return ToolResult(header + snippet, meta={"refs": meta_refs})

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
                limit: int = 100, level: str = "info",
                all_messages: bool = False, since: float | None = None,
                save_path: str | None = None,
                console_type: str = "") -> ToolResult:
        """返回该 tab 捕获的浏览器 console 消息。

        默认只返回最近一次导航之后、级别不低于 ``level``（info 含 warning/error）
        的消息；all_messages=True 返回整个会话累积；console_type 保留为精确类型过滤。
        """
        def _do_console(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._console_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No console messages captured yet.")
            raw = list(buf)
            buffered = len(raw)
            if not all_messages:
                mark = self._console_nav_mark.get(actual_tab, 0)
                if 0 < mark <= len(raw):
                    raw = raw[mark:]
            if clear:
                buf.clear()
                self._console_nav_mark[actual_tab] = 0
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
            else:
                min_sev = _console_level_rank(level)
                msgs = [(t, m) for t, m in msgs if _console_type_rank(t) >= min_sev]
            if not msgs:
                scope = "since last navigation" if not all_messages else "in session"
                return ToolResult(
                    f"No console messages matched (level={level or 'info'}, {scope}; "
                    f"buffer has {buffered} message(s))."
                )
            limit_n = max(1, min(int(limit or 100), 1000))
            total = len(msgs)
            msgs = msgs[-limit_n:]
            lines = [f"[{t}] {m}" for t, m in msgs]
            more = "" if total <= len(lines) else f" (showing last {len(lines)} of {total})"
            text = (f"Console messages (tab {actual_tab}, {len(lines)}{more}):\n"
                    + "\n".join(lines))
            if save_path:
                try:
                    abs_path = (save_path if os.path.isabs(save_path)
                                else os.path.join(self._project_root, save_path))
                    os.makedirs(os.path.dirname(os.path.abspath(abs_path)), exist_ok=True)
                    with open(abs_path, "w", encoding="utf-8") as f:
                        f.write(text)
                except OSError as exc:
                    return ToolResult(f"Error: cannot save console messages: {exc}",
                                      error=True)
                return ToolResult(
                    f"Console messages saved to {abs_path} ({len(lines)} message(s))",
                    meta={"file": abs_path, "tab_index": actual_tab},
                )
            return ToolResult(text)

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
            # 保留缓冲原始下标：request(index) 按同一下标取详情，隐藏扩展请求
            # 或过滤后列表里的编号仍可直接作为 index 使用。
            reqs = list(enumerate(buf))
            if clear:
                buf.clear()
            hidden_ext = 0
            if not include_extensions:
                kept = []
                for idx, r in reqs:
                    if str(r.get("url", "")).startswith("chrome-extension://"):
                        hidden_ext += 1
                    else:
                        kept.append((idx, r))
                reqs = kept
            if since is not None:
                cutoff = time.time() - since
                reqs = [(i, r) for i, r in reqs
                        if float(r.get("ts") or 0) >= cutoff]
            if filter_text:
                reqs = [(i, r) for i, r in reqs
                        if _url_matches(r.get("url", ""), filter_text)]
            if method:
                reqs = [(i, r) for i, r in reqs
                        if str(r.get("method", "")).upper() == method.upper()]
            if resource_type:
                reqs = [(i, r) for i, r in reqs
                        if str(r.get("resource_type", "")).lower() == resource_type.lower()]
            if failed_only:
                reqs = [(i, r) for i, r in reqs
                        if r.get("failure") or r.get("status") == 0]
            if status:
                reqs = [(i, r) for i, r in reqs
                        if _status_matches(int(r.get("status") or 0), status)]
            if not reqs:
                return ToolResult("No matching network requests.")
            total = len(reqs)
            counts = _status_counts([r for _, r in reqs])
            limit_n = max(1, min(int(limit or 200), 1000))
            reqs = reqs[-limit_n:]
            head = (
                f"Network requests (tab {actual_tab}, {len(reqs)} shown / {total} "
                f"matched) — 2xx:{counts['2xx']} 3xx:{counts['3xx']} "
                f"4xx:{counts['4xx']} 5xx:{counts['5xx']} failed:{counts['failed']}"
            )
            lines = []
            for idx, r in reqs:
                line = f"[{idx}] {r['method']} {r['url']} {r['status']}"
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
            note = (
                "Index in [n] is a raw buffer position; pass it directly to "
                "request(index=n) (gaps are hidden extension requests or omitted entries)."
            )
            return ToolResult(head + suffix + ":\n" + "\n".join(lines) + "\n" + note)

        return self._execute_operation("requests", _do_requests, tab_index=tab_index)
