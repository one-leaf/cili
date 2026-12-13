"""Tests for core/session_title.py — 回合后自动标题（只读、吃缓存、不落盘）。"""

from types import SimpleNamespace

import pytest

from core.llm.types import LLMResponse, TextBlock
from core.session.session_title import (
    _clean_title,
    _strip_code_fence,
    _trim_to_budget,
    generate_title,
    title_instruction,
)


def _response(text: str, stop_reason: str = "end_turn") -> LLMResponse:
    return LLMResponse(content=[TextBlock(text=text)], stop_reason=stop_reason)


class _StubClient:
    def __init__(self, responses):
        self.model_name = "stub-model"
        self.base_url = "https://stub.example"
        self._responses = list(responses)
        self.calls = []

    def chat(self, **kwargs):
        self.calls.append(kwargs)
        if not self._responses:
            raise AssertionError("unexpected extra chat call")
        return self._responses.pop(0)


class _StubRunner:
    def __init__(self, *, responses, messages=None, max_ctx=200000, role="master",
                 prefix=None):
        self.role = role
        self.client = _StubClient(responses)
        self.model = SimpleNamespace(max_context_tokens=max_ctx)
        self.tool_schemas = [{"name": "bash", "description": "", "input_schema": {}}]
        self.master_session_id = "sid"
        self._messages = messages if messages is not None else [
            {"role": "user", "content": "帮我修复图片污染"},
            {"role": "assistant", "content": [{"type": "text", "text": "好"}]},
        ]
        self._last_request_prefix = prefix
        self._running = False
        self._turn_interface = None

    def _build_system_prompt(self):
        return ["static", "dynamic"]

    def set_turn_interface(self, interface):
        self._turn_interface = interface

    def build_projected_messages(self, *, force_reference=False):
        assert force_reference is True
        return [dict(m) for m in self._messages]

    def _count_messages_tokens(self, messages):
        return sum(len(str(m.get("content", ""))) for m in messages)


# ─── 清洗 ─────────────────────────────────────────────────────────────


class TestCleanTitle:
    @pytest.mark.parametrize("raw,expected", [
        ('"修复图片污染"', "修复图片污染"),
        ("标题：会话自动标题实现", "会话自动标题实现"),
        ("Title: Auto Title", "Auto Title"),
        ("「自动标题」", "自动标题"),
        ("自动标题\n附带解释", "自动标题"),
        ("```\n自动标题\n```", "自动标题"),
        ("```text\n自动标题\n```", "自动标题"),
        ("  修复图片污染。 ", "修复图片污染"),
        ("", None),
        ("   ", None),
        ("标题：", None),
    ])
    def test_clean(self, raw, expected):
        assert _clean_title(raw) == expected

    def test_truncates_long_title(self):
        # CJK 全部是宽字符：20 字正好保留
        assert len(_clean_title("一" * 30)) == 20

    def test_json_wrapped_output_is_unwrapped(self):
        raw = '```json\n{"title": "修复图片污染"}\n```'
        assert _clean_title(raw) == "修复图片污染"

    def test_bare_json_output_is_unwrapped(self):
        assert _clean_title('{"title":"重构 session_title"}') == "重构 session_title"

    def test_inner_quotes_survive(self):
        # 只剥两端成对引号，标题内部的引号（命令名等）必须保留
        assert _clean_title("修复 'foo' 命令的引号") == "修复 'foo' 命令的引号"

    def test_english_title_truncates_by_words_not_chars(self):
        raw = "Thank you very much for all your help today friend"
        assert _clean_title(raw) == "Thank you very much for all your help"

    def test_short_english_title_untouched(self):
        assert _clean_title("Fix the bug") == "Fix the bug"

    def test_strip_code_fence_without_closing(self):
        assert _strip_code_fence("```\ntitle") == "title"


# ─── 指令 ─────────────────────────────────────────────────────────────


class TestInstruction:
    def test_without_current_title_has_no_stability_rule(self):
        text = title_instruction("")
        assert "当前标题" not in text

    def test_with_current_title_includes_stability_rule(self):
        text = title_instruction("修复图片污染")
        assert "当前标题：「修复图片污染」" in text
        assert "原样返回" in text

    def test_length_hint_matches_cleaner(self):
        # 指令里的上限必须与清洗器一致，否则模型照做仍被截断
        text = title_instruction("")
        assert "不超过 20 个汉字" in text
        assert "不超过 8 个词" in text


