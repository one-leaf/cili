"""Browser tool - 委托给 BrowserService 进行浏览器操作。

所有 Playwright 和 Chrome 进程管理已迁移到 core/browser_service.py。
本工具仅负责：
1. 提供 Tool 接口给 LLM 调用
2. 将操作委托给全局 BrowserService

Tab 管理：每次 navigate 创建新 tab 并返回 tab_index，后续操作可通过
tab_index 指定目标 tab。Inactive tab 在 10 分钟后自动关闭。
"""

from __future__ import annotations

import os
import re
from urllib.parse import quote

from core.security.path_target import OP_WRITE, PathTarget
from core.tools.base import Tool, ToolResult
from core.tools.permission import (
    META_KEY,
    denied_rule_text,
    no_channel_text,
    permission_decision_id,
    permission_placeholder_text,
)


class BrowserTool(Tool):
    # 内部动作分发器的稳定标识；导航审批规则按此名归档，改名会让旧 allow 规则失效。
    name = "browser"
    search_keywords = ("浏览器", "网页", "网页操作", "chrome", "browser")
    prompt_guidelines = (
        "Use only when search results are insufficient or a real browser is needed (JS, login, anti-bot).",
    )
    description = """Connect to a real Chrome browser for sites that block bots or need JS rendering.

Actions:
- navigate (new tab, returns tab_index; localhost/private IP needs approval), snapshot/find (Playwright AI accessibility tree + stable refs), click/fill/type/press/hover/drag/upload/fill_form/select_option/scroll/extract/extract_table, download, dialogs, get_frames, cookies (get/clear/set), go_back/go_forward/reload, console/requests, screenshot, save_pdf, execute JS, get_text/get_links, wait_for, switch_tab/list_tabs/close_tab, reset.
- click supports button='right'/'middle'; fill_form takes fields=[{ref, value}]; requests supports details/body; reset kills Chrome and restarts on the next action.
- execute takes an expression; wrap statements containing a top-level `return` in an IIFE: `(() => { ... })()`.
- get_cookies defaults to the current site, masks sensitive values, and refuses cross-site URLs.
Element flow: snapshot → act by ref → refs stay valid until the page navigates; re-snapshot after navigation.
Frames: iframe refs look like 'f1e2'; pass them directly to actions (no frame index needed).
Tabs: navigate opens a tab; inactive tabs auto-close after 10 minutes; close_tab when done.
Use web_search for simple lookups; use browser when results are insufficient or the site needs a real browser.
"""
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["navigate", "snapshot", "find", "click", "fill", "type", "press",
                         "go_back", "go_forward", "reload", "console", "requests",
                         "screenshot", "save_pdf", "execute", "get_text",
                         "get_links", "wait_for", "switch_tab", "list_tabs", "close_tab",
                         "scroll", "download", "fill_form", "select_option", "extract", "extract_table",
                         "dialogs", "upload", "hover", "drag", "get_frames",
                         "get_cookies", "clear_cookies", "set_cookie", "remove_cookie", "reset",
                         "page_errors", "request_detail", "websocket",
                         "storage_get", "storage_set", "storage_remove", "storage_clear",
                         "api_request", "route", "emulate", "evidence_start", "evidence_stop",
                         "verify", "context_new", "context_close", "context_list",
                         "context_export"],
                "description": "Action to perform on the browser.",
            },
            "url": {
                "type": "string",
                "description": "URL to navigate to (required for 'navigate'). For get_cookies: optional "
                               "same-site URL; defaults to the current page.",
            },
            "wait_until": {
                "type": "string",
                "enum": ["load", "domcontentloaded", "networkidle", "commit"],
                "description": "Navigation wait condition for 'navigate' (default: load). Use "
                               "domcontentloaded for pages with slow ads/trackers.",
            },
            "timeout_ms": {
                "type": "integer",
                "description": "Navigation timeout for 'navigate' in milliseconds (default: 60000).",
            },
            "ref": {
                "type": "string",
                "description": "Target element: a ref from the 'snapshot' action like "
                               "'e12' (iframe: 'f1e2'), 'aria-ref=e12', or a CSS/role "
                               "selector like '#submit' or 'button[type=submit]'. Used by "
                               "click/fill/type/press/hover/drag/upload/select_option.",
            },
            "text": {
                "type": "string",
                "description": "Text to fill or type into the element (used with 'fill'/'type').",
            },
            "pattern": {
                "type": "string",
                "description": "Pattern (regex or substring) to match element role or name "
                               "in the snapshot (used with 'find').",
            },
            "key": {
                "type": "string",
                "description": "Key to press (Enter/Tab/Escape/ArrowDown/Backspace, etc.). "
                               "Used with 'press'. Omit ref to press at page level.",
            },
            "clear": {
                "type": "boolean",
                "description": "Clear the console/request buffer after reading "
                               "(used with 'console'/'requests').",
            },
            "script": {
                "type": "string",
                "description": "JavaScript code to execute (required for 'execute' action).",
            },
            "selector": {
                "type": "string",
                "description": "CSS selector (required for 'extract' and 'wait_for'; "
                               "optional for 'get_text' to read a single element).",
            },
            "timeout": {
                "type": "integer",
                "description": "Timeout in milliseconds for wait_for action (default: 10000).",
            },
            "screenshot_path": {
                "type": "string",
                "description": "Path to save screenshot (default: screenshot.png).",
            },
            "pdf_path": {
                "type": "string",
                "description": "Path to save PDF (default: page.pdf).",
            },
            "tab_index": {
                "type": "integer",
                "description": "Tab index to operate on. If omitted, uses the current active tab. "
                               "Returned by 'navigate' action.",
            },
            "frame": {
                "type": "integer",
                "description": "Deprecated. AI snapshots are page-wide and iframe refs "
                               "already look like 'f1e2'; pass the ref directly. This value "
                               "is only range-checked when snapshot/find is called.",
            },
            "button": {
                "type": "string",
                "enum": ["left", "right", "middle"],
                "description": "Mouse button for 'click' (default: left; right = right-click).",
            },
            "direction": {
                "type": "string",
                "enum": ["down", "up", "top", "bottom", "to_element"],
                "description": "Scroll direction for 'scroll' action (default: down). "
                               "'to_element' scrolls the ref element into view.",
            },
            "amount": {
                "type": "integer",
                "description": "Pixels to scroll for 'scroll' down/up (default: 800).",
            },
            "fields": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ref": {"type": "string"},
                        "value": {"type": "string"},
                    },
                },
                "description": "List of {ref, value} to fill for 'fill_form' action.",
            },
            "attribute": {
                "type": "string",
                "description": "Attribute to extract for 'extract' action (default: 'text').",
            },
            "limit": {
                "type": "integer",
                "description": "Max elements for 'extract' action (default: 50).",
            },
            "index": {
                "type": "integer",
                "description": "Table index for 'extract_table' action (default: 0).",
            },
            "cookie": {
                "type": "object",
                "description": "Cookie to set for 'set_cookie' action: {name, value, domain, path, ...}.",
            },
            "details": {
                "type": "boolean",
                "description": "Expand request/response headers for 'requests' action.",
            },
            "body": {
                "type": "boolean",
                "description": "Include captured response bodies for 'requests' action (with details).",
            },
            "include_extensions": {
                "type": "boolean",
                "description": "Include chrome-extension:// requests for 'requests' action (default false: hidden and counted).",
            },
            "console_type": {
                "type": "string",
                "description": "Filter console messages by type for 'console' action, e.g. error/warning/info/log/debug.",
            },
            "save_path": {
                "type": "string",
                "description": "File path to save the download to (default: suggested filename under workspace downloads/). "
                               "Relative paths resolve against the working directory.",
            },
            "path": {
                "type": "string",
                "description": "Local file path to upload (required for 'upload' action). "
                               "Relative paths resolve against the working directory.",
            },
            "target_ref": {
                "type": "string",
                "description": "Target element ref for 'drag' action (drop target).",
            },
            "value": {
                "type": "string",
                "description": "Option value for 'select_option' action. For multiple selects, "
                               "pass values as a JSON array via 'values'.",
            },
            "values": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Option values for a multiple-select ('select_option').",
            },
            "label": {
                "type": "string",
                "description": "Visible option label for 'select_option' (alternative to value).",
            },
        },
        "required": ["action"],
    }

    @property
    def _session_key(self) -> str:
        """实时读取 session（runner 可在构造后 attach/切换会话）。"""
        session = getattr(self, "session", None)
        sid = getattr(session, "session_id", "") if session is not None else ""
        if not sid:
            sid = getattr(self, "workspace_uuid", "") or ""
        return str(sid) or "default"

    def execute(self, **kwargs) -> ToolResult:
        """执行浏览器操作，并把本次调用标记到当前 cili 会话。"""
        from core.browser_service import get_service

        service = get_service()
        # 测试/独立工具可能注入不含会话作用域的 duck-typed service。
        scope = getattr(service, "session_scope", None)
        if scope is None:
            return self._execute_dispatch(**kwargs)
        with scope(self._session_key):
            return self._execute_dispatch(**kwargs)

    def _execute_dispatch(
        self,
        action: str,
        url: str | None = None,
        script: str | None = None,
        screenshot_path: str | None = None,
        pdf_path: str | None = None,
        tab_index: int | None = None,
        **kwargs,
    ) -> ToolResult:
        """动作分发（由 execute 包一层会话作用域）。"""
        # 懒导入避免 core.browser_service → core.tools.base 触发 registry 的循环依赖
        from core.browser_service import get_service
        from core.browser_url_policy import check_navigate_url, hard_deny_reason

        service = get_service()
        if not service.is_running():
            return ToolResult("Error: Browser service not available", error=True)

        # frame 索引 int 化兜底（schema 声明 integer，但防止模型传字符串）
        frame = kwargs.get("frame")
        if frame is not None:
            try:
                frame = int(frame)
            except (TypeError, ValueError):
                return ToolResult("Error: 'frame' must be an integer", error=True)

        # 根据 action 委托给 service 的对应方法
        if action == "navigate":
            if not url:
                return ToolResult("Error: 'url' is required for navigate action", error=True)
            wait_until = str(kwargs.get("wait_until") or "load")
            if wait_until not in ("load", "domcontentloaded", "networkidle", "commit"):
                return ToolResult(
                    f"Error: invalid wait_until '{wait_until}' "
                    "(load | domcontentloaded | networkidle | commit)",
                    error=True,
                )
            try:
                nav_timeout_ms = int(kwargs.get("timeout_ms") or 60000)
            except (TypeError, ValueError):
                return ToolResult("Error: 'timeout_ms' must be an integer", error=True)
            nav_timeout_ms = max(1000, min(nav_timeout_ms, 300000))
            # 只在显式传入时覆盖服务默认值，避免改变原有 navigate 行为。
            nav_kwargs = {}
            if kwargs.get("wait_until"):
                nav_kwargs["wait_until"] = wait_until
            if kwargs.get("timeout_ms") is not None:
                nav_kwargs["timeout_ms"] = nav_timeout_ms
            # 硬拒绝项（scheme 白名单、云元数据端点）不提供批准通道：
            # 批准卡只用于「访问非公网地址」，不能连带解锁 file:// 读取本地文件
            # 或云元数据端点。
            hard_deny = hard_deny_reason(url)
            if hard_deny:
                return ToolResult(f"Error: 导航被拒绝 — {hard_deny}", error=True)

            # SSRF 防护：非公网地址导航走审批门（设计 §3.1）——规则/会话批准命中直接放行，
            # 否则返回判定占位，由 Loop 做 lite 判定分派（ask → 卡片 / deny → 拒绝）。
            block_reason = check_navigate_url(url)
            if block_reason:
                did = permission_decision_id(url)
                verdict = self._permission_policy().url_verdict(
                    url, decision_id=did, tool=self.name,
                )
                if verdict.action == "allow":
                    return service.navigate(
                        url, tab_index=tab_index, approved_non_public=True, **nav_kwargs
                    )
                approval = self._pending_permission(
                    url, did, [], [],
                    kind="browser:navigate", reason=block_reason,
                    mode=verdict.action, rule=verdict.rule,
                )
                if not self._permission_has_channel():
                    if verdict.action == "deny":
                        return ToolResult(denied_rule_text(approval, verdict.rule), error=True)
                    return ToolResult(no_channel_text(approval), error=True)
                return ToolResult(
                    permission_placeholder_text(approval),
                    completed=False,
                    meta={META_KEY: approval},
                )
            return service.navigate(url, tab_index=tab_index, **nav_kwargs)

        elif action == "snapshot":
            save_path = kwargs.get("save_path")
            depth = kwargs.get("depth")
            if depth is not None:
                depth = max(1, min(int(depth), 20))
            if save_path:
                escape = self._relative_escape_guard(str(save_path))
                if escape is not None:
                    return escape
                path = str(save_path)
                if not os.path.isabs(path):
                    path = os.path.join(self.cwd, path)
                gate = self._path_gate(
                    [PathTarget(OP_WRITE, path, "browser.snapshot",
                                resolved=os.path.realpath(path))])
                if gate is not None:
                    return gate
            else:
                path = None
            return service.snapshot(tab_index=tab_index, frame=frame, depth=depth,
                                    boxes=bool(kwargs.get("boxes")),
                                    save_path=path)

        elif action == "find":
            pattern = kwargs.get("pattern")
            if not pattern:
                return ToolResult("Error: 'pattern' is required for find action", error=True)
            return service.find(pattern, tab_index=tab_index, frame=frame)

        elif action == "click":
            ref = kwargs.get("ref")
            if not ref:
                return ToolResult("Error: 'ref' is required for click action", error=True)
            button = kwargs.get("button", "left") or "left"
            return service.click(ref, button=button, tab_index=tab_index, frame=frame)

        elif action == "fill":
            ref = kwargs.get("ref")
            text = kwargs.get("text")
            if not ref:
                return ToolResult("Error: 'ref' is required for fill action", error=True)
            if text is None:
                return ToolResult("Error: 'text' is required for fill action", error=True)
            return service.fill(ref, text, tab_index=tab_index, frame=frame)

        elif action == "type":
            ref = kwargs.get("ref")
            text = kwargs.get("text")
            if not ref:
                return ToolResult("Error: 'ref' is required for type action", error=True)
            if text is None:
                return ToolResult("Error: 'text' is required for type action", error=True)
            return service.type(ref, text, tab_index=tab_index, frame=frame)

        elif action == "press":
            key = kwargs.get("key")
            if not key:
                return ToolResult("Error: 'key' is required for press action", error=True)
            return service.press(kwargs.get("ref"), key, tab_index=tab_index, frame=frame)

        elif action == "go_back":
            return service.go_back(tab_index=tab_index)

        elif action == "go_forward":
            return service.go_forward(tab_index=tab_index)

        elif action == "reload":
            return service.reload(tab_index=tab_index)

        elif action == "console":
            return service.console(
                clear=bool(kwargs.get("clear")),
                limit=int(kwargs.get("limit") or 20),
                console_type=str(kwargs.get("console_type") or ""),
                since=kwargs.get("since"),
                tab_index=tab_index,
            )

        elif action == "page_errors":
            return service.page_errors(
                clear=bool(kwargs.get("clear")),
                limit=int(kwargs.get("limit") or 20),
                tab_index=tab_index,
            )

        elif action == "requests":
            return service.requests(
                clear=bool(kwargs.get("clear")),
                details=bool(kwargs.get("details")),
                body=bool(kwargs.get("body")),
                include_extensions=bool(kwargs.get("include_extensions")),
                filter_text=str(kwargs.get("filter_text") or ""),
                status=str(kwargs.get("status") or ""),
                method=str(kwargs.get("method") or ""),
                resource_type=str(kwargs.get("resource_type") or ""),
                failed_only=bool(kwargs.get("failed_only")),
                limit=int(kwargs.get("limit") or 200),
                since=kwargs.get("since"),
                tab_index=tab_index,
            )

        elif action == "request_detail":
            return service.request_detail(
                index=int(kwargs.get("index") if kwargs.get("index") is not None else -1),
                tab_index=tab_index,
            )

        elif action == "websocket":
            return service.websocket_frames(
                clear=bool(kwargs.get("clear")),
                limit=int(kwargs.get("limit") or 100),
                direction=str(kwargs.get("direction") or ""),
                url_filter=str(kwargs.get("filter_text") or ""),
                tab_index=tab_index,
            )

        elif action == "scroll":
            direction = kwargs.get("direction", "down") or "down"
            ref = kwargs.get("ref")
            return service.scroll(
                direction=direction,
                amount=int(kwargs.get("amount") or 800),
                ref=ref,
                frame=frame,
                tab_index=tab_index,
            )

        elif action == "hover":
            ref = kwargs.get("ref")
            if not ref:
                return ToolResult("Error: 'ref' is required for hover action", error=True)
            return service.hover(ref, frame=frame, tab_index=tab_index)

        elif action == "drag":
            ref = kwargs.get("ref")
            target_ref = kwargs.get("target_ref")
            if not ref or not target_ref:
                return ToolResult("Error: drag requires 'ref' and 'target_ref'", error=True)
            return service.drag(ref, target_ref, frame=frame, tab_index=tab_index)

        elif action == "select_option":
            ref = kwargs.get("ref")
            if not ref:
                return ToolResult("Error: 'ref' is required for select_option action", error=True)
            value = kwargs.get("values") if kwargs.get("values") is not None else kwargs.get("value")
            label = kwargs.get("label")
            if value is None and label is None:
                return ToolResult(
                    "Error: select_option requires 'value' (or 'values'/'label')", error=True
                )
            return service.select_option(ref, value=value, label=label,
                                         frame=frame, tab_index=tab_index)

        elif action == "upload":
            ref = kwargs.get("ref")
            path = kwargs.get("path")
            if not ref:
                return ToolResult("Error: 'ref' is required for upload action", error=True)
            if not path:
                return ToolResult("Error: 'path' is required for upload action", error=True)
            if not os.path.isabs(path):
                path = os.path.join(self.cwd, path)
            # 青少年模式：上传是把本地文件送出去的通道，默认禁用（解锁窗口内放行）
            from core.teen_mode import get_teen_mode

            _tm = get_teen_mode()
            if _tm.is_enabled() and (_tm.policy().get("browser_upload") or "deny") == "deny" \
                    and not _tm.is_unlocked():
                _tm.audit("deny", action="browser_upload",
                          target=os.path.basename(path), source="tool")
                _tm.record_denied("browser_upload")
                return ToolResult("Error: 青少年模式已开启：浏览器上传需要家长授权。", error=True)
            # P1-23：upload 把本地文件内容交给网页（外传向量），与其他写工具
            # 一样接入路径审批门：工作区内放行，越界需审批/拒绝
            resolved = self._path_policy().resolve(path)
            gate = self._path_gate([PathTarget(OP_WRITE, path, "browser.upload", resolved=resolved)])
            if gate:
                return gate
            return service.upload(ref, path, frame=frame, tab_index=tab_index)

        elif action == "fill_form":
            fields = kwargs.get("fields")
            if not fields:
                return ToolResult("Error: 'fields' (list of {ref, value}) is required for fill_form", error=True)
            return service.fill_form(fields, frame=frame, tab_index=tab_index)

        elif action == "extract":
            selector = kwargs.get("selector")
            if not selector:
                return ToolResult("Error: 'selector' is required for extract action", error=True)
            return service.extract(
                selector,
                attribute=kwargs.get("attribute", "text") or "text",
                limit=int(kwargs.get("limit") or 50),
                frame=frame,
                tab_index=tab_index,
            )

        elif action == "extract_table":
            return service.extract_table(
                index=int(kwargs.get("index") or 0),
                frame=frame,
                tab_index=tab_index,
            )

        elif action == "download":
            ref = kwargs.get("ref")
            dl_url = url or kwargs.get("url")
            save_path = kwargs.get("save_path")
            if not ref and not dl_url:
                return ToolResult("Error: download requires 'ref' (trigger) or 'url'", error=True)
            # 下载 URL 与 navigate 同一套 SSRF 策略：硬拒绝项没有批准通道，
            # 非公网地址走审批卡；ref 触发时 URL 未知，由 service 在下载事件
            # 落地后按「已批准 origin」复核。
            approved_non_public = False
            if dl_url:
                hard_deny = hard_deny_reason(dl_url)
                if hard_deny:
                    return ToolResult(f"Error: 下载被拒绝 — {hard_deny}", error=True)
                block = check_navigate_url(dl_url)
                if block:
                    did = permission_decision_id(dl_url)
                    verdict = self._permission_policy().url_verdict(
                        dl_url, decision_id=did, tool=self.name,
                    )
                    if verdict.action == "allow":
                        approved_non_public = True
                    else:
                        approval = self._pending_permission(
                            dl_url, did, [], [],
                            kind="browser:navigate", reason=block,
                            mode=verdict.action, rule=verdict.rule,
                        )
                        if not self._permission_has_channel():
                            if verdict.action == "deny":
                                return ToolResult(
                                    denied_rule_text(approval, verdict.rule), error=True)
                            return ToolResult(no_channel_text(approval), error=True)
                        return ToolResult(
                            permission_placeholder_text(approval),
                            completed=False,
                            meta={META_KEY: approval},
                        )
            if save_path:
                escape = self._relative_escape_guard(save_path)
                if escape is not None:
                    return escape
                if not os.path.isabs(save_path):
                    save_path = os.path.join(self.cwd, save_path)
            # P1-23：download 落盘路径接入审批门。未提供 save_path 时默认写入
            # 工作区临时目录，避免落到项目根触发越界审批。
            if save_path:
                target = PathTarget(
                    OP_WRITE, save_path, "browser.download",
                    resolved=self._path_policy().resolve(save_path),
                )
            else:
                default_dir = os.path.join(self.cwd, "downloads")
                target = PathTarget(
                    OP_WRITE, default_dir, "browser.download(默认临时目录)",
                    resolved=self._path_policy().resolve(default_dir),
                )
            gate = self._path_gate([target])
            if gate:
                return gate
            if not save_path:
                try:
                    os.makedirs(default_dir, exist_ok=True)
                except OSError as e:
                    return ToolResult(f"Error: cannot create download directory: {e}", error=True)
                return service.download(ref=ref, url=dl_url, save_path=None,
                                        save_dir=default_dir, tab_index=tab_index,
                                        approved_non_public=approved_non_public)
            return service.download(ref=ref, url=dl_url, save_path=save_path,
                                    tab_index=tab_index,
                                    approved_non_public=approved_non_public)

        elif action == "dialogs":
            return service.dialogs(clear=bool(kwargs.get("clear")), tab_index=tab_index)

        elif action == "get_frames":
            return service.get_frames(tab_index=tab_index)

        elif action == "get_cookies":
            return service.get_cookies(url=url, tab_index=tab_index)

        elif action == "remove_cookie":
            name = kwargs.get("name") or kwargs.get("key")
            if not name:
                return ToolResult("Error: cookie name is required for remove_cookie", error=True)
            return service.remove_cookie(
                str(name), domain=kwargs.get("domain") or None,
                path=kwargs.get("path") or None, tab_index=tab_index,
            )

        elif action == "clear_cookies":
            return service.clear_cookies(tab_index=tab_index)

        elif action == "set_cookie":
            cookie = kwargs.get("cookie")
            if not cookie:
                return ToolResult("Error: 'cookie' object is required for set_cookie action", error=True)
            return service.set_cookie(cookie, tab_index=tab_index)

        elif action == "storage_get":
            return service.storage_get(
                kind=str(kwargs.get("storage_kind") or "local"), tab_index=tab_index)

        elif action == "storage_set":
            key = kwargs.get("key")
            if not key:
                return ToolResult("Error: 'key' is required for storage set", error=True)
            return service.storage_set(
                str(kwargs.get("storage_kind") or "local"), str(key),
                str(kwargs.get("value") if kwargs.get("value") is not None else ""),
                tab_index=tab_index,
            )

        elif action == "storage_remove":
            key = kwargs.get("key")
            if not key:
                return ToolResult("Error: 'key' is required for storage remove", error=True)
            return service.storage_remove(
                str(kwargs.get("storage_kind") or "local"), str(key),
                tab_index=tab_index,
            )

        elif action == "storage_clear":
            return service.storage_clear(
                str(kwargs.get("storage_kind") or "local"), tab_index=tab_index)

        elif action == "api_request":
            if not url:
                return ToolResult("Error: 'url' is required for api_request", error=True)
            from core.browser_url_policy import check_navigate_url, hard_deny_reason

            hard_deny = hard_deny_reason(url)
            if hard_deny:
                return ToolResult(f"Error: API request rejected — {hard_deny}", error=True)
            block_reason = check_navigate_url(url)
            if block_reason:
                did = permission_decision_id(url)
                verdict = self._permission_policy().url_verdict(
                    url, decision_id=did, tool=self.name,
                )
                if verdict.action != "allow":
                    approval = self._pending_permission(
                        url, did, [], [],
                        kind="browser:navigate", reason=block_reason,
                        mode=verdict.action, rule=verdict.rule,
                    )
                    if not self._permission_has_channel():
                        if verdict.action == "deny":
                            return ToolResult(
                                denied_rule_text(approval, verdict.rule), error=True)
                        return ToolResult(no_channel_text(approval), error=True)
                    return ToolResult(
                        permission_placeholder_text(approval),
                        completed=False,
                        meta={META_KEY: approval},
                    )
            return service.api_request(
                url,
                method=str(kwargs.get("method") or "GET"),
                headers=kwargs.get("headers"),
                params=kwargs.get("params"),
                json_body=kwargs.get("json"),
                data=kwargs.get("data"),
                timeout=int(kwargs.get("timeout") or 30000),
                tab_index=tab_index,
            )

        elif action == "route":
            return service.route(
                str(kwargs.get("route_action") or ""),
                pattern=str(kwargs.get("pattern") or ""),
                status=int(kwargs.get("status") or 200),
                body=str(kwargs.get("body") or ""),
                headers=kwargs.get("headers"),
                delay_ms=int(kwargs.get("delay_ms") or 0),
                offline=kwargs.get("offline"),
                tab_index=tab_index,
            )

        elif action == "emulate":
            return service.emulate(
                width=kwargs.get("width"),
                height=kwargs.get("height"),
                color_scheme=kwargs.get("color_scheme"),
                offline=kwargs.get("offline"),
                tab_index=tab_index,
            )

        elif action == "evidence_start":
            name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(kwargs.get("name") or ""))
            return service.evidence_start(
                self.cwd, name=name.strip("._-"), tab_index=tab_index)

        elif action == "evidence_stop":
            return service.evidence_stop(tab_index=tab_index)

        elif action == "verify":
            checks = kwargs.get("checks")
            if not isinstance(checks, list) or not checks:
                return ToolResult("Error: 'checks' list is required for verify", error=True)
            return service.verify(checks, tab_index=tab_index, evidence_base=self.cwd)

        elif action == "context_new":
            state = kwargs.get("storage_state")
            if state:
                state = str(state)
                if not os.path.isabs(state):
                    state = os.path.join(self.cwd, state)
                gate = self._read_gate([state])
                if gate is not None:
                    return gate
            return service.context_new(
                name=str(kwargs.get("name") or ""),
                storage_state=state,
            )

        elif action == "context_close":
            name = str(kwargs.get("name") or "")
            if not name:
                return ToolResult("Error: 'name' is required for context close", error=True)
            return service.context_close(name)

        elif action == "context_list":
            return service.context_list()

        elif action == "context_export":
            path = str(kwargs.get("path") or "")
            if not path:
                return ToolResult("Error: 'path' is required for context export", error=True)
            if not os.path.isabs(path):
                path = os.path.join(self.cwd, path)
            gate = self._path_gate(
                [PathTarget(OP_WRITE, path, "browser.context.export",
                            resolved=os.path.realpath(path))])
            if gate is not None:
                return gate
            return service.context_export_storage(path, tab_index=tab_index)

        elif action == "screenshot":
            if screenshot_path:
                escape = self._relative_escape_guard(screenshot_path)
                if escape is not None:
                    return escape
            path = screenshot_path or os.path.join(self.cwd, "screenshot.png")
            if not os.path.isabs(path):
                path = os.path.join(self.cwd, path)
            target = PathTarget(
                OP_WRITE, path, "browser.screenshot",
                resolved=self._path_policy().resolve(path),
            )
            gate = self._path_gate([target])
            if gate:
                return gate
            # 前端按 workspace 相对路径取图；只拼 basename 会在子目录截图时 404。
            # 路径在工作区外时退回 service 的 basename 行为。
            rel = os.path.relpath(path, self.cwd).replace(os.sep, "/")
            image_url = None
            if not rel.startswith("../"):
                rel_q = quote(rel, safe="/")
                image_url = (
                    f"/api/workspaces/{self.workspace_uuid}/files/{rel_q}"
                    if self.workspace_uuid else f"/api/files/{rel_q}"
                )
            return service.screenshot(path, tab_index=tab_index, image_url=image_url)

        elif action == "save_pdf":
            if pdf_path:
                escape = self._relative_escape_guard(pdf_path)
                if escape is not None:
                    return escape
            path = pdf_path or os.path.join(self.cwd, "page.pdf")
            if not os.path.isabs(path):
                path = os.path.join(self.cwd, path)
            target = PathTarget(
                OP_WRITE, path, "browser.save_pdf",
                resolved=self._path_policy().resolve(path),
            )
            gate = self._path_gate([target])
            if gate:
                return gate
            return service.save_pdf(path, tab_index=tab_index)

        elif action == "execute":
            if not script:
                return ToolResult("Error: 'script' is required for execute action", error=True)
            return service.execute_script(script, tab_index=tab_index)

        elif action == "get_text":
            # selector 可选：给了就只返回该元素文本，不再静默忽略参数返回整页。
            raw_limit = kwargs.get("limit")
            limit = None if raw_limit is None else int(raw_limit)
            return service.get_text(tab_index=tab_index,
                                    selector=str(kwargs.get("selector") or ""),
                                    limit=limit)

        elif action == "get_links":
            raw_limit = kwargs.get("limit")
            limit = 100 if raw_limit is None else int(raw_limit)
            return service.get_links(limit=limit, tab_index=tab_index)

        elif action == "wait_for":
            selector = kwargs.get("selector")
            if not selector:
                return ToolResult("Error: 'selector' is required for wait_for action", error=True)
            timeout = kwargs.get("timeout", 10000)
            return service.wait_for(selector, timeout, tab_index=tab_index)

        elif action == "switch_tab":
            if tab_index is None:
                return ToolResult("Error: 'tab_index' is required for switch_tab action", error=True)
            return service.switch_tab(tab_index)

        elif action == "list_tabs":
            return service.list_tabs()

        elif action == "close_tab":
            # 未传 tab_index 时关闭当前活跃 tab（navigate 已返回索引，但模型可能忘传）
            return service.close_tab(tab_index)

        elif action == "reset":
            return service.reset("browser tool action",
                                 force=bool(kwargs.get("force")))

        else:
            return ToolResult(f"Error: unknown action '{action}'", error=True)

    def close(self) -> None:
        """空操作：浏览器服务是全局单例，由 AppContext.shutdown 统一关闭。

        会话淘汰/子代理结束会对每个工具调用 close()；若在此 disconnect，
        会切断所有会话共享的 page 池并误伤其他会话。
        """

