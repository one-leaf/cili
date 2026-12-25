"""浏览器 ref 定位（snapshot/find/click/fill/type/press）与诊断（console/requests）测试。

第一部分：Playwright 原生 AI 快照的提取/拆分（不依赖浏览器/网络）。
第二部分：BrowserTool action 分发（mock BrowserService，验证参数转发与缺参校验）。
"""

from unittest.mock import MagicMock, patch

import pytest


class TestNativeSnapshot:
    """Playwright 原生 AI 快照的提取/拆分（不再自写 YAML 解析）。"""

    SAMPLE = """- banner [ref=e1]:
  - heading "Hello World" [level=1] [ref=e2]
- navigation [ref=e3]:
  - link "Home" [ref=e4]:
    - /url: /home
  - link "About" [ref=e5]:
    - /url: /about
- main [ref=e6]:
  - button "Sign in" [ref=e7]
  - button "Sign in" [ref=e8]
  - textbox "Search..." [ref=e9]
  - paragraph [ref=e10]: Some welcome text"""

    def test_extracts_native_refs(self):
        from core.browser.browser_snapshot import extract_ref_map

        ref_map = extract_ref_map(self.SAMPLE)
        assert list(ref_map) == [f"e{i}" for i in range(1, 11)]
        assert ref_map["e7"]["role"] == "button"
        assert ref_map["e7"]["name"] == "Sign in"

    def test_duplicate_names_keep_distinct_refs(self):
        from core.browser.browser_snapshot import extract_ref_map

        ref_map = extract_ref_map(self.SAMPLE)
        buttons = [e for e in ref_map.values() if e["role"] == "button"]
        assert [e["ref"] for e in buttons] == ["e7", "e8"]

    def test_split_preserves_property_lines(self):
        from core.browser.browser_snapshot import split_snapshot

        lines = split_snapshot(self.SAMPLE)
        joined = "\n".join(line for _, line in lines)
        assert "/url: /home" in joined
        assert ("    ", "    - /url: /home") in lines

    def test_quoted_name_unescaped(self):
        from core.browser.browser_snapshot import extract_ref_map

        ref_map = extract_ref_map('- button "Save \\"file\\"" [ref=e1]')
        assert ref_map["e1"]["name"] == 'Save "file"'

    def test_ref_followed_by_attrs(self):
        from core.browser.browser_snapshot import extract_ref_map

        ref_map = extract_ref_map(
            '- link "锚点链接" [ref=e74] [cursor=pointer]\n'
            '- button "普通按钮" [ref=e75]'
        )
        assert ref_map["e74"]["role"] == "link"
        assert ref_map["e74"]["name"] == "锚点链接"
        assert ref_map["e75"]["role"] == "button"

    def test_ref_followed_by_box_attr(self):
        from core.browser.browser_snapshot import extract_ref_map

        ref_map = extract_ref_map('- button "Save" [ref=e7] [box=0,0,120,32]')
        assert ref_map["e7"]["name"] == "Save"

    def test_inline_text_and_multiple_attrs(self):
        from core.browser.browser_snapshot import extract_ref_map

        ref_map = extract_ref_map('- button "Menu" [disabled] [expanded] [ref=e2]: ≡')
        assert ref_map["e2"]["role"] == "button"
        assert ref_map["e2"]["name"] == "Menu"

    def test_iframe_ref_extracted(self):
        from core.browser.browser_snapshot import extract_ref_map

        ref_map = extract_ref_map('  - button "Inside" [ref=f1e2]')
        assert ref_map["f1e2"]["name"] == "Inside"

    def test_ref_like_text_is_not_a_ref(self):
        from core.browser.browser_snapshot import extract_ref_map

        assert extract_ref_map("- text: use [ref=e5]") == {}

    def test_inline_text_after_ref_is_ignored(self):
        from core.browser.browser_snapshot import extract_ref_map

        ref_map = extract_ref_map("- paragraph [ref=e10]: Some text [ref=e99]")
        assert list(ref_map) == ["e10"]

    def test_count_refs(self):
        from core.browser.browser_snapshot import count_refs

        assert count_refs(self.SAMPLE) == 10

    def test_is_ref_and_normalize(self):
        from core.browser.browser_snapshot import is_ref, normalize_ref

        assert is_ref("e12")
        assert is_ref("f1e2")
        assert is_ref("aria-ref=e12")
        assert not is_ref("#submit")
        assert normalize_ref("aria-ref=e12") == "e12"
        assert normalize_ref("f1e2") == "f1e2"

    def test_ref_locator_uses_page_not_frame(self):
        from unittest.mock import MagicMock

        from core.browser.browser_snapshot import ref_locator

        page = MagicMock()

        class Frame:
            def __init__(self, page):
                self.page = page

        ref_locator(Frame(page), "f1e2")
        page.locator.assert_called_once_with("aria-ref=f1e2")

    def test_take_snapshot_requests_ai_mode(self):
        from unittest.mock import MagicMock

        from core.browser.browser_snapshot import take_snapshot

        page = MagicMock()
        page.aria_snapshot.return_value = "- button [ref=e1]"
        assert take_snapshot(page, depth=3, boxes=True) == "- button [ref=e1]"
        page.aria_snapshot.assert_called_once_with(mode="ai", depth=3, boxes=True)


