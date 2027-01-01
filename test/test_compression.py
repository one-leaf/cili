"""Tests for core/compression.py."""



from core.compression import (
    count_messages_tokens,
    count_tokens_approx,
    truncate_middle_with_offset,
)
from core.runtime.providers.message_repair import repair_tool_pairs


class TestTruncateMiddleOffset:
    def test_offset_is_head_char_length_not_token_budget(self):
        """CJK 下 offset 必须是实际头部字符数，不能把 token/字节预算当 offset。"""
        text = "中" * 20_000
        shown, offset = truncate_middle_with_offset(text, 1_000)
        assert offset > 0
        assert text[:offset] == shown[:offset]
        assert offset < len(text)

    def test_no_truncation_returns_zero_offset(self):
        text = "短文本"
        shown, offset = truncate_middle_with_offset(text, 1_000)
        assert shown == text
        assert offset == 0


class TestCountTokensApprox:
    """count_tokens_approx() 对不同内容的估算。"""

    def test_empty_string(self):
        assert count_tokens_approx("") == 0

    def test_pure_english(self):
        # 英文约 4 字符/token
        text = "hello world"  # 11 chars
        tokens = count_tokens_approx(text)
        assert tokens == int(11 / 4)

    def test_pure_chinese(self):
        # 中文约 2.5 字符/token
        text = "你好世界测试"  # 6 中文字
        tokens = count_tokens_approx(text)
        assert tokens == int(6 / 2.5)

    def test_mixed(self):
        text = "你好hello世界world"
        # 4 中文字 + 10 英文字符
        tokens = count_tokens_approx(text)
        expected = int(4 / 2.5 + 10 / 4)
        assert tokens == expected

    def test_consistency_with_root_agent(self):
        """确保和 root_agent._count_tokens 使用相同比率 (2.5)。"""
        # 验证中文比率是 2.5 而不是 2
        text = "中文测试内容"  # 6 中文字
        tokens = count_tokens_approx(text)
        assert tokens == int(6 / 2.5)  # = 2，如果是 /2 则 = 3


class TestCountMessagesTokens:
    """count_messages_tokens() 估算消息列表的总 token 数。"""

    def test_empty_messages(self):
        assert count_messages_tokens([]) == 0

    def test_string_content(self):
        messages = [{"role": "user", "content": "hello world"}]
        tokens = count_messages_tokens(messages)
        assert tokens == count_tokens_approx("hello world")

    def test_list_content_text_blocks(self):
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "hello"},
            {"type": "text", "text": "world"},
        ]}]
        tokens = count_messages_tokens(messages)
        assert tokens > 0

    def test_tool_result_string(self):
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": "some output"},
        ]}]
        tokens = count_messages_tokens(messages)
        assert tokens == count_tokens_approx("some output")

    def test_tool_result_multimodal(self):
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": [
                {"type": "text", "text": "result text"},
                {"type": "image", "source": {"data": "base64data" * 100}},
            ]},
        ]}]
        tokens = count_messages_tokens(messages)
        assert tokens > 0

    def test_external_truncated_result_uses_sent_size(self):
        """外置且 truncated 的结果按实际发送的 8000 token 估算。"""
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": None,
             "_meta": {"truncated": True, "file_size": 1_000_000}},
        ]}]
        assert count_messages_tokens(messages) == 8200

    def test_external_text_result_bounded_by_sent_chars(self):
        """未截断外置文本按 50k 字符上界估算，不按原始 file_size/4。"""
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": None,
             "_meta": {"truncated": False, "file_size": 8000}},
        ]}]
        assert count_messages_tokens(messages) == 2000

    def test_external_multimodal_result_uses_image_count(self):
        """多模态外置结果按图片张数估算，不能按含 base64 的 file_size 计。"""
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": None,
             "_meta": {
                 "truncated": False,
                 "file_size": 4_000_000,
                 "image_refs": [{"index": 0}, {"index": 1}],
             }},
        ]}]
        tokens = count_messages_tokens(messages)
        assert tokens == 2 * 750 + 1024

    def test_top_level_image(self):
        """顶层 image 块（用户上传的多模态消息）必须计入 token。

        回归：block 循环此前只覆盖 text/tool_result/tool_use/reasoning，
        顶层图片不计 token，导致多模态会话严重低估、压缩触发过晚。
        """
        text_only = [{"role": "user", "content": [
            {"type": "text", "text": "看图"},
        ]}]
        with_image = [{"role": "user", "content": [
            {"type": "text", "text": "看图"},
            {"type": "image", "source": {"data": "base64data" * 100}},
        ]}]
        assert count_messages_tokens(with_image) > count_messages_tokens(text_only)

    def test_tool_use(self):
        messages = [{"role": "assistant", "content": [
            {"type": "tool_use", "name": "bash", "input": {"command": "ls -la"}},
        ]}]
        tokens = count_messages_tokens(messages)
        assert tokens > 0


