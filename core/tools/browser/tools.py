"""浏览器工具集：MCP 同名优先，一动作一工具，共享 BrowserActionTool 分发器。

工具分两类：
- MCP 同名工具（23 个）：参数拼写严格对齐 MCP（camelCase），tab_index 等 cili
  扩展参数保持 snake_case。
- cili 扩展工具（4 个）：browser_observe / browser_extract / browser_scroll /
  browser_debug，把 MCP 没有的观察过滤与测试调试能力按能力合并。
"""

from __future__ import annotations

import re

from core.tools.browser.base import (
    FRAME,
    TAB,
    TARGET,
    BrowserActionTool,
    schema,
)
from core.tools.result import ToolResult

ELEMENT = {
    "type": "string",
    "description": "Human-readable element description (optional context).",
}


def _parse_find_regex(regex: str) -> tuple[str, bool]:
    """解析 MCP 风格 /pattern/flags；无斜杠包裹时按大小写敏感处理。"""
    m = re.match(r"^/(.*)/([a-z]*)$", regex, re.DOTALL)
    if m:
        return m.group(1), "i" in m.group(2)
    return regex, False


class BrowserNavigateTool(BrowserActionTool):
    name = "browser_navigate"
    action = "navigate"
    description = (
        "Navigate to a URL. Opens a new tab unless tab_index is given; returns the "
        "page title and text content."
    )
    parameters = schema({
        "url": {"type": "string", "description": "The URL to navigate to."},
        "wait_until": {
            "type": "string",
            "enum": ["load", "domcontentloaded", "networkidle", "commit"],
            "description": "Navigation wait condition (default: load).",
        },
        "timeout_ms": {"type": "integer", "description": "Navigation timeout in ms."},
        "tab_index": TAB,
    }, ("url",))

    def execute(self, url: str, wait_until: str | None = None,
                timeout_ms: int | None = None, tab_index: int | None = None):
        kwargs: dict = {"url": url, "tab_index": tab_index}
        if wait_until:
            kwargs["wait_until"] = wait_until
        if timeout_ms is not None:
            kwargs["timeout_ms"] = timeout_ms
        return self._run(**kwargs)


class BrowserNavigateBackTool(BrowserActionTool):
    name = "browser_navigate_back"
    action = "go_back"
    description = "Go back to the previous page in the history."
    parameters = schema({"tab_index": TAB})

    def execute(self, tab_index: int | None = None):
        return self._run(tab_index=tab_index)


class BrowserSnapshotTool(BrowserActionTool):
    name = "browser_snapshot"
    action = "snapshot"
    description = (
        "Capture the accessibility snapshot of the current page or a target element "
        "(better than a screenshot for locating elements). Returns elements annotated "
        "with refs like 'e12' (iframe: 'f1e2'); refs stay valid until the page navigates."
    )
    parameters = schema({
        "target": TARGET,
        "filename": {"type": "string",
                     "description": "Save the full snapshot to this workspace path."},
        "depth": {"type": "integer", "description": "Limit tree depth (1–20)."},
        "boxes": {"type": "boolean", "description": "Include element bounding boxes."},
        "tab_index": TAB,
        "frame": FRAME,
    })

    def execute(self, target: str | None = None, filename: str | None = None,
                depth: int | None = None, boxes: bool = False,
                tab_index: int | None = None, frame: int | None = None):
        return self._run(target=target, save_path=filename, depth=depth,
                         boxes=boxes, tab_index=tab_index, frame=frame)


class BrowserFindTool(BrowserActionTool):
    name = "browser_find"
    action = "find"
    description = (
        "Search the accessibility snapshot of the current page for text or a regular "
        "expression. Returns matching snapshot nodes with surrounding context and "
        "refs. Provide exactly one of text or regex."
    )
    parameters = schema({
        "text": {"type": "string",
                 "description": "Plain text to search for (case-insensitive substring)."},
        "regex": {"type": "string",
                  "description": "Regular expression (case-sensitive; wrap in /.../i "
                                 "for flags), e.g. '/error/i'."},
        "maxResults": {"type": "integer",
                       "description": "Maximum number of matching items to return."},
        "filename": {"type": "string",
                     "description": "Save results to this workspace file instead of returning them."},
        "tab_index": TAB,
        "frame": FRAME,
    })

    def execute(self, text: str | None = None, regex: str | None = None,
                maxResults: int | None = None, filename: str | None = None,
                tab_index: int | None = None, frame: int | None = None):
        if (text is None) == (regex is None):
            return ToolResult(
                "Error: provide exactly one of 'text' or 'regex'.", error=True)
        if text is not None:
            pattern = re.escape(str(text))
            ignore_case = True
        else:
            pattern, ignore_case = _parse_find_regex(str(regex))
        return self._run(pattern=pattern, ignore_case=ignore_case,
                         max_results=maxResults, save_path=filename,
                         tab_index=tab_index, frame=frame)


