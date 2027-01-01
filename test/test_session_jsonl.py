"""Tests for 会话新格式布局（messages.jsonl 自描述行 + checkpoints.jsonl + state.json + meta.json）。

覆盖不变式：新会话不写 index.json；UI 读 jsonl 全历史（压缩前消息保留）；
模型视图 = 消息行 + 最新 checkpoint + state.invalidated_ids + 回复 JSON 叠加；
spill 后模型 content=None / UI 原始内容；revert/clear/checkpoint/水位；并发追加、
坏尾恢复、旧格式（单文件 index.json / 旧 3 层）兼容迁移。
"""

import json
import os
import threading
from pathlib import Path

import pytest

from core.migration import migrate_session_to_new_layout
from core.session.session import (
    MESSAGES_FILE,
    SessionStore,
    build_model_messages,
    load_history_messages,
    read_jsonl,
    read_meta,
)
from core.session.session_format import (
    CHECKPOINTS_FILE,
    STATE_FILE,
    read_checkpoints,
    read_state,
    reply_json_path,
    write_state_atomic,
)


def _new_session(test_workspace, name="RT"):
    sessions_dir = Path(test_workspace) / ".sess_jsonl"
    return SessionStore.create_new_session(sessions_dir, name), sessions_dir


def _session_dir(sessions_dir, session_id):
    return sessions_dir / session_id


