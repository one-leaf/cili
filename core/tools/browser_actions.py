"""Browser tool - 委托给 BrowserService 进行浏览器操作。

所有 Playwright 和 Chrome 进程管理已迁移到 core/browser_service.py。
本工具仅负责：
1. 提供 Tool 接口给 LLM 调用
2. 将操作委托给全局 BrowserService

动作分发由 ``_ACTIONS`` 表驱动：每个 action 对应一个 handler（参数校验 /
门禁 / 调用 service）。新增动作只需写 handler 并登记到表里。
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from core.security.tool_gate import PathFence
from core.tools.base import Tool
from core.tools.result import ToolResult


@dataclass
class _Call:
    """一次动作分发的公共参数。"""

    service: Any
    action: str
    url: str | None
    script: str | None
    screenshot_path: str | None
    pdf_path: str | None
    tab_index: int | None
    frame: Any
    kw: dict[str, Any]


class BrowserTool(Tool):
    # 内部动作分发器的稳定标识；导航审批规则按此名归档，改名会让旧 allow 规则失效。
    name = "browser"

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
        from core.browser.browser_service import get_service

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
        # 懒导入避免 core.browser.browser_service → core.tools.base 触发 registry 的循环依赖
        from core.browser.browser_service import get_service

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

        handler = _ACTIONS.get(action)
        if handler is None:
            return ToolResult(f"Error: unknown action '{action}'", error=True)
        call = _Call(
            service=service, action=action, url=url, script=script,
            screenshot_path=screenshot_path, pdf_path=pdf_path,
            tab_index=tab_index, frame=frame, kw=kwargs,
        )
        return handler(self, call)

    def close(self) -> None:
        """空操作：浏览器服务是全局单例，由 AppContext.shutdown 统一关闭。

        会话淘汰/子代理结束会对每个工具调用 close()；若在此 disconnect，
        会切断所有会话共享的 page 池并误伤其他会话。
        """
        pass


# ─── 动作 handlers ──────────────────────────────────────────────────

_Handler = Callable[[BrowserTool, _Call], ToolResult]


def _err(msg: str) -> ToolResult:
    return ToolResult(msg, error=True)


def _act_navigate(tool: BrowserTool, c: _Call) -> ToolResult:
    kw, url, s = c.kw, c.url, c.service
    if not url:
        return _err("Error: 'url' is required for navigate action")
    wait_until = str(kw.get("wait_until") or "load")
    if wait_until not in ("load", "domcontentloaded", "networkidle", "commit"):
        return _err(
            f"Error: invalid wait_until '{wait_until}' "
            "(load | domcontentloaded | networkidle | commit)"
        )
    try:
        nav_timeout_ms = int(kw.get("timeout_ms") or 60000)
    except (TypeError, ValueError):
        return _err("Error: 'timeout_ms' must be an integer")
    nav_timeout_ms = max(1000, min(nav_timeout_ms, 300000))
    # 只在显式传入时覆盖服务默认值，避免改变原有 navigate 行为。
    nav_kwargs = {}
    if kw.get("wait_until"):
        nav_kwargs["wait_until"] = wait_until
    if kw.get("timeout_ms") is not None:
        nav_kwargs["timeout_ms"] = nav_timeout_ms
    # 硬拒绝项（scheme 白名单、云元数据端点）不提供批准通道：
    # 批准卡只用于「访问非公网地址」，不能连带解锁 file:// 读取本地文件
    # 或云元数据端点。SSRF 判定与放行标记都收在 url_intent 里。
    approved, gate = tool._gate().url_intent(url, tool_name=tool.name)
    if gate is not None:
        return gate
    if approved:
        return s.navigate(url, tab_index=c.tab_index, approved_non_public=True, **nav_kwargs)
    return s.navigate(url, tab_index=c.tab_index, **nav_kwargs)


def _act_snapshot(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    save_path = kw.get("save_path")
    depth = kw.get("depth")
    if depth is not None:
        depth = max(1, min(int(depth), 20))
    if save_path:
        path, gate = PathFence(tool._gate()).write_intent(str(save_path), "browser.snapshot")
        if gate is not None:
            return gate
    else:
        path = None
    return c.service.snapshot(tab_index=c.tab_index, frame=c.frame, depth=depth,
                              boxes=bool(kw.get("boxes")), save_path=path)


def _act_find(tool: BrowserTool, c: _Call) -> ToolResult:
    pattern = c.kw.get("pattern")
    if not pattern:
        return _err("Error: 'pattern' is required for find action")
    return c.service.find(pattern, tab_index=c.tab_index, frame=c.frame)


def _act_click(tool: BrowserTool, c: _Call) -> ToolResult:
    ref = c.kw.get("ref")
    if not ref:
        return _err("Error: 'ref' is required for click action")
    button = c.kw.get("button", "left") or "left"
    return c.service.click(ref, button=button, tab_index=c.tab_index, frame=c.frame)


def _act_fill(tool: BrowserTool, c: _Call) -> ToolResult:
    ref, text = c.kw.get("ref"), c.kw.get("text")
    if not ref:
        return _err("Error: 'ref' is required for fill action")
    if text is None:
        return _err("Error: 'text' is required for fill action")
    return c.service.fill(ref, text, tab_index=c.tab_index, frame=c.frame)


def _act_type(tool: BrowserTool, c: _Call) -> ToolResult:
    ref, text = c.kw.get("ref"), c.kw.get("text")
    if not ref:
        return _err("Error: 'ref' is required for type action")
    if text is None:
        return _err("Error: 'text' is required for type action")
    return c.service.type(ref, text, tab_index=c.tab_index, frame=c.frame)


def _act_press(tool: BrowserTool, c: _Call) -> ToolResult:
    key = c.kw.get("key")
    if not key:
        return _err("Error: 'key' is required for press action")
    return c.service.press(c.kw.get("ref"), key, tab_index=c.tab_index, frame=c.frame)


def _act_console(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    return c.service.console(
        clear=bool(kw.get("clear")),
        limit=int(kw.get("limit") or 20),
        console_type=str(kw.get("console_type") or ""),
        since=kw.get("since"),
        tab_index=c.tab_index,
    )


def _act_page_errors(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    return c.service.page_errors(
        clear=bool(kw.get("clear")),
        limit=int(kw.get("limit") or 20),
        tab_index=c.tab_index,
    )


def _act_requests(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    return c.service.requests(
        clear=bool(kw.get("clear")),
        details=bool(kw.get("details")),
        body=bool(kw.get("body")),
        include_extensions=bool(kw.get("include_extensions")),
        filter_text=str(kw.get("filter_text") or ""),
        status=str(kw.get("status") or ""),
        method=str(kw.get("method") or ""),
        resource_type=str(kw.get("resource_type") or ""),
        failed_only=bool(kw.get("failed_only")),
        limit=int(kw.get("limit") or 200),
        since=kw.get("since"),
        tab_index=c.tab_index,
    )


def _act_request_detail(tool: BrowserTool, c: _Call) -> ToolResult:
    index = c.kw.get("index")
    return c.service.request_detail(
        index=int(index if index is not None else -1),
        tab_index=c.tab_index,
    )


def _act_websocket(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    return c.service.websocket_frames(
        clear=bool(kw.get("clear")),
        limit=int(kw.get("limit") or 100),
        direction=str(kw.get("direction") or ""),
        url_filter=str(kw.get("filter_text") or ""),
        tab_index=c.tab_index,
    )


def _act_scroll(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    direction = kw.get("direction", "down") or "down"
    return c.service.scroll(
        direction=direction,
        amount=int(kw.get("amount") or 800),
        ref=kw.get("ref"),
        frame=c.frame,
        tab_index=c.tab_index,
    )


def _act_hover(tool: BrowserTool, c: _Call) -> ToolResult:
    ref = c.kw.get("ref")
    if not ref:
        return _err("Error: 'ref' is required for hover action")
    return c.service.hover(ref, frame=c.frame, tab_index=c.tab_index)


def _act_drag(tool: BrowserTool, c: _Call) -> ToolResult:
    ref, target_ref = c.kw.get("ref"), c.kw.get("target_ref")
    if not ref or not target_ref:
        return _err("Error: drag requires 'ref' and 'target_ref'")
    return c.service.drag(ref, target_ref, frame=c.frame, tab_index=c.tab_index)


def _act_select_option(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    ref = kw.get("ref")
    if not ref:
        return _err("Error: 'ref' is required for select_option action")
    value = kw.get("values") if kw.get("values") is not None else kw.get("value")
    label = kw.get("label")
    if value is None and label is None:
        return _err("Error: select_option requires 'value' (or 'values'/'label')")
    return c.service.select_option(ref, value=value, label=label,
                                  frame=c.frame, tab_index=c.tab_index)


def _act_upload(tool: BrowserTool, c: _Call) -> ToolResult:
    ref, path = c.kw.get("ref"), c.kw.get("path")
    if not ref:
        return _err("Error: 'ref' is required for upload action")
    if not path:
        return _err("Error: 'path' is required for upload action")
    if not os.path.isabs(path):
        path = os.path.join(tool.cwd, path)
    # 青少年模式：上传是把本地文件送出去的通道，默认禁用（解锁窗口内放行）
    from core.teen.teen_mode import get_teen_mode

    _tm = get_teen_mode()
    if _tm.is_enabled() and (_tm.policy().get("browser_upload") or "deny") == "deny" \
            and not _tm.is_unlocked():
        _tm.audit("deny", action="browser_upload",
                  target=os.path.basename(path), source="tool")
        _tm.record_denied("browser_upload")
        return _err("Error: 青少年模式已开启：浏览器上传需要家长授权。")
    # P1-23：upload 把本地文件内容交给网页（外传向量），与其他写工具
    # 一样接入路径审批门：工作区内放行，越界需审批/拒绝
    path, gate = PathFence(tool._gate(), action="browser.upload").write_intent(
        path, "browser.upload")
    if gate:
        return gate
    return c.service.upload(ref, path, frame=c.frame, tab_index=c.tab_index)


def _act_fill_form(tool: BrowserTool, c: _Call) -> ToolResult:
    fields = c.kw.get("fields")
    if not fields:
        return _err("Error: 'fields' (list of {ref, value}) is required for fill_form")
    return c.service.fill_form(fields, frame=c.frame, tab_index=c.tab_index)


def _act_extract(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    selector = kw.get("selector")
    if not selector:
        return _err("Error: 'selector' is required for extract action")
    return c.service.extract(
        selector,
        attribute=kw.get("attribute", "text") or "text",
        limit=int(kw.get("limit") or 50),
        frame=c.frame,
        tab_index=c.tab_index,
    )


def _act_extract_table(tool: BrowserTool, c: _Call) -> ToolResult:
    return c.service.extract_table(
        index=int(c.kw.get("index") or 0),
        frame=c.frame,
        tab_index=c.tab_index,
    )


def _act_download(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    ref = kw.get("ref")
    dl_url = c.url or kw.get("url")
    save_path = kw.get("save_path")
    if not ref and not dl_url:
        return _err("Error: download requires 'ref' (trigger) or 'url'")
    # 下载 URL 与 navigate 同一套 SSRF 策略：硬拒绝项没有批准通道，
    # 非公网地址走审批卡；ref 触发时 URL 未知，由 service 在下载事件
    # 落地后按「已批准 origin」复核。
    approved_non_public = False
    if dl_url:
        approved_non_public, gate = tool._gate().url_intent(
            dl_url, tool_name=tool.name, deny_label="下载被拒绝",
        )
        if gate is not None:
            return gate
    fence = PathFence(tool._gate())
    # P1-23：download 落盘路径接入审批门。未提供 save_path 时默认写入
    # 工作区临时目录，避免落到项目根触发越界审批。
    if save_path:
        # 原始相对路径交给门禁（``..`` 要在拼接前判定）；解析值按 cwd 拼，
        # 保持历史口径（``~`` 不展开成家目录）。
        resolved = save_path if os.path.isabs(save_path) else os.path.join(
            tool.cwd, save_path)
        save_path, gate = fence.write_intent(
            save_path, "browser.download", resolved=resolved)
    else:
        default_dir = os.path.join(tool.cwd, "downloads")
        _, gate = fence.write_intent(
            default_dir, "browser.download(默认临时目录)",
        )
    if gate:
        return gate
    if not save_path:
        try:
            os.makedirs(default_dir, exist_ok=True)
        except OSError as e:
            return _err(f"Error: cannot create download directory: {e}")
        return c.service.download(ref=ref, url=dl_url, save_path=None,
                                  save_dir=default_dir, tab_index=c.tab_index,
                                  approved_non_public=approved_non_public)
    return c.service.download(ref=ref, url=dl_url, save_path=save_path,
                              tab_index=c.tab_index,
                              approved_non_public=approved_non_public)


def _act_dialogs(tool: BrowserTool, c: _Call) -> ToolResult:
    return c.service.dialogs(clear=bool(c.kw.get("clear")), tab_index=c.tab_index)


def _act_remove_cookie(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    name = kw.get("name") or kw.get("key")
    if not name:
        return _err("Error: cookie name is required for remove_cookie")
    return c.service.remove_cookie(
        str(name), domain=kw.get("domain") or None,
        path=kw.get("path") or None, tab_index=c.tab_index,
    )


def _act_set_cookie(tool: BrowserTool, c: _Call) -> ToolResult:
    cookie = c.kw.get("cookie")
    if not cookie:
        return _err("Error: 'cookie' object is required for set_cookie action")
    return c.service.set_cookie(cookie, tab_index=c.tab_index)


def _act_storage_get(tool: BrowserTool, c: _Call) -> ToolResult:
    return c.service.storage_get(
        kind=str(c.kw.get("storage_kind") or "local"), tab_index=c.tab_index)


def _act_storage_set(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    key = kw.get("key")
    if not key:
        return _err("Error: 'key' is required for storage set")
    return c.service.storage_set(
        str(kw.get("storage_kind") or "local"), str(key),
        str(kw.get("value") if kw.get("value") is not None else ""),
        tab_index=c.tab_index,
    )


def _act_storage_remove(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    key = kw.get("key")
    if not key:
        return _err("Error: 'key' is required for storage remove")
    return c.service.storage_remove(
        str(kw.get("storage_kind") or "local"), str(key),
        tab_index=c.tab_index,
    )


def _act_storage_clear(tool: BrowserTool, c: _Call) -> ToolResult:
    return c.service.storage_clear(
        str(c.kw.get("storage_kind") or "local"), tab_index=c.tab_index)


def _act_api_request(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    if not c.url:
        return _err("Error: 'url' is required for api_request")
    _, gate = tool._gate().url_intent(
        c.url, tool_name=tool.name, deny_label="API request rejected",
    )
    if gate is not None:
        return gate
    return c.service.api_request(
        c.url,
        method=str(kw.get("method") or "GET"),
        headers=kw.get("headers"),
        params=kw.get("params"),
        json_body=kw.get("json"),
        data=kw.get("data"),
        timeout=int(kw.get("timeout") or 30000),
        tab_index=c.tab_index,
    )


def _act_route(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    return c.service.route(
        str(kw.get("route_action") or ""),
        pattern=str(kw.get("pattern") or ""),
        status=int(kw.get("status") or 200),
        body=str(kw.get("body") or ""),
        headers=kw.get("headers"),
        delay_ms=int(kw.get("delay_ms") or 0),
        offline=kw.get("offline"),
        tab_index=c.tab_index,
    )


def _act_emulate(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    return c.service.emulate(
        width=kw.get("width"),
        height=kw.get("height"),
        color_scheme=kw.get("color_scheme"),
        offline=kw.get("offline"),
        tab_index=c.tab_index,
    )


def _act_evidence_start(tool: BrowserTool, c: _Call) -> ToolResult:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(c.kw.get("name") or ""))
    return c.service.evidence_start(
        tool.cwd, name=name.strip("._-"), tab_index=c.tab_index)


def _act_verify(tool: BrowserTool, c: _Call) -> ToolResult:
    checks = c.kw.get("checks")
    if not isinstance(checks, list) or not checks:
        return _err("Error: 'checks' list is required for verify")
    return c.service.verify(checks, tab_index=c.tab_index, evidence_base=tool.cwd)


def _act_context_new(tool: BrowserTool, c: _Call) -> ToolResult:
    state = c.kw.get("storage_state")
    if state:
        state = str(state)
        if not os.path.isabs(state):
            state = os.path.join(tool.cwd, state)
        _, gate = PathFence(tool._gate(), read=True).read_intent(state)
        if gate is not None:
            return gate
    return c.service.context_new(
        name=str(c.kw.get("name") or ""),
        storage_state=state,
    )


def _act_context_close(tool: BrowserTool, c: _Call) -> ToolResult:
    name = str(c.kw.get("name") or "")
    if not name:
        return _err("Error: 'name' is required for context close")
    return c.service.context_close(name)


def _act_context_export(tool: BrowserTool, c: _Call) -> ToolResult:
    path = str(c.kw.get("path") or "")
    if not path:
        return _err("Error: 'path' is required for context export")
    if not os.path.isabs(path):
        path = os.path.join(tool.cwd, path)
    _, gate = PathFence(tool._gate()).write_intent(path, "browser.context.export")
    if gate is not None:
        return gate
    return c.service.context_export_storage(path, tab_index=c.tab_index)


def _act_screenshot(tool: BrowserTool, c: _Call) -> ToolResult:
    fence = PathFence(tool._gate(), action="browser.screenshot")
    raw = c.screenshot_path or os.path.join(tool.cwd, "screenshot.png")
    resolved = raw if os.path.isabs(raw) else os.path.join(tool.cwd, raw)
    path, gate = fence.write_intent(raw, "browser.screenshot", resolved=resolved)
    if gate:
        return gate
    # 前端按 workspace 相对路径取图；只拼 basename 会在子目录截图时 404。
    # 路径在工作区外时退回 service 的 basename 行为。
    rel = os.path.relpath(path, tool.cwd).replace(os.sep, "/")
    image_url = None
    if not rel.startswith("../"):
        rel_q = quote(rel, safe="/")
        image_url = (
            f"/api/workspaces/{tool.workspace_uuid}/files/{rel_q}"
            if tool.workspace_uuid else f"/api/files/{rel_q}"
        )
    return c.service.screenshot(path, tab_index=c.tab_index, image_url=image_url)


def _act_save_pdf(tool: BrowserTool, c: _Call) -> ToolResult:
    fence = PathFence(tool._gate(), action="browser.save_pdf")
    raw = c.pdf_path or os.path.join(tool.cwd, "page.pdf")
    resolved = raw if os.path.isabs(raw) else os.path.join(tool.cwd, raw)
    path, gate = fence.write_intent(raw, "browser.save_pdf", resolved=resolved)
    if gate:
        return gate
    return c.service.save_pdf(path, tab_index=c.tab_index)


def _act_execute(tool: BrowserTool, c: _Call) -> ToolResult:
    if not c.script:
        return _err("Error: 'script' is required for execute action")
    return c.service.execute_script(c.script, tab_index=c.tab_index)


def _act_get_text(tool: BrowserTool, c: _Call) -> ToolResult:
    # selector 可选：给了就只返回该元素文本，不再静默忽略参数返回整页。
    raw_limit = c.kw.get("limit")
    limit = None if raw_limit is None else int(raw_limit)
    return c.service.get_text(tab_index=c.tab_index,
                              selector=str(c.kw.get("selector") or ""),
                              limit=limit)


def _act_get_links(tool: BrowserTool, c: _Call) -> ToolResult:
    raw_limit = c.kw.get("limit")
    limit = 100 if raw_limit is None else int(raw_limit)
    return c.service.get_links(limit=limit, tab_index=c.tab_index)


def _act_wait_for(tool: BrowserTool, c: _Call) -> ToolResult:
    selector = c.kw.get("selector")
    if not selector:
        return _err("Error: 'selector' is required for wait_for action")
    timeout = c.kw.get("timeout", 10000)
    return c.service.wait_for(selector, timeout, tab_index=c.tab_index)


def _act_switch_tab(tool: BrowserTool, c: _Call) -> ToolResult:
    if c.tab_index is None:
        return _err("Error: 'tab_index' is required for switch_tab action")
    return c.service.switch_tab(c.tab_index)


def _act_reset(tool: BrowserTool, c: _Call) -> ToolResult:
    return c.service.reset("browser tool action", force=bool(c.kw.get("force")))


_ACTIONS: dict[str, _Handler] = {
    "navigate": _act_navigate,
    "snapshot": _act_snapshot,
    "find": _act_find,
    "click": _act_click,
    "fill": _act_fill,
    "type": _act_type,
    "press": _act_press,
    "go_back": lambda t, c: c.service.go_back(tab_index=c.tab_index),
    "go_forward": lambda t, c: c.service.go_forward(tab_index=c.tab_index),
    "reload": lambda t, c: c.service.reload(tab_index=c.tab_index),
    "console": _act_console,
    "page_errors": _act_page_errors,
    "requests": _act_requests,
    "request_detail": _act_request_detail,
    "websocket": _act_websocket,
    "scroll": _act_scroll,
    "hover": _act_hover,
    "drag": _act_drag,
    "select_option": _act_select_option,
    "upload": _act_upload,
    "fill_form": _act_fill_form,
    "extract": _act_extract,
    "extract_table": _act_extract_table,
    "download": _act_download,
    "dialogs": _act_dialogs,
    "get_frames": lambda t, c: c.service.get_frames(tab_index=c.tab_index),
    "get_cookies": lambda t, c: c.service.get_cookies(url=c.url, tab_index=c.tab_index),
    "remove_cookie": _act_remove_cookie,
    "clear_cookies": lambda t, c: c.service.clear_cookies(tab_index=c.tab_index),
    "set_cookie": _act_set_cookie,
    "storage_get": _act_storage_get,
    "storage_set": _act_storage_set,
    "storage_remove": _act_storage_remove,
    "storage_clear": _act_storage_clear,
    "api_request": _act_api_request,
    "route": _act_route,
    "emulate": _act_emulate,
    "evidence_start": _act_evidence_start,
    "evidence_stop": lambda t, c: c.service.evidence_stop(tab_index=c.tab_index),
    "verify": _act_verify,
    "context_new": _act_context_new,
    "context_close": _act_context_close,
    "context_list": lambda t, c: c.service.context_list(),
    "context_export": _act_context_export,
    "screenshot": _act_screenshot,
    "save_pdf": _act_save_pdf,
    "execute": _act_execute,
    "get_text": _act_get_text,
    "get_links": _act_get_links,
    "wait_for": _act_wait_for,
    "switch_tab": _act_switch_tab,
    "list_tabs": lambda t, c: c.service.list_tabs(),
    "close_tab": lambda t, c: c.service.close_tab(c.tab_index),
    "reset": _act_reset,
}