class BrowserClickTool(BrowserActionTool):
    name = "browser_click"
    action = "click"
    description = "Click an element by snapshot ref or selector."
    parameters = schema({
        "target": TARGET,
        "element": ELEMENT,
        "doubleClick": {"type": "boolean",
                        "description": "Perform a double click instead of a single click."},
        "button": {"type": "string", "enum": ["left", "right", "middle"],
                   "description": "Button to click (default: left)."},
        "modifiers": {"type": "array", "items": {"type": "string"},
                      "description": "Modifier keys to hold (Alt, Control, Meta, Shift)."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("target",))

    def execute(self, target: str, element: str | None = None,
                doubleClick: bool = False, button: str = "left",
                modifiers: list[str] | None = None,
                tab_index: int | None = None, frame: int | None = None):
        return self._run(ref=target, button=button or "left",
                         double_click=bool(doubleClick), modifiers=modifiers,
                         tab_index=tab_index, frame=frame)


class BrowserTypeTool(BrowserActionTool):
    name = "browser_type"
    action = "fill"
    description = (
        "Type text into an editable element. By default fills the whole text at once; "
        "set slowly=true to send key events one by one; set submit=true to press "
        "Enter afterwards."
    )
    parameters = schema({
        "target": TARGET,
        "text": {"type": "string", "description": "Text to type into the element."},
        "submit": {"type": "boolean",
                   "description": "Whether to submit entered text (press Enter after)."},
        "slowly": {"type": "boolean",
                   "description": "Whether to type one character at a time."},
        "element": ELEMENT,
        "tab_index": TAB,
        "frame": FRAME,
    }, ("target", "text"))

    def execute(self, target: str, text: str, submit: bool = False,
                slowly: bool = False, element: str | None = None,
                tab_index: int | None = None, frame: int | None = None):
        action = "type" if slowly else "fill"
        return self._actions.execute(
            action=action, ref=target, text=text, submit=bool(submit),
            tab_index=tab_index, frame=frame,
        )


class BrowserFillFormTool(BrowserActionTool):
    name = "browser_fill_form"
    action = "fill_form"
    description = (
        "Fill multiple form fields in one call. fields=[{ref, type?, value?, checked?}]; "
        "type=textbox|checkbox|radio|combobox|slider; checkbox/radio use checked, "
        "others use value."
    )
    parameters = schema({
        "fields": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "type": {"type": "string",
                             "enum": ["textbox", "checkbox", "radio", "combobox", "slider"]},
                    "ref": {"type": "string"},
                    "value": {"type": "string"},
                    "checked": {"type": "boolean"},
                },
                "required": ["ref"],
            },
            "description": "Fields to fill in.",
        },
        "tab_index": TAB,
        "frame": FRAME,
    }, ("fields",))

    def execute(self, fields: list[dict], tab_index: int | None = None,
                frame: int | None = None):
        return self._run(fields=fields, tab_index=tab_index, frame=frame)


