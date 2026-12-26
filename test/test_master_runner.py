"""Tests for core/runner.py — pure logic methods (master).

注意：大部分方法通过 agent fixture 测试（需要 API key）。
无 API key 时自动 skip。
"""


from core.session.session_runner import SessionRunner


class TestIterContentBlocks:
    """iter_content_blocks() 静态方法，直接测试无需 agent 实例。"""

    def test_string_content(self):
        messages = [{"role": "user", "content": "hello"}]
        blocks = list(SessionRunner.iter_content_blocks(messages))
        assert blocks == [("text", "hello")]

    def test_list_content_text(self):
        messages = [{"role": "user", "content": [
            {"type": "text", "text": "part1"},
            {"type": "text", "text": "part2"},
        ]}]
        blocks = list(SessionRunner.iter_content_blocks(messages))
        assert ("text", "part1") in blocks
        assert ("text", "part2") in blocks

    def test_tool_use_block(self):
        tool_block = {"type": "tool_use", "name": "bash", "input": {"command": "ls"}}
        messages = [{"role": "assistant", "content": [tool_block]}]
        blocks = list(SessionRunner.iter_content_blocks(messages))
        assert ("tool_use", tool_block) in blocks

    def test_tool_result_string(self):
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": "output text"},
        ]}]
        blocks = list(SessionRunner.iter_content_blocks(messages))
        assert ("tool_result_str", "output text") in blocks

    def test_tool_result_multimodal(self):
        messages = [{"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "x", "content": [
                {"type": "text", "text": "result text"},
                {"type": "image", "source": {"data": "base64data"}},
            ]},
        ]}]
        blocks = list(SessionRunner.iter_content_blocks(messages))
        assert ("tool_result_text", "result text") in blocks
        assert ("tool_result_image", "base64data") in blocks

    def test_empty_messages(self):
        assert list(SessionRunner.iter_content_blocks([])) == []

    def test_multiple_messages(self):
        messages = [
            {"role": "user", "content": "question"},
            {"role": "assistant", "content": "answer"},
        ]
        blocks = list(SessionRunner.iter_content_blocks(messages))
        assert len(blocks) == 2


class TestCountTokens:
    """_count_messages_tokens() 委托 compression.count_messages_tokens。"""

    def test_empty(self, runner):
        assert runner._count_messages_tokens([]) == 0

    def test_english(self, runner):
        from core.compression import count_messages_tokens
        messages = [{"role": "user", "content": "hello world"}]
        assert runner._count_messages_tokens(messages) == count_messages_tokens(messages)

    def test_chinese(self, runner):
        messages = [{"role": "user", "content": "中文测试内容"}]
        # 6 中文字 / 2.5 = 2
        assert runner._count_messages_tokens(messages) == 2

    def test_reasoning_blocks_counted(self, runner):
        """reasoning/thinking 块计入估算（统一前 base_agent 版本会漏算）。"""
        messages = [{"role": "assistant", "content": [{"type": "reasoning", "text": "思考内容"}]}]
        assert runner._count_messages_tokens(messages) > 0

    def test_consistency_with_compression(self, runner):
        """runner._count_messages_tokens 和 compression.count_messages_tokens 一致。"""
        from core.compression import count_messages_tokens
        text = "混合mixed测试text内容data"
        messages = [{"role": "user", "content": text}]
        assert runner._count_messages_tokens(messages) == count_messages_tokens(messages)


