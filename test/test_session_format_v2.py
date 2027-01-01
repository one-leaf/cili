# -*- coding: utf-8 -*-
"""新会话格式原语单测（B0）：白名单、自描述行、checkpoint、state、回复 JSON。

覆盖总纲 §3.1/§3.4/§3.6 的核心规则；不依赖 SessionStore。
"""

from __future__ import annotations

import json

from core.session import session_format as sf


def _line(seq: int, msg_id: str, role: str = "user", content="x", meta: dict | None = None) -> dict:
    line = {
        "seq": seq,
        "id": msg_id,
        "role": role,
        "content": content,
        "created_at": "2027-01-01 00:00:00",
    }
    if meta:
        line["meta"] = meta
    return line


class TestWhitelists:
    def test_message_whitelist_count_and_exact_keys(self):
        assert len(sf.PERSIST_MSG_META_KEYS) == 22
        assert len(set(sf.PERSIST_MSG_META_KEYS)) == 22
        expected = {
            "attachment", "separate", "time_context", "background_notification",
            "agent_wrapup", "handoff", "fork", "pinned", "scope", "workflow_run",
            "summary", "persist_history", "compaction", "compaction_event",
            "error_notice", "file_card", "delivery_notice", "context_warning",
            "loop_warning", "budget", "thinking_duration_ms", "after_id",
        }
        assert set(sf.PERSIST_MSG_META_KEYS) == expected

    def test_block_whitelist_count_and_exact_keys(self):
        assert len(sf.PERSIST_BLOCK_META_KEYS) == 35
        assert len(set(sf.PERSIST_BLOCK_META_KEYS)) == 35
        expected = {
            "turn_id", "tool_name", "file_size", "truncated", "outcome", "url",
            "kind", "awaiting_approval", "pending_approval", "workflow_inputs",
            "workflow_link", "ask_user_completed",
            "duration_ms", "exit_code", "lines", "lines_shown", "total_lines",
            "pages", "replacements", "num_matches", "num_files", "total_files",
            "num_results", "num_hits", "num_sessions", "todos", "counts",
            "exec_id", "status", "phase", "stats", "background", "task_id",
            "attachment", "file_mention",
        }
        assert set(sf.PERSIST_BLOCK_META_KEYS) == expected

    def test_filter_keeps_falsy_values_and_drops_unknown(self):
        meta = {
            "ask_user_completed": False,
            "exit_code": 0,
            "todos": [],
            "counts": {},
            "truncated": False,
            "label": "debug",
            "background_running": True,
            "model": "x",
            "none_value": None,
            "url": "about:blank",
        }
        out = sf.filter_block_meta(meta)
        assert out["ask_user_completed"] is False
        assert out["exit_code"] == 0
        assert out["todos"] == []
        assert out["counts"] == {}
        assert out["truncated"] is False
        assert out["url"] == "about:blank"
        for key in ("label", "background_running", "model", "none_value"):
            assert key not in out

    def test_filter_msg_meta_keeps_false_and_empty_containers(self):
        meta = {
            "summary": True,
            "persist_history": False,
            "scope": "turn",
            "pinned": False,
            "compaction": {},
            "attachment": [],
            "run_event": "x",
            "cron_delivery": {"job_id": "j"},
            "model": "m",
            "after_id": "m_1",
        }
        out = sf.filter_msg_meta(meta)
        assert out["summary"] is True
        assert out["persist_history"] is False
        assert out["pinned"] is False
        assert out["compaction"] == {}
        assert out["attachment"] == []
        assert out["after_id"] == "m_1"
        for key in ("run_event", "cron_delivery", "model"):
            assert key not in out

    def test_filters_do_not_alias_input(self):
        meta = {"compaction": {"layer": 2}}
        out = sf.filter_msg_meta(meta)
        out["compaction"]["layer"] = 99
        assert meta["compaction"]["layer"] == 2


