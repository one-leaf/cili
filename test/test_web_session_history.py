"""历史会话工具结果回填：cache 布局定位与多模态输出转文本。"""

from __future__ import annotations

import json
from pathlib import Path

from web.routes_workspace import (
    _multimodal_result_text,
    _resolve_tool_results_for_session,
)

SID = "sess-hyd"
TOOL_USE_ID = "call_hyd_1"


def _session_dir(tmp_path: Path) -> Path:
    session_dir = tmp_path / "sessions" / SID
    session_dir.mkdir(parents=True)
    return session_dir


def _messages(output_path: str = "", content=None,
              tool_use_id: str = TOOL_USE_ID) -> list[dict]:
    meta = {"tool_name": "read"}
    if output_path:
        meta["output_path"] = output_path
    return [
        {"role": "assistant", "content": [{
            "type": "tool_use", "id": tool_use_id, "name": "read",
            "input": {"file_path": "x.png"},
        }]},
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": tool_use_id,
            "content": content, "is_error": False, "_meta": meta,
        }]},
    ]


def _write_cache_output(path: Path, tool_use_id: str) -> Path:
    """把工具输出写进新布局（cache/tool_output/{session}/）。"""
    from core.workspace_layout import tool_output_dir

    out_dir = tool_output_dir("test", SID)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{tool_use_id}.json"
    target.write_text(json.dumps({
        "type": "multimodal",
        "blocks": [
            {"type": "text", "text": "[Image: E:/tmp/x.png (image/png)]"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": "iVBORw0KGgo="}},
        ],
    }), encoding="utf-8")
    return target


def test_stale_commits_falls_back_to_tool_use_id(tmp_path):
    """commits 未同步（回合进行中刷新）时，按 {tool_use_id}.json 兜底定位。

    回归：图片结果 content 为 null，output_path 只在 commits 里；回合中
    commits 仍是旧视图 → 曾显示「[工具输出文件路径缺失]」。
    """
    session_dir = _session_dir(tmp_path)
    _write_cache_output(session_dir, TOOL_USE_ID)
    messages = _messages(output_path="", content=None)

    _resolve_tool_results_for_session(messages, session_dir, "test")

    assert messages[1]["content"][0]["content"] == "[Image: E:/tmp/x.png (image/png)]"


def test_output_path_in_cache_layout(tmp_path):
    """有新布局 commits 的会话：output_path 只有文件名，文件在 cache 下。"""
    session_dir = _session_dir(tmp_path)
    _write_cache_output(session_dir, TOOL_USE_ID)
    messages = _messages(output_path=f"{TOOL_USE_ID}.json", content=None)

    _resolve_tool_results_for_session(messages, session_dir, "test")

    content = messages[1]["content"][0]["content"]
    assert content.startswith("[Image: ")
    assert "base64" not in content and "iVBORw0KGgo" not in content


def test_missing_output_still_reports(tmp_path):
    """文件确实不存在时保留明确提示，不静默吞掉。"""
    session_dir = _session_dir(tmp_path)
    missing_id = "call_hyd_missing"
    messages = _messages(output_path=f"{missing_id}.json", content=None,
                         tool_use_id=missing_id)

    _resolve_tool_results_for_session(messages, session_dir, "test")

    assert "工具输出文件不存在" in messages[1]["content"][0]["content"]


def test_live_runner_view_filters_and_sanitizes():
    """运行中会话直接读内存：过滤合成消息、图片引用化、块级 _meta 保留、深拷贝。"""
    from types import SimpleNamespace

    from web.routes_workspace import _ui_history_from_runner

    source = [
        {"role": "user", "content": "你好", "_meta": {"id": "m1"}},
        {"role": "user", "content": [{"type": "text", "text": "摘要"}],
         "_meta": {"summary": True}},
        {"role": "user", "content": "环境", "_meta": {"dynamic_context": "environment"}},
        {"role": "user", "content": [
            {"type": "image",
             "source": {"type": "base64", "media_type": "image/png", "data": "AAA"},
             "_meta": {"path": "uploads/a.png"}},
            {"type": "text", "text": "看图"},
        ], "_meta": {"id": "m2"}},
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "t1", "content": None,
            "_meta": {"tool_name": "read", "output_path": "t1.json"},
        }], "_meta": {"id": "m3"}},
    ]
    runner = SimpleNamespace(
        session=SimpleNamespace(messages=source, image_history_mode="current_turn"))

    view = _ui_history_from_runner(runner)

    # 摘要 / 动态上下文不进聊天界面
    assert [m["_meta"].get("id") for m in view] == ["m1", "m2", "m3"]
    # 图片块替换为引用文本（与 jsonl 同口径），base64 不下发
    first_block = view[1]["content"][0]
    assert first_block["type"] == "text" and "uploads/a.png" in first_block["text"]
    assert "base64" not in json.dumps(view, ensure_ascii=False)
    # 回合中的块级 _meta 立即可用（不用等 checkpoint 写 commits）
    assert view[2]["content"][0]["_meta"]["output_path"] == "t1.json"
    # 深拷贝：回填不会改到 live 消息
    view[2]["content"][0]["_meta"]["injected"] = True
    assert "injected" not in source[4]["content"][0]["_meta"]


def test_multimodal_result_text_plain_json_passthrough():
    """非多模态 JSON 返回 None，调用方按普通文本处理。"""
    assert _multimodal_result_text('{"a": 1}') is None
    assert _multimodal_result_text("not json") is None
    # 空多模态（无文本无图片）也退回原文，不产出空内容
    assert _multimodal_result_text('{"type": "multimodal", "blocks": []}') is None