class TestMasterFindSplitByUserMessages:
    """_find_split_by_user_messages() — backward walk 保证不拆散 tool pair。"""

    def _msg(self, role, content):
        return {"role": role, "content": content}

    def _tool_use_msg(self):
        return {"role": "assistant", "content": [
            {"type": "tool_use", "name": "bash", "input": {"command": "ls"}, "id": "t1"},
        ]}

    def _tool_result_msg(self):
        return {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "output"},
        ]}

    def test_no_split_when_few_user_messages(self, runner):
        """用户消息 <= keep_user_count 时返回 0。"""
        messages = [
            self._msg("user", "q1"),
            self._msg("assistant", "a1"),
        ]
        assert runner._find_split_by_user_messages(messages, keep_user_count=3) == 0

    def test_basic_split(self, runner):
        """基本分割：保留最后 N 条用户消息。"""
        messages = [
            self._msg("user", "old q1"),       # 0 - 压缩区
            self._msg("assistant", "old a1"),   # 1 - 压缩区
            self._msg("user", "recent q1"),     # 2 - 保留区
            self._msg("assistant", "recent a1"),# 3 - 保留区
        ]
        split = runner._find_split_by_user_messages(messages, keep_user_count=1)
        assert split == 2  # messages[0:2] 压缩，messages[2:] 保留

    def test_does_not_split_tool_chain_from_above(self, runner):
        """backward walk 不会把 tool_result 留在保留区而 tool_use 在压缩区。"""
        messages = [
            self._msg("user", "old q1"),          # 0 - 压缩区
            self._msg("assistant", "old a1"),      # 1 - 压缩区
            self._msg("user", "recent q1"),        # 2 - 这是第2个 user text
            self._msg("assistant", "a2"),           # 3
            self._tool_use_msg(),                   # 4
            self._tool_result_msg(),                # 5
            self._msg("user", "final q"),           # 6 - 这是第3个 user text (keep=2 时起点)
        ]
        # keep_user_count=2，起点是 messages[6]（第3个 user text）
        # backward walk 应该跳过 tool chain，不会在 tool_result 和 tool_use 之间分裂
        split = runner._find_split_by_user_messages(messages, keep_user_count=2)
        # 验证：split 之前的 tool_use 和 tool_result 都在同一侧
        # 即 split 不会落在 4 和 5 之间，也不会落在 5 和 6 之间
        assert split <= 4 or split >= 6  # 不拆散 chain

    def test_does_not_split_tool_chain_backward(self, runner):
        """backward walk 把整个 tool chain 都推到同一侧。"""
        messages = [
            self._msg("user", "old q1"),          # 0
            self._msg("assistant", "old a1"),      # 1
            self._tool_use_msg(),                   # 2
            self._tool_result_msg(),                # 3
            self._msg("user", "recent q"),          # 4 - keep_user_count=1 时起点
        ]
        split = runner._find_split_by_user_messages(messages, keep_user_count=1)
        # split 应该在 4，即 tool chain 全部在压缩区
        assert split == 4

    def test_multiple_tool_chains(self, runner):
        """多个 tool chain 场景。"""
        messages = [
            self._msg("user", "q1"),              # 0
            self._msg("assistant", "a1"),          # 1
            self._tool_use_msg(),                   # 2
            self._tool_result_msg(),                # 3
            self._msg("assistant", "a2"),           # 4
            self._tool_use_msg(),                   # 5
            self._tool_result_msg(),                # 6
            self._msg("user", "q2"),                # 7
        ]
        # keep_user_count=1，起点是 messages[7]
        split = runner._find_split_by_user_messages(messages, keep_user_count=1)
        assert split == 7  # tool chain 全部在压缩区


class TestEstimateRequestBodySize:
    """_estimate_request_body_size() 估算请求体大小。"""

    def test_simple_messages(self, runner):
        messages = [{"role": "user", "content": "hello"}]
        size = runner._estimate_request_body_size(messages)
        assert size > 0
        # 至少包含 "hello" 的字节数
        assert size >= len("hello".encode("utf-8"))

    def test_empty_messages(self, runner):
        size = runner._estimate_request_body_size([])
        # 即使空消息列表也有基础 JSON 开销
        assert size >= 0

    def test_large_content_increases_size(self, runner):
        small = [{"role": "user", "content": "hi"}]
        large = [{"role": "user", "content": "x" * 10000}]
        assert runner._estimate_request_body_size(large) > runner._estimate_request_body_size(small)


class TestPadDanglingToolResults:
    """_pad_dangling_tool_results()：中断后为悬挂的 tool_use 补占位 tool_result"""

    def _assistant_tool_use(self, tool_use_id, meta_id):
        return {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": tool_use_id, "name": "bash", "input": {}}],
            "_meta": {"id": meta_id},
        }

    def _user_tool_result(self, tool_use_id, meta_id):
        return {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": tool_use_id, "content": "ok"}],
            "_meta": {"id": meta_id},
        }

    def test_pads_dangling_tool_use(self, runner):
        """悬挂的 tool_use 在其后插入 is_error 占位结果"""
        runner.messages.clear()
        runner.messages.extend([
            self._assistant_tool_use("tu1", "a1"),
            self._user_tool_result("tu1", "u1"),
            self._assistant_tool_use("tu2", "a2"),
            {"role": "user", "content": "继续", "_meta": {"id": "u2"}},
        ])

        runner._pad_dangling_tool_results()

        # 占位结果应插入在 a2（索引 2）之后、原 user 消息之前
        padded = runner.messages[3]
        assert padded["role"] == "user"
        assert padded["content"][0]["type"] == "tool_result"
        assert padded["content"][0]["tool_use_id"] == "tu2"
        assert padded["content"][0]["is_error"] is True
        assert len(runner.messages) == 5

    def test_no_pad_when_all_paired(self, runner):
        """全部配对时不插入任何消息"""
        runner.messages.clear()
        runner.messages.extend([
            self._assistant_tool_use("tu1", "a1"),
            self._user_tool_result("tu1", "u1"),
        ])

        before = len(runner.messages)
        runner._pad_dangling_tool_results()
        assert len(runner.messages) == before

    def test_idempotent(self, runner):
        """重复调用不会重复插入"""
        runner.messages.clear()
        runner.messages.extend([
            self._assistant_tool_use("tu1", "a1"),
        ])

        runner._pad_dangling_tool_results()
        count_after_first = len(runner.messages)
        runner._pad_dangling_tool_results()
        assert len(runner.messages) == count_after_first

    def test_invalid_messages_skipped(self, runner):
        """标记 valid=False 的消息不参与配对检查"""
        dangling = self._assistant_tool_use("tu1", "a1")
        dangling["_meta"]["valid"] = False
        runner.messages.clear()
        runner.messages.extend([dangling])

        runner._pad_dangling_tool_results()
        assert len(runner.messages) == 1