class TestSelfDescribingLine:
    def test_format_round_trip(self):
        content = [
            {"type": "tool_result", "tool_use_id": "tu1", "content": "ok",
             "meta": {"tool_name": "bash", "ask_user_completed": False,
                       "label": "drop"}},
        ]
        msg = {
            "role": "user",
            "content": content,
            "meta": {
                "id": "m_1",
                "seq": 0,
                "created_at": "2027-01-01 00:00:00",
                "time_context": True,
                "cron_delivery": {"job_id": "j"},
                "after_id": "m_0",
            },
        }
        line = sf.format_message_line(msg, 7)
        assert set(line) == {"seq", "id", "role", "content", "created_at", "meta"}
        assert line["seq"] == 7
        assert line["id"] == "m_1"
        assert line["meta"]["time_context"] is True
        assert line["meta"]["after_id"] == "m_0"
        assert "cron_delivery" not in line["meta"]
        block = line["content"][0]
        assert block["meta"] == {"tool_name": "bash", "ask_user_completed": False}
        assert "label" not in block["meta"]

        restored = sf.message_from_line(line, None, 7)
        assert restored["meta"]["id"] == "m_1"
        assert restored["meta"]["seq"] == 7
        assert restored["meta"]["seq"] == 7
        assert restored["meta"]["after_id"] == "m_0"
        rb = restored["content"][0]
        assert rb["meta"]["ask_user_completed"] is False
        # 不修改入参内容
        assert content[0]["meta"]["label"] == "drop"

    def test_missing_created_at_filled(self):
        msg = {"role": "user", "content": "hi", "meta": {"id": "m_1"}}
        line = sf.format_message_line(msg, 0)
        assert line["created_at"]
        assert msg["meta"]["created_at"] == line["created_at"]

    def test_nested_content_blocks_without_meta_kept(self):
        msg = {
            "role": "user",
            "content": [{
                "type": "tool_result", "tool_use_id": "tu1",
                "content": [
                    {"type": "text", "text": "a"},
                    {"type": "image", "source": {"type": "path", "path": "attachments/a.png",
                                                  "media_type": "image/png"}},
                ],
                "meta": {"turn_id": "t1"},
            }],
            "meta": {"id": "m_1"},
        }
        line = sf.format_message_line(msg, 1)
        nested = line["content"][0]["content"]
        assert nested[1]["source"]["path"] == "attachments/a.png"
        assert "id" in line
        assert line["role"] == "user"


class TestLegacyMetaKey:
    """旧版 `_meta` 键兼容：读时/写时归一化到 `meta`。"""

    def test_message_from_line_normalizes_legacy_meta(self):
        line = {
            "seq": 2,
            "id": "m2",
            "role": "user",
            "created_at": "2027-01-01 00:00:00",
            "_meta": {"time_context": True},
            "content": [
                {"type": "tool_result", "tool_use_id": "tu1", "content": "ok",
                 "_meta": {"tool_name": "bash", "ask_user_completed": False}},
                {"type": "tool_result", "tool_use_id": "tu2", "content": [
                    {"type": "text", "text": "x", "_meta": {"hidden": True}},
                ]},
                {"type": "tool_use", "id": "tu3", "name": "bash",
                 "input": {"_meta": "keep"}},
            ],
        }
        msg = sf.message_from_line(line, None, 2)
        assert msg["meta"]["time_context"] is True
        assert msg["meta"]["id"] == "m2"
        block = msg["content"][0]
        assert block["meta"] == {"tool_name": "bash", "ask_user_completed": False}
        assert "_meta" not in block
        nested = msg["content"][1]["content"][0]
        assert nested["meta"]["hidden"] is True
        assert "_meta" not in nested
        # tool_use 的 input 参数不参与递归改名
        assert msg["content"][2]["input"]["_meta"] == "keep"

    def test_normalize_merges_meta_with_new_key_priority(self):
        msg = {
            "role": "user",
            "content": [{
                "type": "text", "text": "x",
                "_meta": {"kind": "a", "turn_id": "t1"},
                "meta": {"kind": "b"},
            }],
            "_meta": {"pinned": True, "scope": "old"},
            "meta": {"scope": "new"},
        }
        assert sf.normalize_legacy_message_meta(msg) is True
        assert msg["meta"] == {"pinned": True, "scope": "new"}
        assert msg["content"][0]["meta"] == {"kind": "b", "turn_id": "t1"}
        assert "_meta" not in msg
        assert "_meta" not in msg["content"][0]
        assert sf.normalize_legacy_message_meta(msg) is False

    def test_format_message_line_accepts_legacy_meta(self):
        msg = {
            "role": "assistant",
            "content": [{
                "type": "tool_use", "id": "tu1", "name": "bash", "input": {},
                "_meta": {"tool_name": "bash"},
            }],
            "_meta": {"id": "m1", "created_at": "2027-01-01 00:00:00"},
        }
        line = sf.format_message_line(msg, 3)
        assert line["id"] == "m1"
        assert line["created_at"] == "2027-01-01 00:00:00"
        assert "meta" not in line  # 白名单外键（只有 id/created_at）被裁掉
        assert line["content"][0]["meta"] == {"tool_name": "bash"}
        assert "_meta" not in line["content"][0]

    def test_extract_block_meta_and_image_carrier_accept_legacy_key(self):
        content = [
            {"type": "tool_result", "tool_use_id": "tu1", "content": "x",
             "_meta": {"tool_name": "bash"}},
            {"type": "tool_result", "tool_use_id": "tu2", "content": None,
             "_meta": {"output_path": "tu2.json"}},
        ]
        assert sf.extract_block_meta(content) == {
            "tu1": {"tool_name": "bash"},
            "tu2": {"output_path": "tu2.json"},
        }
        assert sf.image_carrier_ids(content) == ["tu2"]