class TestRoundTrip:
    def test_round_trip_full_history_and_model_view(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "hello", meta={"debug_only": 1})
        sm.add_message("assistant", "hi there")
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "toolu_1", "content": "result text",
            "meta": {"tool_name": "bash", "ask_user_completed": False},
        }])
        sm.save()

        sdir = _session_dir(sessions_dir, sm.session_id)
        assert not (sdir / "index.json").exists()

        # UI 全历史 = 全部 jsonl 行（自描述，块级 meta 白名单留在行内）
        hist = load_history_messages(sdir)
        assert len(hist) == 3
        assert hist[0]["content"] == "hello"
        assert hist[0]["meta"]["id"]
        assert hist[0]["meta"]["seq"] == 0
        assert hist[1]["meta"]["seq"] == 1
        block = hist[2]["content"][0]
        assert block["tool_use_id"] == "toolu_1"
        assert block["meta"]["tool_name"] == "bash"
        assert block["meta"]["ask_user_completed"] is False
        assert "debug_only" not in hist[0]["meta"]

        # jsonl 行自描述：顶层字段齐全；白名单外消息级键不落盘；块级白名单 key 保留（含 False）
        lines = read_jsonl(sdir / MESSAGES_FILE)
        assert len(lines) == 3
        assert {"seq", "id", "role", "content", "created_at"} <= set(lines[0])
        assert "debug_only" not in (lines[0].get("meta") or {})
        assert lines[2]["content"][0]["meta"]["tool_name"] == "bash"
        assert lines[2]["content"][0]["meta"]["ask_user_completed"] is False
        assert lines[2]["id"] == hist[2]["meta"]["id"]

        # state.json 列表缓存与当前态
        state, issues = read_state(sdir)
        assert issues == []
        assert state["message_count"] == 3
        assert state["last_message_id"] == lines[-1]["id"]
        assert state["preview"] == "hello"
        assert state["context"]["epoch"] == 0
        assert read_checkpoints(sdir) == []

        # 模型视图与内存消息内容一致（debug_only 不落盘但不影响 content）
        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        assert [m["role"] for m in loaded.messages] == ["user", "assistant", "user"]
        assert [m["content"] for m in loaded.messages] == [m["content"] for m in sm.messages]
        assert [m["meta"]["seq"] for m in loaded.messages] == [0, 1, 2]

    def test_state_tracks_order_without_index_json(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        for i in range(4):
            sm.add_message("user" if i % 2 == 0 else "assistant", f"msg{i}")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        assert not (sdir / "index.json").exists()
        lines = read_jsonl(sdir / MESSAGES_FILE)
        assert [row["seq"] for row in lines] == [0, 1, 2, 3]
        state, issues = read_state(sdir)
        assert issues == []
        assert state["message_count"] == 4
        assert state["last_message_id"] == lines[-1]["id"]


class TestFastReload:
    def test_load_does_not_read_attachments_or_external_text(self, test_workspace, monkeypatch):
        """加载/历史视图只读 jsonl/meta/state/回复 JSON，不读图片附件与外置 .txt。"""
        sm, sessions_dir = _new_session(test_workspace)
        sdir = _session_dir(sessions_dir, sm.session_id)
        sm.add_message("assistant", [{
            "type": "tool_use", "id": "toolu_img", "name": "read", "input": {},
        }])
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "toolu_img", "content": [
                {"type": "text", "text": "图片"},
                {"type": "image", "source": {
                    "type": "path", "path": "attachments/toolu_img-0.png",
                    "media_type": "image/png",
                }},
            ],
        }])
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "toolu_txt", "content": None,
            "meta": {"tool_name": "bash", "truncated": True, "file_size": 10},
        }])
        sm.add_message("assistant", [{
            "type": "tool_use", "id": "toolu_q", "name": "ask_user",
            "input": {"question": "继续？"},
        }])
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "toolu_q",
            "content": "等待用户回答...", "meta": {"ask_user_completed": False, "kind": "question"},
        }])
        sm.save()

        (sdir / "attachments").mkdir(exist_ok=True)
        image_path = sdir / "attachments" / "toolu_img-0.png"
        image_path.write_bytes(b"\x89PNG\r\n")
        (sdir / "tool-results").mkdir(exist_ok=True)
        external_path = sdir / "tool-results" / "toolu_txt.txt"
        external_path.write_text("big output", encoding="utf-8")
        reply_path = reply_json_path(sdir, "toolu_q")
        reply_path.parent.mkdir(parents=True, exist_ok=True)
        reply_path.write_text(json.dumps({
            "version": 1, "tool_use_id": "toolu_q", "kind": "question",
            "outcome": "answered", "text": "继续", "settled_at": "2027-01-01 00:00:00",
        }, ensure_ascii=False), encoding="utf-8")

        read_text_calls: list[Path] = []
        read_bytes_calls: list[Path] = []
        orig_text = Path.read_text
        orig_bytes = Path.read_bytes

        def spy_text(self, *args, **kwargs):
            read_text_calls.append(Path(self))
            return orig_text(self, *args, **kwargs)

        def spy_bytes(self, *args, **kwargs):
            read_bytes_calls.append(Path(self))
            return orig_bytes(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", spy_text)
        monkeypatch.setattr(Path, "read_bytes", spy_bytes)

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        hist = load_history_messages(sdir)
        build_model_messages(sdir)

        accessed = {p.resolve() for p in (*read_text_calls, *read_bytes_calls)}
        assert image_path.resolve() not in accessed
        assert external_path.resolve() not in accessed
        assert reply_path.resolve() in accessed
        # 叠加后占位卡读到答案，图片块仍是路径引用（不内联）
        answered = [m for m in hist if isinstance(m.get("content"), list)
                    and any(b.get("tool_use_id") == "toolu_q" for b in m["content"]
                            if isinstance(b, dict))]
        assert answered and answered[-1]["content"][0]["content"] == "继续"
        image_block = next(
            b for m in loaded.messages if isinstance(m.get("content"), list)
            for b in m["content"]
            if isinstance(b, dict) and b.get("tool_use_id") == "toolu_img"
        )["content"][1]
        assert image_block["source"]["path"] == "attachments/toolu_img-0.png"


class TestCompaction:
    def test_full_compact_preserves_jsonl_history(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        for i in range(5):
            sm.add_message("user", f"msg{i}")
        sm.save()
        ids = [m["meta"]["id"] for m in sm.messages]
        compaction = {"layer": 2, "before_tokens": 100, "after_tokens": 20,
                      "invalidated": 3, "reason": "threshold"}
        sm.add_message(
            "user", "[Previous conversation summary]\n\n摘要",
            meta={"summary": True, "persist_history": True, "compaction": compaction},
        )
        summary_id = sm.messages[-1]["meta"]["id"]
        sm.add_checkpoint(
            reason="compaction", summary_id=summary_id,
            kept_ids=[ids[3], ids[4]], compaction=compaction,
        )
        sm.save(force=True)

        sdir = _session_dir(sessions_dir, sm.session_id)
        # 模型视图：摘要 → kept_ids → 摘要行之后的新消息
        model = build_model_messages(sdir)
        assert len(model) == 3
        assert model[0]["content"].startswith("[Previous conversation summary]")
        assert model[0]["meta"]["summary"] is True
        assert [m["content"] for m in model[1:]] == ["msg3", "msg4"]

        # UI 全历史：5 条原始消息保留，摘要行不进 UI
        hist = load_history_messages(sdir)
        assert [m["content"] for m in hist] == [f"msg{i}" for i in range(5)]
        # jsonl 追加了摘要行（persist_history）
        lines = read_jsonl(sdir / MESSAGES_FILE)
        assert len(lines) == 6
        assert lines[-1]["meta"]["summary"] is True
        assert lines[-1]["meta"]["compaction"]["layer"] == 2
        # checkpoint 记录 summary/kept/compaction
        cps = read_checkpoints(sdir)
        assert len(cps) == 1
        assert cps[0]["reason"] == "compaction"
        assert cps[0]["summary_id"] == summary_id
        assert cps[0]["kept_ids"] == [ids[3], ids[4]]
        assert cps[0]["compaction"]["layer"] == 2

    def test_invalidate_removes_from_model_view_keeps_jsonl(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "keep me")
        sm.add_message("user", "drop me")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        drop_id = sm.messages[1]["meta"]["id"]
        sm.add_invalidated_ids([drop_id])
        sm.save()

        assert [m["content"] for m in build_model_messages(sdir)] == ["keep me"]
        assert len(load_history_messages(sdir)) == 2
        state, _ = read_state(sdir)
        assert state["context"]["invalidated_ids"] == [drop_id]


class TestAskUserAnswer:
    def _seed_placeholder(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "question?")
        sm.add_message("assistant", [{"type": "tool_use", "id": "toolu_q", "name": "ask_user",
                                      "input": {"question": "question?"}}])
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "toolu_q", "content": "等待用户回答...",
            "meta": {"ask_user_completed": False, "kind": "question"},
        }])
        sm.save()
        return sm, sessions_dir, _session_dir(sessions_dir, sm.session_id)

    def test_answer_reload_from_reply_json(self, test_workspace):
        sm, sessions_dir, sdir = self._seed_placeholder(test_workspace)
        answer = "答案是 42"
        reply_path = reply_json_path(sdir, "toolu_q")
        reply_path.parent.mkdir(parents=True, exist_ok=True)
        reply_path.write_text(json.dumps({
            "version": 1,
            "tool_use_id": "toolu_q",
            "kind": "question",
            "outcome": "answered",
            "text": answer,
            "settled_at": "2027-01-01 00:00:00",
        }, ensure_ascii=False), encoding="utf-8")

        # 消息行 append-only：占位行仍保留 pending 状态
        rows = read_jsonl(sdir / MESSAGES_FILE)
        assert rows[-1]["content"][0]["content"] == "等待用户回答..."
        assert rows[-1]["content"][0]["meta"]["ask_user_completed"] is False

        # 加载叠加：模型视图与 UI 历史均读到答案与结算态
        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        block = loaded.messages[-1]["content"][0]
        assert block["content"] == answer
        assert block["meta"]["ask_user_completed"] is True
        assert block["meta"]["outcome"] == "answered"
        assert block["meta"]["settled_at"] == "2027-01-01 00:00:00"
        tool_use = loaded.messages[-2]["content"][0]
        assert tool_use["meta"]["answered"] is True
        assert tool_use["meta"]["answered_outcome"] == "answered"

        hist = load_history_messages(sdir)
        b2 = hist[-1]["content"][0]
        assert b2["content"] == answer
        assert b2["meta"]["ask_user_completed"] is True

    def test_missing_or_invalid_reply_keeps_pending(self, test_workspace):
        sm, sessions_dir, sdir = self._seed_placeholder(test_workspace)
        reply_path = reply_json_path(sdir, "toolu_q")
        reply_path.parent.mkdir(parents=True, exist_ok=True)
        reply_path.write_text(json.dumps({
            "version": 1, "tool_use_id": "other", "kind": "question", "text": "x",
        }), encoding="utf-8")

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        block = loaded.messages[-1]["content"][0]
        assert block["content"] == "等待用户回答..."
        assert block["meta"]["ask_user_completed"] is False


