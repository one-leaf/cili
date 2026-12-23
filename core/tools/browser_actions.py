"""Browser tool - 委托给 BrowserService 进行浏览器操作。

所有 Playwright 和 Chrome 进程管理都在 core/browser/ 下。
本工具仅负责：
1. 提供 Tool 接口给 LLM 调用
2. 将操作委托给全局 BrowserService

动作分发由 ``_ACTIONS`` 表驱动：每个 action 对应一个 handler（参数校验 /
调用 service）。新增动作只需写 handler 并登记到表里。
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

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
    # 内部动作分发器的稳定标识（会话/日志）。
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


def _abs(tool: BrowserTool, path: str) -> str:
    """相对路径按工作区根（tool.cwd）解析，绝对路径直接返回。"""
    if not os.path.isabs(path):
        path = os.path.join(tool.cwd, path)
    return os.path.normpath(path)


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
    return s.navigate(url, tab_index=c.tab_index, **nav_kwargs)


def _act_snapshot(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    save_path = kw.get("save_path")
    depth = kw.get("depth")
    if depth is not None:
        depth = max(1, min(int(depth), 20))
    path = _abs(tool, str(save_path)) if save_path else None
    return c.service.snapshot(tab_index=c.tab_index, frame=c.frame, depth=depth,
                              boxes=bool(kw.get("boxes")), save_path=path,
                              target=kw.get("target"))


def _act_find(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    pattern = kw.get("pattern")
    if not pattern:
        return _err("Error: 'pattern' is required for find action")
    save_path = kw.get("save_path")
    path = _abs(tool, str(save_path)) if save_path else None
    return c.service.find(
        pattern, tab_index=c.tab_index, frame=c.frame,
        max_results=kw.get("max_results"), save_path=path,
        ignore_case=bool(kw.get("ignore_case", True)),
    )


def _act_click(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    ref = kw.get("ref")
    if not ref:
        return _err("Error: 'target' is required for click action")
    button = kw.get("button", "left") or "left"
    return c.service.click(
        ref, button=button, tab_index=c.tab_index, frame=c.frame,
        double_click=bool(kw.get("double_click")),
        modifiers=kw.get("modifiers"),
    )


def _act_fill(tool: BrowserTool, c: _Call) -> ToolResult:
    ref, text = c.kw.get("ref"), c.kw.get("text")
    if not ref:
        return _err("Error: 'target' is required for fill action")
    if text is None:
        return _err("Error: 'text' is required for fill action")
    return c.service.fill(ref, text, tab_index=c.tab_index, frame=c.frame,
                          submit=bool(c.kw.get("submit")))


def _act_type(tool: BrowserTool, c: _Call) -> ToolResult:
    ref, text = c.kw.get("ref"), c.kw.get("text")
    if not ref:
        return _err("Error: 'target' is required for type action")
    if text is None:
        return _err("Error: 'text' is required for type action")
    return c.service.type(ref, text, tab_index=c.tab_index, frame=c.frame,
                          submit=bool(c.kw.get("submit")))


def _act_press(tool: BrowserTool, c: _Call) -> ToolResult:
    key = c.kw.get("key")
    if not key:
        return _err("Error: 'key' is required for press action")
    return c.service.press(c.kw.get("ref"), key, tab_index=c.tab_index, frame=c.frame)


def _act_console(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    save_path = kw.get("save_path")
    path = _abs(tool, str(save_path)) if save_path else None
    return c.service.console(
        clear=bool(kw.get("clear")),
        limit=int(kw.get("limit") or 100),
        level=str(kw.get("level") or "info"),
        all_messages=bool(kw.get("all_messages")),
        since=kw.get("since"),
        save_path=path,
        console_type=str(kw.get("console_type") or ""),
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
        return _err("Error: 'target' is required for hover action")
    return c.service.hover(ref, frame=c.frame, tab_index=c.tab_index)


def _act_drag(tool: BrowserTool, c: _Call) -> ToolResult:
    ref, target_ref = c.kw.get("ref"), c.kw.get("target_ref")
    if not ref or not target_ref:
        return _err("Error: drag requires 'startTarget' and 'endTarget'")
    return c.service.drag(ref, target_ref, frame=c.frame, tab_index=c.tab_index)


def _act_select_option(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    ref = kw.get("ref")
    if not ref:
        return _err("Error: 'target' is required for select_option action")
    value = kw.get("values") if kw.get("values") else kw.get("value")
    label = kw.get("label")
    if value is None and label is None:
        return _err("Error: select_option requires 'values' (or 'value'/'label')")
    return c.service.select_option(ref, value=value, label=label,
                                  frame=c.frame, tab_index=c.tab_index)


def _act_upload(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    ref = kw.get("ref")
    raw_paths = kw.get("paths")
    if raw_paths is None:
        paths: list[str] = []
    elif isinstance(raw_paths, str):
        paths = [_abs(tool, raw_paths)]
    else:
        paths = [_abs(tool, str(p)) for p in raw_paths]
    return c.service.upload(ref, paths=paths, frame=c.frame, tab_index=c.tab_index)


def _act_drop(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    ref = kw.get("ref")
    if not ref:
        return _err("Error: 'target' is required for drop action")
    paths = [_abs(tool, str(p)) for p in (kw.get("paths") or [])]
    data = kw.get("data")
    if not paths and not data:
        return _err("Error: drop requires 'paths' or 'data'")
    return c.service.drop(ref, paths=paths, data=data, frame=c.frame,
                          tab_index=c.tab_index)


def _act_fill_form(tool: BrowserTool, c: _Call) -> ToolResult:
    fields = c.kw.get("fields")
    if not fields:
        return _err("Error: 'fields' is required for fill_form")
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
    timeout_ms = kw.get("timeout_ms")
    if not ref and not dl_url:
        return _err("Error: download requires 'target' (trigger) or 'url'")
    if save_path:
        return c.service.download(ref=ref, url=dl_url,
                                  save_path=_abs(tool, str(save_path)),
                                  timeout_ms=timeout_ms, tab_index=c.tab_index)
    default_dir = os.path.join(tool.cwd, "downloads")
    try:
        os.makedirs(default_dir, exist_ok=True)
    except OSError as e:
        return _err(f"Error: cannot create download directory: {e}")
    return c.service.download(ref=ref, url=dl_url, save_path=None,
                              save_dir=default_dir, timeout_ms=timeout_ms,
                              tab_index=c.tab_index)


def _act_dialogs(tool: BrowserTool, c: _Call) -> ToolResult:
    return c.service.dialogs(clear=bool(c.kw.get("clear")), tab_index=c.tab_index)


def _act_handle_dialog(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    return c.service.handle_dialog(
        accept=bool(kw.get("accept")),
        prompt_text=kw.get("prompt_text"),
        tab_index=c.tab_index,
        list_only=bool(kw.get("list_only")),
        clear=bool(kw.get("clear")),
    )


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


def _act_clear_cookies(tool: BrowserTool, c: _Call) -> ToolResult:
    return c.service.clear_cookies(
        tab_index=c.tab_index, confirm=bool(c.kw.get("confirm")))


def _act_api_request(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    if not c.url:
        return _err("Error: 'url' is required for api_request")
    timeout = kw.get("timeout_ms")
    if timeout is None:
        timeout = kw.get("timeout")
    if timeout is None:
        timeout = 30000
    return c.service.api_request(
        c.url,
        method=str(kw.get("method") or "GET"),
        headers=kw.get("headers"),
        params=kw.get("params"),
        json_body=kw.get("json"),
        data=kw.get("data"),
        timeout=int(timeout),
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


def _act_resize(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    if kw.get("width") is None or kw.get("height") is None:
        return _err("Error: resize requires 'width' and 'height'")
    return c.service.resize(int(kw["width"]), int(kw["height"]),
                            tab_index=c.tab_index)


def _act_emulate_media(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    return c.service.emulate_media(
        color_scheme=kw.get("color_scheme"),
        reduced_motion=kw.get("reduced_motion"),
        forced_colors=kw.get("forced_colors"),
        contrast=kw.get("contrast"),
        media=kw.get("media"),
        tab_index=c.tab_index,
    )


def _act_set_offline(tool: BrowserTool, c: _Call) -> ToolResult:
    return c.service.set_offline(bool(c.kw.get("offline")), tab_index=c.tab_index)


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
        state = _abs(tool, str(state))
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
    context_name = str(c.kw.get("name") or "")
    return c.service.context_export_storage(
        _abs(tool, path), tab_index=c.tab_index, context_name=context_name)


def _act_screenshot(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    img_type = str(kw.get("image_type") or "").lower()
    raw = c.screenshot_path
    if raw:
        path = _abs(tool, str(raw))
    else:
        ext = {"jpeg": "jpg", "webp": "webp"}.get(img_type, "png")
        path = os.path.join(tool.cwd, f"screenshot.{ext}")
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
    return c.service.screenshot(
        path, tab_index=c.tab_index, image_url=image_url,
        target=kw.get("target"), frame=c.frame,
        full_page=bool(kw.get("full_page")),
        image_type=kw.get("image_type"),
        scale=str(kw.get("scale") or "css"),
        omit_background=bool(kw.get("omit_background")),
    )


def _act_save_pdf(tool: BrowserTool, c: _Call) -> ToolResult:
    raw = c.pdf_path or os.path.join(tool.cwd, "page.pdf")
    path = _abs(tool, str(raw))
    return c.service.save_pdf(path, tab_index=c.tab_index)


def _act_execute(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    script = c.script if c.script is not None else kw.get("script")
    if script is None or script == "":
        return _err("Error: 'function' is required for evaluate action")
    save_path = kw.get("save_path")
    path = _abs(tool, str(save_path)) if save_path else None
    return c.service.execute_script(
        script, tab_index=c.tab_index, target=kw.get("target"),
        frame=c.frame, fmt=kw.get("fmt"), save_path=path,
    )


def _act_run_code(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    code = str(kw.get("code") or "")
    filename = kw.get("filename")
    if filename:
        path = _abs(tool, str(filename))
        try:
            with open(path, "r", encoding="utf-8") as f:
                code = f.read()
        except OSError as e:
            return _err(f"Error: cannot read code file '{path}': {e}")
    if not code.strip():
        return _err("Error: run_code_unsafe requires 'code' or 'filename'")
    return c.service.run_code(code, tab_index=c.tab_index)


def _act_close(tool: BrowserTool, c: _Call) -> ToolResult:
    return c.service.close_browser()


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
    kw = c.kw
    selector = kw.get("selector")
    text = kw.get("text")
    text_gone = kw.get("text_gone")
    time_s = kw.get("time_s")
    if not selector and text is None and text_gone is None and time_s is None:
        return _err("Error: wait_for requires selector, text, textGone, or time")
    timeout = kw.get("timeout_ms")
    timeout = 10000 if timeout is None else int(timeout)
    return c.service.wait_for(selector, timeout, tab_index=c.tab_index,
                              text=text, text_gone=text_gone, time_s=time_s)


def _act_tabs_new(tool: BrowserTool, c: _Call) -> ToolResult:
    kw = c.kw
    url = c.url or kw.get("url")
    isolated = kw.get("isolated_context")
    isolated_name = str(isolated).strip() if isolated else ""
    if isolated_name and isolated_name != "default":
        res = c.service.new_tab(isolated_context=isolated_name)
        if res.error:
            return res
        idx = (res.meta or {}).get("tab_index") if isinstance(res.meta, dict) else None
        if url:
            if idx is None:
                return res
            return c.service.navigate(url, tab_index=idx)
        return res
    if url:
        return c.service.navigate(url)
    return c.service.new_tab()


def _act_switch_tab(tool: BrowserTool, c: _Call) -> ToolResult:
    if c.tab_index is None:
        return _err("Error: 'index' is required for tabs action=select")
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
    "drop": _act_drop,
    "fill_form": _act_fill_form,
    "extract": _act_extract,
    "extract_table": _act_extract_table,
    "download": _act_download,
    "dialogs": _act_dialogs,
    "handle_dialog": _act_handle_dialog,
    "get_frames": lambda t, c: c.service.get_frames(tab_index=c.tab_index),
    "get_cookies": lambda t, c: c.service.get_cookies(url=c.url, tab_index=c.tab_index),
    "remove_cookie": _act_remove_cookie,
    "clear_cookies": _act_clear_cookies,
    "set_cookie": _act_set_cookie,
    "storage_get": _act_storage_get,
    "storage_set": _act_storage_set,
    "storage_remove": _act_storage_remove,
    "storage_clear": _act_storage_clear,
    "api_request": _act_api_request,
    "route": _act_route,
    "resize": _act_resize,
    "emulate_media": _act_emulate_media,
    "set_offline": _act_set_offline,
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
    "run_code": _act_run_code,
    "close": _act_close,
    "get_text": _act_get_text,
    "get_links": _act_get_links,
    "wait_for": _act_wait_for,
    "tabs_new": _act_tabs_new,
    "switch_tab": _act_switch_tab,
    "list_tabs": lambda t, c: c.service.list_tabs(),
    "close_tab": lambda t, c: c.service.close_tab(c.tab_index),
    "reset": _act_reset,
}
