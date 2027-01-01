"""上下文预算：usage 锚点计量、阈值线、警告生命周期与 /context 一致口径。"""

from __future__ import annotations

from unittest.mock import patch

from core.compression import count_messages_tokens
from core.context_budget import (
    IMAGE_REFERENCE_SAVING_TOKENS,
    compute_budget,
    find_usage_anchor,
    measure_context,
)
from core.session.session import SessionStore


class TestComputeBudget:
    def test_large_window_buffers(self):
        # M=200k, max_output=128k → R_out=20k, W_eff=180k
        b = compute_budget(0, 200_000, 128_000)
        assert b.output_reserve == 20_000
        assert b.effective_window == 180_000
        assert b.l1_line == 130_000
        assert b.l1_target == 121_000
        assert b.warn_line == 147_000
        assert b.compact_line == 167_000
        assert b.block_line == 177_000

    def test_small_window_clamps_buffers_and_keeps_order(self):
        # M=32k, max_output=128k → R_out=8k, W_eff=24k
        b = compute_budget(0, 32_000, 128_000)
        assert b.output_reserve == 8_000
        assert b.effective_window == 24_000
        # 0.30/0.25/0.08/0.02 钳制
        assert b.l1_line == 24_000 - 7_200
        assert b.warn_line == 24_000 - 6_000
        assert b.compact_line == 24_000 - 1_920
        assert b.block_line == 24_000 - 480
        assert b.l1_line < b.warn_line < b.compact_line < b.block_line < 24_000
        assert 0 < b.l1_target < b.l1_line

    def test_tiny_window_reserve_capped_at_quarter(self):
        # M=16k, max_output=128k → R_out=min(128k,20k,4k)=4k，阈值恒正且有序
        b = compute_budget(0, 16_000, 128_000)
        assert b.output_reserve == 4_000
        assert b.effective_window == 12_000
        assert 0 < b.l1_line < b.warn_line < b.compact_line < b.block_line

    def test_small_max_output_lowers_reserve(self):
        b = compute_budget(0, 100_000, 4_096)
        assert b.output_reserve == 4_096
        assert b.effective_window == 100_000 - 4_096

    def test_missing_window_returns_zero_lines(self):
        b = compute_budget(123, 0, 128_000)
        assert b.max_tokens == 0
        assert b.ratio == 0.0
        assert b.remaining == 0
        assert b.compact_line == 0

    def test_remaining_clamped_at_zero(self):
        b = compute_budget(120, 100, 0)
        assert b.remaining == 0