class TestCheckpoints:
    def _write_checkpoint(self, sdir, ck):
        sf.append_checkpoint(sdir, ck)

    def test_append_preserves_all_and_repairs_bad_tail(self, tmp_path):
        rec1 = {
            "type": "checkpoint", "version": 1, "id": "ck1", "generation": 1,
            "timestamp": "t1", "reason": "clear", "summary_id": None,
            "kept_ids": [], "anchor_id": None,
        }
        rec2 = {
            "type": "checkpoint", "version": 1, "id": "ck2", "generation": 2,
            "timestamp": "t2", "reason": "compaction", "summary_id": "sum1",
            "kept_ids": ["m1"], "compaction": {"layer": 2},
        }
        sf.append_checkpoint(tmp_path, rec1)
        path = tmp_path / sf.CHECKPOINTS_FILE
        with open(path, "a", encoding="utf-8") as f:
            f.write('{"type":"checkpoint","version":1,"id":"broken"\n')
        assert sf.read_latest_checkpoint(tmp_path)["id"] == "ck1"
        sf.append_checkpoint(tmp_path, rec2)
        records = sf.read_checkpoints(tmp_path)
        assert [r["id"] for r in records] == ["ck1", "ck2"]
        # 坏尾已修正，文件每行都可解析
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert all(json.loads(x) for x in lines)
        assert sf.read_latest_checkpoint(tmp_path)["id"] == "ck2"

    def test_latest_skips_non_checkpoint_and_bad_version(self, tmp_path):
        sf.append_checkpoint(tmp_path, {
            "type": "checkpoint", "version": 1, "id": "ck1", "generation": 1,
            "reason": "clear", "summary_id": None, "kept_ids": [], "anchor_id": None,
        })
        sf.append_checkpoint(tmp_path, {"type": "other"})
        sf.append_checkpoint(tmp_path, {
            "type": "checkpoint", "version": 99, "id": "ck_future", "reason": "clear",
            "summary_id": None, "kept_ids": [],
        })
        assert sf.read_latest_checkpoint(tmp_path)["id"] == "ck1"

    def test_build_context_summary_kept_and_after(self):
        s = _line(0, "m0", content="old")
        a0 = _line(1, "m1", role="assistant", content="a1")
        u0 = _line(2, "m2", content="u2")
        summary = _line(
            4, "sum1", content="summary", meta={"summary": True, "persist_history": True}
        )
        new = _line(5, "m5", content="new")
        lines = [s, a0, u0, summary, new]
        ck = {
            "type": "checkpoint", "version": 1, "id": "ck1", "generation": 1,
            "reason": "compaction", "summary_id": "sum1",
            "kept_ids": ["m2", "m1"], "compaction": {"layer": 2},
        }
        msgs = sf.build_context_from_checkpoint(lines, ck)
        assert [m["meta"]["id"] for m in msgs] == ["sum1", "m2", "m1", "m5"]
        assert msgs[0]["content"] == "summary"
        assert msgs[0]["meta"]["summary"] is True

    def test_build_context_filters_invalidated_and_orphan_summary(self):
        lines = [
            _line(0, "m0"),
            _line(1, "m1"),
            _line(2, "sum_orphan", content="orphan", meta={"summary": True}),
            _line(3, "m3"),
        ]
        msgs = sf.build_context_from_checkpoint(lines, None, invalidated_ids=["m1"])
        assert [m["meta"]["id"] for m in msgs] == ["m0", "m3"]

    def test_build_context_summary_missing_falls_back(self):
        lines = [_line(0, "m0"), _line(1, "m1")]
        ck = {
            "type": "checkpoint", "version": 1, "id": "ck1", "generation": 1,
            "reason": "compaction", "summary_id": "missing", "kept_ids": [],
        }
        warnings: list[str] = []
        msgs = sf.build_context_from_checkpoint(lines, ck, warnings=warnings)
        assert [m["meta"]["id"] for m in msgs] == ["m0", "m1"]
        assert warnings

    def test_build_context_anchor_missing_falls_back(self):
        lines = [_line(0, "m0"), _line(1, "m1")]
        ck = {
            "type": "checkpoint", "version": 1, "id": "ck1", "generation": 1,
            "reason": "revert", "summary_id": None, "kept_ids": ["m0"],
            "anchor_id": "missing",
        }
        warnings: list[str] = []
        msgs = sf.build_context_from_checkpoint(lines, ck, warnings=warnings)
        assert [m["meta"]["id"] for m in msgs] == ["m0", "m1"]
        assert warnings

    def test_build_context_revert_anchor_and_clear(self):
        lines = [_line(0, "m0"), _line(1, "m1")]
        revert_ck = {
            "type": "checkpoint", "version": 1, "id": "ck_r", "generation": 1,
            "reason": "revert", "summary_id": None, "kept_ids": ["m0", "m1"],
            "anchor_id": "m1",
        }
        msgs = sf.build_context_from_checkpoint(lines, revert_ck)
        assert [m["meta"]["id"] for m in msgs] == ["m0", "m1"]
        # checkpoint 之后追加的新消息按文件位置排在其后
        with_new = lines + [_line(2, "m2")]
        msgs = sf.build_context_from_checkpoint(with_new, revert_ck)
        assert [m["meta"]["id"] for m in msgs] == ["m0", "m1", "m2"]
        # clear 后文件有全新消息：anchor null 取全部现存行
        clear_ck = {
            "type": "checkpoint", "version": 1, "id": "ck_c", "generation": 1,
            "reason": "clear", "summary_id": None, "kept_ids": [], "anchor_id": None,
        }
        fresh = [_line(3, "m3")]
        assert [m["meta"]["id"] for m in sf.build_context_from_checkpoint(fresh, clear_ck)] == ["m3"]

    def test_build_context_after_id_moves_after_target(self):
        # 边界 system 事件行在文件尾，但 after_id 指向 user m0
        lines = [
            _line(0, "m0", content="u"),
            _line(1, "m1", role="assistant", content="a"),
            _line(2, "m2", role="user", content="u2"),
            _line(3, "ev1", role="system", content="ev1", meta={"after_id": "m0", "scope": "turn"}),
            _line(4, "ev2", role="system", content="ev2", meta={"after_id": "m0", "scope": "turn"}),
        ]
        msgs = sf.build_context_from_checkpoint(lines, None)
        # 保持文件顺序 ev1→ev2，都紧跟 m0
        assert [m["meta"]["id"] for m in msgs] == ["m0", "ev1", "ev2", "m1", "m2"]

    def test_build_context_after_id_ignores_future_missing_self(self):
        lines = [
            _line(0, "m0", content="u"),
            _line(1, "ev_future", role="system", content="f", meta={"after_id": "m1"}),
            _line(2, "m1", content="u1"),
            _line(3, "ev_missing", role="system", content="m", meta={"after_id": "no_such"}),
            _line(4, "ev_self", role="system", content="s", meta={"after_id": "ev_self"}),
        ]
        msgs = sf.build_context_from_checkpoint(lines, None)
        assert [m["meta"]["id"] for m in msgs] == [
            "m0", "ev_future", "m1", "ev_missing", "ev_self",
        ]

    def test_build_context_after_id_chain(self):
        lines = [
            _line(0, "m0", content="u"),
            _line(1, "x", role="assistant", content="x"),
            _line(2, "ev1", role="system", content="e1", meta={"after_id": "m0"}),
            _line(3, "ev2", role="system", content="e2", meta={"after_id": "ev1"}),
        ]
        msgs = sf.build_context_from_checkpoint(lines, None)
        assert [m["meta"]["id"] for m in msgs] == ["m0", "ev1", "ev2", "x"]

    def test_build_context_after_id_target_in_summary_or_kept(self):
        lines = [
            _line(0, "m0", content="u"),
            _line(1, "m1", content="keep"),
            _line(2, "sum1", role="user", content="sum", meta={"summary": True}),
            _line(3, "new", content="new"),
            _line(4, "ev", role="system", content="e", meta={"after_id": "m1"}),
        ]
        ck = {
            "type": "checkpoint", "version": 1, "id": "ck", "generation": 1,
            "reason": "compaction", "summary_id": "sum1", "kept_ids": ["m1"],
        }
        msgs = sf.build_context_from_checkpoint(lines, ck)
        # 摘要行之后追加的边界事件 after_id 指向 kept 中的 m1 → 排到 m1 后
        assert [m["meta"]["id"] for m in msgs] == ["sum1", "m1", "ev", "new"]