class TestRevertClear:
    def test_revert_truncates_jsonl_and_rolls_back_seq(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        for i in range(5):
            sm.add_message("user", f"m{i}")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)

        target_id = sm.messages[2]["meta"]["id"]
        deleted = sm.revert_to_message(target_id)
        assert deleted == 3  # m2、m3、m4 删除（撤销到 m2 之前，与旧 API 一致）

        lines = read_jsonl(sdir / MESSAGES_FILE)
        assert [row["seq"] for row in lines] == [0, 1]
        assert [m["content"] for m in sm.messages] == ["m0", "m1"]

        # next_seq 回退：新消息复用被截断的序号
        sm.add_message("user", "after revert")
        sm.save()
        lines = read_jsonl(sdir / MESSAGES_FILE)
        assert lines[-1]["seq"] == 2

    def test_revert_unknown_id_raises(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "m0")
        sm.save()
        try:
            sm.revert_to_message("no-such-id")
            assert False, "should raise ValueError"
        except ValueError:
            pass

    def test_revert_keeps_messages_list_identity(self, test_workspace):
        """live runner/ConversationStore 共享 messages list：revert 必须原地切片。"""
        sm, sessions_dir = _new_session(test_workspace)
        for i in range(3):
            sm.add_message("user", f"m{i}")
        sm.save()
        shared = sm.messages
        sm.revert_to_message(sm.messages[1]["meta"]["id"])
        assert sm.messages is shared
        assert [m["content"] for m in shared] == ["m0"]

    def test_revert_pre_compaction_message_by_raw_line(self, test_workspace):
        """L2 后 UI 全历史仍可见的旧消息可按原始行 id revert。"""
        sm, sessions_dir = _new_session(test_workspace)
        for i in range(5):
            sm.add_message("user", f"m{i}")
        sm.save()
        ids = [m["meta"]["id"] for m in sm.messages]
        compaction = {"layer": 2, "invalidated": 3, "reason": "threshold"}
        sm.add_message(
            "user", "[Previous conversation summary]\n\n摘要",
            meta={"summary": True, "persist_history": True, "compaction": compaction},
        )
        summary_id = sm.messages[-1]["meta"]["id"]
        sm.add_checkpoint(
            reason="compaction", summary_id=summary_id,
            kept_ids=[ids[3], ids[4]], compaction=compaction,
        )
        sm.save(force=True)
        sdir = _session_dir(sessions_dir, sm.session_id)
        sm = SessionStore.load_session(sm.session_id, sessions_dir)
        assert sm is not None
        # 模型视图只有 摘要 + m3 + m4，m1 不在其中
        assert ids[1] not in [m.get("meta", {}).get("id") for m in sm.messages]
        raw_before = read_jsonl(sdir / MESSAGES_FILE)
        expected_remaining = [r for r in raw_before if r.get("seq", -1) < 1]
        expected_deleted = len(raw_before) - len(expected_remaining)

        deleted = sm.revert_to_message(ids[1])
        assert deleted == expected_deleted
        assert [m["content"] for m in sm.messages] == ["m0"]
        assert [r["content"] for r in read_jsonl(sdir / MESSAGES_FILE)] == ["m0"]
        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert [m["content"] for m in loaded.messages] == ["m0"]

    def test_clear_writes_disk(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "m0")
        sm.add_message("assistant", "m1")
        sm.save()
        sm.clear()
        sdir = _session_dir(sessions_dir, sm.session_id)
        assert sm.messages == []
        assert load_history_messages(sdir) == []
        assert read_jsonl(sdir / MESSAGES_FILE) == []
        assert not (sdir / "index.json").exists()
        assert not (sdir / "baseline.jsonl").exists()
        state, issues = read_state(sdir)
        assert issues == []
        assert state["message_count"] == 0
        assert state["last_message_id"] == ""
        assert state["context"]["epoch"] == 1
        cps = read_checkpoints(sdir)
        assert len(cps) == 1
        assert cps[0]["reason"] == "clear"
        assert cps[0]["summary_id"] is None
        assert cps[0]["kept_ids"] == []


