"""浏览器动作测试共享基类。"""

from __future__ import annotations

from unittest.mock import MagicMock, patch


class BrowserActionsTestBase:
    @staticmethod
    def _service(tmp_path="C:\\proj"):
        from core.browser.browser_service import BrowserService
        service = BrowserService.__new__(BrowserService)
        # 会话容器必须先建立，否则 _SESSION_ATTR_MAP 中的字段会被写成
        # 实例属性、遮蔽会话代理。
        import threading
        service._session_local = threading.local()
        service._default_session_key = "default"
        service._sessions = {}
        service._sessions_lock = threading.Lock()
        service._snapshot_refs = {}
        service._snapshot_gen = {}
        service._doc_generation = {0: 0}
        service._page_pool = {}
        service._active_tab_index = 0
        service._dialog_buffers = {}
        service._request_buffers = {}
        service._console_buffers = {}
        service._page_error_buffers = {}
        service._ws_buffers = {}
        service._tab_contexts = {}
        service._extra_contexts = {}
        service._evidence_dir = None
        service._file_choosers = {}
        service._dialog_responses = {}
        service._console_nav_mark = {}
        service._listener_pages = set()
        service._project_root = str(tmp_path)
        service._free_tab_indices = []
        service._next_tab_index = 1
        return service

    @staticmethod
    def _run(service, method, page, **kwargs):

        def fake_execute(op_name, func, tab_index=None, timeout=None):
            return func(page)

        with patch.object(service, "_execute_operation", side_effect=fake_execute):
            return getattr(service, method)(**kwargs)

    @staticmethod
    def _ref(role="button", name="Go", ref="e1", index=None):
        # index 仅为兼容旧测试调用；原生 ref 不再需要 nth
        return {"ref": ref, "role": role, "name": name}

    @staticmethod
    def _download_cm(filename="file.bin"):
        dl = MagicMock()
        dl.suggested_filename = filename
        dl.failure.return_value = None
        cm = MagicMock()
        cm.__enter__.return_value.value = dl
        return cm, dl
