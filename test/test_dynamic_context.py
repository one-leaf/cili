"""统一基线视图：旧格式过滤、user_blocks 注入与 overhead 口径。

原 ``core.prompt.dynamic_context``（首条 user 注入 / 旧 diff / overlay）已删除；
新机制见 ``core.session.baseline``，这里只覆盖视图与口径本身。
"""

from core.session import baseline


def _meta(msg: dict) -> dict:
    return msg.get("_meta") or {}


class TestFilterLegacyMessages:
    def test_drops_dynamic_context_messages(self):
        msgs = [
            {"role": "user", "content": "你好"},
            {"role": "system", "content": "ENV", "_meta": {"dynamic_context": "baseline"}},
            {"role": "assistant", "content": "好的"},
            {"role": "user", "content": "diff", "_meta": {"dynamic_context": "diff"}},
        ]
        out = baseline.filter_legacy_messages(msgs)
        assert [m["content"] for m in out] == ["你好", "好的"]

    def test_strips_injected_prefix_and_old_meta_keys(self):
        msgs = [
            {"role": "user", "content": [
                {"type": "text", "text": "记忆"},
                {"type": "text", "text": "项目指令"},
                {"type": "text", "text": "真实输入"},
            ], "_meta": {
                "injected_blocks": [0],
                "user_layer_blocks": [1],
                "real_input_block": 2,
                "attachment": {"path": "a.py"},
                "separate": True,
            }},
        ]
        out = baseline.filter_legacy_messages(msgs)
        first = out[0]
        assert [b["text"] for b in first["content"]] == ["真实输入"]
        meta = _meta(first)
        for key in baseline.OLD_BASELINE_META_KEYS:
            assert key not in meta
        assert meta["attachment"] == {"path": "a.py"}
        assert meta["separate"] is True
        # 原消息不被修改
        assert len(msgs[0]["content"]) == 3
        assert "injected_blocks" in msgs[0]["_meta"]

    def test_old_summary_keeps_only_summary_block(self):
        msgs = [{
            "role": "user",
            "content": [
                {"type": "text", "text": "旧注入"},
                {"type": "text", "text": "[Previous conversation summary]\n\n摘要文本"},
            ],
            "_meta": {
                "summary": True,
                "persist_history": True,
                "injected_blocks": [0],
                "summary_block": 1,
                "real_input_block": 1,
            },
        }]
        out = baseline.filter_legacy_messages(msgs)
        first = out[0]
        assert first["content"] == [
            {"type": "text", "text": "[Previous conversation summary]\n\n摘要文本"}
        ]
        assert _meta(first).get("summary") is True
        assert "summary_block" not in _meta(first)

    def test_keeps_attachment_tool_result_and_events(self):
        msgs = [
            {"role": "user", "content": "hi"},
            {"role": "user", "content": [
                {"type": "text", "text": "<ide_opened_file>a.py</ide_opened_file>"},
            ], "_meta": {"attachment": {"path": "a.py"}, "separate": True}},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
            ]},
            {"role": "system", "content": "警告", "_meta": {"loop_warning": True, "scope": "turn"}},
            {"role": "user", "content": "time", "_meta": {"time_context": "x"}},
        ]
        out = baseline.filter_legacy_messages(msgs)
        assert len(out) == len(msgs)
        assert _meta(out[3])["loop_warning"] is True
        assert _meta(out[4])["time_context"] == "x"

    def test_idempotent(self):
        msgs = [
            {"role": "user", "content": [
                {"type": "text", "text": "注入"},
                {"type": "text", "text": "正文"},
            ], "_meta": {"injected_blocks": [0], "real_input_block": 1}},
        ]
        once = baseline.filter_legacy_messages(msgs)
        twice = baseline.filter_legacy_messages(once)
        assert once == twice


