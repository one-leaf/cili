"""browser_* 工具集：参数映射与 schema 契约测试（MCP 同名优先版）。"""

from __future__ import annotations

from unittest.mock import MagicMock

from core.tools.browser import BROWSER_TOOL_CLASSES
from core.tools.browser.tools import (
    BrowserClickTool,
    BrowserCloseTool,
    BrowserConsoleMessagesTool,
    BrowserDebugTool,
    BrowserDragTool,
    BrowserDropTool,
    BrowserEmulateMediaTool,
    BrowserEvaluateTool,
    BrowserExtractTool,
    BrowserFileUploadTool,
    BrowserFillFormTool,
    BrowserFindTool,
    BrowserHandleDialogTool,
    BrowserHoverTool,
    BrowserNavigateBackTool,
    BrowserNavigateTool,
    BrowserObserveTool,
    BrowserPressKeyTool,
    BrowserResizeTool,
    BrowserRunCodeUnsafeTool,
    BrowserSelectOptionTool,
    BrowserSnapshotTool,
    BrowserTabsTool,
    BrowserTakeScreenshotTool,
    BrowserTypeTool,
    BrowserWaitForTool,
)


def _tool(cls):
    tool = cls(cwd=".")
    tool._actions = MagicMock()
    return tool


class TestWrapperMapping:
    def test_navigate_passes_wait_options(self):
        tool = _tool(BrowserNavigateTool)
        tool.execute(url="https://x", wait_until="domcontentloaded", timeout_ms=1000,
                     tab_index=2)
        tool._actions.execute.assert_called_once_with(
            action="navigate", url="https://x", tab_index=2,
            wait_until="domcontentloaded", timeout_ms=1000,
        )

    def test_navigate_back(self):
        tool = _tool(BrowserNavigateBackTool)
        tool.execute(tab_index=2)
        tool._actions.execute.assert_called_once_with(action="go_back", tab_index=2)

    def test_snapshot_options(self):
        tool = _tool(BrowserSnapshotTool)
        tool.execute(target="e1", depth=3, boxes=True, filename="snap.txt", tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="snapshot", target="e1", depth=3, boxes=True, save_path="snap.txt",
            tab_index=1, frame=None,
        )

    def test_find_text_and_regex(self):
        tool = _tool(BrowserFindTool)
        tool.execute(text="Sign.in", maxResults=5, filename="out.txt", tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="find", pattern=r"Sign\.in", ignore_case=True, max_results=5,
            save_path="out.txt", tab_index=1, frame=None,
        )
        tool._actions.reset_mock()
        tool.execute(regex="/error/i")
        tool._actions.execute.assert_called_once_with(
            action="find", pattern="error", ignore_case=True, max_results=None,
            save_path=None, tab_index=None, frame=None,
        )
        tool._actions.reset_mock()
        tool.execute(regex="E\\d+")
        tool._actions.execute.assert_called_once_with(
            action="find", pattern="E\\d+", ignore_case=False, max_results=None,
            save_path=None, tab_index=None, frame=None,
        )

    def test_find_requires_exactly_one(self):
        tool = _tool(BrowserFindTool)
        assert tool.execute().error
        assert tool.execute(text="a", regex="b").error
        tool._actions.execute.assert_not_called()

    def test_click_maps_target_to_ref(self):
        tool = _tool(BrowserClickTool)
        tool.execute(target="e3", doubleClick=True, button="right",
                     modifiers=["Shift"], tab_index=1, frame=0)
        tool._actions.execute.assert_called_once_with(
            action="click", ref="e3", button="right", double_click=True,
            modifiers=["Shift"], tab_index=1, frame=0,
        )

    def test_type_slowly_and_submit(self):
        fill = _tool(BrowserTypeTool)
        fill.execute(target="e1", text="hi", submit=True)
        fill._actions.execute.assert_called_once_with(
            action="fill", ref="e1", text="hi", submit=True,
            tab_index=None, frame=None,
        )
        typed = _tool(BrowserTypeTool)
        typed.execute(target="e1", text="hi", slowly=True, submit=True)
        typed._actions.execute.assert_called_once_with(
            action="type", ref="e1", text="hi", submit=True,
            tab_index=None, frame=None,
        )

    def test_fill_form(self):
        tool = _tool(BrowserFillFormTool)
        fields = [{"ref": "e1", "type": "textbox", "value": "x"},
                  {"ref": "e2", "type": "checkbox", "checked": True}]
        tool.execute(fields=fields, tab_index=2)
        tool._actions.execute.assert_called_once_with(
            action="fill_form", fields=fields, tab_index=2, frame=None,
        )

    def test_select_option_uses_values(self):
        tool = _tool(BrowserSelectOptionTool)
        tool.execute(target="e1", values=["a", "b"], label=None, tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="select_option", ref="e1", value=["a", "b"],
            label=None, tab_index=1, frame=None,
        )
        tool._actions.reset_mock()
        tool.execute(target="e1", label="Two")
        tool._actions.execute.assert_called_once_with(
            action="select_option", ref="e1", value=None,
            label="Two", tab_index=None, frame=None,
        )
        tool._actions.reset_mock()
        assert tool.execute(target="e1").error
        tool._actions.execute.assert_not_called()

    def test_hover_and_drag(self):
        hover = _tool(BrowserHoverTool)
        hover.execute(target="e1", tab_index=1)
        hover._actions.execute.assert_called_once_with(
            action="hover", ref="e1", tab_index=1, frame=None,
        )
        drag = _tool(BrowserDragTool)
        drag.execute(startTarget="e1", endTarget="e2", tab_index=2)
        drag._actions.execute.assert_called_once_with(
            action="drag", ref="e1", target_ref="e2", tab_index=2, frame=None,
        )

    def test_press_key(self):
        tool = _tool(BrowserPressKeyTool)
        tool.execute(key="Enter", target="e1", tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="press", ref="e1", key="Enter", tab_index=1, frame=None,
        )

    def test_evaluate(self):
        tool = _tool(BrowserEvaluateTool)
        tool.execute(function="() => document.title", target="e1",
                     filename="out.txt", format="json", tab_index=2)
        tool._actions.execute.assert_called_once_with(
            action="execute", script="() => document.title", target="e1",
            save_path="out.txt", fmt="json", tab_index=2,
        )

    def test_take_screenshot(self):
        tool = _tool(BrowserTakeScreenshotTool)
        tool.execute(scale="css", target="e1", type="jpeg", filename="a.jpg",
                     fullPage=True, omitBackground=True, tab_index=2)
        tool._actions.execute.assert_called_once_with(
            action="screenshot", target="e1", image_type="jpeg",
            screenshot_path="a.jpg", full_page=True, scale="css",
            omit_background=True, tab_index=2,
        )

    def test_wait_for(self):
        tool = _tool(BrowserWaitForTool)
        tool.execute(text="Done", textGone="Loading", time=5.0, tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="wait_for", selector=None, text="Done", text_gone="Loading",
            time_s=5.0, timeout_ms=None, tab_index=1,
        )
        tool._actions.reset_mock()
        tool.execute(selector="#ok", timeout_ms=3000)
        tool._actions.execute.assert_called_once_with(
            action="wait_for", selector="#ok", text=None, text_gone=None,
            time_s=None, timeout_ms=3000, tab_index=None,
        )
        tool._actions.reset_mock()
        assert tool.execute().error
        tool._actions.execute.assert_not_called()

    def test_tabs_actions(self):
        tool = _tool(BrowserTabsTool)
        tool.execute(action="list")
        tool._actions.execute.assert_called_once_with(action="list_tabs")
        tool._actions.reset_mock()
        tool.execute(action="select", index=2)
        tool._actions.execute.assert_called_once_with(action="switch_tab", tab_index=2)
        tool._actions.reset_mock()
        tool.execute(action="close", index=3)
        tool._actions.execute.assert_called_once_with(action="close_tab", tab_index=3)
        tool._actions.reset_mock()
        tool.execute(action="new", url="https://x", isolatedContext="ctx1")
        tool._actions.execute.assert_called_once_with(
            action="tabs_new", url="https://x", isolated_context="ctx1",
        )
        tool._actions.reset_mock()
        assert tool.execute(action="select").error
        assert tool.execute(action="bogus").error
        tool._actions.execute.assert_not_called()

    def test_console_messages(self):
        tool = _tool(BrowserConsoleMessagesTool)
        tool.execute(level="error", clear=True, tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="console", level="error", all_messages=False, save_path=None,
            since=None, clear=True, limit=100, tab_index=1,
        )
        tool._actions.reset_mock()
        tool.execute(**{"all": True, "filename": "c.log"})
        tool._actions.execute.assert_called_once_with(
            action="console", level="info", all_messages=True, save_path="c.log",
            since=None, clear=False, limit=100, tab_index=None,
        )

    def test_handle_dialog(self):
        tool = _tool(BrowserHandleDialogTool)
        tool.execute(accept=True, promptText="hi", tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="handle_dialog", accept=True, prompt_text="hi",
            list_only=False, clear=False, tab_index=1,
        )
        tool._actions.reset_mock()
        tool.execute(accept=False, list=True)
        tool._actions.execute.assert_called_once_with(
            action="handle_dialog", accept=False, prompt_text=None,
            list_only=True, clear=False, tab_index=None,
        )

    def test_file_upload(self):
        tool = _tool(BrowserFileUploadTool)
        tool.execute(paths=["a.txt", "b.txt"], target="e1", tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="upload", ref="e1", paths=["a.txt", "b.txt"],
            tab_index=1, frame=None,
        )
        tool._actions.reset_mock()
        tool.execute()
        tool._actions.execute.assert_called_once_with(
            action="upload", ref=None, paths=None, tab_index=None, frame=None,
        )

    def test_resize_and_emulate_media(self):
        resize = _tool(BrowserResizeTool)
        resize.execute(width=800, height=600, tab_index=1)
        resize._actions.execute.assert_called_once_with(
            action="resize", width=800, height=600, tab_index=1,
        )
        emu = _tool(BrowserEmulateMediaTool)
        emu.execute(colorScheme="dark", reducedMotion="reduce", tab_index=2)
        emu._actions.execute.assert_called_once_with(
            action="emulate_media", color_scheme="dark", reduced_motion="reduce",
            forced_colors=None, contrast=None, media=None, tab_index=2,
        )

    def test_drop(self):
        tool = _tool(BrowserDropTool)
        tool.execute(target="e1", data={"text/plain": "hi"}, tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="drop", ref="e1", paths=None, data={"text/plain": "hi"},
            tab_index=1, frame=None,
        )
        tool._actions.reset_mock()
        assert tool.execute(target="e1").error
        tool._actions.execute.assert_not_called()

    def test_close(self):
        tool = _tool(BrowserCloseTool)
        tool.execute()
        tool._actions.execute.assert_called_once_with(action="close")

    def test_run_code_unsafe(self):
        tool = _tool(BrowserRunCodeUnsafeTool)
        tool.execute(code="result = page.title()", tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="run_code", code="result = page.title()", filename=None,
            tab_index=1,
        )
        tool._actions.reset_mock()
        assert tool.execute().error
        tool._actions.execute.assert_not_called()

    def test_observe_kinds(self):
        tool = _tool(BrowserObserveTool)
        tool.execute(kind="network", details=True, body=True)
        tool._actions.execute.assert_called_once_with(
            action="requests", details=True, body=True, clear=False,
            filter_text="", status="", method="", resource_type="",
            failed_only=False, limit=200, since=None, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(kind="pageerror", clear=True)
        tool._actions.execute.assert_called_once_with(
            action="page_errors", clear=True, limit=20, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(kind="request", index=2)
        tool._actions.execute.assert_called_once_with(
            action="request_detail", index=2, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(kind="websocket", direction="received", limit=5)
        tool._actions.execute.assert_called_once_with(
            action="websocket", clear=False, limit=5, direction="received",
            filter_text="", tab_index=None,
        )
        tool._actions.reset_mock()
        err = tool.execute(kind="console")
        assert err.error and "browser_console_messages" in err.output
        tool._actions.execute.assert_not_called()

    def test_extract_kinds(self):
        tool = _tool(BrowserExtractTool)
        tool.execute(kind="text", selector="#x")
        tool._actions.execute.assert_called_once_with(
            action="get_text", selector="#x", limit=None, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(kind="links")
        tool._actions.execute.assert_called_once_with(
            action="get_links", limit=50, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(kind="table", index=2)
        tool._actions.execute.assert_called_once_with(
            action="extract_table", index=2, tab_index=None, frame=None,
        )

    def test_debug_forward_reload(self):
        tool = _tool(BrowserDebugTool)
        tool.execute(action="forward", tab_index=2)
        tool._actions.execute.assert_called_once_with(action="go_forward", tab_index=2)
        tool._actions.reset_mock()
        tool.execute(action="reload", tab_index=1)
        tool._actions.execute.assert_called_once_with(action="reload", tab_index=1)

    def test_debug_storage(self):
        tool = _tool(BrowserDebugTool)
        tool.execute(action="storage", sub_action="get", url="https://x")
        tool._actions.execute.assert_called_once_with(
            action="get_cookies", url="https://x", tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="storage", sub_action="clear")
        tool._actions.execute.assert_called_once_with(
            action="clear_cookies", tab_index=None, confirm=False,
        )
        tool._actions.reset_mock()
        tool.execute(action="storage", sub_action="clear", confirm=True)
        tool._actions.execute.assert_called_once_with(
            action="clear_cookies", tab_index=None, confirm=True,
        )
        tool._actions.reset_mock()
        tool.execute(action="storage", sub_action="remove", key="sid",
                     cookie={"domain": "x.com"})
        tool._actions.execute.assert_called_once_with(
            action="remove_cookie", name="sid", domain="x.com", path=None,
            tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="storage", sub_action="get", kind="local")
        tool._actions.execute.assert_called_once_with(
            action="storage_get", storage_kind="local", tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="storage", sub_action="set", kind="session",
                     key="k", value="v")
        tool._actions.execute.assert_called_once_with(
            action="storage_set", storage_kind="session", key="k", value="v",
            tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="storage", sub_action="clear", kind="session")
        tool._actions.execute.assert_called_once_with(
            action="storage_clear", storage_kind="session", tab_index=None,
        )

    def test_debug_api(self):
        tool = _tool(BrowserDebugTool)
        tool.execute(action="api", url="https://x/api", method="POST",
                     json={"a": 1}, headers={"h": "v"}, timeout_ms=5000)
        tool._actions.execute.assert_called_once_with(
            action="api_request", url="https://x/api", method="POST",
            headers={"h": "v"}, params=None, json={"a": 1}, data=None,
            timeout_ms=5000, tab_index=None,
        )
        tool._actions.reset_mock()
        assert tool.execute(action="api").error
        tool._actions.execute.assert_not_called()

    def test_debug_route_and_network_state(self):
        tool = _tool(BrowserDebugTool)
        tool.execute(action="route", sub_action="mock", pattern="**/api/*",
                     status=500, body="err")
        tool._actions.execute.assert_called_once_with(
            action="route", route_action="mock", pattern="**/api/*",
            status=500, body="err", headers=None, delay_ms=0, offline=None,
            tab_index=None,
        )
        tool._actions.reset_mock()
        assert tool.execute(action="route", sub_action="mock").error
        tool._actions.execute.assert_not_called()
        # sub_action=offline 省略 offline 参数时默认离线
        tool.execute(action="route", sub_action="offline", tab_index=4)
        tool._actions.execute.assert_called_once_with(
            action="route", route_action="offline", pattern="",
            status=200, body="", headers=None, delay_ms=0, offline=True,
            tab_index=4,
        )
        tool._actions.execute.reset_mock()
        tool.execute(action="route", sub_action="offline", offline=False)
        assert tool._actions.execute.call_args.kwargs["offline"] is False
        tool._actions.execute.reset_mock()
        assert "network_state" in tool.execute(action="route", sub_action="bogus").output
        tool.execute(action="route", sub_action="online", tab_index=3)
        tool._actions.execute.assert_called_once_with(
            action="set_offline", offline=False, tab_index=3,
        )
        tool._actions.reset_mock()
        tool.execute(action="network_state", state="offline", tab_index=2)
        tool._actions.execute.assert_called_once_with(
            action="set_offline", offline=True, tab_index=2,
        )
        tool._actions.reset_mock()
        assert tool.execute(action="network_state", state="bogus").error
        tool._actions.execute.assert_not_called()

    def test_debug_verify(self):
        tool = _tool(BrowserDebugTool)
        checks = [{"kind": "visible", "target": "e1"}]
        tool.execute(action="verify", checks=checks)
        tool._actions.execute.assert_called_once_with(
            action="verify", checks=checks, tab_index=None,
        )
        tool._actions.reset_mock()
        assert tool.execute(action="verify", checks=[]).error
        tool._actions.execute.assert_not_called()

    def test_debug_evidence_and_context(self):
        tool = _tool(BrowserDebugTool)
        tool.execute(action="evidence", sub_action="start", name="run", tab_index=2)
        tool._actions.execute.assert_called_once_with(
            action="evidence_start", name="run", tab_index=2,
        )
        tool._actions.reset_mock()
        tool.execute(action="evidence", sub_action="stop")
        tool._actions.execute.assert_called_once_with(
            action="evidence_stop", tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="context", sub_action="new", name="c1")
        tool._actions.execute.assert_called_once_with(action="context_new", name="c1")
        tool._actions.reset_mock()
        tool.execute(action="context", sub_action="import", name="c2", path="state.json")
        tool._actions.execute.assert_called_once_with(
            action="context_new", name="c2", storage_state="state.json",
        )
        tool._actions.reset_mock()
        tool.execute(action="context", sub_action="export", path="state.json", tab_index=3)
        tool._actions.execute.assert_called_once_with(
            action="context_export", path="state.json", name="", tab_index=3,
        )
        tool._actions.reset_mock()
        tool.execute(action="context", sub_action="export", path="state.json", name="ctx1")
        tool._actions.execute.assert_called_once_with(
            action="context_export", path="state.json", name="ctx1", tab_index=None,
        )

    def test_debug_download_pdf_reset(self):
        tool = _tool(BrowserDebugTool)
        tool.execute(action="download", url="https://x/a.bin", save_path="a.bin")
        tool._actions.execute.assert_called_once_with(
            action="download", ref=None, url="https://x/a.bin",
            save_path="a.bin", timeout_ms=None, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="download", url="https://x/a.bin", timeout_ms=4000)
        tool._actions.execute.assert_called_once_with(
            action="download", ref=None, url="https://x/a.bin",
            save_path=None, timeout_ms=4000, tab_index=None,
        )
        tool._actions.reset_mock()
        assert tool.execute(action="download").error
        tool.execute(action="pdf", filename="p.pdf", tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="save_pdf", pdf_path="p.pdf", tab_index=1,
        )
        tool._actions.reset_mock()
        tool.execute(action="reset", force=True)
        tool._actions.execute.assert_called_once_with(action="reset", force=True)
        tool._actions.reset_mock()
        assert tool.execute(action="bogus").error
        tool._actions.execute.assert_not_called()


class TestToolSchemas:
    def test_all_names_unique_and_prefixed(self):
        names = [cls.name for cls in BROWSER_TOOL_CLASSES]
        assert len(names) == len(set(names)) == 27
        assert all(n.startswith("browser_") for n in names)
        assert "browser" not in names

    def test_required_fields(self):
        assert BrowserClickTool.parameters["required"] == ["target"]
        assert BrowserNavigateTool.parameters["required"] == ["url"]
        assert BrowserTypeTool.parameters["required"] == ["target", "text"]
        assert BrowserObserveTool.parameters["required"] == ["kind"]
        assert BrowserSelectOptionTool.parameters["required"] == ["target"]
        assert BrowserDragTool.parameters["required"] == ["startTarget", "endTarget"]
        assert BrowserHandleDialogTool.parameters["required"] == ["accept"]
        assert BrowserResizeTool.parameters["required"] == ["width", "height"]
        assert BrowserFindTool.parameters["required"] == []

    def test_camel_case_mcp_params_exposed(self):
        assert "maxResults" in BrowserFindTool.parameters["properties"]
        assert "doubleClick" in BrowserClickTool.parameters["properties"]
        assert "fullPage" in BrowserTakeScreenshotTool.parameters["properties"]
        assert "textGone" in BrowserWaitForTool.parameters["properties"]
        assert "promptText" in BrowserHandleDialogTool.parameters["properties"]
        assert "isolatedContext" in BrowserTabsTool.parameters["properties"]
        assert "colorScheme" in BrowserEmulateMediaTool.parameters["properties"]
        assert "all" in BrowserConsoleMessagesTool.parameters["properties"]
        assert "redacted" not in str(BrowserFileUploadTool.parameters)

    def test_target_accepts_selector_in_description(self):
        desc = BrowserClickTool.parameters["properties"]["target"]["description"]
        assert "selector" in desc.lower()

    def test_dispatcher_session_key_from_session_id(self):
        from types import SimpleNamespace

        from core.tools.browser_actions import BrowserTool

        tool = BrowserTool(session=SimpleNamespace(session_id="s-1"))
        assert tool._session_key == "s-1"
        # runner.attach_session 只替换 tool.session，不再重建工具
        tool.session = SimpleNamespace(session_id="s-2")
        assert tool._session_key == "s-2"

    def test_wrapper_proxy_syncs_attached_session(self):
        from types import SimpleNamespace

        tool = BrowserNavigateTool(session=SimpleNamespace(session_id="s-1"))
        assert tool._actions._dispatcher()._session_key == "s-1"
        tool.session = SimpleNamespace(session_id="s-2")
        assert tool._actions._dispatcher()._session_key == "s-2"

    def test_test_debug_tools_registered(self):
        """测试/调试能力随浏览器组注册，不存在「测试组未激活」的误报。"""
        from core.tools.registry import TOOL_REGISTRY

        for name in ("browser_debug", "browser_observe", "browser_extract",
                     "browser_scroll", "browser_drop", "browser_close",
                     "browser_run_code_unsafe", "browser_handle_dialog"):
            assert name in TOOL_REGISTRY