class TestFindWithoutRef:
    """browser_find 也能搜到快照里没有 ref 的节点（如 <option>）。"""

    def test_find_matches_option_without_ref(self):
        from test.browser_actions_support import BrowserActionsTestBase

        service = BrowserActionsTestBase._service()
        page = MagicMock()
        lines = [
            ("", '- combobox [ref=e7]:'),
            ("  ", '- option "选项一" [selected]'),
            ("  ", '- option "选项三"'),
        ]
        service._build_snapshot = lambda page, tab, frame: (
            lines, {"e7": {"role": "combobox", "name": ""}})
        result = BrowserActionsTestBase._run(service, "find", page, pattern="选项三")
        assert not result.error
        assert "Found 1 element(s)" in result.output
        assert "选项三" in result.output


class TestWaitForTextGone:
    """textGone 本来就不在页面里时，回执要说明"无需等待"而不是"已消失"。"""

    def test_text_gone_absent_before_wait(self):
        from test.browser_actions_support import BrowserActionsTestBase

        service = BrowserActionsTestBase._service()
        page = MagicMock()
        page.evaluate.return_value = False
        result = BrowserActionsTestBase._run(
            service, "wait_for", page, text_gone="加载中")
        assert not result.error
        assert "was not present" in result.output
        assert "disappeared" not in result.output
        page.wait_for_function.assert_not_called()

    def test_text_gone_present_waits_until_disappeared(self):
        from test.browser_actions_support import BrowserActionsTestBase

        service = BrowserActionsTestBase._service()
        page = MagicMock()
        page.evaluate.return_value = True
        result = BrowserActionsTestBase._run(
            service, "wait_for", page, text_gone="加载中")
        assert not result.error
        assert "disappeared" in result.output
        page.wait_for_function.assert_called_once()


class TestActionableGuard:
    """fill/type/select 前拒绝 text 节点或其他非表单 ref，避免 10s 超时。"""

    def test_text_node_rejected_for_fill(self):
        from core.browser.browser_service import (
            _EDITABLE_ROLES,
            RefNotActionable,
            ensure_actionable,
        )

        with pytest.raises(RefNotActionable, match="text element"):
            ensure_actionable({"role": "text", "name": "log:"},
                              "e2", _EDITABLE_ROLES, "fill")

    def test_button_rejected_for_fill(self):
        from core.browser.browser_service import (
            _EDITABLE_ROLES,
            RefNotActionable,
            ensure_actionable,
        )

        with pytest.raises(RefNotActionable, match="button element"):
            ensure_actionable({"mode": "role", "role": "button", "name": "Go"},
                              "r1", _EDITABLE_ROLES, "fill")

    def test_text_mode_editable_role_allowed(self):
        """- textbox: foo（无名 textarea）是 text 定位，但 role 可编辑，不能拒。"""
        from core.browser.browser_service import _EDITABLE_ROLES, ensure_actionable

        ensure_actionable({"mode": "text", "role": "textbox", "name": "foo"},
                          "r1", _EDITABLE_ROLES, "fill")

    def test_textbox_and_combobox_allowed(self):
        from core.browser.browser_service import (
            _EDITABLE_ROLES,
            _SELECTABLE_ROLES,
            ensure_actionable,
        )

        ensure_actionable({"mode": "role", "role": "textbox", "name": "q"},
                          "r1", _EDITABLE_ROLES, "fill")
        ensure_actionable({"mode": "role", "role": "combobox", "name": "s"},
                          "r2", _SELECTABLE_ROLES, "select_option")