class TestInjectUserBlocks:
    def test_injects_before_first_anchor_without_touching_original(self):
        msgs = [
            {"role": "user", "content": "第一句", "_meta": {"x": 1}},
            {"role": "assistant", "content": "答"},
        ]
        blocks = [
            {"kind": "project_instructions", "text": "<system-reminder>规则</system-reminder>"},
        ]
        out = baseline.inject_user_blocks(msgs, blocks)
        assert out[0]["content"] == [
            {"type": "text", "text": "<system-reminder>规则</system-reminder>"},
            {"type": "text", "text": "第一句"},
        ]
        assert "injected_blocks" not in _meta(out[0])
        assert msgs[0]["content"] == "第一句"  # 原消息不变

    def test_skips_attachment_and_tool_result_anchors(self):
        msgs = [
            {"role": "user", "content": "att", "_meta": {"attachment": {"path": "a"}, "separate": True}},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
            ]},
            {"role": "user", "content": "真正输入"},
        ]
        out = baseline.inject_user_blocks(msgs, [{"kind": "x", "text": "BLOCK"}])
        assert isinstance(out[0]["content"], str)
        assert out[1]["content"][0]["type"] == "tool_result"
        assert out[2]["content"][0] == {"type": "text", "text": "BLOCK"}
        assert out[2]["content"][1] == {"type": "text", "text": "真正输入"}

    def test_virtual_user_when_no_anchor(self):
        msgs = [{"role": "assistant", "content": "答"}]
        out = baseline.inject_user_blocks(msgs, [{"kind": "x", "text": "BLOCK"}])
        assert out[0] == {
            "role": "user",
            "content": [{"type": "text", "text": "BLOCK"}],
        }
        assert out[1]["content"] == "答"

    def test_summary_message_can_be_anchor(self):
        msgs = [{
            "role": "user",
            "content": "[Previous conversation summary]\n\n摘要",
            "_meta": {"summary": True},
        }]
        out = baseline.inject_user_blocks(msgs, [{"kind": "x", "text": "BLOCK"}])
        assert out[0]["content"][0]["text"] == "BLOCK"
        assert out[0]["content"][1]["text"].startswith("[Previous conversation summary]")

    def test_empty_blocks_returns_shallow_copies(self):
        msgs = [{"role": "user", "content": "hi"}]
        out = baseline.inject_user_blocks(msgs, [])
        assert out == msgs
        assert out[0] is not msgs[0]


class TestRequestView:
    def test_filter_then_inject_once(self):
        msgs = [
            {"role": "user", "content": [
                {"type": "text", "text": "旧注入"},
                {"type": "text", "text": "问题"},
            ], "_meta": {"injected_blocks": [0]}},
            {"role": "system", "content": "旧环境", "_meta": {"dynamic_context": "baseline"}},
        ]
        state = {
            "system": ["SYS"],
            "tools": [],
            "user_blocks": [{"kind": "project_instructions", "text": "NEW"}],
        }
        view = baseline.request_view(msgs, state)
        assert [m.get("content") for m in view][0] == [
            {"type": "text", "text": "NEW"},
            {"type": "text", "text": "问题"},
        ]
        assert len(view) == 1


class TestOverheadBreakdown:
    def test_counts_system_tools_and_user_blocks(self):
        state = {
            "system": ["你是助手"],
            "tools": [{"name": "bash", "description": "run", "input_schema": {}}],
            "user_blocks": [{"kind": "project_instructions", "text": "规则文本"}],
        }
        info = baseline.overhead_breakdown(state)
        assert info["system_prompt_tokens"] > 0
        assert info["tool_schema_tokens"] > 0
        assert info["baseline_context_tokens"] > 0
        assert info["overhead_tokens"] == (
            info["system_prompt_tokens"]
            + info["tool_schema_tokens"]
            + info["baseline_context_tokens"]
        )

    def test_empty_state_zero(self):
        info = baseline.overhead_breakdown({})
        assert info == {
            "system_prompt_tokens": 0,
            "tool_schema_tokens": 0,
            "baseline_context_tokens": 0,
            "overhead_tokens": 0,
        }
