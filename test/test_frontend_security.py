# -*- coding: utf-8 -*-
"""前端静态回归：mermaid 输出必须按不可信 HTML 处理。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_mermaid_security_level_is_strict():
    for rel in ("web/static/session.html", "web/static/utils.js", "web/static/app.js"):
        text = _read(rel)
        assert "securityLevel: 'loose'" not in text, rel
        assert "securityLevel: 'strict'" in text, rel


def test_mermaid_svg_is_sanitized():
    session = _read("web/static/session.html")
    utils = _read("web/static/utils.js")
    assert "DOMPurify.sanitize(svg" in session
    assert "DOMPurify.sanitize(svg" in utils


def test_mermaid_error_branch_escapes_source():
    session = _read("web/static/session.html")
    assert "escapeHtml(e.message" in session
    assert "escapeHtml(el.textContent)" in session


def test_preview_has_copy_local_path_action():
    index = _read("web/static/index.html")
    file_tree = _read("web/static/file-tree.js")
    assert 'id="preview-copy-path-btn"' in index
    assert "copyPreviewLocalPath" in file_tree
    assert "localPath" in file_tree


def test_todo_has_no_standalone_list_renderer():
    """任务清单不再单独渲染，只在 todo_write 成功气泡里显示进度。"""
    display = _read("web/static/tool-display.js")
    assert "todo_write(i = {})" in display
    assert "任务清单设置成功" in display
    assert "renderTodoCard" in display
    chat = _read("web/static/chat.js")
    assert "renderTodoList" not in chat
    style = _read("web/static/style.css")
    assert ".todo-list-container" not in style
    assert ".todo-result-card" in style


def test_fetch_has_timeout_fallback():
    utils = _read("web/static/utils.js")
    assert "function patchFetchWithTimeout" in utils
    assert "patchFetchWithTimeout();" in utils
    assert "AbortController" in utils
    assert "_isStreamingRequest" in utils
    assert "ask-user" in utils