# ─── 预算裁剪 ─────────────────────────────────────────────────────────


class TestTrimToBudget:
    def _runner(self):
        return _StubRunner(responses=[])

    def test_under_budget_returns_as_is(self):
        runner = self._runner()
        msgs = [{"role": "user", "content": "abc"}]
        assert _trim_to_budget(runner, msgs, budget=1000) is msgs

    def test_over_budget_keeps_tail_dropping_to_user_boundary(self):
        runner = self._runner()
        msgs = [
            {"role": "user", "content": "u" * 100},
            {"role": "assistant", "content": "a" * 100},
            {"role": "user", "content": [{"type": "tool_result", "content": "r" * 100}]},
            {"role": "user", "content": "u" * 100},
        ]
        # 预算只够最后两条：头部会被丢到带 tool_result 的那条，再继续往下丢
        kept = _trim_to_budget(runner, msgs, budget=250)
        assert kept is not None
        assert kept[0].get("role") == "user"
        content = kept[0].get("content")
        if isinstance(content, list):
            assert not any(b.get("type") == "tool_result" for b in content)

    def test_returns_none_when_no_clean_head(self):
        runner = self._runner()
        msgs = [
            {"role": "assistant", "content": "a" * 100},
            {"role": "user", "content": [{"type": "tool_result", "content": "r" * 100}]},
        ]
        assert _trim_to_budget(runner, msgs, budget=150) is None


# ─── generate_title ───────────────────────────────────────────────────


class TestGenerateTitle:
    def test_happy_path_uses_prefix_and_returns_title(self):
        runner = _StubRunner(responses=[_response('"图片污染修复"')])
        title = generate_title(runner)
        assert title == "图片污染修复"
        call = runner.client.calls[0]
        assert call["max_tokens"] == 64
        assert call["system"] == runner.client.calls[0]["system"]
        assert call["tools"] == runner.tool_schemas
        # 合成指令必须是最后一条
        assert call["messages"][-1].role in ("user", "assistant")

    def test_current_title_is_embedded_in_instruction(self):
        runner = _StubRunner(responses=[_response("修复图片污染")])
        generate_title(runner, current_title="修复图片污染")
        content = runner.client.calls[0]["messages"][-1].content
        text = content if isinstance(content, str) else "\n".join(b.text for b in content)
        assert "当前标题：「修复图片污染」" in text

    def test_truncated_output_returns_none(self):
        runner = _StubRunner(responses=[_response("修复图片污染", stop_reason="length")])
        assert generate_title(runner) is None

    def test_non_master_role_returns_none(self):
        runner = _StubRunner(responses=[_response("x")], role="worker")
        assert generate_title(runner) is None
        assert runner.client.calls == []

    def test_exception_is_swallowed(self):
        class _Boom(_StubClient):
            def chat(self, **kwargs):
                raise RuntimeError("network down")

        runner = _StubRunner(responses=[])
        runner.client = _Boom([])
        assert generate_title(runner) is None

    def test_dangling_tool_use_returns_none(self):
        runner = _StubRunner(
            responses=[_response("x")],
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "t1", "name": "bash", "input": {}},
                ]},
            ],
        )
        assert generate_title(runner) is None
        assert runner.client.calls == []

    def test_paired_tool_use_proceeds(self):
        runner = _StubRunner(
            responses=[_response("标题")],
            messages=[
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "t1", "name": "bash", "input": {}},
                ]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "ok"},
                ]},
            ],
        )
        assert generate_title(runner) == "标题"

    def test_empty_messages_returns_none(self):
        runner = _StubRunner(responses=[], messages=[])
        assert generate_title(runner) is None
        assert runner.client.calls == []

    def test_skips_chat_when_turn_already_running(self):
        runner = _StubRunner(responses=[_response("标题")])
        runner.is_running = lambda: True
        assert generate_title(runner) is None
        assert runner.client.calls == []

    def test_appends_after_assistant_without_merging(self):
        runner = _StubRunner(responses=[_response("标题")])
        generate_title(runner)
        msgs = runner.client.calls[0]["messages"]
        assert msgs[-1].role == "user"