class TestSidecarCleanup:
    def test_revert_removes_orphan_sidecars_and_keeps_referenced(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("assistant", [{
            "type": "tool_use", "id": "tu_keep", "name": "read", "input": {},
        }])
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "tu_keep", "content": [
                {"type": "text", "text": "图"},
                {"type": "image", "source": {
                    "type": "path", "path": "attachments/tu_keep-0.png",
                    "media_type": "image/png",
                }},
            ],
        }])
        sm.add_message("assistant", [{
            "type": "tool_use", "id": "tu_drop", "name": "read", "input": {},
        }])
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "tu_drop", "content": [
                {"type": "image", "source": {
                    "type": "path", "path": "attachments/tu_drop-0.png",
                    "media_type": "image/png",
                }},
            ],
        }])
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        att = sdir / "attachments"
        tr = sdir / "tool-results"
        att.mkdir(parents=True)
        tr.mkdir(parents=True)
        for name in ("tu_keep-0.png", "tu_drop-0.png", "stray.png"):
            (att / name).write_bytes(b"img")
        (tr / "tu_keep.txt").write_text("keep output", encoding="utf-8")
        (tr / "tu_keep.json").write_text("{}", encoding="utf-8")
        (tr / "tu_drop.txt").write_text("drop output", encoding="utf-8")
        (tr / "tu_drop.json").write_text("{}", encoding="utf-8")
        (tr / "stray.txt").write_text("orphan", encoding="utf-8")
        # 逻辑文件 / compacted 备份 / exec 子目录不在清理范围
        (sdir / "goal.json").write_text("{}", encoding="utf-8")
        compacted = sdir / "compacted"
        compacted.mkdir()
        (compacted / "old.messages.jsonl").write_text("{}\n", encoding="utf-8")
        exec_att = sdir / "exec_abc" / "attachments"
        exec_att.mkdir(parents=True)
        (exec_att / "keep.png").write_bytes(b"exec")

        sm.revert_to_message(sm.messages[2]["meta"]["id"])

        assert sorted(p.name for p in att.iterdir()) == ["tu_keep-0.png"]
        assert sorted(p.name for p in tr.iterdir()) == ["tu_keep.json", "tu_keep.txt"]
        assert (sdir / "goal.json").exists()
        assert (compacted / "old.messages.jsonl").exists()
        assert (exec_att / "keep.png").exists()

    def test_clear_removes_all_sidecars(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "tu_clear", "content": [{
                "type": "image", "source": {
                    "type": "path", "path": "attachments/tu_clear-0.png",
                    "media_type": "image/png",
                },
            }],
        }])
        sm.add_message("assistant", [{
            "type": "tool_use", "id": "tu_clear", "name": "bash", "input": {},
        }])
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        att = sdir / "attachments"
        tr = sdir / "tool-results"
        att.mkdir(parents=True)
        tr.mkdir(parents=True)
        (att / "tu_clear-0.png").write_bytes(b"img")
        (tr / "tu_clear.txt").write_text("out", encoding="utf-8")
        (tr / "tu_clear.json").write_text("{}", encoding="utf-8")

        sm.clear()

        assert list(att.iterdir()) == []
        assert list(tr.iterdir()) == []
        assert load_history_messages(sdir) == []
        assert (sdir / STATE_FILE).exists()
        assert (sdir / CHECKPOINTS_FILE).exists()

    def test_legacy_revert_uses_commits_refs_for_cleanup(self, test_workspace):
        sessions_dir = Path(test_workspace) / ".sess_legacy_cleanup"
        sm = SessionStore.create_new_session(
            sessions_dir, "legacy-cleanup", legacy_format=True,
        )
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "tu_old_keep", "content": None,
            "meta": {
                "output_path": "tool-results/custom_keep.txt",
                "image_refs": [{"path": "sessions/s/attachments/legacy_keep.png"}],
            },
        }])
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "tu_old_drop", "content": None,
            "meta": {
                "output_path": "tool-results/custom_drop.txt",
                "image_refs": [{"path": "sessions/s/attachments/legacy_drop.png"}],
            },
        }])
        sm.save(force=True)
        sdir = _session_dir(sessions_dir, sm.session_id)
        att = sdir / "attachments"
        tr = sdir / "tool-results"
        att.mkdir(parents=True)
        tr.mkdir(parents=True)
        for name in ("legacy_keep.png", "legacy_drop.png", "stray.png"):
            (att / name).write_bytes(b"img")
        for name in ("custom_keep.txt", "custom_drop.txt", "stray.txt"):
            (tr / name).write_text("out", encoding="utf-8")

        sm.revert_to_message(sm.messages[1]["meta"]["id"])

        assert sorted(p.name for p in att.iterdir()) == ["legacy_keep.png"]
        assert sorted(p.name for p in tr.iterdir()) == ["custom_keep.txt"]

    def test_clear_legacy_removes_sidecars(self, test_workspace):
        sessions_dir = Path(test_workspace) / ".sess_legacy_clear"
        sm = SessionStore.create_new_session(
            sessions_dir, "legacy-clear", legacy_format=True,
        )
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "tu_old", "content": "x",
        }])
        sm.save(force=True)
        sdir = _session_dir(sessions_dir, sm.session_id)
        att = sdir / "attachments"
        tr = sdir / "tool-results"
        att.mkdir(parents=True)
        tr.mkdir(parents=True)
        (att / "tu_old-0.png").write_bytes(b"img")
        (tr / "tu_old.json").write_text("{}", encoding="utf-8")

        sm.clear()

        assert list(att.iterdir()) == []
        assert list(tr.iterdir()) == []
        assert (sdir / "index.json").exists()
        assert (sdir / "meta.json").exists()


class TestTornTail:
    def test_torn_tail_dropped(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        for i in range(3):
            sm.add_message("user", f"m{i}")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)

        # 追加一个损坏行（缺闭合括号）
        with open(sdir / MESSAGES_FILE, "a", encoding="utf-8") as f:
            f.write('{"seq": 3, "id": "x", "role": "user", "content": "crashed"\n')

        assert len(read_jsonl(sdir / MESSAGES_FILE)) == 3
        assert len(load_history_messages(sdir)) == 3


class TestSaveFrequency:
    def test_save_no_change_does_not_rewrite(self, test_workspace):
        """save 降频：无变更时短路，不重写 state.json/meta.json。"""
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "a")
        sm.add_message("assistant", "b")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        state_mtime = (sdir / STATE_FILE).stat().st_mtime_ns
        meta_mtime = (sdir / "meta.json").stat().st_mtime_ns

        sm.save()  # 无变更 → 短路，不触碰磁盘

        assert (sdir / STATE_FILE).stat().st_mtime_ns == state_mtime
        assert (sdir / "meta.json").stat().st_mtime_ns == meta_mtime

    def test_flush_then_crash_reload_recovers_tail(self, test_workspace):
        """flush 落盘 jsonl 并刷新 state 列表缓存；崩溃重启后 load 从全部行恢复。"""
        sm, sessions_dir = _new_session(test_workspace)
        for i in range(3):
            sm.add_message("user", f"m{i}")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        sm.add_message("user", "tail-0", flush=True)
        sm.add_message("user", "tail-1", flush=True)
        assert len(read_jsonl(sdir / MESSAGES_FILE)) == 5
        state, issues = read_state(sdir)
        assert issues == []
        assert state["message_count"] == 5

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        assert [m["content"] for m in loaded.messages] == ["m0", "m1", "m2", "tail-0", "tail-1"]
        assert [m["meta"]["seq"] for m in loaded.messages] == [0, 1, 2, 3, 4]
        assert read_checkpoints(sdir) == []  # 普通回合不产生 checkpoint

        loaded.add_message("user", "after-restart")
        loaded.save()
        state, _ = read_state(sdir)
        assert state["message_count"] == 6

    def test_flush_refreshes_state_not_meta(self, test_workspace):
        """回合进行中 flush 刷新 state.json（updated_at/message_count/preview），meta.json 静态不重写。"""
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "first")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        old_updated = read_state(sdir)[0]["updated_at"]
        meta_mtime = (sdir / "meta.json").stat().st_mtime_ns

        sm.add_message("user", "second")
        sm.add_message("assistant", "answer")
        sm.flush()

        meta = read_meta(sdir)
        assert meta["message_count"] == 3
        assert meta["preview"] == "second"
        assert meta["metadata"]["updated_at"] >= old_updated
        raw_meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
        assert "preview" not in raw_meta and "message_count" not in raw_meta
        assert (sdir / "meta.json").stat().st_mtime_ns == meta_mtime

    def test_session_list_updated_at_refreshed_on_checkpoint(self, test_workspace, monkeypatch):
        """会话列表 updated_at 排序：checkpoint save 保证 meta 刷新不滞后。"""
        from datetime import datetime as _real_datetime

        class _FakeClock:
            t = _real_datetime(2026, 1, 1, 12, 0, 0)

            @classmethod
            def now(cls):
                return cls.t

        # 假时钟：updated_at 秒级精度，快进时间保证排序可判定，不依赖墙钟（墙钟下跨秒不可靠）
        monkeypatch.setattr("core.time_utils.datetime", _FakeClock)

        sessions_dir = Path(test_workspace) / ".sess_list"
        a = SessionStore.create_new_session(sessions_dir, "A")
        a.add_message("user", "a1")
        a.save()
        _FakeClock.t = _real_datetime(2026, 1, 1, 12, 0, 5)  # 快进 5 秒
        b = SessionStore.create_new_session(sessions_dir, "B")
        b.add_message("user", "b1")
        b.save()

        sessions = SessionStore.list_sessions(sessions_dir)
        assert [s["name"] for s in sessions] == ["B", "A"]

        # 旧会话 A 新增消息 + checkpoint：updated_at 反超 B，排序随之更新
        _FakeClock.t = _real_datetime(2026, 1, 1, 12, 0, 6)
        a.add_message("user", "a2")
        a.save()
        sessions = SessionStore.list_sessions(sessions_dir)
        assert [s["name"] for s in sessions] == ["A", "B"]