class TestMeasureContext:
    @staticmethod
    def _assistant_usage(usage):
        return {"role": "assistant", "content": "ok", "_meta": {"context_usage": usage}}

    def test_anchor_plus_delta(self):
        raw = [
            {"role": "user", "content": "q"},
            self._assistant_usage({"total": 5000, "epoch": 0, "fingerprint": "fp"}),
            {"role": "user", "content": "new message"},
        ]
        projected = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "new message"},
        ]
        used, source = measure_context(
            projected, raw_messages=raw, fingerprint="fp", epoch=0, overhead=999,
        )
        assert source == "usage"
        assert used == 5000 + count_messages_tokens(projected[2:])

    def test_server_usage_anchor_message_id_positions_delta(self):
        """新格式锚点带消息 id：后续无 usage 的 assistant 不影响增量起点。"""
        raw = [
            {"role": "user", "content": "q", "_meta": {"id": "m1"}},
            {"role": "assistant", "content": "a1", "_meta": {"id": "m2"}},
            {"role": "assistant", "content": "a2", "_meta": {"id": "m3"}},
            {"role": "user", "content": "new", "_meta": {"id": "m4"}},
        ]
        projected = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a1"},
            {"role": "assistant", "content": "a2"},
            {"role": "user", "content": "new"},
        ]
        usage = {
            "total": 5000, "epoch": 0, "fingerprint": "fp",
            "anchor_message_id": "m2",
        }
        used, source = measure_context(
            projected, raw_messages=raw, server_usage=usage,
            fingerprint="fp", epoch=0,
        )
        assert source == "usage"
        assert used == 5000 + count_messages_tokens(projected[2:])

    def test_server_usage_anchor_message_id_missing_falls_back_estimate(self):
        """锚点消息已被 revert/压缩移除时不再拿其它 assistant 位置硬套 usage。"""
        raw = [
            {"role": "user", "content": "q", "_meta": {"id": "m1"}},
            {"role": "assistant", "content": "a1", "_meta": {"id": "m2"}},
        ]
        projected = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a1"},
        ]
        usage = {
            "total": 5000, "epoch": 0, "fingerprint": "fp",
            "anchor_message_id": "gone",
        }
        used, source = measure_context(
            projected, raw_messages=raw, server_usage=usage,
            fingerprint="fp", epoch=0,
        )
        assert source == "estimate"
        assert used == count_messages_tokens(projected)

    def test_fallback_when_fingerprint_or_epoch_mismatch(self):
        raw = [
            self._assistant_usage({"total": 5000, "epoch": 0, "fingerprint": "fp"}),
            {"role": "user", "content": "x"},
        ]
        projected = [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "x"}]
        for fingerprint, epoch in (("other", 0), ("fp", 1), (None, 5)):
            used, source = measure_context(
                projected, raw_messages=raw,
                fingerprint=fingerprint if fingerprint != "other" else "other",
                epoch=epoch, overhead=42,
            )
            assert source == "estimate"
            assert used == count_messages_tokens(projected) + 42

    def test_relaxed_anchor_when_only_prefix_changed(self):
        """工具集/系统前缀变化导致指纹失配时，同端点锚点按 overhead 差额修正。"""
        raw = [
            self._assistant_usage({
                "total": 100_000, "epoch": 0, "fingerprint": "old-fp",
                "model": "dgx", "base_url": "http://gw/llm/", "overhead_tokens": 20_000,
            }),
            {"role": "user", "content": "x"},
        ]
        projected = [
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "x"},
        ]
        used, source = measure_context(
            projected, raw_messages=raw, fingerprint="new-fp", epoch=0,
            overhead=21_000, model="dgx", base_url="http://gw/llm",
        )
        assert source == "usage"
        assert used == 100_000 - 20_000 + 21_000 + count_messages_tokens(projected[1:])

    def test_relaxed_anchor_requires_same_endpoint(self):
        """换模型/端点，或旧锚点没记端点信息时，不采用松弛锚点。"""
        raw = [
            self._assistant_usage({
                "total": 100_000, "epoch": 0, "fingerprint": "old-fp",
                "model": "dgx", "base_url": "http://gw/llm", "overhead_tokens": 20_000,
            }),
        ]
        projected = [{"role": "assistant", "content": "ok"}]
        for model, base_url in (
            ("other", "http://gw/llm"),
            ("dgx", "http://other/llm"),
            ("", ""),
        ):
            used, source = measure_context(
                projected, raw_messages=raw, fingerprint="new-fp", epoch=0,
                overhead=21_000, model=model, base_url=base_url,
            )
            assert source == "estimate"
            assert used == count_messages_tokens(projected) + 21_000
        # 旧锚点缺 model/base_url 字段：不松弛
        legacy = [self._assistant_usage({"total": 100_000, "epoch": 0, "fingerprint": "old-fp"})]
        _, source = measure_context(
            projected, raw_messages=legacy, fingerprint="new-fp", epoch=0,
            overhead=21_000, model="dgx", base_url="http://gw/llm",
        )
        assert source == "estimate"

    def test_most_recent_eligible_anchor_selected(self):
        """取最新的可用锚点：更新的松弛锚点优于更早的指纹一致锚点。"""
        anchor = {
            "epoch": 0, "model": "dgx", "base_url": "http://gw/llm",
            "overhead_tokens": 20_000,
        }
        raw = [
            self._assistant_usage({**anchor, "total": 10_000, "fingerprint": "fp"}),
            self._assistant_usage({**anchor, "total": 30_000, "fingerprint": "old-fp"}),
        ]
        projected = [
            {"role": "assistant", "content": "ok"},
            {"role": "assistant", "content": "ok"},
        ]
        used, source = measure_context(
            projected, raw_messages=raw, fingerprint="fp", epoch=0,
            overhead=20_000, model="dgx", base_url="http://gw/llm",
        )
        assert source == "usage"
        assert used == 30_000

    def test_fallback_when_messages_shorter_than_anchor(self):
        raw = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "ok", "_meta": {"context_usage": {
                "total": 5000, "epoch": 0, "fingerprint": "fp",
            }}},
        ]
        used, source = measure_context(
            raw[:1], raw_messages=raw, fingerprint="fp", epoch=0, overhead=10,
        )
        assert source == "estimate"
        assert used == count_messages_tokens(raw[:1]) + 10

    def test_last_valid_anchor_selected(self):
        msgs = [
            {"role": "assistant", "content": "a0", "_meta": {"context_usage": {
                "total": 100, "epoch": 0, "fingerprint": "fp",
            }}},
            {"role": "assistant", "content": "a1", "_meta": {"context_usage": {
                "total": 200, "epoch": 0, "fingerprint": "fp",
            }}},
            {"role": "assistant", "content": "synthetic", "_meta": {"error_notice": True}},
        ]
        anchor = find_usage_anchor(msgs, fingerprint="fp", epoch=0)
        assert anchor is not None
        assert anchor[0] == 1
        assert anchor[1]["total"] == 200

    def test_fingerprint_exception_forces_estimate(self, runner):
        """指纹算不出来时必须退回全量估算，不能把 None 当跳过校验接受旧锚点。"""
        record = runner.ensure_baseline_record()
        fp = runner.runner._prefix_fingerprint(
            record["state"]["system"], record, record["state"]["tools"],
        )
        runner.add_message("user", "旧消息")
        runner.add_message("assistant", "答复", meta={"context_usage": {
            "version": 1, "epoch": 0, "total": 1000, "fingerprint": fp,
        }})
        messages = runner.build_projected_messages()
        expected = (
            count_messages_tokens(messages)
            + runner.runner._prompt_overhead_tokens(record)
        )
        with patch.object(
            runner.runner, "_prefix_fingerprint", side_effect=RuntimeError("boom"),
        ):
            assert runner.runner._measure_fingerprint(record) == ""
            assert runner.runner._measure_context(messages, record) == expected

    def test_inline_image_projection_deducts_fixed_tokens(self):
        usage = {
            "total": 5000, "epoch": 0, "fingerprint": "fp",
            "inline_images": [
                {"key": "a.png", "turn_id": "t1"},
                {"key": "b.png", "turn_id": "t1"},
            ],
        }
        raw = [self._assistant_usage(usage)]
        projected = [{"role": "assistant", "content": "ok"}]
        used, _ = measure_context(
            projected, raw_messages=raw, fingerprint="fp", epoch=0,
            demoted_paths={"a.png"}, image_mode="full",
        )
        assert used == 5000 - IMAGE_REFERENCE_SAVING_TOKENS
        # current_turn 模式下旧回合图片也算变引用
        used2, _ = measure_context(
            projected, raw_messages=raw, fingerprint="fp", epoch=0,
            image_mode="current_turn", current_turn_id="t2",
        )
        assert used2 == 5000 - 2 * IMAGE_REFERENCE_SAVING_TOKENS
        # force_reference 全部计为引用
        used3, _ = measure_context(
            projected, raw_messages=raw, fingerprint="fp", epoch=0,
            image_mode="full", force_reference=True,
        )
        assert used3 == 5000 - 2 * IMAGE_REFERENCE_SAVING_TOKENS
        # 给出当前仍内联的 key 集合：差集即被引用（覆盖请求级预算退役等）
        used4, _ = measure_context(
            projected, raw_messages=raw, fingerprint="fp", epoch=0,
            inline_keys={"a.png"},
        )
        assert used4 == 5000 - IMAGE_REFERENCE_SAVING_TOKENS