class TestBrowserToolDispatch:
    """BrowserTool action 转发：mock BrowserService，验证参数映射与缺参报错。"""

    def _service(self):
        svc = MagicMock()
        svc.is_running.return_value = True
        return svc

    def _execute(self, svc, **kwargs):
        from core.tools.browser_actions import BrowserTool
        with patch("core.browser.browser_service.get_service", return_value=svc):
            return BrowserTool().execute(**kwargs)

    def test_snapshot(self):
        svc = self._service()
        self._execute(svc, action="snapshot", tab_index=2)
        svc.snapshot.assert_called_once_with(tab_index=2, frame=None, depth=None,
                                             boxes=False, save_path=None, target=None)

    def test_find(self):
        svc = self._service()
        self._execute(svc, action="find", pattern="Sign in")
        svc.find.assert_called_once_with("Sign in", tab_index=None, frame=None,
                                         max_results=None, save_path=None,
                                         ignore_case=True)

    def test_click(self):
        svc = self._service()
        self._execute(svc, action="click", ref="r4")
        svc.click.assert_called_once_with("r4", button="left", tab_index=None,
                                          frame=None, double_click=False,
                                          modifiers=None)

    def test_click_right_button(self):
        svc = self._service()
        self._execute(svc, action="click", ref="r4", button="right",
                      double_click=True, modifiers=["Shift"])
        svc.click.assert_called_once_with("r4", button="right", tab_index=None,
                                          frame=None, double_click=True,
                                          modifiers=["Shift"])

    def test_fill(self):
        svc = self._service()
        self._execute(svc, action="fill", ref="r6", text="hello", submit=True)
        svc.fill.assert_called_once_with("r6", "hello", tab_index=None,
                                         frame=None, submit=True)

    def test_type(self):
        svc = self._service()
        self._execute(svc, action="type", ref="r6", text="hi")
        svc.type.assert_called_once_with("r6", "hi", tab_index=None,
                                         frame=None, submit=False)

    def test_press_with_ref(self):
        svc = self._service()
        self._execute(svc, action="press", ref="r3", key="Enter")
        svc.press.assert_called_once_with("r3", "Enter", tab_index=None, frame=None)

    def test_press_page_level(self):
        svc = self._service()
        self._execute(svc, action="press", key="Escape")
        svc.press.assert_called_once_with(None, "Escape", tab_index=None, frame=None)

    def test_go_back_forward_reload(self):
        svc = self._service()
        self._execute(svc, action="go_back")
        svc.go_back.assert_called_once_with(tab_index=None)
        self._execute(svc, action="go_forward")
        svc.go_forward.assert_called_once_with(tab_index=None)
        self._execute(svc, action="reload")
        svc.reload.assert_called_once_with(tab_index=None)

    def test_console_requests(self):
        svc = self._service()
        self._execute(svc, action="console", clear=True)
        svc.console.assert_called_once_with(
            clear=True, limit=100, level="info", all_messages=False,
            since=None, save_path=None, console_type="", tab_index=None
        )
        self._execute(svc, action="requests")
        svc.requests.assert_called_once_with(
            clear=False, details=False, body=False, include_extensions=False,
            filter_text="", status="", method="", resource_type="",
            failed_only=False, limit=200, since=None, tab_index=None,
        )

    def test_missing_required_args(self):
        svc = self._service()
        assert self._execute(svc, action="click").error
        assert self._execute(svc, action="fill", ref="r1").error  # 缺 text
        assert self._execute(svc, action="fill", text="x").error  # 缺 ref
        assert self._execute(svc, action="type", ref="r1").error
        assert self._execute(svc, action="find").error
        assert self._execute(svc, action="press").error
        assert self._execute(svc, action="navigate").error
        assert self._execute(svc, action="hover").error
        assert self._execute(svc, action="drag", ref="r1").error
        assert self._execute(svc, action="drop", ref="r1").error
        assert self._execute(svc, action="resize").error
        assert self._execute(svc, action="fill_form").error
        assert self._execute(svc, action="extract").error
        assert self._execute(svc, action="download").error
        assert self._execute(svc, action="set_cookie").error
        # 缺参时不调用 service
        svc.click.assert_not_called()
        svc.fill.assert_not_called()


