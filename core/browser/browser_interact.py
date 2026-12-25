"""BrowserService 的 browser-interact 方法组（mixin）。

方法从 browser_service.py 机械拆出，行为不变；跨方法调用经 self。
"""

from __future__ import annotations

import os
import time

from core.tools.result import (
    ToolResult,
)

from .browser_support import (
    _ACTION_TIMEOUT_MS,
    _DOWNLOAD_TIMEOUT_MS,
    _DOWNLOAD_WORKER_TIMEOUT,
    _NAV_TIMEOUT_MS,
    _TRUNCATE_OUTPUT_CHARS,
    _TYPE_DELAY_MS,
    ensure_editable,
    ensure_selectable,
    logger,
)


class BrowserInteractMixin:
    def click(self, ref: str, button: str = "left", tab_index: int | None = None,
              frame: int | None = None, double_click: bool = False,
              modifiers: list[str] | None = None) -> ToolResult:
        """点击 snapshot 中指定 ref 的元素（支持双击、右键/中键、修饰键）。"""
        def _do_click(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            kwargs: dict = {"button": button, "timeout": _ACTION_TIMEOUT_MS}
            if double_click:
                kwargs["click_count"] = 2
            if modifiers:
                kwargs["modifiers"] = list(modifiers)
            loc.click(**kwargs)
            how = "Double-clicked" if double_click else "Clicked"
            mod = f" with {','.join(modifiers)}" if modifiers else ""
            return ToolResult(
                f"{how} [{ref}] ({entry['role']} \"{entry['name']}\") "
                f"[{button}]{mod}",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("click", _do_click, tab_index=tab_index)

    def fill(self, ref: str, text: str, tab_index: int | None = None,
             frame: int | None = None, submit: bool = False) -> ToolResult:
        """向 snapshot 中指定 ref 的输入框填入文本（触发一次 input 事件）。"""
        def _do_fill(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            ensure_editable(loc, entry, ref, "fill")
            loc.fill(text, timeout=_ACTION_TIMEOUT_MS)
            if submit:
                loc.press("Enter")
            suffix = " and pressed Enter" if submit else ""
            return ToolResult(
                f"Filled [{ref}] ({entry['role']} \"{entry['name']}\") with {len(text)} chars{suffix}",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("fill", _do_fill, tab_index=tab_index)

    def type(self, ref: str, text: str, tab_index: int | None = None,
             frame: int | None = None, submit: bool = False) -> ToolResult:
        """向 snapshot 中指定 ref 的元素逐键输入文本（触发按键级事件）。"""
        def _do_type(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            ensure_editable(loc, entry, ref, "type")
            # 逐键输入前先清空，保持与 fill 相同的“替换”语义
            loc.fill("", timeout=_ACTION_TIMEOUT_MS)
            loc.press_sequentially(text, delay=_TYPE_DELAY_MS)
            if submit:
                loc.press("Enter")
            suffix = " and pressed Enter" if submit else ""
            return ToolResult(
                f"Typed {len(text)} chars into [{ref}] ({entry['role']} \"{entry['name']}\"){suffix}",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("type", _do_type, tab_index=tab_index)

    def press(self, ref: str | None, key: str, tab_index: int | None = None,
              frame: int | None = None) -> ToolResult:
        """按指定键。

        Args:
            ref: snapshot 中的元素 ref；None 表示在页面全局按（page.keyboard.press）
            key: 按键名（Enter/Tab/Escape/ArrowDown/Backspace 等）
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            frame: 指定 frame 索引（见 get_frames），None 表示主 frame
        """
        def _do_press(page):
            actual_tab = self._find_tab_index(page) or 0
            if ref:
                entry = self._resolve_ref(actual_tab, ref, frame)
                base = self._resolve_frame(page, frame)
                loc = self._locator_for(base, entry)
                loc.press(key)
                return ToolResult(
                    f"Pressed '{key}' on [{ref}] ({entry['role']} \"{entry['name']}\")",
                    meta={"tab_index": actual_tab},
                )
            # Frame 无独立 keyboard API：page 级按键统一走 page.keyboard（发给当前聚焦元素）
            page.keyboard.press(key)
            return ToolResult(f"Pressed '{key}' (page level)", meta={"tab_index": actual_tab})

        return self._execute_operation("press", _do_press, tab_index=tab_index)

    def scroll(self, direction: str = "down", amount: int = 800, ref: str | None = None,
               frame: int | None = None, tab_index: int | None = None) -> ToolResult:
        """滚动页面或滚动到指定元素。

        Args:
            direction: down/up（按 amount 像素滚动）/ top/bottom（到顶/到底）/ to_element（滚动到 ref）
            amount: down/up 的滚动像素量（默认 800）
            ref: direction='to_element' 时目标元素 ref
            frame: 指定 frame 索引（见 get_frames），None 表示主 frame
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        def _do_scroll(page):
            actual_tab = self._find_tab_index(page) or 0
            if direction == "to_element":
                if not ref:
                    return ToolResult("Error: 'ref' is required for scroll direction='to_element'", error=True)
                entry = self._resolve_ref(actual_tab, ref, frame)
                base = self._resolve_frame(page, frame)
                loc = self._locator_for(base, entry)
                loc.scroll_into_view_if_needed(timeout=_ACTION_TIMEOUT_MS)
                return ToolResult(
                    f"Scrolled [{ref}] ({entry['role']} \"{entry['name']}\") into view",
                    meta={"tab_index": actual_tab},
                )
            delta = {"up": -amount, "down": amount}.get(direction)
            if delta is not None:
                base = self._resolve_frame(page, frame)
                base.evaluate(f"window.scrollBy(0, {delta})")
                return ToolResult(f"Scrolled {direction} by {amount}px", meta={"tab_index": actual_tab})
            if direction == "top":
                base = self._resolve_frame(page, frame)
                base.evaluate("window.scrollTo(0, 0)")
                return ToolResult("Scrolled to top", meta={"tab_index": actual_tab})
            if direction == "bottom":
                base = self._resolve_frame(page, frame)
                base.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                return ToolResult("Scrolled to bottom", meta={"tab_index": actual_tab})
            return ToolResult(
                f"Error: unknown direction '{direction}' (use down/up/top/bottom/to_element)", error=True
            )

        return self._execute_operation("scroll", _do_scroll, tab_index=tab_index)

    def hover(self, ref: str, frame: int | None = None, tab_index: int | None = None) -> ToolResult:
        """悬停到 snapshot 中指定 ref 的元素。"""
        def _do_hover(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            loc.hover(timeout=_ACTION_TIMEOUT_MS)
            return ToolResult(
                f"Hovered [{ref}] ({entry['role']} \"{entry['name']}\")",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("hover", _do_hover, tab_index=tab_index)

    def drag(self, ref: str, target_ref: str, frame: int | None = None,
             tab_index: int | None = None) -> ToolResult:
        """把 snapshot 中 ref 元素拖拽到 target_ref 元素上。"""
        def _do_drag(page):
            actual_tab = self._find_tab_index(page) or 0
            base = self._resolve_frame(page, frame)
            src = self._resolve_ref(actual_tab, ref, frame)
            dst = self._resolve_ref(actual_tab, target_ref, frame)
            src_loc = self._locator_for(base, src)
            dst_loc = self._locator_for(base, dst)
            src_loc.drag_to(dst_loc, timeout=_ACTION_TIMEOUT_MS)
            try:
                draggable = src_loc.get_attribute("draggable")
            except Exception:
                draggable = None
            if draggable not in (True, "true", "True"):
                return ToolResult(
                    f"Dragged [{ref}] ({src['role']} \"{src['name']}\") onto "
                    f"[{target_ref}], but the source has no draggable=true attribute; "
                    "the drag may not have changed the page.",
                    meta={"tab_index": actual_tab},
                )
            return ToolResult(
                f"Dragged [{ref}] ({src['role']} \"{src['name']}\") onto [{target_ref}]",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("drag", _do_drag, tab_index=tab_index)

    def upload(self, ref: str | None = None, paths: list[str] | str | None = None,
               frame: int | None = None, tab_index: int | None = None) -> ToolResult:
        """向文件输入框上传文件，或响应已打开的 file chooser（paths 省略=取消）。"""
        if isinstance(paths, str):
            files = [paths]
        else:
            files = list(paths) if paths else []

        def _do_upload(page):
            actual_tab = self._find_tab_index(page) or 0
            if ref:
                entry = self._resolve_ref(actual_tab, ref, frame)
                base = self._resolve_frame(page, frame)
                loc = self._locator_for(base, entry)
                loc.set_input_files(files, timeout=_ACTION_TIMEOUT_MS)
                if not files:
                    return ToolResult(
                        f"Cleared files on [{ref}] ({entry['role']} \"{entry['name']}\")",
                        meta={"tab_index": actual_tab},
                    )
                # CDP 的 DOM.setInputFiles 不校验 input 类型：对 input[type=text]
                # 等非 file 控件静默 no-op，Playwright 却按成功返回。必须回读确认。
                # 目标可以是 <label>（Playwright 会 retarget 到关联 input），
                # 所以取 el.control 回落；导航/自动提交导致元素脱离时不阻断。
                try:
                    attached = loc.evaluate(
                        "el => (el.control ?? el).files?.length ?? 0",
                        timeout=_ACTION_TIMEOUT_MS,
                    )
                except Exception:  # noqa: BLE001
                    attached = None
                if attached == 0:
                    return ToolResult(
                        f"Error: [{ref}] ({entry['role']} \"{entry['name']}\") did not "
                        "accept the file (no files attached). Target must be an "
                        "<input type=\"file\"> element.",
                        error=True,
                    )
                return ToolResult(
                    f"Uploaded {len(files)} file(s) to [{ref}] ({entry['role']} "
                    f"\"{entry['name']}\"): "
                    + ", ".join(os.path.normpath(p) for p in files),
                    meta={"tab_index": actual_tab, "files": files},
                )
            choosers = self._file_choosers.get(actual_tab) or []
            if not choosers:
                return ToolResult(
                    "Error: no file chooser is open. Click the upload button first, "
                    "or pass target to set files on a file input directly.",
                    error=True,
                )
            chooser = choosers.pop()
            chooser.set_files(files)
            if not files:
                return ToolResult("File chooser cancelled (no files selected).",
                                  meta={"tab_index": actual_tab})
            return ToolResult(
                f"Uploaded {len(files)} file(s) to file chooser: "
                + ", ".join(os.path.normpath(p) for p in files),
                meta={"tab_index": actual_tab, "files": files},
            )

        return self._execute_operation("upload", _do_upload, tab_index=tab_index)

    def drop(self, ref: str, paths: list[str] | None = None,
             data: dict | None = None, frame: int | None = None,
             tab_index: int | None = None) -> ToolResult:
        """把文件或 MIME 数据拖放到元素上（模拟从页面外拖入）。"""
        files = [str(p) for p in (paths or [])]
        items = {str(k): str(v) for k, v in (data or {}).items()}
        if not files and not items:
            return ToolResult("Error: drop requires 'paths' or 'data'", error=True)

        def _do_drop(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            payload: dict = {}
            if files:
                payload["files"] = files
            if items:
                payload["data"] = items
            loc.drop(payload, timeout=_ACTION_TIMEOUT_MS)
            return ToolResult(
                f"Dropped {len(files)} file(s) and {len(items)} data item(s) "
                f"onto [{ref}] ({entry['role']} \"{entry['name']}\")",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("drop", _do_drop, tab_index=tab_index)

    def select_option(self, ref: str, value: str | list[str] | None = None,
                      label: str | None = None, frame: int | None = None,
                      tab_index: int | None = None) -> ToolResult:
        """选择原生 <select> 的选项（按 value 或可见 label）。"""
        def _do_select(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            ensure_selectable(loc, ref, "select_option")
            kwargs = {"timeout": _ACTION_TIMEOUT_MS}
            if label is not None:
                kwargs["label"] = label
            else:
                kwargs["value"] = value
            loc.select_option(**kwargs)
            target = f"label={label!r}" if label is not None else f"value={value!r}"
            return ToolResult(
                f"Selected [{ref}] ({entry['role']} \"{entry['name']}\") {target}",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("select_option", _do_select, tab_index=tab_index)

    def fill_form(self, fields: list[dict], frame: int | None = None,
                  tab_index: int | None = None) -> ToolResult:
        """批量填充表单：fields=[{ref, type?, value?, checked?}, ...]。

        兼容旧 ``{ref, value}``；MCP 风格字段 type=textbox/checkbox/radio/
        combobox/slider，checkbox/radio 用 checked，其余用 value。
        """
        def _do_fill_form(page):
            actual_tab = self._find_tab_index(page) or 0
            base = self._resolve_frame(page, frame)
            results = []
            planned = []
            # 先全部解析/校验再落笔：后面的字段非法时，前面的字段不会被改掉。
            for field in fields or []:
                if not isinstance(field, dict):
                    results.append("  [?:]: skipped (field must be an object)")
                    continue
                ref = field.get("ref")
                ftype = str(field.get("type") or "").lower()
                has_checked = "checked" in field and field.get("checked") is not None
                value = field.get("value")
                if not ref or (value is None and not has_checked):
                    results.append(f"  [{ref}]: skipped (missing ref/value)")
                    continue
                try:
                    entry = self._resolve_ref(actual_tab, ref, frame)
                    loc = self._locator_for(base, entry)
                    if ftype in ("checkbox", "radio") or (
                            has_checked and value is None):
                        if ftype in ("checkbox", "radio"):
                            if has_checked:
                                mode = "check"
                            else:
                                mode = "check" if value is not None else "skip"
                        else:
                            mode = "check"
                    elif ftype == "combobox":
                        mode = "combobox"
                    elif ftype == "slider":
                        mode = "slider"
                    else:
                        ensure_editable(loc, entry, ref, "fill_form")
                        mode = "fill"
                except Exception as e:  # noqa: BLE001
                    return ToolResult(
                        f"Fill form aborted before writing: [{ref}] {e}\n"
                        f"Fields filled: none",
                        error=True,
                    )
                if mode == "skip":
                    results.append(f"  [{ref}]: skipped (missing checked/value)")
                    continue
                planned.append((ref, value, field.get("checked"), mode, entry, loc))
            filled: list[str] = []
            for ref, value, checked, mode, entry, loc in planned:
                try:
                    if mode == "check":
                        want = bool(checked) if checked is not None else bool(value)
                        if want:
                            loc.check(timeout=_ACTION_TIMEOUT_MS)
                        else:
                            loc.uncheck(timeout=_ACTION_TIMEOUT_MS)
                        desc = f"checked={want}"
                    elif mode == "combobox":
                        try:
                            loc.select_option(value=str(value), timeout=_ACTION_TIMEOUT_MS)
                            desc = f"selected {value!r}"
                        except Exception:  # noqa: BLE001 —— 非原生 select 退回文本填充
                            loc.fill(str(value), timeout=_ACTION_TIMEOUT_MS)
                            desc = f"filled {len(str(value))} chars"
                    elif mode == "slider":
                        loc.evaluate(
                            """(el, v) => {
                                el.value = String(v);
                                el.dispatchEvent(new Event('input', {bubbles: true}));
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                            }""",
                            value,
                        )
                        desc = f"set slider value {value!r}"
                    else:
                        loc.fill(str(value), timeout=_ACTION_TIMEOUT_MS)
                        desc = f"filled {len(str(value))} chars"
                except Exception as e:  # noqa: BLE001
                    done = ", ".join(filled) if filled else "none"
                    return ToolResult(
                        f"Fill form failed at [{ref}]: {e}\n"
                        f"Fields filled before failure: {done}",
                        error=True,
                    )
                filled.append(f"[{ref}]")
                results.append(
                    f"  [{ref}] ({entry['role']} \"{entry['name']}\") {desc}"
                )
            return ToolResult(
                f"Fill form ({len(fields or [])} fields):\n" + "\n".join(results),
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("fill_form", _do_fill_form, tab_index=tab_index)

    def extract(self, selector: str, attribute: str = "text", limit: int = 50,
                frame: int | None = None, tab_index: int | None = None) -> ToolResult:
        """按 CSS 选择器批量提取元素文本或属性值。"""
        def _do_extract(page):
            base = self._resolve_frame(page, frame)
            js = (
                "({sel, attr, limit}) => Array.from(document.querySelectorAll(sel))"
                ".slice(0, limit)"
                ".map(el => attr === 'text' ? (el.textContent || '').trim() "
                ": (el.getAttribute(attr) ?? el[attr] ?? ''))"
            )
            try:
                # evaluate 只接受 1 个 arg，多个参数必须打包成一个对象
                data = base.evaluate(js, {"sel": selector, "attr": attribute, "limit": limit})
            except Exception as e:
                return ToolResult(f"Error: extract failed — {e}", error=True)
            if not data:
                return ToolResult(f"No elements match selector '{selector}'")
            lines = [f"{i + 1}. {str(v)}" for i, v in enumerate(data)]
            return ToolResult(
                f"Extracted {len(data)} element(s) via '{selector}' (attr={attribute}):\n"
                + "\n".join(lines)
            )

        return self._execute_operation("extract", _do_extract, tab_index=tab_index)

    def extract_table(self, index: int = 0, frame: int | None = None,
                      tab_index: int | None = None) -> ToolResult:
        """把页面第 index 个 <table> 转为 markdown 表格。"""
        def _do_extract_table(page):
            base = self._resolve_frame(page, frame)
            try:
                rows = base.evaluate(
                    "(i) => { const table = document.querySelectorAll('table')[i];"
                    " if (!table) return []; return Array.from(table.rows)"
                    ".map(r => Array.from(r.cells).map(c => (c.textContent || '').trim())); }",
                    index,
                )
            except Exception as e:
                return ToolResult(f"Error: extract_table failed — {e}", error=True)
            if not rows:
                return ToolResult(f"No <table> elements found (or table {index} is empty)")
            if not rows[0]:
                return ToolResult(f"Table {index} has no cells")

            def _fmt_row(cells):
                return "| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |"

            header = _fmt_row(rows[0])
            sep = "| " + " | ".join("---" for _ in rows[0]) + " |"
            body_lines = [_fmt_row(r) for r in rows[1:]]
            out = "\n".join([header, sep] + body_lines)
            if len(out) > _TRUNCATE_OUTPUT_CHARS:
                out = out[:_TRUNCATE_OUTPUT_CHARS] + "\n... (truncated)"
            return ToolResult(f"Table {index} ({len(rows) - 1} data rows):\n{out}")

        return self._execute_operation("extract_table", _do_extract_table, tab_index=tab_index)

    @staticmethod
    def _short_error(exc: Exception) -> str:
        """Playwright 异常常带多行 Call log；回执只保留首行。"""
        text = str(exc).strip()
        return text.splitlines()[0][:300] if text else type(exc).__name__

    def download(self, ref: str | None = None, url: str | None = None, save_path: str | None = None,
                 save_dir: str | None = None, tab_index: int | None = None,
                 timeout_ms: int | None = None) -> ToolResult:
        """下载文件：点击 ref 触发，或直接导航到下载 URL。

        Args:
            ref: 触发下载的元素 ref（点击后等待下载）
            url: 直接导航到的下载 URL（与 ref 二选一）
            save_path: 保存路径（绝对路径，由工具层解析）；缺省用 suggested_filename
            save_dir: 未给 save_path 时的保存目录（工具层默认工作区 downloads/）
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            timeout_ms: 等待下载事件的超时（ms）；None 用默认 15s
        """
        effective_timeout_ms = _DOWNLOAD_TIMEOUT_MS
        if timeout_ms is not None:
            try:
                parsed = int(timeout_ms)
            except (TypeError, ValueError):
                parsed = 0
            if parsed > 0:
                effective_timeout_ms = parsed

        def _do_download(page):
            actual_tab = self._find_tab_index(page) or 0
            if not url and not ref:
                return ToolResult("Error: download requires 'ref' (trigger) or 'url'", error=True)
            before_url = page.url
            try:
                with page.expect_download(timeout=effective_timeout_ms) as dl_info:
                    if url:
                        try:
                            page.goto(url, wait_until="commit", timeout=_NAV_TIMEOUT_MS)
                        except Exception as exc:  # noqa: BLE001
                            # 直接指向下载资源时 goto 会抛 "Download is starting"；
                            # 下载事件已被 expect_download 接住，不应把它当失败。
                            if "Download is starting" not in str(exc):
                                raise
                    else:
                        entry = self._resolve_ref(actual_tab, ref)
                        loc = self._locator_for(page, entry)
                        loc.click(timeout=_ACTION_TIMEOUT_MS)
            except Exception as exc:  # noqa: BLE001
                # 只有 URL 路径的「等待下载事件超时」才归因于非附件链接；
                # ref 失效/点击失败等要保持原始错误，避免误导模型。
                if not url or "timeout" not in str(exc).lower():
                    return ToolResult(
                        f"Browser download failed: {self._short_error(exc)}", error=True
                    )
                # URL 不是 Content-Disposition: attachment 时不会触发 download 事件，
                # goto 已经把页面导航走；恢复原页面并给出可读提示。
                if page.url != before_url:
                    try:
                        page.goto(before_url, wait_until="commit", timeout=5000)
                    except Exception:
                        pass
                return ToolResult(
                    "Browser download failed: 该 URL 没有触发下载事件（通常不是 "
                    "Content-Disposition: attachment 链接）。请用 navigate 查看，"
                    "或用 bash/curl 下载；当前标签页已恢复到调用前的 URL。"
                    f" 原始错误: {self._short_error(exc)}",
                    error=True,
                )
            download = dl_info.value
            suggested = download.suggested_filename
            if save_path:
                abs_path = save_path if os.path.isabs(save_path) else os.path.join(self._project_root, save_path)
            elif save_dir:
                os.makedirs(save_dir, exist_ok=True)
                abs_path = os.path.join(save_dir, suggested)
            else:
                abs_path = os.path.join(self._project_root, suggested)
            # 下载可能被浏览器/服务端取消；failure() 会等下载结束并返回原因，
            # 先查一次，避免把「下载失败」误报成 save_as 的 ENOENT。
            try:
                failure = download.failure()
            except Exception:  # noqa: BLE001 —— 连接异常时仍尝试落盘
                failure = None
            if failure:
                return ToolResult(
                    f"Browser download failed before saving: {failure}\n"
                    "The file was not saved; check the URL/server and retry.",
                    error=True,
                )
            try:
                os.makedirs(os.path.dirname(os.path.abspath(abs_path)), exist_ok=True)
                download.save_as(abs_path)
            except Exception as exc:  # noqa: BLE001 —— 附上下载失败原因，便于定位
                artifact = ""
                try:
                    path_value = download.path()
                    if isinstance(path_value, str):
                        artifact = path_value
                except Exception:  # noqa: BLE001
                    artifact = ""
                detail = ""
                if artifact:
                    try:
                        detail = (f"\nDownload artifact: {artifact} "
                                  f"(exists={os.path.exists(artifact)})")
                    except OSError:
                        detail = f"\nDownload artifact: {artifact}"
                logger.warning(
                    "[BrowserService] download save_as failed: %s artifact=%r exists=%s",
                    self._short_error(exc), artifact,
                    os.path.exists(artifact) if artifact else None,
                )
                return ToolResult(
                    f"Browser download failed while saving: {self._short_error(exc)}\n"
                    f"Failure reason: {failure or 'none reported'}.{detail} "
                    "The downloaded temp file was missing when saving; retry the download.",
                    error=True,
                )
            return ToolResult(
                f"Downloaded '{suggested}' -> {abs_path} (tab {actual_tab})",
                meta={"tab_index": actual_tab, "file": abs_path, "filename": suggested},
            )

        return self._execute_operation(
            "download", _do_download, tab_index=tab_index,
            timeout=max(_DOWNLOAD_WORKER_TIMEOUT, effective_timeout_ms / 1000 + 20))

    def new_tab(self, isolated_context: str | None = None) -> ToolResult:
        """新建空白 tab；isolated_context 非空且非 default 时在隔离 context 中新建。"""
        name = (isolated_context or "").strip()
        if name and name != "default":
            return self.context_new_page(name)

        def _do_new():
            idx = self._open_new_page()
            page = self._get_page(idx)
            url = page.url if page is not None else "about:blank"
            return ToolResult(
                f"Opened new tab {idx}\nURL: {url}",
                meta={"tab_index": idx},
            )

        try:
            return self._run_in_worker(_do_new)
        except Exception as e:
            return ToolResult(f"Browser new_tab failed with worker error: {e}", error=True)

    def switch_tab(self, tab_index: int) -> ToolResult:
        """切换到指定 tab 并设为活跃。

        Args:
            tab_index: 要切换到的 tab 编号

        Returns:
            ToolResult 包含切换结果和当前 URL
        """
        def _do_switch():
            page = self._get_page(tab_index)
            if not page:
                return ToolResult(f"Tab {tab_index} not found", error=True)
            # 显式切到辅助 tab 视为接管：恢复为会话页
            self._read_session().aux_tabs.discard(tab_index)
            self._touch_page(tab_index, page)
            url = page.url
            title = page.title() if not page.is_closed() else "(closed)"
            return ToolResult(
                f"Switched to tab {tab_index}\n"
                f"URL: {url}\n"
                f"Title: {title}"
            )

        try:
            return self._run_in_worker(_do_switch)
        except Exception as e:
            return ToolResult(f"Browser switch_tab failed with worker error: {e}", error=True)

    def list_tabs(self) -> ToolResult:
        """列出所有打开的 tab。

        Returns:
            ToolResult 包含每个 tab 的信息（index, url, title, active）
        """
        def _do_list():
            # 站点自身关闭的页面不会经过 close_tab；列表示前先清理墓碑。
            for idx in list(self._page_pool):
                entry = self._page_pool.get(idx)
                if entry and entry[0].is_closed():
                    self._close_page_internal(idx, entry[0])
            if not self._page_pool:
                return ToolResult("No tabs open")
            active_tab = self._session_tab()
            lines = []
            for idx, (page, ts) in sorted(self._page_pool.items()):
                active = " [ACTIVE]" if idx == active_tab else ""
                try:
                    if page.is_closed():
                        status = "closed"
                        url = "(closed)"
                        title = ""
                    else:
                        status = "open"
                        url = page.url
                        title = page.title()
                except Exception:
                    status = "error"
                    url = "(error)"
                    title = ""
                idle_seconds = int(time.time() - ts)
                lines.append(
                    f"  tab {idx}: {status}, idle={idle_seconds}s{active}\n"
                    f"    URL: {url}\n"
                    f"    Title: {title}"
                )
            return ToolResult(f"Tabs ({len(self._page_pool)}):\n\n" + "\n".join(lines))

        try:
            return self._run_in_worker(_do_list)
        except Exception as e:
            return ToolResult(f"Browser list_tabs failed with worker error: {e}", error=True)

    def close_tab(self, tab_index: int | None = None) -> ToolResult:
        """关闭指定 tab；未指定时关闭本会话当前使用的 tab。

        Args:
            tab_index: 要关闭的 tab 编号；None = 本会话当前使用的 tab

        Returns:
            ToolResult 包含关闭结果
        """
        def _do_close():
            idx = tab_index if tab_index is not None else self._session_tab()
            if idx is None:
                return ToolResult("No active tab to close", error=True)
            entry = self._page_pool.get(idx)
            if not entry:
                return ToolResult(f"Tab {idx} not found", error=True)
            page, _ = entry
            url = page.url if not page.is_closed() else "(already closed)"
            self._close_page_internal(idx, page)
            return ToolResult(f"Closed tab {idx}\nURL: {url}")

        try:
            return self._run_in_worker(_do_close)
        except Exception as e:
            return ToolResult(f"Browser close_tab failed with worker error: {e}", error=True)