class TestCaptureUsage:
    def test_capture_writes_state_context_usage(self, runner):
        from core.llm.types import LLMResponse, TextBlock, UsageData
        from core.session.session_format import read_state
        from core.session_runner_runtime.loop import _response_message_meta

        record = runner.ensure_baseline_record()
        response = LLMResponse(
            content=[TextBlock(text="ok")],
            usage=UsageData(
                input_tokens=100, cache_read_tokens=20,
                cache_write_tokens=5, output_tokens=10,
            ),
            model="dgx",
        )
        runner.runner._capture_request_prefix(
            record["state"]["system"], response, record=record,
            tools=record["state"]["tools"],
            inline_images=[{"key": "a.png", "turn_id": "t1"}],
        )
        cu = runner.session.get_server_usage()
        assert cu["total"] == 135
        assert cu["prompt_tokens"] == 125
        assert cu["output_tokens"] == 10
        assert cu["epoch"] == 0
        assert cu["fingerprint"] == runner.runner._measure_fingerprint(record)
        assert cu["inline_images"] == [{"key": "a.png", "turn_id": "t1"}]
        # 新格式不写 response.context_usage / assistant 消息 meta
        assert response.context_usage is None
        assert "context_usage" not in response.message_meta()
        meta = _response_message_meta(response)
        assert "context_usage" not in meta
        assert meta["_usage_anchor_pending"] is True
        runner.add_message("assistant", "ok", meta=meta)
        anchor_id = runner.session.messages[-1]["_meta"]["id"]
        assert runner.session.get_server_usage()["anchor_message_id"] == anchor_id
        assert runner.runner.ctx.last_server_usage is None

        runner.session.save(force=True)
        state, issues = read_state(runner.session.session_dir)
        assert issues == []
        assert state["context"]["usage"]["total"] == 135
        assert state["context"]["usage"]["captured_at"]
        assert state["context"]["usage"]["anchor_message_id"] == anchor_id

    def test_capture_skips_zero_usage_and_stopped(self, runner):
        from core.llm.types import LLMResponse, TextBlock, UsageData

        record = runner.ensure_baseline_record()
        good = LLMResponse(
            content=[TextBlock(text="ok")],
            usage=UsageData(input_tokens=100, output_tokens=10),
            model="dgx",
        )
        runner.runner._capture_request_prefix(
            record["state"]["system"], good, record=record,
            tools=record["state"]["tools"],
        )
        first = runner.session.get_server_usage()
        assert first["total"] == 110

        empty = LLMResponse(content=[TextBlock(text="")], usage=UsageData(), model="dgx")
        runner.runner._capture_request_prefix(
            record["state"]["system"], empty, record=record,
            tools=record["state"]["tools"],
        )
        assert empty.context_usage is None
        assert "context_usage" not in empty.message_meta()
        assert runner.session.get_server_usage() == first

        stopped = LLMResponse(
            content=[TextBlock(text="cut")],
            usage=UsageData(input_tokens=100, output_tokens=5),
            stop_reason="stopped", model="dgx",
        )
        runner.runner._capture_request_prefix(
            record["state"]["system"], stopped, record=record,
            tools=record["state"]["tools"],
        )
        assert stopped.context_usage is None
        assert runner.session.get_server_usage() == first


