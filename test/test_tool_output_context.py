"""context 估算的外置工具结果解析（多模态 JSON / 文本截断）。"""

import json

import core.ws.workspace_layout as layout
from core.tool_output import resolve_tool_results_for_context


def _msg(output_path, content=None, truncated=False):
    return {
        "role": "user",
        "content": [{
            "type": "tool_result",
            "tool_use_id": "t1",
            "content": content,
            "_meta": {
                "output_path": output_path,
                "truncated": truncated,
                "file_size": 0,
            },
        }],
    }


def test_multimodal_json_parsed_to_blocks(tmp_path):
    (tmp_path / "t1.json").write_text(json.dumps({
        "type": "multimodal",
        "blocks": [
            {"type": "text", "text": "hello"},
            {"type": "image", "source": {
                "type": "base64", "media_type": "image/png", "data": "AAAA",
            }},
        ],
    }), encoding="utf-8")
    messages = [_msg("t1.json")]

    resolve_tool_results_for_context(messages, tmp_path)

    blocks = messages[0]["content"][0]["content"]
    assert isinstance(blocks, list)
    assert [b["type"] for b in blocks] == ["text", "image"]


def test_text_result_truncated_like_runner(tmp_path):
    (tmp_path / "t1.txt").write_text("x" * 50_000, encoding="utf-8")
    messages = [_msg("t1.txt", truncated=True)]

    resolve_tool_results_for_context(messages, tmp_path)

    content = messages[0]["content"][0]["content"]
    assert isinstance(content, str)
    assert len(content) < 40_000


def test_rejects_path_outside_session(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    messages = [_msg("../outside.txt")]

    resolve_tool_results_for_context(messages, tmp_path)

    # 路径穿越时不注入内容，保持原样
    assert messages[0]["content"][0]["content"] is None


def test_cache_fallback(tmp_path, monkeypatch):
    cache_dir = tmp_path / "cache-tool-output"
    cache_dir.mkdir()
    (cache_dir / "t1.txt").write_text("from cache", encoding="utf-8")
    monkeypatch.setattr(layout, "legacy_tool_output_dir", lambda *_: cache_dir)
    messages = [_msg("t1.txt")]

    resolve_tool_results_for_context(
        messages, tmp_path / "session", workspace_uuid="ws", key="s1"
    )

    assert messages[0]["content"][0]["content"] == "from cache"


def test_new_format_content_none_resolves_by_tool_id(tmp_path):
    from core.session.session_format import derive_tool_result_path

    session_dir = tmp_path / "sessions" / "sess"
    result_path = derive_tool_result_path(session_dir, "tu_new", "txt")
    result_path.parent.mkdir(parents=True)
    result_path.write_text("new format output", encoding="utf-8")
    messages = [{
        "role": "user",
        "content": [{
            "type": "tool_result", "tool_use_id": "tu_new", "content": None,
            "_meta": {"truncated": False, "file_size": 17},
        }],
    }]

    resolve_tool_results_for_context(messages, session_dir)

    assert messages[0]["content"][0]["content"] == "new format output"


def test_new_format_truncated_resolves_and_truncates(tmp_path):
    from core.session.session_format import derive_tool_result_path

    session_dir = tmp_path / "sessions" / "sess"
    result_path = derive_tool_result_path(session_dir, "tu_big", "txt")
    result_path.parent.mkdir(parents=True)
    result_path.write_text("x" * 40_000, encoding="utf-8")
    messages = [{
        "role": "user",
        "content": [{
            "type": "tool_result", "tool_use_id": "tu_big", "content": None,
            "_meta": {"truncated": True, "file_size": 40_000},
        }],
    }]

    resolve_tool_results_for_context(messages, session_dir)

    content = messages[0]["content"][0]["content"]
    assert isinstance(content, str)
    assert len(content) < 40_000
    assert "tokens truncated" in content


def test_arbitrary_tool_id_derives_safe_filename(tmp_path):
    from core.session.session_format import derive_tool_result_path, safe_filename

    session_dir = tmp_path / "sessions" / "sess"
    bad_id = "../evil id"
    result_path = derive_tool_result_path(session_dir, bad_id, "txt")
    assert result_path.name == f"{safe_filename(bad_id)}.txt"
    result_path.parent.mkdir(parents=True)
    result_path.write_text("safe derived content", encoding="utf-8")
    messages = [{
        "role": "user",
        "content": [{
            "type": "tool_result", "tool_use_id": bad_id, "content": None,
            "_meta": {"truncated": False},
        }],
    }]

    resolve_tool_results_for_context(messages, session_dir)

    assert messages[0]["content"][0]["content"] == "safe derived content"


def test_legacy_output_path_falls_back_to_tool_results_dir(tmp_path):
    session_dir = tmp_path / "sessions" / "sess"
    (session_dir / "tool-results").mkdir(parents=True)
    (session_dir / "tool-results" / "old.txt").write_text("from tool-results", encoding="utf-8")
    messages = [_msg("old.txt")]

    resolve_tool_results_for_context(messages, session_dir)

    assert messages[0]["content"][0]["content"] == "from tool-results"