class TestState:
    def test_default_and_roundtrip(self, tmp_path):
        state = sf.default_state("sid")
        sf.write_state_atomic(tmp_path, state)
        loaded, issues = sf.read_state(tmp_path, session_id="sid",
                                       actual_message_count=0, actual_last_message_id="")
        assert issues == []
        assert loaded["version"] == sf.STATE_VERSION
        assert loaded["context"]["epoch"] == 0
        assert loaded["context"]["usage"] is None
        assert loaded["context"]["invalidated_ids"] == []
        assert loaded["context"]["pruned_images"]["demoted_until"] is None

    def test_preserves_extra_runtime_keys(self, tmp_path):
        state = sf.default_state("sid")
        state["pending_system_events"] = [{"text": "x", "meta": {}}]
        state["context"]["invalidated_ids"] = ["m1", "m1", "m2"]
        state["context"]["pruned_images"]["demoted_until"] = "tu1"
        sf.write_state_atomic(tmp_path, state)
        loaded, issues = sf.read_state(tmp_path, session_id="sid")
        assert issues == []
        assert loaded["pending_system_events"][0]["text"] == "x"
        assert loaded["context"]["invalidated_ids"] == ["m1", "m2"]
        assert loaded["context"]["pruned_images"]["demoted_until"] == "tu1"

    def test_missing_invalid_version_and_identity(self, tmp_path):
        loaded, issues = sf.read_state(tmp_path, session_id="sid")
        assert issues == ["missing"]
        assert loaded["session_id"] == "sid"
        assert loaded["context"]["epoch"] == 0

        (tmp_path / sf.STATE_FILE).write_text("{bad", encoding="utf-8")
        _, issues = sf.read_state(tmp_path, session_id="sid")
        assert issues == ["invalid_json"]

        sf.write_state_atomic(tmp_path, {**sf.default_state("other"), "context": {
            "epoch": 3, "invalidated_ids": ["m1"],
        }})
        loaded, issues = sf.read_state(tmp_path, session_id="sid")
        assert issues == ["session_id_mismatch"]
        assert loaded["context"]["epoch"] == 0

        (tmp_path / sf.STATE_FILE).write_text(json.dumps({
            "version": 99, "session_id": "sid", "context": {"epoch": 5},
        }), encoding="utf-8")
        loaded, issues = sf.read_state(tmp_path, session_id="sid")
        assert issues == ["unsupported_version"]
        assert loaded["context"]["epoch"] == 0

    def test_drops_legacy_derived_fields(self, tmp_path):
        """旧派生字段（patches/baseline_id/last_compact_at 等）不保留进 state.json。"""
        state = sf.default_state("sid")
        state.update({
            "patches": [{"id": "p1"}],
            "baseline_id": "bl_1",
            "last_compact_at": "2027-01-01 00:00:00",
            "context_overhead": {"overhead_tokens": 10},
            "last_server_usage": {"total": 10},
            "context_usage_epoch": 2,
        })
        sf.write_state_atomic(tmp_path, state)
        raw = json.loads((tmp_path / sf.STATE_FILE).read_text(encoding="utf-8"))
        for key in ("patches", "baseline_id", "last_compact_at", "context_overhead",
                    "last_server_usage", "context_usage_epoch"):
            assert key not in raw
        loaded, issues = sf.read_state(tmp_path, session_id="sid")
        assert issues == []
        for key in ("patches", "baseline_id", "last_compact_at", "context_overhead",
                    "last_server_usage", "context_usage_epoch"):
            assert key not in loaded

    def test_stale_cache_only_resets_cache_fields(self, tmp_path):
        state = sf.default_state("sid")
        state.update({"preview": "hello", "message_count": 2, "agent_count": 1,
                      "updated_at": "2027-01-01 00:00:00"})
        state["context"] = {
            "epoch": 3,
            "usage": {"epoch": 3, "total": 100},
            "invalidated_ids": ["m9"],
            "pruned_images": {"demoted_until": "tu9"},
        }
        state["usage"] = {"input_tokens": 10}
        state["exec"] = {"status": "running"}
        sf.write_state_atomic(tmp_path, state)

        loaded, issues = sf.read_state(
            tmp_path, session_id="sid",
            actual_message_count=3, actual_last_message_id="m3",
        )
        assert issues == ["cache_stale"]
        assert loaded["message_count"] == 3
        assert loaded["last_message_id"] == "m3"
        assert loaded["preview"] == ""
        assert loaded["agent_count"] == 0
        assert loaded["updated_at"] == ""
        # 权威字段保留
        assert loaded["context"]["epoch"] == 3
        assert loaded["context"]["usage"]["total"] == 100
        assert loaded["context"]["invalidated_ids"] == ["m9"]
        assert loaded["context"]["pruned_images"]["demoted_until"] == "tu9"
        assert loaded["usage"] == {"input_tokens": 10}
        assert loaded["exec"] == {"status": "running"}


