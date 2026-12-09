"""浏览器工具集：一动作一工具，共享 BrowserActionTool 分发器。"""

from __future__ import annotations

from core.tools.base import ToolResult
from core.tools.browser.base import (
    FRAME,
    TAB,
    TARGET,
    BrowserActionTool,
    schema,
)


class BrowserNavigateTool(BrowserActionTool):
    name = "browser_navigate"
    action = "navigate"
    description = (
        "Open a URL in a new tab (or the given tab) and return page text. "
        "localhost/private IPs require approval; http/https only."
    )
    parameters = schema({
        "url": {"type": "string", "description": "URL to open."},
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


class BrowserSnapshotTool(BrowserActionTool):
    name = "browser_snapshot"
    action = "snapshot"
    description = (
        "Capture the Playwright AI accessibility snapshot. Returns elements annotated "
        "with refs like 'e12' (iframe: 'f1e2'); refs stay valid until the page navigates."
    )
    parameters = schema({
        "depth": {"type": "integer", "description": "Limit tree depth (1–20)."},
        "boxes": {"type": "boolean", "description": "Include element bounding boxes."},
        "filename": {"type": "string",
                     "description": "Save the full snapshot to this workspace path."},
        "tab_index": TAB,
        "frame": FRAME,
    })

    def execute(self, depth: int | None = None, boxes: bool = False,
                filename: str | None = None, tab_index: int | None = None,
                frame: int | None = None):
        return self._run(depth=depth, boxes=boxes, save_path=filename,
                         tab_index=tab_index, frame=frame)


class BrowserFindTool(BrowserActionTool):
    name = "browser_find"
    action = "find"
    description = (
        "Search the accessibility snapshot for text or a regex and return matching "
        "lines with refs. Cheaper than a full snapshot when locating one element."
    )
    parameters = schema({
        "pattern": {"type": "string", "description": "Text or regex (case-insensitive)."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("pattern",))

    def execute(self, pattern: str, tab_index: int | None = None, frame: int | None = None):
        return self._run(pattern=pattern, tab_index=tab_index, frame=frame)


class BrowserClickTool(BrowserActionTool):
    name = "browser_click"
    action = "click"
    description = "Click an element by snapshot ref or selector."
    parameters = schema({
        "target": TARGET,
        "button": {"type": "string", "enum": ["left", "right", "middle"]},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("target",))

    def execute(self, target: str, button: str = "left",
                tab_index: int | None = None, frame: int | None = None):
        return self._run(ref=target, button=button, tab_index=tab_index, frame=frame)


class BrowserTypeTool(BrowserActionTool):
    name = "browser_type"
    action = "fill"
    description = (
        "Type into an editable element. By default fills the whole text at once; "
        "set slowly=true to send key events one by one."
    )
    parameters = schema({
        "target": TARGET,
        "text": {"type": "string", "description": "Text to enter."},
        "slowly": {"type": "boolean", "description": "Type character by character."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("target", "text"))

    def execute(self, target: str, text: str, slowly: bool = False,
                tab_index: int | None = None, frame: int | None = None):
        action = "type" if slowly else "fill"
        return self._actions.execute(
            action=action, ref=target, text=text, tab_index=tab_index, frame=frame,
        )


class BrowserPressKeyTool(BrowserActionTool):
    name = "browser_press_key"
    action = "press"
    description = "Press a key (Enter/Tab/Escape/ArrowDown/...). With target, press on that element; without, press page-wide."
    parameters = schema({
        "key": {"type": "string", "description": "Key name, e.g. Enter or ArrowDown."},
        "target": {"type": "string", "description": "Optional element ref/selector."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("key",))

    def execute(self, key: str, target: str | None = None,
                tab_index: int | None = None, frame: int | None = None):
        return self._run(ref=target, key=key, tab_index=tab_index, frame=frame)


class BrowserSelectOptionTool(BrowserActionTool):
    name = "browser_select_option"
    action = "select_option"
    description = "Select an option in a <select> or combobox by value, values, or visible label."
    parameters = schema({
        "target": TARGET,
        "value": {"type": "string", "description": "Option value."},
        "values": {"type": "array", "items": {"type": "string"},
                   "description": "Option values for a multiple select."},
        "label": {"type": "string", "description": "Visible option label."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("target",))

    def execute(self, target: str, value: str | None = None, values: list[str] | None = None,
                label: str | None = None, tab_index: int | None = None,
                frame: int | None = None):
        if value is None and values is None and label is None:
            return ToolResult("Error: select_option requires value, values, or label", error=True)
        return self._actions.execute(
            action="select_option", ref=target, value=values if values is not None else value,
            label=label, tab_index=tab_index, frame=frame,
        )


class BrowserTabsTool(BrowserActionTool):
    name = "browser_tabs"
    action = "list_tabs"
    description = "List, switch, close, or open browser tabs."
    parameters = schema({
        "action": {"type": "string", "enum": ["list", "new", "switch", "close"]},
        "tab_id": {"type": "integer", "description": "Tab index for switch/close."},
        "url": {"type": "string",
                "description": "URL for new (required when action=new)."},
    }, ("action",))

    def execute(self, action: str, tab_id: int | None = None, url: str | None = None):
        if action == "list":
            return self._actions.execute(action="list_tabs")
        if action == "new":
            if not url:
                return ToolResult("Error: url is required for tabs action=new", error=True)
            return self._actions.execute(action="navigate", url=url)
        if action == "switch":
            if tab_id is None:
                return ToolResult("Error: tab_id is required for tabs action=switch", error=True)
            return self._actions.execute(action="switch_tab", tab_index=tab_id)
        if action == "close":
            return self._actions.execute(action="close_tab", tab_index=tab_id)
        return ToolResult(f"Error: unknown tabs action '{action}'", error=True)


class BrowserScrollTool(BrowserActionTool):
    name = "browser_scroll"
    action = "scroll"
    description = "Scroll the page or an element into view."
    parameters = schema({
        "direction": {"type": "string", "enum": ["down", "up", "top", "bottom", "to_element"]},
        "amount": {"type": "integer", "description": "Pixels for down/up (default 800)."},
        "target": {"type": "string", "description": "Element for direction=to_element."},
        "tab_index": TAB,
        "frame": FRAME,
    })

    def execute(self, direction: str = "down", amount: int = 800, target: str | None = None,
                tab_index: int | None = None, frame: int | None = None):
        return self._run(direction=direction, amount=amount, ref=target,
                         tab_index=tab_index, frame=frame)


class BrowserTakeScreenshotTool(BrowserActionTool):
    name = "browser_take_screenshot"
    action = "screenshot"
    description = "Take a full-page screenshot and save it in the workspace."
    parameters = schema({
        "filename": {"type": "string", "description": "Save path (default screenshot.png)."},
        "tab_index": TAB,
    })

    def execute(self, filename: str | None = None, tab_index: int | None = None):
        return self._run(screenshot_path=filename, tab_index=tab_index)


class BrowserEvaluateTool(BrowserActionTool):
    name = "browser_evaluate"
    action = "execute"
    description = (
        "Run a JavaScript expression in the page (not in the server process). "
        "Wrap statements containing a top-level return in an IIFE."
    )
    parameters = schema({
        "function": {"type": "string", "description": "JavaScript expression or IIFE."},
        "tab_index": TAB,
    }, ("function",))

    def execute(self, function: str, tab_index: int | None = None):
        return self._run(script=function, tab_index=tab_index)


class BrowserObserveTool(BrowserActionTool):
    name = "browser_observe"
    action = "console"
    description = (
        "Inspect console logs, uncaught page errors, network requests, one request's "
        "detail, or WebSocket frames. kind=console|pageerror|network|request|websocket. "
        "Unsupported kinds list the supported values."
    )
    parameters = schema({
        "kind": {"type": "string",
                 "enum": ["console", "pageerror", "network", "request", "websocket"]},
        "level": {"type": "string", "description": "Console type filter (error/warning/info/log/debug)."},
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

    def execute(self, kind: str, level: str | None = None, filter: str | None = None,
                status: str | None = None, method: str | None = None,
                resource_type: str | None = None, failed_only: bool = False,
                index: int | None = None, direction: str | None = None,
                since: float | None = None, limit: int | None = None,
                details: bool = False, body: bool = False, clear: bool = False,
                tab_index: int | None = None):
        if kind == "console":
            return self._actions.execute(
                action="console", console_type=level or "", clear=clear,
                limit=limit or 20, since=since, tab_index=tab_index,
            )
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
            "console, pageerror, network, request, websocket.",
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
        "limit": {"type": "integer", "description": "Max elements for links/selector (default 50); max characters for text (default 20000)."},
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


class BrowserFileTool(BrowserActionTool):
    name = "browser_file"
    action = "upload"
    description = "Upload a local file or download a file from the page/URL."
    parameters = schema({
        "action": {"type": "string", "enum": ["upload", "download"]},
        "path": {"type": "string", "description": "Local file to upload."},
        "target": {"type": "string", "description": "Upload input ref/selector or download trigger."},
        "url": {"type": "string", "description": "Download URL (alternative to target)."},
        "save_path": {"type": "string", "description": "Where to save the download."},
        "tab_index": TAB,
        "frame": FRAME,
    }, ("action",))

    def execute(self, action: str, path: str | None = None, target: str | None = None,
                url: str | None = None, save_path: str | None = None,
                tab_index: int | None = None, frame: int | None = None):
        if action == "upload":
            if not target or not path:
                return ToolResult("Error: upload requires target and path", error=True)
            return self._actions.execute(action="upload", ref=target, path=path,
                                         tab_index=tab_index, frame=frame)
        if action == "download":
            if not target and not url:
                return ToolResult("Error: download requires target or url", error=True)
            return self._actions.execute(action="download", ref=target, url=url,
                                         save_path=save_path, tab_index=tab_index)
        return ToolResult(f"Error: unknown file action '{action}'", error=True)


class BrowserStorageTool(BrowserActionTool):
    name = "browser_storage"
    action = "get_cookies"
    description = (
        "Read, set, remove, or clear cookies, localStorage, or sessionStorage. "
        "Sensitive values are masked. kind=cookie|local|session (default cookie)."
    )
    parameters = schema({
        "action": {"type": "string", "enum": ["get", "set", "remove", "clear"]},
        "kind": {"type": "string", "enum": ["cookie", "local", "session"]},
        "url": {"type": "string", "description": "Same-site URL for cookie get."},
        "cookie": {"type": "object",
                   "description": "Cookie object for cookie set/remove: {name, value?, domain?, path?}."},
        "key": {"type": "string",
                "description": "Storage key for local/session, or cookie name for cookie remove."},
        "value": {"type": "string", "description": "Storage value for local/session set."},
        "tab_index": TAB,
    }, ("action",))

    def execute(self, action: str, kind: str = "cookie", url: str | None = None,
                cookie: dict | None = None, key: str | None = None,
                value: str | None = None, tab_index: int | None = None):
        kind = kind or "cookie"
        if kind == "cookie":
            if action == "get":
                return self._actions.execute(action="get_cookies", url=url,
                                             tab_index=tab_index)
            if action == "set":
                if not cookie:
                    return ToolResult(
                        "Error: cookie is required for storage action=set", error=True)
                return self._actions.execute(action="set_cookie", cookie=cookie,
                                             tab_index=tab_index)
            if action == "remove":
                # 与 set 对称：既接受 cookie 对象（name/domain/path），也接受 key 字符串
                cookie = cookie or {}
                name = cookie.get("name") or key
                if not name:
                    return ToolResult(
                        "Error: cookie (with name) or key is required for cookie remove",
                        error=True,
                    )
                return self._actions.execute(
                    action="remove_cookie", name=name,
                    domain=cookie.get("domain"), path=cookie.get("path"),
                    tab_index=tab_index,
                )
            if action == "clear":
                return self._actions.execute(action="clear_cookies", tab_index=tab_index)
            return ToolResult(
                "Error: cookie supports action get/set/remove/clear.",
                error=True,
            )
        if kind not in ("local", "session"):
            return ToolResult(
                f"Error: unknown storage kind '{kind}'. Supported: cookie, local, session.",
                error=True,
            )
        storage_kind = "local" if kind == "local" else "session"
        if action == "get":
            return self._actions.execute(action="storage_get",
                                         storage_kind=storage_kind, tab_index=tab_index)
        if action == "set":
            if not key:
                return ToolResult("Error: key is required for storage set", error=True)
            return self._actions.execute(action="storage_set", storage_kind=storage_kind,
                                         key=key, value=value, tab_index=tab_index)
        if action == "remove":
            if not key:
                return ToolResult("Error: key is required for storage remove", error=True)
            return self._actions.execute(action="storage_remove",
                                         storage_kind=storage_kind, key=key,
                                         tab_index=tab_index)
        if action == "clear":
            return self._actions.execute(action="storage_clear",
                                         storage_kind=storage_kind, tab_index=tab_index)
        return ToolResult(
            f"Error: unknown storage action '{action}'. Supported: get, set, remove, clear.",
            error=True,
        )


class BrowserApiTool(BrowserActionTool):
    name = "browser_api"
    action = "api_request"
    description = (
        "Call a backend API with the browser's cookies and bypass page CORS. "
        "Returns status, headers, and body; use it to replay requests seen in "
        "browser_observe(kind='network') with different parameters."
    )
    parameters = schema({
        "url": {"type": "string", "description": "Absolute API URL."},
        "method": {"type": "string", "description": "HTTP method (default GET)."},
        "headers": {"type": "object", "description": "Request headers."},
        "params": {"type": "object", "description": "Query parameters."},
        "json": {"type": "object", "description": "JSON request body."},
        "data": {"type": "string", "description": "Raw request body."},
        "timeout": {"type": "integer", "description": "Timeout in ms (default 30000)."},
        "tab_index": TAB,
    }, ("url",))

    def execute(self, url: str, method: str = "GET", headers: dict | None = None,
                params: dict | None = None, json: dict | None = None,
                data: str | None = None, timeout: int = 30000,
                tab_index: int | None = None):
        return self._actions.execute(
            action="api_request", url=url, method=method, headers=headers,
            params=params, json=json, data=data, timeout=timeout,
            tab_index=tab_index,
        )


class BrowserRouteTool(BrowserActionTool):
    name = "browser_route"
    action = "route"
    description = (
        "Mock, abort, or delay matching requests, remove a route, or toggle offline. "
        "action=mock|abort|delay|unroute|offline."
    )
    parameters = schema({
        "action": {"type": "string", "enum": ["mock", "abort", "delay", "unroute", "offline"]},
        "pattern": {"type": "string", "description": "URL pattern (glob/regex)."},
        "status": {"type": "integer", "description": "Response status for mock (default 200)."},
        "body": {"type": "string", "description": "Response body for mock."},
        "headers": {"type": "object", "description": "Response headers for mock."},
        "delay_ms": {"type": "integer", "description": "Delay for action=delay."},
        "offline": {"type": "boolean", "description": "Offline state for action=offline."},
        "tab_index": TAB,
    }, ("action",))

    def execute(self, action: str, pattern: str | None = None, status: int = 200,
                body: str = "", headers: dict | None = None, delay_ms: int = 0,
                offline: bool | None = None, tab_index: int | None = None):
        if action in ("mock", "abort", "delay", "unroute") and not pattern:
            return ToolResult(f"Error: pattern is required for route action={action}",
                              error=True)
        if action == "offline" and offline is None:
            return ToolResult("Error: offline is required for route action=offline",
                              error=True)
        return self._actions.execute(
            action="route", route_action=action, pattern=pattern or "",
            status=status, body=body, headers=headers, delay_ms=delay_ms,
            offline=offline, tab_index=tab_index,
        )


class BrowserVerifyTool(BrowserActionTool):
    name = "browser_verify"
    action = "verify"
    description = (
        "Assert page state. checks=[{kind, target, expected, match?}], kind="
        "visible|text|value|count|url|status. Returns PASS/FAIL/INCONCLUSIVE per "
        "check; failures save screenshot/snapshot/network/console evidence."
    )
    parameters = schema({
        "checks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string",
                             "enum": ["visible", "text", "value", "count", "url", "status"]},
                    "target": {"type": "string",
                               "description": "Ref/selector for visible/text/value/count; "
                                              "URL regex to pick a captured request for status; "
                                              "ignored for url (the current page URL is checked)."},
                    "expected": {"description": "Expected value. For kind=url: a substring of "
                                                "the current URL (or exact match with match=equals)."},
                    "match": {"type": "string", "enum": ["contains", "equals"]},
                },
                "required": ["kind"],
            },
            "description": "Assertions to run.",
        },
        "tab_index": TAB,
    }, ("checks",))

    def execute(self, checks: list[dict], tab_index: int | None = None):
        if not checks:
            return ToolResult("Error: checks must be a non-empty list", error=True)
        return self._actions.execute(action="verify", checks=checks,
                                     tab_index=tab_index)


class BrowserEvidenceTool(BrowserActionTool):
    name = "browser_evidence"
    action = "evidence_start"
    description = (
        "Record a Playwright trace and export evidence (trace.zip, network.har, "
        "console.log, page-errors.log, snapshots, screenshots, report.md) under "
        ".cili/browser/evidence/. action=start|stop."
    )
    parameters = schema({
        "action": {"type": "string", "enum": ["start", "stop"]},
        "name": {"type": "string", "description": "Optional evidence directory suffix."},
        "tab_index": TAB,
    }, ("action",))

    def execute(self, action: str, name: str = "", tab_index: int | None = None):
        if action == "start":
            return self._actions.execute(action="evidence_start", name=name,
                                         tab_index=tab_index)
        if action == "stop":
            return self._actions.execute(action="evidence_stop", tab_index=tab_index)
        return ToolResult(
            f"Error: unknown evidence action '{action}'. Supported: start, stop.",
            error=True,
        )


class BrowserContextTool(BrowserActionTool):
    name = "browser_context"
    action = "context_list"
    description = (
        "Create/list/close isolated browser contexts, or export/import storage state. "
        "action=new|list|close|export|import."
    )
    parameters = schema({
        "action": {"type": "string", "enum": ["new", "list", "close", "export", "import"]},
        "name": {"type": "string", "description": "Context id for close; optional name for new/import."},
        "path": {"type": "string", "description": "Storage-state file for export/import."},
        "tab_index": TAB,
    }, ("action",))

    def execute(self, action: str, name: str = "", path: str | None = None,
                tab_index: int | None = None):
        if action == "new":
            return self._actions.execute(action="context_new", name=name)
        if action == "list":
            return self._actions.execute(action="context_list")
        if action == "close":
            if not name:
                return ToolResult("Error: name is required for context close", error=True)
            return self._actions.execute(action="context_close", name=name)
        if action in ("export", "import"):
            if not path:
                return ToolResult(
                    f"Error: path is required for context {action}", error=True)
            if action == "export":
                return self._actions.execute(action="context_export", path=path,
                                             tab_index=tab_index)
            return self._actions.execute(
                action="context_new", name=name or "imported", storage_state=path)
        return ToolResult(
            f"Error: unknown context action '{action}'. Supported: new, list, close, "
            "export, import.",
            error=True,
        )


class BrowserEmulateTool(BrowserActionTool):
    name = "browser_emulate"
    action = "emulate"
    description = (
        "Emulate viewport size, color scheme, or offline state. Locale is not "
        "switchable at runtime; use browser_context to create a context instead."
    )
    parameters = schema({
        "width": {"type": "integer", "description": "Viewport width."},
        "height": {"type": "integer", "description": "Viewport height."},
        "color_scheme": {"type": "string", "enum": ["light", "dark", "no-preference"]},
        "offline": {"type": "boolean", "description": "Offline state."},
        "locale": {"type": "string", "description": "Not supported at runtime."},
        "tab_index": TAB,
    })

    def execute(self, width: int | None = None, height: int | None = None,
                color_scheme: str | None = None, offline: bool | None = None,
                locale: str | None = None, tab_index: int | None = None):
        if locale:
            return ToolResult(
                "Error: locale cannot be changed at runtime; create an isolated "
                "context with browser_context(action='new'). Supported keys: "
                "width, height, color_scheme, offline.",
                error=True,
            )
        if width is None and height is None and color_scheme is None and offline is None:
            return ToolResult(
                "Error: nothing to emulate. Supported keys: width, height, "
                "color_scheme, offline.",
                error=True,
            )
        return self._actions.execute(
            action="emulate", width=width, height=height,
            color_scheme=color_scheme, offline=offline, tab_index=tab_index,
        )


class BrowserPdfTool(BrowserActionTool):
    name = "browser_pdf"
    action = "save_pdf"
    description = "Save the current page as PDF."
    parameters = schema({
        "filename": {"type": "string", "description": "Save path (default page.pdf)."},
        "tab_index": TAB,
    })

    def execute(self, filename: str | None = None, tab_index: int | None = None):
        return self._run(pdf_path=filename, tab_index=tab_index)


class BrowserDialogTool(BrowserActionTool):
    name = "browser_dialog"
    action = "dialogs"
    description = "List captured alert/confirm/prompt dialogs (dialogs are auto-dismissed)."
    parameters = schema({
        "clear": {"type": "boolean", "description": "Clear the buffer after reading."},
        "tab_index": TAB,
    })

    def execute(self, clear: bool = False, tab_index: int | None = None):
        return self._run(clear=clear, tab_index=tab_index)


class BrowserWaitForTool(BrowserActionTool):
    name = "browser_wait_for"
    action = "wait_for"
    description = "Wait for a CSS selector to appear."
    parameters = schema({
        "selector": {"type": "string", "description": "CSS selector to wait for."},
        "timeout": {"type": "integer", "description": "Timeout in ms (default 10000)."},
        "tab_index": TAB,
    }, ("selector",))

    def execute(self, selector: str, timeout: int = 10000, tab_index: int | None = None):
        return self._run(selector=selector, timeout=timeout, tab_index=tab_index)


class BrowserHoverTool(BrowserActionTool):
    name = "browser_hover"
    action = "hover"
    description = "Hover an element by ref or selector."
    parameters = schema({"target": TARGET, "tab_index": TAB, "frame": FRAME}, ("target",))

    def execute(self, target: str, tab_index: int | None = None, frame: int | None = None):
        return self._run(ref=target, tab_index=tab_index, frame=frame)


class BrowserDragTool(BrowserActionTool):
    name = "browser_drag"
    action = "drag"
    description = "Drag one element onto another by ref/selector."
    parameters = schema({
        "source": TARGET,
        "target": TARGET,
        "tab_index": TAB,
        "frame": FRAME,
    }, ("source", "target"))

    def execute(self, source: str, target: str, tab_index: int | None = None,
                frame: int | None = None):
        return self._run(ref=source, target_ref=target, tab_index=tab_index, frame=frame)


class BrowserHistoryTool(BrowserActionTool):
    name = "browser_history"
    action = "go_back"
    description = "Go back, forward, or reload the current tab."
    parameters = schema({
        "action": {"type": "string", "enum": ["back", "forward", "reload"]},
        "tab_index": TAB,
    }, ("action",))

    def execute(self, action: str, tab_index: int | None = None):
        mapping = {"back": "go_back", "forward": "go_forward", "reload": "reload"}
        if action not in mapping:
            return ToolResult(f"Error: unknown history action '{action}'", error=True)
        return self._actions.execute(action=mapping[action], tab_index=tab_index)


class BrowserFillFormTool(BrowserActionTool):
    name = "browser_fill_form"
    action = "fill_form"
    description = "Fill multiple form fields in one call: fields=[{ref, value}]."
    parameters = schema({
        "fields": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"ref": {"type": "string"}, "value": {"type": "string"}},
            },
            "description": "List of {ref, value} pairs.",
        },
        "tab_index": TAB,
        "frame": FRAME,
    }, ("fields",))

    def execute(self, fields: list[dict], tab_index: int | None = None,
                frame: int | None = None):
        return self._run(fields=fields, tab_index=tab_index, frame=frame)


class BrowserResetTool(BrowserActionTool):
    name = "browser_reset"
    action = "reset"
    description = (
        "Restart Chrome when a page is blocked by a native dialog or frozen renderer. "
        "Use force=true if an automatic recovery keeps reporting 'in progress'."
    )
    parameters = schema({
        "force": {"type": "boolean",
                  "description": "Preempt an in-progress automatic recovery."},
    })

    def execute(self, force: bool = False):
        return self._run(force=bool(force))


BROWSER_TOOL_CLASSES = (
    BrowserNavigateTool,
    BrowserSnapshotTool,
    BrowserFindTool,
    BrowserClickTool,
    BrowserTypeTool,
    BrowserPressKeyTool,
    BrowserSelectOptionTool,
    BrowserTabsTool,
    BrowserScrollTool,
    BrowserTakeScreenshotTool,
    BrowserEvaluateTool,
    BrowserObserveTool,
    BrowserExtractTool,
    BrowserFileTool,
    BrowserStorageTool,
    BrowserApiTool,
    BrowserRouteTool,
    BrowserVerifyTool,
    BrowserEvidenceTool,
    BrowserContextTool,
    BrowserEmulateTool,
    BrowserPdfTool,
    BrowserDialogTool,
    BrowserWaitForTool,
    BrowserHoverTool,
    BrowserDragTool,
    BrowserHistoryTool,
    BrowserFillFormTool,
    BrowserResetTool,
)
