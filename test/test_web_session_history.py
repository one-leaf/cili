"""历史会话工具结果回填：cache 布局定位与多模态输出转文本。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from web.session_history import _multimodal_result_text, _resolve_tool_results_for_session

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
    from core.ws.workspace_layout import legacy_tool_output_dir

    out_dir = legacy_tool_output_dir("test", SID)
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

    from web.session_history import _ui_history_from_runner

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
    # 图片块转路径视图：保留缩略图路径，base64 不下发
    first_block = view[1]["content"][0]
    assert first_block["type"] == "image"
    assert first_block["_meta"]["path"] == "uploads/a.png"
    assert first_block["source"]["type"] == "path"
    assert "base64" not in json.dumps(view, ensure_ascii=False)
    # 回合中的块级 _meta 立即可用（不用等 checkpoint 写 commits）
    assert view[2]["content"][0]["_meta"]["output_path"] == "t1.json"
    # 深拷贝：回填不会改到 live 消息
    view[2]["content"][0]["_meta"]["injected"] = True
    assert "injected" not in source[4]["content"][0]["_meta"]


def test_live_new_format_merges_disk_full_history(tmp_path):
    """新格式内存 messages 是压缩后的模型视图：UI 以磁盘全量为底并合并未落盘尾部。"""
    from core.session.session import SessionStore
    from web.session_history import _ui_history_from_runner

    sessions_dir = tmp_path / ".cili" / "sessions"
    store = SessionStore.create_new_session(sessions_dir, "live-merge")
    store.add_message("user", "m1")
    store.add_message("assistant", "m2")
    store.save(force=True)
    id1 = store.messages[0]["_meta"]["id"]
    id2 = store.messages[1]["_meta"]["id"]

    # 模拟 L2 压缩后内存只剩最后一条 + 一条尚未落盘的新消息
    kept = dict(store.messages[-1])
    kept["content"] = "m2-live"
    pending = {"role": "user", "content": "m3-pending", "_meta": {"id": "m3"}}
    store.messages = [kept, pending]

    view = _ui_history_from_runner(SimpleNamespace(session=store))

    assert [m["content"] for m in view] == ["m1", "m2-live", "m3-pending"]
    assert [m["_meta"]["id"] for m in view] == [id1, id2, "m3"]
    # 深拷贝隔离：修改视图不改内存对象
    view[1]["content"] = "changed"
    assert kept["content"] == "m2-live"


def test_full_content_truncated_images_reads_external_text(tmp_path):
    """执行详情 full_content=True：含图截断结果也要拼回外置完整文本 + 图片块。"""
    from web.session_history import _resolve_tool_results_for_session

    session_dir = _session_dir(tmp_path)
    tool_dir = session_dir / "tool-results"
    tool_dir.mkdir()
    full_text = "完整文本" * 2000
    (tool_dir / "tu_img.txt").write_text(full_text, encoding="utf-8")
    messages = [{
        "role": "user",
        "content": [{
            "type": "tool_result", "tool_use_id": "tu_img",
            "content": [{
                "type": "image",
                "source": {"type": "path", "path": "attachments/a.png",
                           "media_type": "image/png"},
            }],
            "_meta": {"tool_name": "read", "truncated": True,
                      "file_size": len(full_text)},
        }],
    }]

    _resolve_tool_results_for_session(messages, session_dir, full_content=True)

    content = messages[0]["content"][0]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": full_text}
    assert content[1]["type"] == "image"
    assert content[1]["source"]["path"] == "attachments/a.png"
    assert "已截断显示" not in content[0]["text"]
    # 非 full_content 仍走截断提示
    messages2 = [{
        "role": "user",
        "content": [{
            "type": "tool_result", "tool_use_id": "tu_img",
            "content": [{
                "type": "image",
                "source": {"type": "path", "path": "attachments/a.png"},
            }],
            "_meta": {"tool_name": "read", "truncated": True,
                      "file_size": len(full_text)},
        }],
    }]
    _resolve_tool_results_for_session(messages2, session_dir, full_content=False)
    text = messages2[0]["content"][0]["content"][0]["text"]
    assert "已截断显示" in text
    assert len(text) < len(full_text)


def test_multimodal_result_text_plain_json_passthrough():
    """非多模态 JSON 返回 None，调用方按普通文本处理。"""
    assert _multimodal_result_text('{"a": 1}') is None
    assert _multimodal_result_text("not json") is None
    # 空多模态（无文本无图片）也退回原文，不产出空内容
    assert _multimodal_result_text('{"type": "multimodal", "blocks": []}') is None


def test_build_history_view_strips_inline_base64():
    """老会话 jsonl 里内联的图片 base64 不下发：只留工作区相对路径。"""
    from core.media.image_pipeline import build_history_view

    messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "看图"},
            {"type": "image",
             "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
             "_meta": {"path": "uploads/a.png", "media_type": "image/png"}},
        ]},
        # 没有落盘路径的老图：只留占位标记
        {"role": "user", "content": [
            {"type": "image",
             "source": {"type": "base64", "media_type": "image/jpeg", "data": "BBBB"}},
        ]},
        {"role": "assistant", "content": "普通消息不动"},
    ]

    view = build_history_view(messages)

    assert "AAAA" not in json.dumps(view, ensure_ascii=False)
    assert "BBBB" not in json.dumps(view, ensure_ascii=False)
    img = view[0]["content"][1]
    assert img["type"] == "image" and img["_meta"]["path"] == "uploads/a.png"
    assert img["source"]["type"] == "path" and "data" not in img["source"]
    assert view[1]["content"][0]["source"]["type"] == "missing"
    # 不含图片的消息原样共享，不复制
    assert view[2] is messages[2]
    # 不改原消息
    assert messages[0]["content"][1]["source"]["data"] == "AAAA"


def test_build_history_view_tool_result_images_use_image_refs():
    """tool_result 内嵌图片按 image_refs 顺序拿路径，base64 同样剔除。"""
    from core.media.image_pipeline import build_history_view

    messages = [{"role": "user", "content": [{
        "type": "tool_result", "tool_use_id": "t1",
        "content": [
            {"type": "text", "text": "shot"},
            {"type": "image",
             "source": {"type": "base64", "media_type": "image/png", "data": "CCCC"}},
        ],
        "_meta": {"image_refs": [{"path": "attachments/t1-0.png"}]},
    }]}]

    view = build_history_view(messages)

    tool_result = view[0]["content"][0]
    assert "CCCC" not in json.dumps(view, ensure_ascii=False)
    img = tool_result["content"][1]
    assert img["_meta"]["path"] == "attachments/t1-0.png"
    assert img["source"]["type"] == "path"


def test_get_session_disk_view_has_no_inline_base64(tmp_path, monkeypatch):
    """磁盘历史与 runner 历史同口径：接口响应里不出现 base64 图片。"""
    import asyncio

    from web import routes_session_admin as routes_workspace

    (tmp_path / "sessions" / "abc12345").mkdir(parents=True)
    (tmp_path / "sessions" / "abc12345" / "index.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        routes_workspace, "load_history_meta",
        lambda d: {"session_id": "abc12345", "name": "n", "metadata": {}},
    )
    monkeypatch.setattr(
        routes_workspace, "load_history_messages",
        lambda d: [{"role": "user", "content": [
            {"type": "image",
             "source": {"type": "base64", "media_type": "image/jpeg", "data": "DDDD"},
             "_meta": {"path": "uploads/a.jpg"}},
        ], "_meta": {}}],
    )
    monkeypatch.setattr(routes_workspace, "registry", SimpleNamespace(get=lambda key: None))
    monkeypatch.setattr(routes_workspace, "read_todos", lambda *a, **k: [], raising=False)

    result = asyncio.run(
        routes_workspace.get_session("ws-uuid", "abc12345", None, 0, ws_dir=tmp_path)
    )

    payload = json.dumps(result["messages"], ensure_ascii=False)
    assert "DDDD" not in payload
    assert result["messages"][0]["content"][0]["_meta"]["path"] == "uploads/a.jpg"


# ─── 新格式：tool-results 按 id 推导 / path 图片块 / 回复 JSON 叠加 ───


def test_new_format_external_text_resolves_by_tool_id(tmp_path):
    """新格式 content=None 的纯文本结果按 tool_use_id 推导 tool-results/{id}.txt。"""
    session_dir = _session_dir(tmp_path)
    (session_dir / "tool-results").mkdir(parents=True)
    (session_dir / "tool-results" / "call_new_1.txt").write_text("完整输出内容", encoding="utf-8")
    messages = _messages(output_path="", content=None, tool_use_id="call_new_1")

    _resolve_tool_results_for_session(messages, session_dir, "test")

    block = messages[1]["content"][0]
    assert block["content"] == "完整输出内容"
    assert "output_path" not in block["_meta"]


def test_new_format_truncated_result_guide_uses_tool_results_path(tmp_path):
    """新格式截断结果：指南里的文件路径应指向 tool-results/ 内相对路径。"""
    session_dir = _session_dir(tmp_path)
    (session_dir / "tool-results").mkdir(parents=True)
    text = "HEAD-" + "x" * 30_000 + "-TAIL"
    path = session_dir / "tool-results" / "call_trunc_1.txt"
    path.write_text(text, encoding="utf-8")
    messages = _messages(output_path="", content=None, tool_use_id="call_trunc_1")
    messages[1]["content"][0]["_meta"].update({
        "truncated": True, "file_size": len(text),
    })

    _resolve_tool_results_for_session(messages, session_dir, "test")

    content = messages[1]["content"][0]["content"]
    assert "tokens truncated" in content
    assert "tool-results/call_trunc_1.txt" in content
    assert "完整输出保存在文件: 。" not in content


def test_new_format_arbitrary_tool_id_derives_safe_filename(tmp_path):
    session_dir = _session_dir(tmp_path)
    from core.session.session_format import safe_filename

    tool_id = "call:with:colon"
    (session_dir / "tool-results").mkdir(parents=True)
    (session_dir / "tool-results" / f"{safe_filename(tool_id)}.txt").write_text(
        "任意 id 输出", encoding="utf-8")
    messages = _messages(output_path="", content=None, tool_use_id=tool_id)

    _resolve_tool_results_for_session(messages, session_dir, "test")

    assert messages[1]["content"][0]["content"] == "任意 id 输出"


def test_new_format_path_image_block_expands_and_derives_image_refs(tmp_path):
    """新 path 图片块按 session_dir 展开为工作区相对路径，并派生 UI image_refs。"""
    from core.media.image_pipeline import build_history_view
    from web.session_history import session_path_resolver

    workspace = tmp_path / "ws"
    session_dir = workspace / ".cili" / "sessions" / "s1"
    session_dir.mkdir(parents=True)
    messages = [{"role": "user", "content": [{
        "type": "tool_result", "tool_use_id": "t1",
        "content": [
            {"type": "text", "text": "[Image: x]"},
            {"type": "image", "source": {
                "type": "path", "path": "attachments/t1-0.png",
                "media_type": "image/png",
            }, "width": 8, "height": 8},
        ],
        "_meta": {"tool_name": "read"},
    }]}]

    view = build_history_view(
        messages, path_resolver=session_path_resolver(session_dir, workspace))
    _resolve_tool_results_for_session(view, session_dir, "test")

    block = view[0]["content"][0]
    expected = ".cili/sessions/s1/attachments/t1-0.png"
    img = block["content"][1]
    assert img["type"] == "image"
    assert img["_meta"]["path"] == expected
    assert img["source"]["type"] == "path" and "data" not in img["source"]
    assert block["_meta"]["image_refs"] == [{
        "path": expected, "media_type": "image/png",
    }]
    assert "base64" not in json.dumps(view, ensure_ascii=False)


def test_old_meta_path_not_expanded_as_session_relative(tmp_path):
    """旧格式 _meta.path 是工作区相对路径，不能被 path_resolver 二次展开。"""
    from core.media.image_pipeline import build_history_view
    from web.session_history import session_path_resolver

    workspace = tmp_path / "ws"
    session_dir = workspace / ".cili" / "sessions" / "s1"
    session_dir.mkdir(parents=True)
    messages = [{"role": "user", "content": [{
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
        "_meta": {"path": "uploads/a.png", "media_type": "image/png"},
    }]}]

    view = build_history_view(
        messages, path_resolver=session_path_resolver(session_dir, workspace))

    img = view[0]["content"][0]
    assert img["_meta"]["path"] == "uploads/a.png"
    assert "AAAA" not in json.dumps(view, ensure_ascii=False)


def test_live_runner_view_expands_new_path_images(tmp_path):
    from web.session_history import _ui_history_from_runner

    workspace = tmp_path / "ws"
    session_dir = workspace / ".cili" / "sessions" / "s1"
    session_dir.mkdir(parents=True)
    source = [
        {"role": "user", "content": "你好", "_meta": {"id": "m1"}},
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "t1",
            "content": [{
                "type": "image",
                "source": {"type": "path", "path": "attachments/t1-0.png",
                           "media_type": "image/png"},
            }],
            "_meta": {"tool_name": "read"},
        }], "_meta": {"id": "m2"}},
    ]
    runner = SimpleNamespace(
        session=SimpleNamespace(messages=source, session_dir=session_dir))

    view = _ui_history_from_runner(runner, workspace_dir=workspace)

    img = view[1]["content"][0]["content"][0]
    assert img["_meta"]["path"] == ".cili/sessions/s1/attachments/t1-0.png"
    # 深拷贝：live 消息不被改写
    assert "path" not in source[1]["content"][0]["content"][0].get("_meta", {})


def test_resolve_applies_reply_json_overlay(tmp_path):
    """直接拿未叠加的占位消息渲染时，也读回复 JSON 回填答案与 answered 标记。"""
    from core.session.session_format import write_reply_json

    session_dir = _session_dir(tmp_path)
    messages = [
        {"role": "assistant", "content": [{
            "type": "tool_use", "id": "ask_1", "name": "ask_user",
            "input": {"questions": [{"question": "q"}]},
        }]},
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "ask_1", "content": None,
            "_meta": {"ask_user_completed": False, "tool_name": "ask_user"},
        }]},
    ]
    write_reply_json(session_dir, "ask_1", kind="question", outcome="answered",
                     text="答案文本")

    _resolve_tool_results_for_session(messages, session_dir, "test")

    block = messages[1]["content"][0]
    assert block["content"] == "答案文本"
    assert block["_meta"]["ask_user_completed"] is True
    assert block["_meta"]["outcome"] == "answered"
    assert messages[0]["content"][0]["_meta"]["answered"] is True
    assert messages[0]["content"][0]["_meta"]["answered_outcome"] == "answered"


def test_get_session_new_format_expands_path_images(tmp_path, monkeypatch):
    """get_session 磁盘视图：新格式 path 图片展开、派生 image_refs、不下发 base64。"""
    import asyncio

    from core.session.session import SessionStore
    from web import routes_session_admin as routes_workspace

    workspace = tmp_path / "ws"
    ws_dir = workspace / ".cili"
    sessions_dir = ws_dir / "sessions"
    store = SessionStore.create_new_session(sessions_dir, "新格式会话")
    store.add_message("user", "看图", flush=True)
    store.add_message("assistant", [{
        "type": "tool_use", "id": "t1", "name": "read",
        "input": {"file_path": "x.png"},
    }], flush=True)
    store.add_message("user", [{
        "type": "tool_result", "tool_use_id": "t1",
        "content": [
            {"type": "text", "text": "[Image: x.png (image/png)]"},
            {"type": "image", "source": {
                "type": "path", "path": "attachments/t1-0.png",
                "media_type": "image/png",
            }, "width": 8, "height": 8},
        ],
        "_meta": {"tool_name": "read"},
    }], flush=True)
    store.save(force=True)
    (store.session_dir / "attachments").mkdir(exist_ok=True)
    (store.session_dir / "attachments" / "t1-0.png").write_bytes(b"png")
    monkeypatch.setattr(routes_workspace, "registry", SimpleNamespace(get=lambda key: None))

    result = asyncio.run(
        routes_workspace.get_session("ws-uuid", store.session_id, None, 0, ws_dir=ws_dir)
    )

    block = result["messages"][2]["content"][0]
    expected = f".cili/sessions/{store.session_id}/attachments/t1-0.png"
    assert block["content"][1]["_meta"]["path"] == expected
    assert block["_meta"]["image_refs"][0]["path"] == expected
    assert "base64" not in json.dumps(result["messages"], ensure_ascii=False)