class TestReplyJson:
    def _write(self, tmp_path, tid, data):
        path = sf.reply_json_path(tmp_path, tid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def test_read_valid_and_reject_invalid(self, tmp_path):
        good = {
            "version": 1, "tool_use_id": "tu_1", "kind": "question",
            "outcome": "answered", "settled_at": "2027-01-01 00:00:00",
            "text": "42",
        }
        self._write(tmp_path, "tu_1", good)
        assert sf.read_reply_json(tmp_path, "tu_1")["text"] == "42"

        bad_cases = [
            {**good, "version": 2},
            {**good, "tool_use_id": "other"},
            {**good, "kind": "weird"},
            {**good, "text": 123},
            {"type": "multimodal", "tool_use_id": "tu_1"},
            {**good, "outcome": 1},
        ]
        for idx, bad in enumerate(bad_cases):
            tid = f"bad_{idx}"
            if bad.get("tool_use_id") == "other":
                # 文件名匹配但内容 id 不符
                path = sf.reply_json_path(tmp_path, tid)
                path.write_text(json.dumps({**good, "tool_use_id": "other"}), encoding="utf-8")
            else:
                self._write(tmp_path, tid, {**bad, "tool_use_id": tid})
            assert sf.read_reply_json(tmp_path, tid) is None

    def test_apply_overlay_to_placeholder_and_tool_use(self, tmp_path):
        tid = "tu_q1"
        self._write(tmp_path, tid, {
            "version": 1, "tool_use_id": tid, "kind": "question",
            "outcome": "answered", "settled_at": "t", "text": "答案 42",
            "permission_outcome": "expired",
            "workflow_link": {"workflow_id": "w1"},
        })
        messages = [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": tid, "name": "ask_user", "input": {}},
            ], "meta": {"id": "a1"}},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "content": "等待回答",
                 "meta": {"ask_user_completed": False, "kind": "question",
                           "pending_approval": True}},
            ], "meta": {"id": "u1"}},
        ]
        count = sf.apply_reply_overlay(messages, tmp_path)
        assert count == 1
        block = messages[1]["content"][0]
        assert block["content"] == "答案 42"
        bm = block["meta"]
        assert bm["ask_user_completed"] is True
        assert bm["outcome"] == "answered"
        assert bm["settled_at"] == "t"
        assert bm["permission_outcome"] == "expired"
        assert bm["workflow_link"] == {"workflow_id": "w1"}
        assert bm["kind"] == "question"
        tu_meta = messages[0]["content"][0]["meta"]
        assert tu_meta["answered"] is True
        assert tu_meta["answered_outcome"] == "answered"

    def test_apply_overlay_ignores_missing_reply(self, tmp_path):
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_x", "content": "wait",
             "meta": {"ask_user_completed": False}},
        ], "meta": {}}]
        assert sf.apply_reply_overlay(messages, tmp_path) == 0
        assert messages[0]["content"][0]["meta"]["ask_user_completed"] is False