class TestMicrocompactOrphans:
    """repair_tool_pairs()：修复 tool_use / tool_result 配对（标记孤立 tool_result）。"""

    def _make_tool_use_msg(self, tool_use_id: str) -> dict:
        return {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": tool_use_id, "name": "bash", "input": {}}],
        }

    def _make_tool_result_msg(self, tool_use_id: str, is_error: bool = False) -> dict:
        return {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_use_id, "content": "output", "is_error": is_error}],
        }

    def test_orphan_marked_invalid(self):
        """tool_result 无对应 tool_use 时，整条 user 消息标记 valid=False。"""
        messages = [
            self._make_tool_result_msg("orphan_1"),  # 无对应 tool_use
        ]
        count = repair_tool_pairs(messages)
        assert count == 1
        assert messages[0]["_meta"]["valid"] is False

    def test_paired_not_invalidated(self):
        """有对应 tool_use 的 tool_result 不被标记。"""
        messages = [
            self._make_tool_use_msg("call_1"),
            self._make_tool_result_msg("call_1"),
        ]
        count = repair_tool_pairs(messages)
        assert count == 0
        assert not messages[1].get("_meta", {}).get("valid")

    def test_orphan_after_tool_use_invalidated(self):
        """当 tool_use 所在 assistant 消息已被标记失效，tool_result 成为孤立。"""
        messages = [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "call_1", "name": "bash", "input": {}}],
             "_meta": {"valid": False}},
            self._make_tool_result_msg("call_1"),  # 对应 tool_use 已失效 → 孤立
        ]
        count = repair_tool_pairs(messages)
        assert count == 1
        assert messages[1]["_meta"]["valid"] is False

    def test_already_invalidated_skipped(self):
        """已标记失效的消息不重复计数。"""
        messages = [
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": ""}],
             "_meta": {"valid": False}},
        ]
        count = repair_tool_pairs(messages)
        assert count == 0

    def test_on_invalidate_callback_reports_marked_ids(self):
        """新格式：失效标记通过回调通知调用方写 state.invalidated_ids。"""
        messages = [
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "orphan_1", "content": "x"}],
             "_meta": {"id": "m_orphan"}},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "orphan_2", "content": "x"}],
             "_meta": {"id": "m_orphan2", "valid": False}},
        ]
        seen = []
        count = repair_tool_pairs(messages, on_invalidate=lambda m: seen.append(
            (m.get("_meta") or {}).get("id")
        ))
        assert count == 1
        assert seen == ["m_orphan"]


class TestMicrocompactErrors:
    """旧错误结果对不再例行清理：修复只处理配对，避免改写历史、打断 prompt cache。"""

    def _make_pair(self, tool_use_id: str, is_error: bool = False) -> tuple[dict, dict]:
        use_msg = {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": tool_use_id, "name": "bash", "input": {}}],
        }
        result_msg = {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_use_id, "content": "err" if is_error else "ok", "is_error": is_error}],
        }
        return use_msg, result_msg

    def test_old_error_pairs_are_kept(self):
        """错误结果对即使超过历史阈值也保留（只清孤立 tool_result）。"""
        messages = []
        for i in range(12):
            use, result = self._make_pair(f"call_{i}", is_error=True)
            messages.extend([use, result])
        assert repair_tool_pairs(messages) == 0
        assert all(not m.get("_meta", {}).get("valid") for m in messages)

    def test_non_error_results_not_affected(self):
        """非错误结果不受影响。"""
        messages = []
        for i in range(12):
            use, result = self._make_pair(f"call_{i}", is_error=False)
            messages.extend([use, result])
        assert repair_tool_pairs(messages) == 0

    def test_empty_messages(self):
        assert repair_tool_pairs([]) == 0

class TestToolPairingConsistency:
    """多工具批量调用的成对性：不能留下孤立 tool_result / 悬空 tool_use。"""

    @staticmethod
    def _use(ids: list[str]) -> dict:
        return {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": tid, "name": "bash", "input": {}}
                for tid in ids
            ],
        }

    @staticmethod
    def _result(tid: str, is_error: bool = False) -> dict:
        return {
            "role": "user",
            "content": [{
                "type": "tool_result", "tool_use_id": tid,
                "content": "err" if is_error else "ok", "is_error": is_error,
            }],
        }

    def test_partial_multi_tool_batch_invalidated_together(self):
        # 双工具批量里一条 result 已失效：配对校验必须整批失效，
        # 不能留下孤立 tool_result / 悬空 tool_use。
        messages = [
            self._use(["t0a", "t0b"]),
            {**self._result("t0a"), "_meta": {"valid": False}},
            self._result("t0b"),
        ]

        count = repair_tool_pairs(messages)
        assert count == 2
        assert messages[0]["_meta"]["valid"] is False   # 整条 assistant 失效
        assert messages[2]["_meta"]["valid"] is False   # 同批兄弟结果也必须失效

    def test_dangling_tool_use_invalidated(self):
        messages = [
            self._use(["t1"]),
            {**self._result("t1"), "_meta": {"valid": False}},
        ]
        count = repair_tool_pairs(messages)
        assert count == 1
        assert messages[0]["_meta"]["valid"] is False

    def test_complete_multi_tool_batch_untouched(self):
        messages = [
            self._use(["a", "b"]),
            self._result("a"),
            self._result("b"),
        ]
        assert repair_tool_pairs(messages) == 0
        assert all(not m.get("_meta", {}).get("valid") for m in messages)