class TestEnhancedDispatch:
    """新增动作的分发转发：参数映射 + 缺参校验（按 MCP 语义无 URL 审批门）。"""

    def _service(self):
        svc = MagicMock()
        svc.is_running.return_value = True
        return svc

    def _execute(self, svc, **kwargs):
        from core.tools.browser_actions import BrowserTool
        with patch("core.browser.browser_service.get_service", return_value=svc):
            return BrowserTool().execute(**kwargs)

    def test_scroll(self):
        svc = self._service()
        self._execute(svc, action="scroll", direction="down", amount=400)
        svc.scroll.assert_called_once_with(direction="down", amount=400, ref=None, frame=None, tab_index=None)

    def test_scroll_default_direction(self):
        svc = self._service()
        self._execute(svc, action="scroll")
        svc.scroll.assert_called_once_with(direction="down", amount=800, ref=None, frame=None, tab_index=None)

    def test_hover(self):
        svc = self._service()
        self._execute(svc, action="hover", ref="r1")
        svc.hover.assert_called_once_with("r1", frame=None, tab_index=None)

    def test_drag(self):
        svc = self._service()
        self._execute(svc, action="drag", ref="r1", target_ref="r2")
        svc.drag.assert_called_once_with("r1", "r2", frame=None, tab_index=None)

    def test_upload_resolves_relative_path(self):
        import os
        svc = self._service()
        self._execute(svc, action="upload", ref="r1", paths=["a.txt"])
        assert svc.upload.call_args.args[0] == "r1"
        paths = svc.upload.call_args.kwargs["paths"]
        assert os.path.isabs(paths[0]) and paths[0].endswith("a.txt")
        assert svc.upload.call_args.kwargs["frame"] is None
        assert svc.upload.call_args.kwargs["tab_index"] is None

    def test_upload_without_paths_cancels_file_chooser(self):
        svc = self._service()
        self._execute(svc, action="upload")
        assert svc.upload.call_args.args[0] is None
        assert svc.upload.call_args.kwargs["paths"] == []

    def test_fill_form(self):
        svc = self._service()
        fields = [{"ref": "r1", "value": "x"}, {"ref": "r2", "value": "y"}]
        self._execute(svc, action="fill_form", fields=fields)
        svc.fill_form.assert_called_once_with(fields, frame=None, tab_index=None)

    def test_extract(self):
        svc = self._service()
        self._execute(svc, action="extract", selector=".item", attribute="href", limit=5)
        svc.extract.assert_called_once_with(".item", attribute="href", limit=5, frame=None, tab_index=None)

    def test_extract_table(self):
        svc = self._service()
        self._execute(svc, action="extract_table", index=1)
        svc.extract_table.assert_called_once_with(index=1, frame=None, tab_index=None)

    def test_download_with_ref(self):
        svc = self._service()
        self._execute(svc, action="download", ref="r1", save_path="dl.bin")
        assert svc.download.call_args.kwargs["ref"] == "r1"
        assert svc.download.call_args.kwargs["url"] is None
        assert svc.download.call_args.kwargs["save_path"].endswith("dl.bin")
        assert svc.download.call_args.kwargs["tab_index"] is None

    def test_download_private_url_no_gate(self):
        """按 MCP 语义：内网下载地址直接交给 service，不弹审批卡。"""
        from core.tools.browser_actions import BrowserTool
        from core.tools.permission import PermissionStore
        url = "http://127.0.0.1:8885/f.bin"
        svc = self._service()
        with patch("core.browser.browser_service.get_service", return_value=svc):
            BrowserTool(permission_store=PermissionStore()).execute(
                action="download", url=url, save_path="f.bin")
        assert svc.download.call_args.kwargs["url"] == url
        assert svc.download.call_args.kwargs["save_path"].endswith("f.bin")

    def test_dialogs(self):
        svc = self._service()
        self._execute(svc, action="dialogs", clear=True)
        svc.dialogs.assert_called_once_with(clear=True, tab_index=None)

    def test_get_frames(self):
        svc = self._service()
        self._execute(svc, action="get_frames")
        svc.get_frames.assert_called_once_with(tab_index=None)

    def test_cookies_actions(self):
        svc = self._service()
        self._execute(svc, action="get_cookies", url="https://example.com")
        svc.get_cookies.assert_called_once_with(url="https://example.com", tab_index=None)
        self._execute(svc, action="clear_cookies")
        svc.clear_cookies.assert_called_once_with(tab_index=None, confirm=False)
        cookie = {"name": "a", "value": "b", "domain": "example.com"}
        self._execute(svc, action="set_cookie", cookie=cookie)
        svc.set_cookie.assert_called_once_with(cookie, tab_index=None)

    def test_frame_passed_to_actions(self):
        svc = self._service()
        self._execute(svc, action="click", ref="r1", frame=2)
        svc.click.assert_called_once_with(
            "r1", button="left", tab_index=None, frame=2, double_click=False,
            modifiers=None)
        self._execute(svc, action="snapshot", frame="1")
        svc.snapshot.assert_called_once_with(tab_index=None, frame=1, depth=None,
                                             boxes=False, save_path=None, target=None)

    def test_navigate_public_url_no_gate(self):
        svc = self._service()
        self._execute(svc, action="navigate", url="https://example.com")
        svc.navigate.assert_called_once_with("https://example.com", tab_index=None)

    def test_navigate_passes_wait_until_and_timeout(self):
        svc = self._service()
        self._execute(
            svc, action="navigate", url="https://example.com",
            wait_until="domcontentloaded", timeout_ms=20000,
        )
        svc.navigate.assert_called_once_with(
            "https://example.com", tab_index=None,
            wait_until="domcontentloaded", timeout_ms=20000,
        )

    def test_navigate_private_url_no_gate(self):
        """按 MCP 语义：内网/环回 URL 直接导航，不弹审批卡。"""
        svc = self._service()
        self._execute(svc, action="navigate", url="http://127.0.0.1:8885/tcmp-war/")
        svc.navigate.assert_called_once_with("http://127.0.0.1:8885/tcmp-war/",
                                             tab_index=None)

    def test_api_private_url_no_gate(self):
        svc = self._service()
        self._execute(svc, action="api_request", url="http://127.0.0.1:8885/api")
        svc.api_request.assert_called_once()

    def test_api_public_url_passes(self):
        svc = self._service()
        self._execute(svc, action="api_request", url="https://example.com/api")
        svc.api_request.assert_called_once()

    def test_create_tools_wires_permission_store_to_browser(self):
        """create_tools 仍把共享 permission_store 注入浏览器分发表（其它工具共用）。"""
        from core.role_config import load_role
        from core.tools.permission import PermissionStore
        from core.tools.registry import create_tools
        url = "http://127.0.0.1:8000/"
        store = PermissionStore()
        tools = create_tools(
            load_role("master"),
            cwd=".", workspace_uuid="d1b45267",
            config=None, permission_store=store,
        )
        bt = next(t for t in tools if t.name == "browser_navigate")
        assert bt.permission_store is store
        svc = self._service()
        with patch("core.browser.browser_service.get_service", return_value=svc):
            bt.execute(url=url)
        svc.navigate.assert_called_once_with(url, tab_index=None)

