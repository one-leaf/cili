# -*- coding: utf-8 -*-
"""模型视图派生的金标测试（P5 只做测试，不改实现）。

同一会话在四条路径下派生的模型视图必须一致：

1. 首次运行：构造 → 请求投影
2. 重载：落盘 → 新 SessionStore.load() → 请求投影
3. fork：把有效消息复制进新会话 → 请求投影
4. 压缩后：追加摘要、标记旧消息失效 → 请求投影

**为什么只做测试**：设计文档 P5 原计划把压缩改成事件溯源、让
``derive_messages`` 成为唯一视图。实测有两点冲突——已落盘的
``_meta.valid`` 需要迁移，且不同调用点需要不同投影
（``routes_chat.py`` 明确不能剥 ``output_path``）。因此这里固定
「当前实现的不变量」，让未来任何改动先撞上这组断言，而不是改架构。

哈希口径：只对**结构**取哈希（role + 内容块类型/文本），不含 id /
created_at / seq 等每次生成都不同的字段。
"""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

from core.session.session import SessionStore


def _fingerprint(messages: list[dict]) -> str:
    """稳定的结构指纹：role + 块类型与文本，忽略 id/时间戳/seq。"""
    def norm_block(block):
        if not isinstance(block, dict):
            return block
        btype = block.get("type", "")
        if btype == "text":
            return ["text", block.get("text", "")]
        if btype == "tool_use":
            return ["tool_use", block.get("name", ""), block.get("input", {})]
        if btype == "tool_result":
            return ["tool_result", block.get("content", "")]
        if btype == "image":
            return ["image"]
        return ["other", btype]

    normalized = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, list):
            blocks = [norm_block(b) for b in content]
        else:
            blocks = content
        normalized.append([msg.get("role"), blocks])
    raw = json.dumps(normalized, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _seed(session: SessionStore) -> None:
    """一段带工具调用、工具结果与多轮对话的会话。"""
    session.add_message("user", "读一下 README")
    session.add_message("assistant", [
        {"type": "text", "text": "好的"},
        {"type": "tool_use", "id": "tu-1", "name": "read",
         "input": {"file_path": "README.md"}},
    ])
    session.add_message("user", [
        {"type": "tool_result", "tool_use_id": "tu-1", "content": "# Project"},
    ])
    session.add_message("assistant", [{"type": "text", "text": "README 是项目说明。"}])
    session.add_message("user", "再总结一下")
    session.add_message("assistant", [{"type": "text", "text": "总结完毕。"}])


def _session(tmp_path, name="sess"):
    """sessions_dir 是工作区级目录，SessionStore 自己拼出 {sessions_dir}/{id}。"""
    store = SessionStore(name, tmp_path)
    store.messages = []
    return store


# ─── 首次运行 vs 重载 ──────────────────────────────────────────────


def test_reload_derives_identical_view(tmp_path):
    """落盘后重载，模型视图与首次运行逐字节一致。"""
    store = _session(tmp_path)
    _seed(store)
    store.save(force=True)
    before = _fingerprint(store.get_valid_messages())

    reloaded = SessionStore(store.session_id, store.sessions_dir)
    assert reloaded.load() is True
    after = _fingerprint(reloaded.get_valid_messages())

    assert before == after


def test_reload_preserves_tool_use_result_pairing(tmp_path):
    """重载后 tool_use / tool_result 仍配对（不可拆散）。"""
    store = _session(tmp_path, "pair")
    _seed(store)
    store.save(force=True)

    reloaded = SessionStore(store.session_id, store.sessions_dir)
    reloaded.load()
    roles = [m["role"] for m in reloaded.get_valid_messages()]
    assert roles[1] == "assistant"
    assert roles[2] == "user"
    blocks = reloaded.get_valid_messages()[2]["content"]
    assert blocks[0]["type"] == "tool_result"
    assert blocks[0]["tool_use_id"] == "tu-1"


# ─── fork ──────────────────────────────────────────────────────────


def test_fork_copy_derives_identical_view(tmp_path):
    """把有效消息复制进新会话（fork 的快照路径），视图不变。"""
    store = _session(tmp_path, "src")
    _seed(store)
    source_view = _fingerprint(store.get_valid_messages())

    forked = _session(tmp_path, "dst")
    # SessionStore.get_valid_messages() 不带 strip_meta 参数；直接按上下文谓词
    # 取有效消息（与 runner 层 fork 复制同一条过滤规则）
    from core.session.session import is_message_in_context

    for msg in store.messages:
        if not is_message_in_context(msg):
            continue
        meta = {k: v for k, v in (msg.get("_meta") or {}).items() if k != "seq"}
        forked.add_message(msg["role"], copy.deepcopy(msg.get("content")), meta=meta)

    assert _fingerprint(forked.get_valid_messages()) == source_view


# ─── 压缩后 ────────────────────────────────────────────────────────


def test_compaction_view_contains_summary_and_tail(tmp_path):
    """压缩后：摘要在最前，未被标记失效的尾部仍在，顺序不变。"""
    store = _session(tmp_path, "compact")
    _seed(store)

    # 模拟 full compact：旧消息标记失效，摘要置顶
    for msg in store.messages[:4]:
        msg.setdefault("_meta", {})["valid"] = False
    store.insert_message(
        0, "user", [{"type": "text", "text": "[Previous conversation summary]\n\n摘要"}],
        meta={"summary": True, "persist_history": True},
    )
    store.save(force=True)

    view = store.get_valid_messages()
    assert view[0]["content"][0]["text"].startswith("[Previous conversation summary]")
    assert [m["role"] for m in view] == ["user", "user", "assistant"]


def test_compaction_view_survives_reload(tmp_path):
    """压缩后的视图在重载后保持一致（摘要行 + checkpoint 落盘）。"""
    store = _session(tmp_path, "compact2")
    _seed(store)
    store.save(force=True)
    ids = [m["_meta"]["id"] for m in store.messages]
    compaction = {"layer": 2}
    store.add_message(
        "user", [{"type": "text", "text": "[Previous conversation summary]\n\n摘要"}],
        meta={"summary": True, "persist_history": True, "compaction": compaction},
    )
    summary = store.messages[-1]
    kept = [store.messages[4], store.messages[5]]
    store.add_checkpoint(
        reason="compaction", summary_id=summary["_meta"]["id"],
        kept_ids=[ids[4], ids[5]], compaction=compaction,
    )
    store.save(force=True)
    # 模拟新格式压缩后的内存视图：摘要 + kept_ids
    store.messages = [summary, *kept]
    store.mark_dirty()
    before = _fingerprint(store.get_valid_messages())

    reloaded = SessionStore(store.session_id, store.sessions_dir)
    reloaded.load()
    assert _fingerprint(reloaded.get_valid_messages()) == before


# ─── 请求投影 ──────────────────────────────────────────────────────


def test_projection_is_stable_across_calls(runner):
    """同一 runner 连续两次投影结果一致（缓存不引入漂移）。"""
    runner.add_message("user", "问题")
    runner.add_message("assistant", [{"type": "text", "text": "回答"}])

    first = _fingerprint(runner.runner.build_projected_messages())
    second = _fingerprint(runner.runner.build_projected_messages())
    assert first == second


def test_projection_strips_internal_meta(runner):
    """投影剥掉内部 _meta：模型看不到 seq / valid 这类落盘字段。"""
    runner.add_message("user", "问题")
    runner.add_message("assistant", [{"type": "text", "text": "回答"}])
    runner.session.save(force=True)

    projected = runner.runner.build_projected_messages()
    for msg in projected:
        meta = msg.get("_meta") or {}
        assert "seq" not in meta
        assert "valid" not in meta
        assert "conclusion" not in meta


@pytest.mark.parametrize("strip", [True, False])
def test_valid_messages_cache_matches_rebuild(runner, strip):
    """脏标记缓存的返回值与重新构建一致（缓存只是加速，不改变语义）。"""
    runner.add_message("user", "问题")
    runner.add_message("assistant", [{"type": "text", "text": "回答"}])

    cached = _fingerprint(runner.session.get_valid_messages())
    # 强制让缓存失效后重建
    runner.session.mark_dirty()
    rebuilt = _fingerprint(runner.session.get_valid_messages())
    assert cached == rebuilt