class TestConcurrency:
    def test_concurrent_save_no_loss_no_dup(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        n_threads, per_thread = 4, 20

        def worker(n):
            for i in range(per_thread):
                sm.add_message("user", f"t{n}-{i}")
                sm.save()

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        hist = load_history_messages(_session_dir(sessions_dir, sm.session_id))
        assert len(hist) == n_threads * per_thread
        seqs = [m["meta"]["seq"] for m in hist]
        assert len(set(seqs)) == len(seqs)  # 无重复 seq


class TestStateValidation:
    def test_corrupt_state_falls_back_and_rewrites_on_save(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "m0")
        sm.add_message("assistant", "m1")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        (sdir / STATE_FILE).write_text("{not json", encoding="utf-8")

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        assert [m["content"] for m in loaded.messages] == ["m0", "m1"]
        assert loaded.get_context_state()["epoch"] == 0
        assert loaded.get_invalidated_ids() == []
        assert loaded.get_demoted_until() is None
        assert loaded.get_server_usage() is None

        loaded.add_message("user", "m2")
        loaded.save(force=True)
        state, issues = read_state(sdir)
        assert issues == []
        assert state["message_count"] == 3

    @pytest.mark.parametrize("mutate", [
        lambda st, sid: st.update({"version": 99}),
        lambda st, sid: st.update({"session_id": "other-session"}),
    ])
    def test_bad_version_or_identity_falls_back(self, test_workspace, mutate):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "m0")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        state, _ = read_state(sdir)
        state["context"]["epoch"] = 5
        state["context"]["pruned_images"]["demoted_until"] = "tu_x"
        mutate(state, sm.session_id)
        (sdir / STATE_FILE).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        assert [m["content"] for m in loaded.messages] == ["m0"]
        assert loaded.get_context_state()["epoch"] == 0
        assert loaded.get_demoted_until() is None
        loaded.save(force=True)
        _, issues = read_state(sdir)
        assert issues == []

    def test_cache_stale_recomputes_only_list_cache(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "m0")
        sm.add_message("assistant", "m1")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        lines = read_jsonl(sdir / MESSAGES_FILE)
        m0_id = lines[0]["id"]
        state, _ = read_state(sdir)
        state["message_count"] = 99
        state["last_message_id"] = "ghost"
        state["preview"] = "old"
        state["context"]["epoch"] = 4
        state["context"]["usage"] = {"epoch": 4, "total_tokens": 77}
        state["context"]["invalidated_ids"] = [m0_id]
        write_state_atomic(sdir, state)

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        assert loaded.get_context_state()["epoch"] == 4
        assert loaded.get_invalidated_ids() == [m0_id]
        assert loaded.get_server_usage()["total_tokens"] == 77
        assert loaded._jsonl_line_count == 2
        assert loaded._last_message_id == lines[-1]["id"]
        assert [m["content"] for m in loaded.messages] == ["m1"]

        loaded.save(force=True)
        state, issues = read_state(sdir)
        assert issues == []
        assert state["message_count"] == 2
        assert state["last_message_id"] == lines[-1]["id"]
        # m1 是 assistant，预览回退到 meta.json 的 initial_preview
        assert state["preview"] == "m0"
        assert state["context"]["epoch"] == 4