class TestInlineImageEntries:
    def test_collects_top_level_and_tool_result_images(self):
        from core.media.image_view import collect_inline_image_entries

        messages = [
            {"role": "user", "content": [
                {"type": "image", "source": {"data": "x"},
                 "_meta": {"path": "a.png", "turn_id": "t1"}},
                {"type": "text", "text": "hi"},
            ]},
            {"role": "user", "content": [{
                "type": "tool_result",
                "_meta": {"turn_id": "t2", "image_refs": [{"path": "b.png"}]},
                "content": [
                    {"type": "image", "source": {"data": "y"}},
                    {"type": "text", "text": "out"},
                ],
            }]},
        ]
        assert collect_inline_image_entries(messages) == [
            {"key": "a.png", "turn_id": "t1"},
            {"key": "b.png", "turn_id": "t2"},
        ]


class TestWarningLifecycle:
    def test_clear_warning_message_and_pending_event(self, runner):
        from core.session_runner_runtime.events import (
            add_system_event,
            clear_context_warnings,
            has_context_warning,
        )

        runner.add_message("user", "hi")
        add_system_event(runner, "[context] warn1", {"context_warning": True})
        assert has_context_warning(runner)
        runner.add_message("assistant", "ok")
        add_system_event(runner, "[context] warn2", {"context_warning": True})
        pending = runner.session.metadata.get("pending_system_events") or []
        assert any((e.get("meta") or {}).get("context_warning") for e in pending)

        assert clear_context_warnings(runner) >= 2
        assert not has_context_warning(runner)
        pending = runner.session.metadata.get("pending_system_events") or []
        assert not any((e.get("meta") or {}).get("context_warning") for e in pending)
        warnings = [
            m for m in runner.messages
            if (m.get("_meta") or {}).get("context_warning")
        ]
        assert warnings and all(
            m["_meta"].get("valid") is False for m in warnings
        )

    def test_state_usage_epoch_mismatch_falls_back_to_estimate(self, runner):
        from core.compression import count_messages_tokens

        runner.add_message("user", "旧消息")
        runner.add_message("assistant", "答复")
        messages = runner.build_projected_messages()
        record = runner.ensure_baseline_record()
        fp = runner.runner._measure_fingerprint(record)
        runner.session.set_server_usage({
            "version": 1, "epoch": 0, "total": 5000, "fingerprint": fp,
        })
        delta = count_messages_tokens(
            messages[runner.runner._prefix_fingerprint is not None and
                     max(i for i, m in enumerate(messages) if m.get("role") == "assistant") + 1:]
        )
        assert runner.runner._measure_context(messages, record) == 5000 + delta

        # 压缩后 epoch +1：旧 usage 锚点因 epoch 不符失效，退回全量估算
        runner.session.set_context_epoch(1)
        expected = (
            count_messages_tokens(messages)
            + runner.runner._prompt_overhead_tokens(record)
        )
        assert runner.runner._measure_context(messages, record) == expected

    def test_compaction_bumps_epoch_records_warning_invalidated(self, runner):
        from core.session.session_format import read_state
        from core.session_runner_runtime.executor import TurnExecutor

        runner.add_message("user", "旧问题" * 20)
        runner.add_message("assistant", "旧回答" * 20)
        runner.add_message("user", "[context] warn", meta={"context_warning": True})
        runner.add_message("user", "tail")
        runner.session.set_server_usage({
            "version": 1, "epoch": 0, "total": 999, "fingerprint": "old",
        })
        warn_id = runner.messages[2]["_meta"]["id"]
        tail_id = runner.messages[3]["_meta"]["id"]
        sdir = runner.session.session_dir
        from core.session.session import MESSAGES_FILE, load_history_messages, read_jsonl
        from core.session.session_format import read_checkpoints

        assert read_jsonl(sdir / MESSAGES_FILE) == []

        with patch.object(TurnExecutor, "_prompt_overhead_tokens", lambda self, record=None: 0), \
             patch.object(runner.executor, "_summarize_messages", return_value="摘要"):
            before, after = runner.executor._perform_full_compact(
                keep_user_messages=2, keep_tokens=0,
            )

        assert after < before
        # 新格式：内存视图 = 摘要 + kept；警告消息留在 kept 列表但被阶段失效
        assert runner.messages[0]["_meta"]["summary"] is True
        assert runner.messages[0]["content"].startswith("[Previous conversation summary]")
        assert runner.messages[-1]["content"] == "tail"
        warning_msgs = [
            m for m in runner.messages
            if (m.get("_meta") or {}).get("context_warning")
        ]
        assert warning_msgs and all(
            m["_meta"].get("valid") is False for m in warning_msgs
        )
        ctx = runner.session.get_context_state()
        assert ctx["epoch"] == 1
        assert warn_id in ctx["invalidated_ids"]
        # 旧 usage 锚点保留但 epoch 已过期；消息行不再写 context_usage
        assert runner.session.get_server_usage()["epoch"] == 0
        assert all(
            "context_usage" not in ((m.get("_meta") or {}))
            for m in runner.messages
        )
        state, issues = read_state(runner.session.session_dir)
        assert issues == []
        assert state["context"]["epoch"] == 1
        assert warn_id in state["context"]["invalidated_ids"]
        # 磁盘：旧行保留，摘要行追加在文件末尾（新 seq）
        after_lines = read_jsonl(sdir / MESSAGES_FILE)
        assert len(after_lines) == 5
        assert [row["content"] for row in after_lines[:4]] == [
            "旧问题" * 20, "旧回答" * 20, "[context] warn", "tail",
        ]
        assert after_lines[2]["id"] == warn_id
        assert after_lines[3]["id"] == tail_id
        assert [row["seq"] for row in after_lines] == [0, 1, 2, 3, 4]
        assert after_lines[4]["role"] == "user"
        summary_id = after_lines[4]["id"]
        assert after_lines[4]["meta"]["summary"] is True
        assert after_lines[4]["content"].startswith("[Previous conversation summary]")
        # UI 历史保留压缩前全部原始消息，摘要行不进 UI
        hist = load_history_messages(sdir)
        assert [m["content"] for m in hist] == [
            "旧问题" * 20, "旧回答" * 20, "[context] warn", "tail",
        ]
        # checkpoint 记录 summary_id / kept_ids / compaction
        cps = read_checkpoints(sdir)
        assert len(cps) == 1
        cp = cps[0]
        assert cp["reason"] == "compaction"
        assert cp["summary_id"] == summary_id
        assert cp["kept_ids"] == [warn_id, tail_id]
        assert cp["compaction"]["before_tokens"] == before
        assert cp["compaction"]["after_tokens"] == after
        assert cp["compaction"]["reason"] == "threshold"
        loaded = SessionStore.load_session(
            runner.session.session_id, runner.session.sessions_dir
        )
        assert loaded is not None
        contents = [m.get("content") for m in loaded.messages]
        assert contents[0].startswith("[Previous conversation summary]")
        assert contents[-1] == "tail"
        assert "[context] warn" not in contents
        # 有效投影视图与重载视图一致（失效的警告消息仍在内存但被过滤）
        projected = [m.get("content") for m in runner.build_projected_messages()]
        assert contents == projected