class BrowserSelectOptionTool(BrowserActionTool):
    name = "browser_select_option"
    action = "select_option"
    description = "Select an option in a <select> or combobox by value(s) or visible label."
    parameters = schema({
        "target": TARGET,
        "values": {"type": "array", "items": {"type": "string"},
                   "description": "Array of values to select in the dropdown."},
        "element": ELEMENT,
        "value": {"type": "string", "description": "Single option value (convenience)."},
        "label": {"type": "string", "description": "Visible option label."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("target",))

    def execute(self, target: str, values: list[str] | None = None,
                element: str | None = None, value: str | None = None,
                label: str | None = None, tab_index: int | None = None,
                frame: int | None = None):
        if not values and value is None and label is None:
            return ToolResult(
                "Error: select_option requires 'values' (or 'value'/'label')",
                error=True,
            )
        return self._actions.execute(
            action="select_option", ref=target,
            value=values if values else value,
            label=label, tab_index=tab_index, frame=frame,
        )


class BrowserHoverTool(BrowserActionTool):
    name = "browser_hover"
    action = "hover"
    description = "Hover over an element on the page."
    parameters = schema({
        "target": TARGET,
        "element": ELEMENT,
        "tab_index": TAB,
        "frame": FRAME,
    }, ("target",))

    def execute(self, target: str, element: str | None = None,
                tab_index: int | None = None, frame: int | None = None):
        return self._run(ref=target, tab_index=tab_index, frame=frame)


class BrowserDragTool(BrowserActionTool):
    name = "browser_drag"
    action = "drag"
    description = "Perform drag and drop between two elements."
    parameters = schema({
        "startTarget": TARGET,
        "endTarget": TARGET,
        "startElement": ELEMENT,
        "endElement": ELEMENT,
        "tab_index": TAB,
        "frame": FRAME,
    }, ("startTarget", "endTarget"))

    def execute(self, startTarget: str, endTarget: str,
                startElement: str | None = None, endElement: str | None = None,
                tab_index: int | None = None, frame: int | None = None):
        return self._run(ref=startTarget, target_ref=endTarget,
                         tab_index=tab_index, frame=frame)


class BrowserPressKeyTool(BrowserActionTool):
    name = "browser_press_key"
    action = "press"
    description = (
        "Press a key on the keyboard (Enter/Tab/Escape/ArrowDown/...). With target, "
        "press on that element; without, press page-wide."
    )
    parameters = schema({
        "key": {"type": "string",
                "description": "Name of the key to press or a character, e.g. ArrowLeft or a."},
        "target": {"type": "string", "description": "Optional element ref/selector."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("key",))

    def execute(self, key: str, target: str | None = None,
                tab_index: int | None = None, frame: int | None = None):
        return self._run(ref=target, key=key, tab_index=tab_index, frame=frame)


class BrowserEvaluateTool(BrowserActionTool):
    name = "browser_evaluate"
    action = "execute"
    description = (
        "Evaluate a JavaScript expression or function on the page or a target element "
        "(not in the server process). With target, the function receives the element: "
        "(el) => .... format: json|string|default; filename saves the result to a "
        "workspace file."
    )
    parameters = schema({
        "function": {"type": "string",
                     "description": "() => { /* code */ } or (element) => ... when target is provided."},
        "target": TARGET,
        "element": ELEMENT,
        "filename": {"type": "string",
                     "description": "Save the result to this workspace file instead of returning it."},
        "format": {"type": "string", "enum": ["json", "string", "default"],
                   "description": "Result format: json uses JSON.stringify, string uses "
                                  "String, default uses JSON for JSON-compatible values."},
        "tab_index": TAB,
    }, ("function",))

    def execute(self, function: str, target: str | None = None,
                element: str | None = None, filename: str | None = None,
                format: str | None = None, tab_index: int | None = None):
        return self._run(script=function, target=target, save_path=filename,
                         fmt=format, tab_index=tab_index)


class BrowserTakeScreenshotTool(BrowserActionTool):
    name = "browser_take_screenshot"
    action = "screenshot"
    description = (
        "Take a screenshot of the current page or a target element. Use browser_snapshot "
        "for actions by default. Returns the image and the saved file path."
    )
    parameters = schema({
        "target": TARGET,
        "element": ELEMENT,
        "type": {"type": "string", "enum": ["png", "jpeg", "webp"],
                 "description": "Image format; inferred from filename, otherwise png."},
        "filename": {"type": "string",
                     "description": "Save path (relative paths resolve against the workspace root)."},
        "fullPage": {"type": "boolean",
                     "description": "Take a full-page screenshot instead of the viewport "
                                    "(default: false; not for element screenshots)."},
        "scale": {"type": "string", "enum": ["css", "device"],
                  "description": "Image resolution scale: css (default) or device."},
        "omitBackground": {"type": "boolean",
                           "description": "Hide the default white background (png/webp)."},
        "tab_index": TAB,
    })

    def execute(self, scale: str = "css", target: str | None = None,
                element: str | None = None, type: str | None = None,
                filename: str | None = None, fullPage: bool = False,
                omitBackground: bool = False, tab_index: int | None = None):
        return self._run(target=target, image_type=type, screenshot_path=filename,
                         full_page=bool(fullPage), scale=scale or "css",
                         omit_background=bool(omitBackground), tab_index=tab_index)


class BrowserWaitForTool(BrowserActionTool):
    name = "browser_wait_for"
    action = "wait_for"
    description = (
        "Wait for text to appear, text to disappear, or a specified time to pass. "
        "When both text and textGone are provided, waits for the first one to happen. "
        "selector + timeout_ms are cili extensions."
    )
    parameters = schema({
        "time": {"type": "number",
                 "description": "Time to wait in seconds (at most 30); with text/textGone "
                                "acts as their timeout."},
        "text": {"type": "string", "description": "Text to wait for."},
        "textGone": {"type": "string", "description": "Text to wait for to disappear."},
        "selector": {"type": "string", "description": "CSS selector to wait for."},
        "timeout_ms": {"type": "integer",
                       "description": "Timeout in ms for selector/text waits (default 10000)."},
        "tab_index": TAB,
    })

    def execute(self, time: float | None = None, text: str | None = None,
                textGone: str | None = None, selector: str | None = None,
                timeout_ms: int | None = None, tab_index: int | None = None):
        if time is None and text is None and textGone is None and not selector:
            return ToolResult(
                "Error: wait_for requires time, text, textGone, or selector",
                error=True,
            )
        return self._run(selector=selector, text=text, text_gone=textGone,
                         time_s=time, timeout_ms=timeout_ms, tab_index=tab_index)


class BrowserTabsTool(BrowserActionTool):
    name = "browser_tabs"
    action = "list_tabs"
    description = "List, create, close, or select a browser tab."
    parameters = schema({
        "action": {"type": "string", "enum": ["list", "new", "close", "select"],
                   "description": "Operation to perform."},
        "index": {"type": "integer",
                  "description": "Tab index, used for close/select. If omitted for close, "
                                 "the current tab is closed."},
        "url": {"type": "string",
                "description": "URL to navigate to in the new tab, used for new."},
        "isolatedContext": {"type": "string",
                            "description": "Name of an isolated browser context for the new "
                                           "tab (used for new; tabs in the same context share "
                                           "cookies/storage)."},
        "tab_index": TAB,
    }, ("action",))

    def execute(self, action: str, index: int | None = None,
                url: str | None = None, isolatedContext: str | None = None,
                tab_index: int | None = None):
        if action == "list":
            return self._actions.execute(action="list_tabs")
        if action == "new":
            return self._actions.execute(
                action="tabs_new", url=url, isolated_context=isolatedContext,
            )
        idx = index if index is not None else tab_index
        if action == "select":
            if idx is None:
                return ToolResult(
                    "Error: index is required for tabs action=select", error=True)
            return self._actions.execute(action="switch_tab", tab_index=idx)
        if action == "close":
            return self._actions.execute(action="close_tab", tab_index=idx)
        return ToolResult(
            f"Error: unknown tabs action '{action}'. Supported: list, new, close, select.",
            error=True,
        )


class BrowserConsoleMessagesTool(BrowserActionTool):
    name = "browser_console_messages"
    action = "console"
    description = (
        "Returns console messages of the page. By default only messages since the last "
        "navigation with level info or more severe are returned."
    )
    parameters = schema({
        "level": {"type": "string", "enum": ["error", "warning", "info", "debug", "log"],
                  "description": "Level of console messages to return; each level includes "
                                 "messages of more severe levels (default: info)."},
        "all": {"type": "boolean",
                "description": "Return all console messages since the beginning of the "
                               "session, not just since the last navigation. Defaults to false."},
        "filename": {"type": "string",
                     "description": "Save console messages to this workspace file instead of "
                                    "returning them."},
        "since": {"type": "number", "description": "Only messages from the last N seconds."},
        "clear": {"type": "boolean", "description": "Clear the buffer after reading."},
        "limit": {"type": "integer", "description": "Max messages to return (default 100)."},
        "tab_index": TAB,
    })

    def execute(self, level: str | None = None, filename: str | None = None,
                since: float | None = None, clear: bool = False,
                limit: int | None = None, tab_index: int | None = None,
                **kwargs):
        include_all = bool(kwargs.get("all"))
        return self._actions.execute(
            action="console", level=level or "info", all_messages=include_all,
            save_path=filename, since=since, clear=bool(clear),
            limit=limit or 100, tab_index=tab_index,
        )


class BrowserHandleDialogTool(BrowserActionTool):
    name = "browser_handle_dialog"
    action = "handle_dialog"
    description = (
        "Handle a JavaScript dialog (alert/confirm/prompt). Dialogs are auto-dismissed "
        "and recorded by default; calling this arms the response for the next dialog on "
        "the tab (accept or dismiss, optional promptText). list=true returns recorded "
        "dialogs; clear=true clears the record."
    )
    parameters = schema({
        "accept": {"type": "boolean", "description": "Whether to accept the dialog."},
        "promptText": {"type": "string",
                       "description": "Text to enter in a prompt dialog."},
        "list": {"type": "boolean", "description": "List recorded dialogs instead of arming."},
        "clear": {"type": "boolean", "description": "List and clear recorded dialogs."},
        "tab_index": TAB,
    }, ("accept",))

    def execute(self, accept: bool, promptText: str | None = None,
                list: bool = False, clear: bool = False,
                tab_index: int | None = None):
        return self._actions.execute(
            action="handle_dialog", accept=bool(accept), prompt_text=promptText,
            list_only=bool(list), clear=bool(clear), tab_index=tab_index,
        )


class BrowserFileUploadTool(BrowserActionTool):
    name = "browser_file_upload"
    action = "upload"
    description = (
        "Upload one or multiple files. Without target, responds to the currently open "
        "file chooser (omit paths to cancel it); with target, sets files directly on "
        "that file input element."
    )
    parameters = schema({
        "paths": {"type": "array", "items": {"type": "string"},
                  "description": "Paths to the files to upload. If omitted, the file "
                                 "chooser is cancelled."},
        "target": {"type": "string",
                   "description": "Optional file input ref/selector (cili extension)."},
        "element": ELEMENT,
        "tab_index": TAB,
        "frame": FRAME,
    })

    def execute(self, paths: list[str] | None = None, target: str | None = None,
                element: str | None = None, tab_index: int | None = None,
                frame: int | None = None):
        return self._actions.execute(
            action="upload", ref=target, paths=paths,
            tab_index=tab_index, frame=frame,
        )


class BrowserResizeTool(BrowserActionTool):
    name = "browser_resize"
    action = "resize"
    description = "Resize the browser viewport."
    parameters = schema({
        "width": {"type": "integer", "description": "Width of the browser window."},
        "height": {"type": "integer", "description": "Height of the browser window."},
        "tab_index": TAB,
    }, ("width", "height"))

    def execute(self, width: int, height: int, tab_index: int | None = None):
        return self._run(width=width, height=height, tab_index=tab_index)


class BrowserEmulateMediaTool(BrowserActionTool):
    name = "browser_emulate_media"
    action = "emulate_media"
    description = (
        "Emulate CSS media features for the page, for example switch between light and "
        "dark color scheme. Omitted parameters are left unchanged; 'null' clears an override."
    )
    parameters = schema({
        "colorScheme": {"type": "string",
                        "enum": ["light", "dark", "no-preference", "null"],
                        "description": "Emulates the prefers-color-scheme media feature."},
        "reducedMotion": {"type": "string",
                          "enum": ["reduce", "no-preference", "null"],
                          "description": "Emulates the prefers-reduced-motion media feature."},
        "forcedColors": {"type": "string", "enum": ["active", "none", "null"],
                         "description": "Emulates the forced-colors media feature."},
        "contrast": {"type": "string",
                     "enum": ["more", "less", "no-preference", "custom", "null"],
                     "description": "Emulates the prefers-contrast media feature."},
        "media": {"type": "string", "enum": ["screen", "print", "null"],
                  "description": "Changes the CSS media type of the page."},
        "tab_index": TAB,
    })

    def execute(self, colorScheme: str | None = None,
                reducedMotion: str | None = None,
                forcedColors: str | None = None,
                contrast: str | None = None, media: str | None = None,
                tab_index: int | None = None):
        return self._run(color_scheme=colorScheme, reduced_motion=reducedMotion,
                         forced_colors=forcedColors, contrast=contrast,
                         media=media, tab_index=tab_index)


class BrowserDropTool(BrowserActionTool):
    name = "browser_drop"
    action = "drop"
    description = (
        "Drop files or MIME-typed data onto an element, as if dragged from outside the "
        "page. At least one of paths or data must be provided."
    )
    parameters = schema({
        "target": TARGET,
        "element": ELEMENT,
        "paths": {"type": "array", "items": {"type": "string"},
                  "description": "Paths to files to drop onto the element."},
        "data": {"type": "object", "additionalProperties": {"type": "string"},
                 "description": "Data to drop, as a map of MIME type to string value."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("target",))

    def execute(self, target: str, element: str | None = None,
                paths: list[str] | None = None, data: dict | None = None,
                tab_index: int | None = None, frame: int | None = None):
        if not paths and not data:
            return ToolResult(
                "Error: drop requires 'paths' or 'data'.", error=True)
        return self._run(ref=target, paths=paths, data=data,
                         tab_index=tab_index, frame=frame)


class BrowserCloseTool(BrowserActionTool):
    name = "browser_close"
    action = "close"
    description = "Close the browser and all open tabs."
    parameters = schema({})

    def execute(self):
        return self._run()


class BrowserRunCodeUnsafeTool(BrowserActionTool):
    name = "browser_run_code_unsafe"
    action = "run_code"
    description = (
        "Run a Playwright code snippet. Unsafe: executes arbitrary Python in the browser "
        "worker process and is RCE-equivalent. The code runs with `page`, `context`, and "
        "`browser` (Playwright Python API) in scope; an expression result or a `result` "
        "variable is returned. Example: `page.get_by_role('button', name='Submit').click(); "
        "result = page.title()`."
    )
    parameters = schema({
        "code": {"type": "string",
                 "description": "Python snippet using Playwright's sync API with `page` in scope."},
        "filename": {"type": "string",
                     "description": "Load code from this workspace file (relative paths resolve "
                                    "against the workspace root). If both code and filename are "
                                    "provided, code is ignored."},
        "tab_index": TAB,
    })

    def execute(self, code: str | None = None, filename: str | None = None,
                tab_index: int | None = None):
        if not code and not filename:
            return ToolResult(
                "Error: run_code_unsafe requires 'code' or 'filename'.", error=True)
        return self._run(code=code or "", filename=filename, tab_index=tab_index)


class BrowserObserveTool(BrowserActionTool):
    name = "browser_observe"
    action = "requests"
    description = (
        "Inspect uncaught page errors, network requests, one request's detail, or "
        "WebSocket frames. kind=network|request|pageerror|websocket. (Console messages "
        "are in browser_console_messages.) Unsupported kinds list the supported values."
    )
    parameters = schema({
        "kind": {"type": "string",
                 "enum": ["network", "request", "pageerror", "websocket"]},
        "filter": {"type": "string", "description": "URL regex for network/websocket."},
        "status": {"type": "string", "description": "Status filter: 4xx/5xx/500/200-299/failed."},
        "method": {"type": "string", "description": "HTTP method filter (GET/POST/...)."},
        "resource_type": {"type": "string",
                          "description": "document/script/xhr/fetch/image/stylesheet/..."},
        "failed_only": {"type": "boolean", "description": "Only failed requests."},
        "index": {"type": "integer", "description": "Request index for kind=request."},
        "direction": {"type": "string", "enum": ["sent", "received", "open", "close"],
                      "description": "WebSocket frame direction."},
        "since": {"type": "number", "description": "Only entries from the last N seconds."},
        "limit": {"type": "integer", "description": "Max entries (default 20/200)."},
        "details": {"type": "boolean", "description": "Include request/response headers."},
        "body": {"type": "boolean", "description": "Include captured response bodies."},
        "clear": {"type": "boolean", "description": "Clear the buffer after reading."},
        "tab_index": TAB,
    }, ("kind",))

    def execute(self, kind: str, filter: str | None = None,
                status: str | None = None, method: str | None = None,
                resource_type: str | None = None, failed_only: bool = False,
                index: int | None = None, direction: str | None = None,
                since: float | None = None, limit: int | None = None,
                details: bool = False, body: bool = False, clear: bool = False,
                tab_index: int | None = None):
        if kind == "pageerror":
            return self._actions.execute(
                action="page_errors", clear=clear, limit=limit or 20, tab_index=tab_index,
            )
        if kind == "network":
            return self._actions.execute(
                action="requests", details=details, body=body, clear=clear,
                filter_text=filter or "", status=status or "", method=method or "",
                resource_type=resource_type or "", failed_only=failed_only,
                limit=limit or 200, since=since, tab_index=tab_index,
            )
        if kind == "request":
            return self._actions.execute(
                action="request_detail",
                index=index if index is not None else -1,
                tab_index=tab_index,
            )
        if kind == "websocket":
            return self._actions.execute(
                action="websocket", clear=clear, limit=limit or 100,
                direction=direction or "", filter_text=filter or "", tab_index=tab_index,
            )
        return ToolResult(
            f"Error: unknown observe kind '{kind}'. Supported: "
            "network, request, pageerror, websocket. "
            "Use browser_console_messages for console logs.",
            error=True,
        )


class BrowserExtractTool(BrowserActionTool):
    name = "browser_extract"
    action = "extract"
    description = "Extract page text, links, selector-matched values, or a table."
    parameters = schema({
        "kind": {"type": "string", "enum": ["text", "links", "selector", "table"]},
        "selector": {"type": "string", "description": "CSS selector for kind=selector."},
        "attribute": {"type": "string", "description": "Attribute for kind=selector (default text)."},
        "limit": {"type": "integer",
                  "description": "Max elements for links/selector (default 50); max characters "
                                 "for text (default 20000)."},
        "index": {"type": "integer", "description": "Table index for kind=table (default 0)."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("kind",))

    def execute(self, kind: str, selector: str | None = None, attribute: str = "text",
                limit: int | None = None, index: int = 0, tab_index: int | None = None,
                frame: int | None = None):
        if kind == "text":
            return self._actions.execute(action="get_text", selector=selector or "",
                                         limit=limit, tab_index=tab_index)
        if kind == "links":
            return self._actions.execute(
                action="get_links", limit=50 if limit is None else limit,
                tab_index=tab_index)
        if kind == "selector":
            if not selector:
                return ToolResult("Error: selector is required for kind=selector", error=True)
            return self._actions.execute(
                action="extract", selector=selector, attribute=attribute,
                limit=50 if limit is None else limit,
                tab_index=tab_index, frame=frame)
        if kind == "table":
            return self._actions.execute(action="extract_table", index=index,
                                         tab_index=tab_index, frame=frame)
        return ToolResult(f"Error: unknown extract kind '{kind}'", error=True)


class BrowserScrollTool(BrowserActionTool):
    name = "browser_scroll"
    action = "scroll"
    description = "Scroll the page or scroll an element into view."
    parameters = schema({
        "direction": {"type": "string",
                      "enum": ["down", "up", "top", "bottom", "to_element"]},
        "amount": {"type": "integer", "description": "Pixels for down/up (default 800)."},
        "target": {"type": "string", "description": "Element for direction=to_element."},
        "tab_index": TAB,
        "frame": FRAME,
    })

    def execute(self, direction: str = "down", amount: int = 800,
                target: str | None = None, tab_index: int | None = None,
                frame: int | None = None):
        return self._run(direction=direction, amount=amount, ref=target,
                         tab_index=tab_index, frame=frame)


class BrowserDebugTool(BrowserActionTool):
    name = "browser_debug"
    action = "debug"
    description = (
        "cili testing/debugging actions: forward/reload, storage (sub_action=get/set/remove/"
        "clear, kind=cookie/local/session; clearing cookies on the default context needs "
        "confirm=true), api (replay a request with the browser's "
        "cookies), route (sub_action=mock/abort/delay/unroute/offline/online), network_state "
        "(state=offline/online), verify (checks=[{kind,target,expected,match?}]), evidence "
        "(sub_action=start/stop), context (sub_action=new/list/close/export/import; export "
        "accepts name to pick an isolated context), "
        "download (target or url), pdf (filename), reset (force). Use 'sub_action' for "
        "storage/route/evidence/context."
    )
    parameters = schema({
        "action": {
            "type": "string",
            "enum": ["forward", "reload", "storage", "api", "route", "network_state",
                     "verify", "evidence", "context", "download", "pdf", "reset"],
            "description": "Debug action to run.",
        },
        "sub_action": {
            "type": "string",
            "description": "Sub-action for storage (get/set/remove/clear), route "
                           "(mock/abort/delay/unroute/offline/online), evidence (start/stop), or "
                           "context (new/list/close/export/import).",
        },
        "tab_index": TAB,
        "kind": {"type": "string", "enum": ["cookie", "local", "session"],
                 "description": "Storage kind for action=storage (default cookie)."},
        "url": {"type": "string", "description": "URL for action=api or download."},
        "cookie": {"type": "object", "description": "Cookie object for storage cookie set/remove."},
        "key": {"type": "string", "description": "Storage key or cookie name."},
        "value": {"type": "string", "description": "Storage value."},
        "method": {"type": "string", "description": "HTTP method for action=api (default GET)."},
        "headers": {"type": "object", "description": "Request/response headers."},
        "params": {"type": "object", "description": "Query parameters for action=api."},
        "json": {"type": "object", "description": "JSON request body for action=api."},
        "data": {"type": "string", "description": "Raw request body for action=api."},
        "timeout_ms": {"type": "integer",
                       "description": "Timeout in ms for action=api or action=download."},
        "confirm": {"type": "boolean",
                    "description": "Explicit confirmation for destructive actions: "
                                   "storage clear (kind=cookie) on the default browser context."},
        "pattern": {"type": "string", "description": "URL pattern for action=route."},
        "status": {"type": "integer", "description": "Response status for mock (default 200)."},
        "body": {"type": "string", "description": "Response body for mock."},
        "delay_ms": {"type": "integer", "description": "Delay for route sub_action=delay."},
        "offline": {"type": "boolean", "description": "Offline state for route sub_action=offline."},
        "state": {"type": "string", "enum": ["offline", "online"],
                  "description": "Network state for action=network_state."},
        "checks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string",
                             "enum": ["visible", "text", "value", "count", "url", "status"]},
                    "target": {"type": "string"},
                    "expected": {},
                    "match": {"type": "string", "enum": ["contains", "equals"]},
                },
                "required": ["kind"],
            },
            "description": "Assertions to run for action=verify.",
        },
        "name": {"type": "string",
                 "description": "Evidence/context name. For context export: the context "
                                "to export from (default context if omitted)."},
        "path": {"type": "string",
                 "description": "Storage-state file for context export/import (required)."},
        "target": {"type": "string", "description": "Element ref/selector for action=download."},
        "save_path": {"type": "string", "description": "Download save path."},
        "filename": {"type": "string", "description": "Save path for action=pdf."},
        "force": {"type": "boolean",
                  "description": "Preempt an in-progress automatic recovery (action=reset)."},
    }, ("action",))

    def execute(self, action: str, sub_action: str | None = None,
                tab_index: int | None = None, kind: str = "cookie",
                url: str | None = None, cookie: dict | None = None,
                key: str | None = None, value: str | None = None,
                method: str | None = None, headers: dict | None = None,
                params: dict | None = None, json: dict | None = None,
                data: str | None = None, timeout_ms: int | None = None,
                pattern: str | None = None, status: int = 200, body: str = "",
                delay_ms: int = 0, offline: bool | None = None,
                state: str | None = None, checks: list[dict] | None = None,
                name: str = "", path: str | None = None,
                target: str | None = None, save_path: str | None = None,
                filename: str | None = None, force: bool = False,
                confirm: bool = False):
        if action == "forward":
            return self._actions.execute(action="go_forward", tab_index=tab_index)
        if action == "reload":
            return self._actions.execute(action="reload", tab_index=tab_index)
        if action == "storage":
            return self._debug_storage(
                sub_action or "", kind or "cookie", url, cookie, key, value,
                tab_index, confirm=bool(confirm))
        if action == "api":
            if not url:
                return ToolResult("Error: 'url' is required for action=api", error=True)
            return self._actions.execute(
                action="api_request", url=url, method=method or "GET",
                headers=headers, params=params, json=json, data=data,
                timeout_ms=timeout_ms if timeout_ms is not None else 30000,
                tab_index=tab_index,
            )
        if action == "route":
            return self._debug_route(
                sub_action or "", pattern, status, body, headers, delay_ms,
                offline, tab_index)
        if action == "network_state":
            if state not in ("offline", "online"):
                return ToolResult(
                    "Error: 'state' must be 'offline' or 'online' for action=network_state",
                    error=True,
                )
            return self._actions.execute(
                action="set_offline", offline=(state == "offline"), tab_index=tab_index)
        if action == "verify":
            if not isinstance(checks, list) or not checks:
                return ToolResult("Error: 'checks' must be a non-empty list for action=verify",
                                  error=True)
            return self._actions.execute(action="verify", checks=checks,
                                         tab_index=tab_index)
        if action == "evidence":
            if sub_action == "start":
                return self._actions.execute(action="evidence_start", name=name,
                                             tab_index=tab_index)
            if sub_action == "stop":
                return self._actions.execute(action="evidence_stop", tab_index=tab_index)
            return ToolResult(
                "Error: sub_action must be 'start' or 'stop' for action=evidence.",
                error=True,
            )
        if action == "context":
            return self._debug_context(sub_action or "", name, path, tab_index)
        if action == "download":
            if not target and not url:
                return ToolResult(
                    "Error: download requires 'target' or 'url'.", error=True)
            return self._actions.execute(
                action="download", ref=target, url=url, save_path=save_path,
                timeout_ms=timeout_ms, tab_index=tab_index,
            )
        if action == "pdf":
            return self._actions.execute(action="save_pdf", pdf_path=filename,
                                         tab_index=tab_index)
        if action == "reset":
            return self._actions.execute(action="reset", force=bool(force))
        return ToolResult(
            f"Error: unknown debug action '{action}'. Supported: forward, reload, storage, "
            "api, route, network_state, verify, evidence, context, download, pdf, reset.",
            error=True,
        )

    def _debug_storage(self, sub_action: str, kind: str, url: str | None,
                       cookie: dict | None, key: str | None, value: str | None,
                       tab_index: int | None, confirm: bool = False) -> ToolResult:
        if kind == "cookie":
            if sub_action == "get":
                return self._actions.execute(action="get_cookies", url=url,
                                             tab_index=tab_index)
            if sub_action == "set":
                if not cookie:
                    return ToolResult(
                        "Error: cookie is required for storage action=set", error=True)
                return self._actions.execute(action="set_cookie", cookie=cookie,
                                             tab_index=tab_index)
            if sub_action == "remove":
                cookie = cookie or {}
                cname = cookie.get("name") or key
                if not cname:
                    return ToolResult(
                        "Error: cookie (with name) or key is required for cookie remove",
                        error=True,
                    )
                return self._actions.execute(
                    action="remove_cookie", name=cname,
                    domain=cookie.get("domain"), path=cookie.get("path"),
                    tab_index=tab_index,
                )
            if sub_action == "clear":
                return self._actions.execute(
                    action="clear_cookies", tab_index=tab_index, confirm=confirm)
            return ToolResult(
                "Error: storage cookie sub_action must be get/set/remove/clear.",
                error=True,
            )
        if kind not in ("local", "session"):
            return ToolResult(
                f"Error: unknown storage kind '{kind}'. Supported: cookie, local, session.",
                error=True,
            )
        storage_kind = "local" if kind == "local" else "session"
        if sub_action == "get":
            return self._actions.execute(action="storage_get",
                                         storage_kind=storage_kind, tab_index=tab_index)
        if sub_action == "set":
            if not key:
                return ToolResult("Error: key is required for storage set", error=True)
            return self._actions.execute(
                action="storage_set", storage_kind=storage_kind, key=key,
                value=value, tab_index=tab_index)
        if sub_action == "remove":
            if not key:
                return ToolResult("Error: key is required for storage remove", error=True)
            return self._actions.execute(
                action="storage_remove", storage_kind=storage_kind, key=key,
                tab_index=tab_index)
        if sub_action == "clear":
            return self._actions.execute(
                action="storage_clear", storage_kind=storage_kind, tab_index=tab_index)
        return ToolResult(
            "Error: storage sub_action must be get/set/remove/clear.", error=True)

    def _debug_route(self, sub_action: str, pattern: str | None, status: int,
                     body: str, headers: dict | None, delay_ms: int,
                     offline: bool | None, tab_index: int | None) -> ToolResult:
        if sub_action == "online":
            return self._actions.execute(
                action="set_offline", offline=False, tab_index=tab_index)
        if sub_action not in ("mock", "abort", "delay", "unroute", "offline"):
            return ToolResult(
                "Error: route sub_action must be mock/abort/delay/unroute/offline/online "
                "(restore network: sub_action=online, or action=network_state state=online).",
                error=True,
            )
        if sub_action in ("mock", "abort", "delay", "unroute") and not pattern:
            return ToolResult(
                f"Error: 'pattern' is required for route sub_action={sub_action}",
                error=True,
            )
        if sub_action == "offline" and offline is None:
            return ToolResult(
                "Error: 'offline' is required for route sub_action=offline",
                error=True,
            )
        return self._actions.execute(
            action="route", route_action=sub_action, pattern=pattern or "",
            status=status, body=body, headers=headers, delay_ms=delay_ms,
            offline=offline, tab_index=tab_index,
        )

    def _debug_context(self, sub_action: str, name: str, path: str | None,
                       tab_index: int | None) -> ToolResult:
        if sub_action == "new":
            return self._actions.execute(action="context_new", name=name)
        if sub_action == "list":
            return self._actions.execute(action="context_list")
        if sub_action == "close":
            if not name:
                return ToolResult("Error: 'name' is required for context close", error=True)
            return self._actions.execute(action="context_close", name=name)
        if sub_action in ("export", "import"):
            if not path:
                return ToolResult(
                    f"Error: 'path' is required for context {sub_action}", error=True)
            if sub_action == "export":
                return self._actions.execute(action="context_export", path=path,
                                             name=name, tab_index=tab_index)
            return self._actions.execute(
                action="context_new", name=name or "imported", storage_state=path)
        return ToolResult(
            "Error: context sub_action must be new/list/close/export/import.",
            error=True,
        )


BROWSER_TOOL_CLASSES = (
    BrowserNavigateTool,
    BrowserNavigateBackTool,
    BrowserSnapshotTool,
    BrowserFindTool,
    BrowserClickTool,
    BrowserTypeTool,
    BrowserFillFormTool,
    BrowserSelectOptionTool,
    BrowserHoverTool,
    BrowserDragTool,
    BrowserPressKeyTool,
    BrowserEvaluateTool,
    BrowserTakeScreenshotTool,
    BrowserWaitForTool,
    BrowserTabsTool,
    BrowserConsoleMessagesTool,
    BrowserHandleDialogTool,
    BrowserFileUploadTool,
    BrowserResizeTool,
    BrowserEmulateMediaTool,
    BrowserDropTool,
    BrowserCloseTool,
    BrowserRunCodeUnsafeTool,
    BrowserObserveTool,
    BrowserExtractTool,
    BrowserScrollTool,
    BrowserDebugTool,
)