class TestRevertCheckpointAndWatermark:
    @staticmethod
    def _img_content(tool_use_id: str):
        return [{
            "type": "tool_result", "tool_use_id": tool_use_id,
            "content": [{"type": "image", "source": {
                "type": "path", "path": "attachments/x.png"}}],
        }]

    def test_revert_advances_watermark_to_last_remaining_carrier(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", self._img_content("tu_1"))
        sm.add_message("assistant", "a1")
        sm.add_message("user", self._img_content("tu_2"))
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        sm.set_demoted_until("tu_2")
        sm.save()

        sm.revert_to_message(sm.messages[2]["meta"]["id"])
        assert sm.get_demoted_until() == "tu_1"
        state, _ = read_state(sdir)
        assert state["context"]["pruned_images"]["demoted_until"] == "tu_1"
        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded.get_demoted_until() == "tu_1"

        sm.revert_to_message(sm.messages[0]["meta"]["id"])
        assert sm.get_demoted_until() is None
        state, _ = read_state(sdir)
        assert state["context"]["pruned_images"]["demoted_until"] is None

    def test_revert_keeps_watermark_when_carrier_still_present(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", self._img_content("tu_1"))
        sm.add_message("user", self._img_content("tu_2"))
        sm.add_message("user", "tail")
        sm.save()
        sm.set_demoted_until("tu_1")
        sm.save()

        # 截断掉尾部的 tail：tu_1 仍在文件里 → 水位保持 tu_1（不误推进到 tu_2）
        sm.revert_to_message(sm.messages[2]["meta"]["id"])
        assert sm.get_demoted_until() == "tu_1"
        assert [m["content"] for m in sm.messages if isinstance(m["content"], list)] == [
            self._img_content("tu_1"), self._img_content("tu_2"),
        ]

    def test_revert_truncating_summary_writes_revert_checkpoint(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        for i in range(5):
            sm.add_message("user", f"m{i}")
        sm.save()
        ids = [m["meta"]["id"] for m in sm.messages]
        compaction = {"layer": 2, "invalidated": 3, "reason": "threshold"}
        sm.add_message(
            "user", "[Previous conversation summary]\n\n摘要",
            meta={"summary": True, "persist_history": True, "compaction": compaction},
        )
        summary_id = sm.messages[-1]["meta"]["id"]
        sm.add_checkpoint(
            reason="compaction", summary_id=summary_id,
            kept_ids=[ids[3], ids[4]], compaction=compaction,
        )
        sm.save(force=True)
        sdir = _session_dir(sessions_dir, sm.session_id)

        reloaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert reloaded is not None
        assert [m["content"] for m in reloaded.messages][0].startswith(
            "[Previous conversation summary]")
        deleted = reloaded.revert_to_message(ids[3])
        assert deleted == 2

        cps = read_checkpoints(sdir)
        assert cps[-1]["reason"] == "revert"
        assert cps[-1]["summary_id"] is None
        assert cps[-1]["anchor_id"] == ids[2]
        assert cps[-1]["kept_ids"] == ids[:3]
        again = SessionStore.load_session(sm.session_id, sessions_dir)
        assert [m["content"] for m in again.messages] == ["m0", "m1", "m2"]

    def test_crash_window_watermark_advances_on_load(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", self._img_content("tu_1"))
        sm.add_message("assistant", "a1")
        sm.add_message("user", self._img_content("tu_2"))
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        sm.set_demoted_until("tu_2")
        sm.save()
        # 模拟 revert 物理截断后 state.json 尚未更新（last_message_id 已不在文件）
        lines = read_jsonl(sdir / MESSAGES_FILE)
        from core.session.session_format import write_jsonl
        write_jsonl(sdir / MESSAGES_FILE, lines[:2])

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        assert loaded.get_demoted_until() == "tu_1"
        loaded.save(force=True)
        state, issues = read_state(sdir)
        assert issues == []
        assert state["context"]["pruned_images"]["demoted_until"] == "tu_1"

    def test_clear_keeps_old_watermark_id_for_new_images(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", self._img_content("tu_1"))
        sm.save()
        sm.set_demoted_until("tu_1")
        sm.save()
        sm.clear()
        assert sm.get_demoted_until() == "tu_1"
        sm.add_message("user", self._img_content("tu_2"))
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        state, issues = read_state(sdir)
        assert issues == []
        assert state["context"]["pruned_images"]["demoted_until"] == "tu_1"
        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded.get_demoted_until() == "tu_1"
        # 旧水位 id 在新载体序列里找不到 → 视为无水位，新图不误降级
        assert loaded.demoted_carriers() == set()

    def test_revert_after_clear_does_not_advance_stale_watermark(self, test_workspace):
        """clear 保留的旧水位不在截断前文件里：revert 不应把它误推进/清空。"""
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", self._img_content("tu_1"))
        sm.save()
        sm.set_demoted_until("tu_1")
        sm.save()
        sm.clear()
        sm.add_message("user", self._img_content("tu_2"))
        sm.save()
        sm.revert_to_message(sm.messages[0]["meta"]["id"])
        assert sm.get_demoted_until() == "tu_1"
        state, _ = read_state(_session_dir(sessions_dir, sm.session_id))
        assert state["context"]["pruned_images"]["demoted_until"] == "tu_1"

    def test_demoted_carriers_uses_raw_file_order_across_compaction(self, test_workspace):
        """L2 后水位仍按 messages.jsonl 原始文件序解析（含已压缩旧行）。"""
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", self._img_content("tu_1"))
        sm.add_message("assistant", "a1")
        sm.add_message("user", self._img_content("tu_2"))
        sm.save()
        ids = [m["meta"]["id"] for m in sm.messages]
        sm.set_demoted_until("tu_1")
        compaction = {"layer": 2, "invalidated": 2, "reason": "threshold"}
        sm.add_message(
            "user", "[Previous conversation summary]\n\n摘要",
            meta={"summary": True, "persist_history": True, "compaction": compaction},
        )
        summary_id = sm.messages[-1]["meta"]["id"]
        sm.add_checkpoint(
            reason="compaction", summary_id=summary_id,
            kept_ids=[ids[2]], compaction=compaction,
        )
        sm.save(force=True)
        sdir = _session_dir(sessions_dir, sm.session_id)

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        # 模型视图只有摘要 + kept tu_2，但原始文件序里 tu_1 仍在 tu_2 之前
        assert [m.get("meta", {}).get("summary") for m in loaded.messages].count(True) == 1
        assert loaded.demoted_carriers() == {"tu_1"}


class TestTornTailRepair:
    def test_messages_bad_tail_repaired_before_next_append(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        for i in range(3):
            sm.add_message("user", f"m{i}")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        with open(sdir / MESSAGES_FILE, "a", encoding="utf-8") as f:
            f.write('{"seq": 3, "id": "half"')

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        raw = (sdir / MESSAGES_FILE).read_bytes()
        assert raw.endswith(b"\n")
        assert len(read_jsonl(sdir / MESSAGES_FILE)) == 3
        assert [m["content"] for m in loaded.messages] == ["m0", "m1", "m2"]

        loaded.add_message("user", "m3")
        loaded.save()
        again = SessionStore.load_session(sm.session_id, sessions_dir)
        assert [m["content"] for m in again.messages] == ["m0", "m1", "m2", "m3"]

    def test_checkpoints_bad_tail_repaired_before_append(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "m0")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        (sdir / CHECKPOINTS_FILE).write_text('{"type": "checkpoint", "bad\n', encoding="utf-8")
        sm.add_checkpoint(reason="compaction", kept_ids=[])
        sm.save(force=True)

        cps = read_checkpoints(sdir)
        assert len(cps) == 1
        assert cps[0]["reason"] == "compaction"
        raw_lines = (sdir / CHECKPOINTS_FILE).read_text(encoding="utf-8").splitlines()
        assert len(raw_lines) == 1
        json.loads(raw_lines[0])


class TestSessionExistenceNewFormat:
    def test_require_session_dir_accepts_new_format(self, tmp_path):
        from fastapi import HTTPException

        from web.deps import require_session_dir
        sm = SessionStore.create_new_session(tmp_path / "sessions", "S")
        assert require_session_dir(sm.session_dir) == sm.session_dir
        empty = tmp_path / "sessions" / "empty"
        empty.mkdir()
        with pytest.raises(HTTPException) as ei:
            require_session_dir(empty)
        assert ei.value.status_code == 404

    def test_session_routing_exists_accepts_new_format(self, tmp_path, monkeypatch):
        from core.interfaces.common import session_routing as sr
        sm = SessionStore.create_new_session(tmp_path / "sessions", "S")
        monkeypatch.setattr(sr, "_sessions_dir", lambda ws: tmp_path / "sessions")
        assert sr._session_exists("ws", sm.session_id) is True
        assert sr._session_exists("ws", "missing") is False

    def test_registry_attach_requested_loads_existing_new_format(self, tmp_path):
        from core.session.session_registry import SessionRegistry
        sm = SessionStore.create_new_session(tmp_path / "sessions", "Existing")
        sm.add_message("user", "keep")
        sm.save(force=True)

        class FakeSession:
            def __init__(self, d):
                self.session_dir = d

        class FakeRunner:
            def __init__(self):
                self.sessions_dir = tmp_path / "sessions"
                self.current_session_id = "old0"
                self.session = FakeSession(tmp_path / "sessions" / "old0")
                self.switched = None
                self.attached = None

            def switch_session(self, sid):
                self.switched = sid

            def attach_session(self, store):
                self.attached = store

        reg = SessionRegistry()
        runner = FakeRunner()
        reg._attach_requested_session(runner, sm.session_id)
        assert runner.switched == sm.session_id
        assert runner.attached is None


class TestMigration:
    def test_old_layout_migrated_to_new(self, test_workspace):
        sessions_dir = Path(test_workspace) / ".sess_mig"
        sid = "abc12345"
        session_dir = sessions_dir / sid
        session_dir.mkdir(parents=True, exist_ok=True)
        old = {
            "session_id": sid,
            "name": "Old",
            "metadata": {"created_at": "2026-01-01 00:00:00"},
            "messages": [
                {"role": "user", "content": "old q"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1",
                                                   "name": "read", "input": {}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                              "content": "res", "meta": {"tool_name": "read"}}]},
            ],
        }
        (session_dir / "index.json").write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")

        assert migrate_session_to_new_layout(session_dir) is True
        assert (session_dir / "messages.jsonl").exists()
        assert (session_dir / "meta.json").exists()
        assert (session_dir / "index.json.legacy").exists()

        sm = SessionStore.load_session(sid, sessions_dir)
        assert sm is not None
        assert sm.name == "Old"
        assert len(sm.messages) == 3
        assert sm.messages[2]["content"][0]["meta"]["tool_name"] == "read"
        assert [m["meta"]["seq"] for m in sm.messages] == [0, 1, 2]
        assert len(load_history_messages(session_dir)) == 3

        # 幂等：已是新布局则不再迁移
        assert migrate_session_to_new_layout(session_dir) is False

    def test_invalid_messages_survive_migration_in_jsonl(self, test_workspace):
        sessions_dir = Path(test_workspace) / ".sess_mig_inv"
        sid = "def67890"
        session_dir = sessions_dir / sid
        session_dir.mkdir(parents=True, exist_ok=True)
        old = {
            "session_id": sid,
            "name": "N",
            "metadata": {},
            "messages": [
                {"role": "user", "content": "valid"},
                {"role": "user", "content": "invalid", "meta": {"valid": False}},
            ],
        }
        (session_dir / "index.json").write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
        assert migrate_session_to_new_layout(session_dir) is True
        # 模型视图只剩有效消息；jsonl 两条都保留（UI 可见）
        assert len(build_model_messages(session_dir)) == 1
        assert len(load_history_messages(session_dir)) == 2


class TestMetaPreview:
    """meta.json 下沉 preview/message_count：列表纯 meta 读，免扫 jsonl。"""

    def test_meta_payload_has_preview_and_message_count(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        for m in [
            {"role": "user", "content": "第一条问题"},
            {"role": "assistant", "content": "回答"},
            {"role": "user", "content": "最后一条问题"},
        ]:
            sm.add_message(m["role"], m["content"])
        sm.save()

        sdir = _session_dir(sessions_dir, sm.session_id)
        meta = read_meta(sdir)
        assert meta["preview"] == "最后一条问题"
        assert meta["message_count"] == 3

    def test_meta_preview_skips_summary_and_tool_result_only(self, test_workspace):
        """语义对齐旧 jsonl 扫描：取最后一条含文本的 user 消息。

        纯 tool_result 的 user 消息无文本 → 回退到上一条；summary 消息不进 jsonl → 跳过。
        """
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "问题")
        sm.add_message("assistant", "回答")
        sm.add_message("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "res"}])
        sm.add_message("user", "后面的总结", meta={"summary": True})
        sm.save()

        sdir = _session_dir(sessions_dir, sm.session_id)
        meta = read_meta(sdir)
        assert meta["preview"] == "问题"
        assert meta["message_count"] == 3  # summary 不进 jsonl，仍 3 行

    def test_clear_resets_message_count_and_preview(self, test_workspace):
        """回归：clear() 顺序缺陷——_meta_payload 先于 _jsonl_max_seq=-1 会残留旧计数。"""
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "hello")
        sm.save()
        sm.clear()

        sdir = _session_dir(sessions_dir, sm.session_id)
        meta = read_meta(sdir)
        assert meta["message_count"] == 0
        assert meta["preview"] == ""


class TestReadMetaRecompute:
    def test_missing_state_recomputes_cache_from_jsonl(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "问题")
        sm.add_message("assistant", "回答")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        (sdir / STATE_FILE).unlink()

        meta = read_meta(sdir)
        assert meta["message_count"] == 2
        assert meta["preview"] == "问题"
        assert meta["metadata"]["updated_at"]

    def test_corrupt_state_recomputes_cache_from_jsonl(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "问题")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        (sdir / STATE_FILE).write_text("{broken", encoding="utf-8")

        meta = read_meta(sdir)
        assert meta["message_count"] == 1
        assert meta["preview"] == "问题"

    def test_messages_newer_than_state_recomputes_cache(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.add_message("user", "旧消息")
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        lines = read_jsonl(sdir / MESSAGES_FILE)
        next_seq = max((row.get("seq", -1) for row in lines), default=-1) + 1
        with open(sdir / MESSAGES_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "seq": next_seq, "id": "m_crash_tail", "role": "user",
                "content": "崩溃后追加", "created_at": "2027-01-01 00:00:01",
            }, ensure_ascii=False) + "\n")
        state_stat = (sdir / STATE_FILE).stat()
        messages_path = sdir / MESSAGES_FILE
        os.utime(messages_path, ns=(
            messages_path.stat().st_atime_ns, state_stat.st_mtime_ns + 1_000_000_000))

        meta = read_meta(sdir)
        assert meta["message_count"] == 2
        assert meta["preview"] == "崩溃后追加"


class TestUsageAnchorPending:
    def test_add_message_links_usage_anchor_to_assistant_id(self, test_workspace):
        sm, sessions_dir = _new_session(test_workspace)
        sm.set_server_usage({
            "version": 1, "epoch": 0, "total": 100,
            "fingerprint": "fp",
        })
        sm.add_message(
            "assistant", "hi", meta={"usage_anchor_pending": True},
        )
        msg_id = sm.messages[0]["meta"]["id"]
        assert sm.get_server_usage()["anchor_message_id"] == msg_id
        assert "usage_anchor_pending" not in sm.messages[0]["meta"]
        sm.save()
        sdir = _session_dir(sessions_dir, sm.session_id)
        state, _ = read_state(sdir)
        assert state["context"]["usage"]["anchor_message_id"] == msg_id
        row = read_jsonl(sdir / MESSAGES_FILE)[0]
        assert "usage_anchor_pending" not in (row.get("meta") or {})

    def test_marker_without_usage_is_noop(self, test_workspace):
        sm, _ = _new_session(test_workspace)
        sm.add_message("assistant", "hi", meta={"usage_anchor_pending": True})
        assert sm.get_server_usage() is None
        assert "usage_anchor_pending" not in sm.messages[0]["meta"]

    def test_get_usage_fills_missing_counter_defaults(self, test_workspace):
        sm, _ = _new_session(test_workspace)
        sm.metadata["usage"] = {}
        usage = sm.get_usage()
        for key in ("input_tokens", "output_tokens", "api_calls",
                    "cache_read_tokens", "cache_creation_tokens"):
            assert usage[key] == 0


class TestLegacyCompatibility:
    def test_new_format_legacy_block_meta_key_compat(self, test_workspace):
        """旧新格式会话块级 `_meta` 读取、历史展示与模型视图都归一化为 `meta`。"""
        sm, sessions_dir = _new_session(test_workspace, "legacy-meta")
        sm.add_message("user", "hi", meta={"pinned": True})
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "tu1", "content": "ok",
            "meta": {"tool_name": "bash", "ask_user_completed": False},
        }])
        sm.save(force=True)
        sdir = _session_dir(sessions_dir, sm.session_id)
        raw_lines = [
            json.loads(line)
            for line in (sdir / MESSAGES_FILE).read_text(encoding="utf-8").splitlines()
        ]
        block = raw_lines[1]["content"][0]
        block["_meta"] = block.pop("meta")
        (sdir / MESSAGES_FILE).write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in raw_lines) + "\n",
            encoding="utf-8",
        )

        hist = load_history_messages(sdir)
        assert hist[1]["content"][0]["meta"]["tool_name"] == "bash"
        assert "_meta" not in hist[1]["content"][0]

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None
        loaded_block = loaded.messages[-1]["content"][0]
        assert loaded_block["meta"]["tool_name"] == "bash"
        assert "_meta" not in loaded_block

        model_msg = build_model_messages(sdir)[-1]
        assert model_msg["content"][0]["meta"]["tool_name"] == "bash"
        assert "_meta" not in model_msg["content"][0]

    def test_legacy_session_reply_overlay_and_legacy_creation(self, test_workspace):
        sessions_dir = Path(test_workspace) / ".sess_legacy"
        sm = SessionStore.create_new_session(
            sessions_dir, "legacy", legacy_format=True,
        )
        sdir = _session_dir(sessions_dir, sm.session_id)
        assert (sdir / "index.json").exists()
        assert not (sdir / STATE_FILE).exists()
        sm.add_message("user", "问题")
        sm.add_message("assistant", [{
            "type": "tool_use", "id": "tu_q", "name": "ask_user", "input": {},
        }])
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "tu_q", "content": "等待",
            "meta": {"ask_user_completed": False, "kind": "question"},
        }])
        sm.save(force=True)
        reply_path = reply_json_path(sdir, "tu_q")
        reply_path.parent.mkdir(parents=True, exist_ok=True)
        reply_path.write_text(json.dumps({
            "version": 1, "tool_use_id": "tu_q", "kind": "question",
            "outcome": "answered", "text": "42",
            "settled_at": "2027-01-01 00:00:00",
        }, ensure_ascii=False), encoding="utf-8")

        loaded = SessionStore.load_session(sm.session_id, sessions_dir)
        assert loaded is not None and loaded._new_format is False
        block = loaded.messages[-1]["content"][0]
        assert block["content"] == "42"
        assert block["meta"]["ask_user_completed"] is True
        hist = load_history_messages(sdir)
        assert hist[-1]["content"][0]["content"] == "42"

    def test_legacy_format_keeps_path_image_blocks_on_save(self, test_workspace):
        """旧格式会话保存 path 图片块不得被 sanitize 成文本引用。"""
        sessions_dir = Path(test_workspace) / ".sess_legacy_img"
        sm = SessionStore.create_new_session(
            sessions_dir, "legacy-img", legacy_format=True,
        )
        sm.add_message("user", [{
            "type": "tool_result", "tool_use_id": "tu_img", "content": [{
                "type": "image",
                "source": {"type": "path", "path": "attachments/tu_img-0.png",
                           "media_type": "image/png"},
            }],
        }])
        sm.save(force=True)
        sdir = _session_dir(sessions_dir, sm.session_id)
        hist = load_history_messages(sdir)
        block = hist[-1]["content"][0]["content"][0]
        assert block["type"] == "image"
        assert block["source"]["path"] == "attachments/tu_img-0.png"
