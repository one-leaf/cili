"""Tests for handoff document/tool, user-input compaction and snapshot padding."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core.turn.handoff import build_handoff_document, user_input_text
from core.llm import Message, ToolCallBlock, ToolResultBlock
from core.session.session import default_branch_name
from core.session_runner_runtime.executor import TurnExecutor


class TestHandoffDocument:
    def test_contains_next_steps_and_reason(self):
        doc = build_handoff_document("实现登录", "并行探索")
        assert "## Next-Phase Tasks (Execute Immediately)" in doc
        assert "实现登录" in doc
        assert "并行探索" in doc

    def test_braces_are_not_formatted(self):
        doc = build_handoff_document("处理 {a} 与 {b}", "")
        assert "处理 {a} 与 {b}" in doc


class TestUserInputText:
    def test_string(self):
        assert user_input_text("  hello  ") == "hello"

    def test_blocks(self):
        blocks = [
            {"type": "text", "text": "第一段"},
            {"type": "image", "source": {}},
            {"type": "text", "text": "第二段"},
        ]
        assert user_input_text(blocks) == "第一段\n第二段"

    def test_empty(self):
        assert user_input_text([]) == ""
        assert user_input_text(None) == ""


class TestDefaultBranchName:
    def test_uses_label(self):
        assert default_branch_name("原会话", "实验分支") == "实验分支"

    def test_dedupe(self):
        existing = ["实验分支", "实验分支-2"]
        assert default_branch_name("原会话", "实验分支", existing) == "实验分支-3"

    def test_defaults_to_parent_name(self):
        assert default_branch_name("原会话", None) == "原会话·分支"


class TestPadDanglingInMessages:
    def test_pads_and_excludes(self):
        messages = [
            Message(role="assistant", content=[
                ToolCallBlock(id="keep", name="x", arguments="{}"),
                ToolCallBlock(id="excluded", name="y", arguments="{}"),
            ])
        ]
        TurnExecutor.pad_dangling_in_messages(messages, exclude_ids={"excluded"})
        assert len(messages) == 2
        result = messages[1]
        assert result.role == "user"
        ids = [
            block.tool_use_id for block in result.content
            if isinstance(block, ToolResultBlock)
        ]
        assert ids == ["keep"]


class TestSummarizeForHandoff:
    def test_instruction_includes_next_steps(self):
        response = MagicMock()
        response.usage = None
        handoff = (
            "## Original User Requests\n- x\n\n## Current Goal\n- y\n\n"
            "## Success Criteria\n- z\n\n## Next-Phase Tasks (Execute Immediately)\n- 下一阶段"
        )
        response.get_text.return_value = handoff

        outer = SimpleNamespace(
            _mode="interactive",
            client=MagicMock(),
            tool_schemas=[],
            master_session_id="sid",
            _build_system_prompt=lambda: "system",
            _update_usage=MagicMock(),
        )
        outer.client.chat.return_value = response

        runner = TurnExecutor(outer)
        runner._prepare_messages_for_llm = lambda **_: []
        out = runner.summarize_for_handoff("下一阶段", "原因")

        assert out == handoff
        call = outer.client.chat.call_args
        instruction = call.kwargs["messages"][0].content
        assert "下一阶段" in instruction
        assert "原因" in instruction
        # 字符串 system 经临时基线记录归一为分段列表
        assert call.kwargs["system"] == ["system"]
        assert call.kwargs["session_id"] == "sid"


class TestMaybeFullCompactForUserInput:
    def _runner(self, total, max_context=10_000):
        outer = MagicMock()
        outer._mode = "interactive"
        outer.get_valid_messages.return_value = [{"role": "user", "content": "x"}]
        outer.messages = []
        outer._get_messages_with_header.return_value = []
        outer._count_messages_tokens.return_value = total
        outer.model.max_context_tokens = max_context
        outer.model.max_output_tokens = 0
        outer.cache_state = MagicMock()
        runner = TurnExecutor(outer)
        runner._perform_full_compact = MagicMock(return_value=(total, total // 2))
        return runner, outer

    def test_below_threshold_no_compact(self):
        runner, _ = self._runner(total=100)
        runner.maybe_full_compact_for_user_input("继续")
        runner._perform_full_compact.assert_not_called()

    def test_above_threshold_uses_input_as_next_steps(self):
        # M=10000, max_output=0 → compact_line=9200；输入本身也计入预检
        runner, outer = self._runner(total=9_500)
        runner.maybe_full_compact_for_user_input("实现登录")

        runner._perform_full_compact.assert_called_once()
        assert (
            runner._perform_full_compact.call_args.kwargs["next_steps"]
            == "实现登录"
        )
        assert (
            runner._perform_full_compact.call_args.kwargs["reason"]
            == "用户新输入触发的全压缩"
        )
        # 压缩后不重置缓存基线：下一轮响应据此检测压缩造成的失效并归因 L2
        outer.cache_state.reset_after_compact.assert_not_called()
        outer.cache_state.on_compression.assert_called_once_with(2)

    def test_failed_compact_does_not_mark_cache_compressed(self):
        runner, outer = self._runner(total=9_500)
        runner._perform_full_compact = MagicMock(return_value=(9_500, 9_500))
        runner.maybe_full_compact_for_user_input("实现登录")
        outer.cache_state.on_compression.assert_not_called()
        outer.cache_state.reset_after_compact.assert_not_called()


def test_all_roles_have_no_handoff():
    from core.role_config import load_role

    for role in ("master", "worker", "lite"):
        assert "handoff" not in load_role(role).tools


class TestRegisterHosted:
    def test_register_and_claim(self, monkeypatch):
        import core.session.session_registry as reg_mod
        from core.session.session_registry import SessionRegistry

        fake_teen = MagicMock()
        fake_teen.guard_workspace.return_value = None
        monkeypatch.setattr(reg_mod, "get_teen_mode", lambda: fake_teen)

        reg = SessionRegistry(max_runners=2)
        runner = MagicMock()
        runner.is_running.return_value = False

        key = reg.register_hosted("ws", "sid", runner, claim=True)
        assert key == "ws:sid"
        assert reg.get(key) is runner
        assert not reg.is_idle(key)

        reg.release(key)
        assert reg.is_idle(key)


class TestFullCompactInstruction:
    def test_next_steps_used_in_summary(self, tmp_path):
        from core.session.base_session_runner import BaseSessionRunner
        from test.support import make_dgx_config

        runner = BaseSessionRunner(
            config=make_dgx_config("anthropic"), session_dir=tmp_path
        )
        runner.messages = [
            {"role": "user", "content": "question 1"},
            {"role": "assistant", "content": "answer 1"},
            {"role": "user", "content": "recent question"},
        ]
        captured = []

        def fake_summarize(split_idx=0, instruction=None, **kwargs):
            captured.append(instruction)
            return "摘要"

        with patch.object(
            runner.runner, "_summarize_messages", side_effect=fake_summarize
        ):
            runner._perform_full_compact(
                keep_user_messages=1, keep_tokens=0, next_steps="继续登录"
            )

        assert captured and captured[0]
        assert "继续登录" in captured[0]
        assert "## Next-Phase Tasks (Execute Immediately)" in captured[0]


class TestMasterInitialSession:
    def test_initial_session_attached(self, tmp_path):
        from core.session.session import SessionStore
        from core.session.session_runner import SessionRunner
        from test.support import make_dgx_config

        store = SessionStore.create_new_session(tmp_path, "Branch")
        config = make_dgx_config("anthropic")
        with patch("core.session.session_runner.create_llm_client", return_value=MagicMock()), \
             patch("core.session.session_runner.create_tools", return_value=[]):
            runner = SessionRunner(
                config,
                role="master",
                cwd=str(tmp_path),
                workspace_uuid="test-workspace",
                initial_session=store,
            )

        assert runner.session is store
        assert runner.current_session_id == store.session_id