class TestAttachSessionResetsServerUsage:
    """切会话后上一次请求的服务端实际值不能跨会话沿用。"""

    def test_attach_clears_last_server_usage(self, runner, test_workspace):
        from pathlib import Path

        from core.session.session import SessionStore

        store = SessionStore.create_new_session(
            Path(test_workspace) / "sessions-attach", "切换目标"
        )
        runner._last_server_usage = {"total_tokens": 123}
        runner.attach_session(store)
        assert runner._last_server_usage is None

    def test_attach_resets_permission_store(self, runner, test_workspace):
        """切会话后旧会话的批准/待决审批不能带进新会话（cron 复用 runner 尤甚）。"""
        from pathlib import Path

        from core.session.session import SessionStore

        store = SessionStore.create_new_session(
            Path(test_workspace) / "sessions-attach-perm", "切换目标"
        )
        runner.permission_store.approve("did-1", "rm -rf /tmp/x")
        runner.permission_store.set_pending({"decision_id": "did-1"})
        runner.attach_session(store)
        assert not runner.permission_store.is_approved("did-1")
        assert runner.permission_store.pending is None


class TestAttachmentOnlyTurn:
    """纯附件回合没有正文：不落空 user 消息（空文本块会被 provider 拒绝）。"""

    def test_no_empty_user_message(self, runner, monkeypatch):
        monkeypatch.setattr(
            runner.runner, "maybe_full_compact_for_user_input", lambda text: False
        )
        monkeypatch.setattr(runner.loop, "run_interactive", lambda: None)

        runner._run_interactive("", extra_messages=[{
            "role": "user",
            "content": [{"type": "text", "text": "<ide_opened_file>a.py</ide_opened_file>"}],
            "_meta": {"attachment": {"path": "a.py"}, "separate": True},
        }])

        users = [m for m in runner.messages if m.get("role") == "user"]
        assert len(users) == 1
        assert users[0]["_meta"]["attachment"]["path"] == "a.py"


class TestOldSessionCompactionOrder:
    """旧格式会话：纯消息视图过滤旧注入/旧 diff，请求视图按当前基线注入 user_blocks。"""

    def test_old_session_request_view_filters_legacy_and_injects_baseline(self, runner):
        runner.add_message("user", [
            {"type": "text", "text": "<system-reminder>记忆</system-reminder>"},
            {"type": "text", "text": "旧会话首条"},
        ], meta={"injected_blocks": [0], "user_layer_blocks": [0], "real_input_block": 1})
        runner.add_message("system", "旧环境", meta={"dynamic_context": "baseline"})
        runner.add_message("assistant", "旧答复")
        runner.session.save(force=True)

        pure = runner._get_messages_with_header()
        assert all(
            not (m.get("_meta") or {}).get("dynamic_context") for m in pure
        )
        assert pure[0]["content"] == [{"type": "text", "text": "旧会话首条"}]
        assert "injected_blocks" not in pure[0]["_meta"]

        runner._build_user_layer_blocks = lambda: [
            {"kind": "project_instructions", "text": "<system-reminder>规则</system-reminder>"}
        ]
        record = runner.ensure_baseline_record()
        messages = runner._prepare_messages_for_llm(record=record)
        texts = [getattr(block, "text", "") for block in messages[0].content]
        assert texts[:2] == [
            "<system-reminder>规则</system-reminder>", "旧会话首条",
        ]
