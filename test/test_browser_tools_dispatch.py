"""browser_* 工具集：参数映射与 schema 契约测试。"""

from __future__ import annotations

from unittest.mock import MagicMock

from core.tools.browser import BROWSER_TOOL_CLASSES
from core.tools.browser.tools import (
    BrowserApiTool,
    BrowserClickTool,
    BrowserContextTool,
    BrowserEmulateTool,
    BrowserEvidenceTool,
    BrowserExtractTool,
    BrowserFileTool,
    BrowserHistoryTool,
    BrowserNavigateTool,
    BrowserObserveTool,
    BrowserResetTool,
    BrowserRouteTool,
    BrowserSnapshotTool,
    BrowserStorageTool,
    BrowserTabsTool,
    BrowserTypeTool,
    BrowserVerifyTool,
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

    def test_snapshot_options(self):
        tool = _tool(BrowserSnapshotTool)
        tool.execute(depth=3, boxes=True, filename="snap.txt", tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="snapshot", depth=3, boxes=True, save_path="snap.txt",
            tab_index=1, frame=None,
        )

    def test_click_maps_target_to_ref(self):
        tool = _tool(BrowserClickTool)
        tool.execute(target="e3", button="right", tab_index=1, frame=0)
        tool._actions.execute.assert_called_once_with(
            action="click", ref="e3", button="right", tab_index=1, frame=0,
        )

    def test_type_slowly_switches_to_type_action(self):
        fill = _tool(BrowserTypeTool)
        fill.execute(target="e1", text="hi")
        fill._actions.execute.assert_called_once_with(
            action="fill", ref="e1", text="hi", tab_index=None, frame=None,
        )
        typed = _tool(BrowserTypeTool)
        typed.execute(target="e1", text="hi", slowly=True)
        typed._actions.execute.assert_called_once_with(
            action="type", ref="e1", text="hi", tab_index=None, frame=None,
        )

    def test_tabs_actions(self):
        tool = _tool(BrowserTabsTool)
        tool.execute(action="list")
        tool._actions.execute.assert_called_once_with(action="list_tabs")
        tool._actions.reset_mock()
        tool.execute(action="switch", tab_id=2)
        tool._actions.execute.assert_called_once_with(action="switch_tab", tab_index=2)
        tool._actions.reset_mock()
        tool.execute(action="close", tab_id=3)
        tool._actions.execute.assert_called_once_with(action="close_tab", tab_index=3)
        tool._actions.reset_mock()
        tool.execute(action="new", url="https://x")
        tool._actions.execute.assert_called_once_with(action="navigate", url="https://x")

    def test_observe_kinds(self):
        tool = _tool(BrowserObserveTool)
        tool.execute(kind="console", level="error", clear=True, tab_index=1)
        tool._actions.execute.assert_called_once_with(
            action="console", console_type="error", clear=True, limit=20,
            since=None, tab_index=1,
        )
        tool._actions.reset_mock()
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

    def test_extract_kinds(self):
        tool = _tool(BrowserExtractTool)
        tool.execute(kind="text", selector="#x")
        tool._actions.execute.assert_called_once_with(
            action="get_text", selector="#x", limit=None, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(kind="text", limit=500)
        tool._actions.execute.assert_called_once_with(
            action="get_text", selector="", limit=500, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(kind="links")
        tool._actions.execute.assert_called_once_with(
            action="get_links", limit=50, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(kind="links", limit=0)
        tool._actions.execute.assert_called_once_with(
            action="get_links", limit=0, tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(kind="table", index=2)
        tool._actions.execute.assert_called_once_with(
            action="extract_table", index=2, tab_index=None, frame=None,
        )

    def test_file_actions(self):
        tool = _tool(BrowserFileTool)
        tool.execute(action="upload", target="e1", path="a.txt")
        tool._actions.execute.assert_called_once_with(
            action="upload", ref="e1", path="a.txt", tab_index=None, frame=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="download", url="https://x/a.bin", save_path="a.bin")
        tool._actions.execute.assert_called_once_with(
            action="download", ref=None, url="https://x/a.bin",
            save_path="a.bin", tab_index=None,
        )

    def test_history_actions(self):
        tool = _tool(BrowserHistoryTool)
        for action, mapped in (("back", "go_back"), ("forward", "go_forward"),
                               ("reload", "reload")):
            tool._actions.reset_mock()
            tool.execute(action=action, tab_index=2)
            tool._actions.execute.assert_called_once_with(action=mapped, tab_index=2)

    def test_storage_actions(self):
        tool = _tool(BrowserStorageTool)
        tool.execute(action="get", url="https://x")
        tool._actions.execute.assert_called_once_with(
            action="get_cookies", url="https://x", tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="clear")
        tool._actions.execute.assert_called_once_with(
            action="clear_cookies", tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="remove", key="sid", cookie={"domain": "x.com"})
        tool._actions.execute.assert_called_once_with(
            action="remove_cookie", name="sid", domain="x.com", path=None,
            tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="get", kind="local")
        tool._actions.execute.assert_called_once_with(
            action="storage_get", storage_kind="local", tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="set", kind="session", key="k", value="v")
        tool._actions.execute.assert_called_once_with(
            action="storage_set", storage_kind="session", key="k", value="v",
            tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="remove", kind="local", key="k")
        tool._actions.execute.assert_called_once_with(
            action="storage_remove", storage_kind="local", key="k", tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="clear", kind="session")
        tool._actions.execute.assert_called_once_with(
            action="storage_clear", storage_kind="session", tab_index=None,
        )

    def test_cookie_remove_accepts_cookie_object_without_key(self):
        """remove 与 set 对称：cookie 对象里的 name 优先，无需再传 key。"""
        tool = _tool(BrowserStorageTool)
        tool.execute(action="remove", cookie={"name": "sid", "domain": "x.com"})
        tool._actions.execute.assert_called_once_with(
            action="remove_cookie", name="sid", domain="x.com", path=None,
            tab_index=None,
        )

    def test_api_mapping(self):
        tool = _tool(BrowserApiTool)
        tool.execute(url="https://x/api", method="POST", json={"a": 1}, headers={"h": "v"})
        tool._actions.execute.assert_called_once_with(
            action="api_request", url="https://x/api", method="POST",
            headers={"h": "v"}, params=None, json={"a": 1}, data=None,
            timeout=30000, tab_index=None,
        )

    def test_route_mapping_and_validation(self):
        tool = _tool(BrowserRouteTool)
        tool.execute(action="mock", pattern="**/api/*", status=500, body="err")
        tool._actions.execute.assert_called_once_with(
            action="route", route_action="mock", pattern="**/api/*",
            status=500, body="err", headers=None, delay_ms=0, offline=None,
            tab_index=None,
        )
        tool._actions.reset_mock()
        assert tool.execute(action="mock").error
        tool._actions.execute.assert_not_called()
        assert tool.execute(action="offline").error
        tool._actions.execute.assert_not_called()

    def test_verify_mapping(self):
        tool = _tool(BrowserVerifyTool)
        checks = [{"kind": "visible", "target": "e1"}]
        tool.execute(checks=checks)
        tool._actions.execute.assert_called_once_with(
            action="verify", checks=checks, tab_index=None,
        )
        assert tool.execute(checks=[]).error

    def test_evidence_and_context_mapping(self):
        tool = _tool(BrowserEvidenceTool)
        tool.execute(action="start", name="run")
        tool._actions.execute.assert_called_once_with(
            action="evidence_start", name="run", tab_index=None,
        )
        tool._actions.reset_mock()
        tool.execute(action="start", name="run", tab_index=2)
        tool._actions.execute.assert_called_once_with(
            action="evidence_start", name="run", tab_index=2,
        )
        tool._actions.reset_mock()
        tool.execute(action="stop")
        tool._actions.execute.assert_called_once_with(
            action="evidence_stop", tab_index=None,
        )

        ctx = _tool(BrowserContextTool)
        ctx.execute(action="new", name="c1")
        ctx._actions.execute.assert_called_once_with(action="context_new", name="c1")
        ctx._actions.reset_mock()
        ctx.execute(action="import", name="c2", path="state.json")
        ctx._actions.execute.assert_called_once_with(
            action="context_new", name="c2", storage_state="state.json",
        )
        ctx._actions.reset_mock()
        ctx.execute(action="export", path="state.json", tab_index=3)
        ctx._actions.execute.assert_called_once_with(
            action="context_export", path="state.json", tab_index=3,
        )

    def test_reset_mapping(self):
        tool = _tool(BrowserResetTool)
        tool.execute()
        tool._actions.execute.assert_called_once_with(action="reset", force=False)
        tool._actions.reset_mock()
        tool.execute(force=True)
        tool._actions.execute.assert_called_once_with(action="reset", force=True)

    def test_emulate_mapping(self):
        tool = _tool(BrowserEmulateTool)
        tool.execute(width=800, height=600, offline=True)
        tool._actions.execute.assert_called_once_with(
            action="emulate", width=800, height=600, color_scheme=None,
            offline=True, tab_index=None,
        )

    def test_emulate_schema_has_no_locale(self):
        """locale 运行时不支持，schema 里就不该出现，免得模型照抄必失败。"""
        assert "locale" not in BrowserEmulateTool.parameters["properties"]
        assert "locale" not in BrowserEmulateTool.execute.__code__.co_varnames


class TestToolSchemas:
    def test_all_names_unique_and_prefixed(self):
        names = [cls.name for cls in BROWSER_TOOL_CLASSES]
        assert len(names) == len(set(names)) == 29
        assert all(n.startswith("browser_") for n in names)
        assert "browser" not in names

    def test_required_fields(self):
        assert BrowserClickTool.parameters["required"] == ["target"]
        assert BrowserNavigateTool.parameters["required"] == ["url"]
        assert BrowserTypeTool.parameters["required"] == ["target", "text"]
        assert BrowserObserveTool.parameters["required"] == ["kind"]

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

        for name in ("browser_api", "browser_route", "browser_verify",
                     "browser_evidence", "browser_context", "browser_emulate"):
            assert name in TOOL_REGISTRY