class TestImageCarrierIds:
    def test_legacy_multimodal_json_and_image_refs_are_carriers(self):
        """旧格式含图 tool_result（output_path .json / image_refs）也要识别为图片载体。"""
        content = [
            {"type": "tool_result", "tool_use_id": "tu_json", "content": None,
             "meta": {"output_path": "tu_json.json"}},
            {"type": "tool_result", "tool_use_id": "tu_refs", "content": None,
             "meta": {"image_refs": [{"path": "attachments/a.png"}]}},
            {"type": "tool_result", "tool_use_id": "tu_plain", "content": "text",
             "meta": {"output_path": "x.txt"}},
        ]
        assert sf.image_carrier_ids(content) == ["tu_json", "tu_refs"]


class TestPathsAndDirs:
    def test_safe_filename_deterministic(self):
        assert sf.safe_filename("toolu_abc-123") == "toolu_abc-123"
        weird = "tu/../evil id"
        first = sf.safe_filename(weird)
        assert first.startswith("t_") and len(first) == 18
        assert sf.safe_filename(weird) == first
        assert sf.safe_filename("") == sf.safe_filename("")
        assert "/" not in sf.safe_filename("a/b")

    def test_derive_and_resolve_paths(self, tmp_path):
        p = sf.derive_tool_result_path(tmp_path, "a/b", "txt")
        assert p == tmp_path / "tool-results" / (sf.safe_filename("a/b") + ".txt")
        assert sf.reply_json_path(tmp_path, "tu1") == tmp_path / "tool-results" / "tu1.json"
        target = tmp_path / "attachments" / "x.png"
        target.parent.mkdir(parents=True)
        target.write_text("x")
        resolved = sf.resolve_inside_session(tmp_path, "attachments/x.png")
        assert resolved == target.resolve()
        assert sf.resolve_inside_session(tmp_path, "../outside.png") is None
        assert sf.resolve_inside_session(tmp_path, str(target.resolve())) is None

    def test_is_session_dir_new_and_legacy(self, tmp_path):
        d_new = tmp_path / "new"
        d_new.mkdir()
        assert not sf.is_session_dir(d_new)
        (d_new / sf.STATE_FILE).write_text("{}", encoding="utf-8")
        assert sf.is_session_dir(d_new)
        assert sf.is_new_format_dir(d_new)

        d_legacy = tmp_path / "legacy"
        d_legacy.mkdir()
        (d_legacy / sf.INDEX_FILE).write_text("{}", encoding="utf-8")
        assert sf.is_session_dir(d_legacy)
        assert not sf.is_new_format_dir(d_legacy)

        d_msgs = tmp_path / "msgs"
        d_msgs.mkdir()
        (d_msgs / sf.MESSAGES_FILE).write_text("", encoding="utf-8")
        assert sf.is_session_dir(d_msgs)
