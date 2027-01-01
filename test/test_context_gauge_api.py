"""上下文占用接口（/context）：口径、两条路径、缓存比与兜底。

沿用 web 路由测试约定：不用 TestClient（会与 asyncio.to_thread 死锁），
直接调用路由函数。
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core.config import (
    AgentConfig,
    Config,
    ImageConfig,
    ModelSpec,
    ProviderConfig,
    SystemConfig,
)
from core.usage import cache_hit_ratio as _cache_hit_ratio
from web import routes_chat


def _config(interface="anthropic", max_ctx=10000, extra_models=None):
    models = {"a": ModelSpec(name="Model A", max_context_tokens=max_ctx)}
    if extra_models:
        models.update(extra_models)
    return Config(
        providers={
            "p": ProviderConfig(
                protocol=interface,
                api_key="test",
                base_url="http://localhost",
                models=models,
            )
        },
        agents={"master": AgentConfig(model="p/a")},
        system=SystemConfig(),
        images=ImageConfig(),
    )


class _FakeSM:
    """SessionStore 最小替身：messages / metadata / get_usage。"""

    def __init__(self, messages, metadata=None, name="测试会话", session_dir=None):
        self.messages = messages
        self.metadata = metadata or {
            "created_at": "2026-11-12 10:00:00",
            "updated_at": "2026-11-13 15:00:00",
        }
        self.name = name
        self.session_dir = Path(session_dir or ".")

    def get_usage(self):
        return {
            "input_tokens": 100,
            "output_tokens": 20,
            "api_calls": 2,
            "cache_read_tokens": 300,
            "cache_creation_tokens": 50,
        }


class _FakeRunner:
    """master runner 最小替身（只暴露 /context 使用的方法）。"""

    def __init__(self, sm, messages, config, running=False):
        self.session = sm
        self.model = config.resolve_model("p/a")
        self.model_ref = "p/a"
        self._messages = messages
        self._running = running
        self.tool_schemas = [{
            "name": "x", "description": "tool x", "input_schema": {},
        }]
        self.usage = {
            "input_tokens": 10,
            "output_tokens": 5,
            "api_calls": 1,
            "cache_read_tokens": 90,
            "cache_creation_tokens": 0,
        }

    def build_projected_messages(self):
        return self._messages

    def _build_system_prompt(self):
        return ["system prompt"]

    def _count_messages_tokens(self, messages):
        return 1234

    def get_usage(self):
        return dict(self.usage)

    def is_running(self):
        return self._running


def _patch(monkeypatch, config, sm=None, runner=None):
    monkeypatch.setattr(routes_chat, "load_config", lambda: config)
    monkeypatch.setattr(routes_chat, "_get_session", lambda ws, sid: sm)
    monkeypatch.setattr(
        routes_chat, "registry", SimpleNamespace(get=lambda key: runner)
    )


def _call(workspace="ws-a", session="s1"):
    return asyncio.run(
        routes_chat.get_session_context(workspace, session, Path("."))
    )


class TestFallbackPath:
    """无 runner：从存盘消息估算。"""

    @staticmethod
    def _messages():
        return [
            {"role": "user", "content": "请帮我查一下这个文件的内容"},
            {"role": "assistant", "content": [{"type": "text", "text": "好的"}]},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t1", "content": "工具输出"}
                ],
            },
            # 压缩失效消息不计入
            {"role": "user", "content": "失效的历史", "_meta": {"valid": False}},
            # 仅 UI 展示的卡片不计入
            {"role": "assistant", "content": "文件卡片", "_meta": {"file_card": True}},
        ]

    def test_fallback_path_image_key_expands_session_relative(self, monkeypatch, tmp_path):
        """无 runner 时 path 图片块 key 展开为工作区相对路径，与锚点 inline_images 匹配。"""
        cfg = _config()
        cfg.images.history_mode = "full"
        session_dir = tmp_path / ".cili" / "sessions" / "s1"
        expanded = (session_dir / "attachments" / "a.png").relative_to(
            tmp_path).as_posix()
        sm = _FakeSM([
            {"role": "user", "content": [{
                "type": "tool_result", "tool_use_id": "tu1", "content": [{
                    "type": "image",
                    "source": {"type": "path", "path": "attachments/a.png",
                               "media_type": "image/png"},
                }],
            }]},
            {"role": "assistant", "content": "ok"},
        ], session_dir=session_dir)
        sm.get_context_state = lambda: {"epoch": 0}
        sm.get_server_usage = lambda: {
            "version": 1, "epoch": 0, "total": 5000, "fingerprint": "fp",
            "inline_images": [{"key": expanded, "turn_id": ""}],
        }
        _patch(monkeypatch, cfg, sm=sm, runner=None)
        monkeypatch.setattr(routes_chat, "get_workspace_cwd", lambda *_: str(tmp_path))

        data = _call()

        assert data["used_tokens"] == 5000

    def test_report_fields(self, monkeypatch):
        cfg = _config()
        sm = _FakeSM(self._messages())
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        assert data["estimated"] is True
        assert data["running"] is False
        assert data["model"]["ref"] == "p/a"
        assert data["model"]["name"] == "Model A"
        assert data["model"]["protocol"] == "anthropic"
        assert data["max_context_tokens"] == 10000
        # M=10000，ModelSpec max_output 默认 128k → R_out=min(128k,20k,2500)=2500，
        # W_eff=7500，compact_line=7500-min(13k,600)=6900
        assert data["output_reserve_tokens"] == 2500
        assert data["compact_threshold_tokens"] == 6900
        assert data["warn_threshold_tokens"] == 5625
        assert data["blocking_threshold_tokens"] == 7350
        assert data["soft_context_tokens"] == 6900
        assert data["hard_context_tokens"] == 10000
        assert data["context_tokens"] > 0
        assert data["ratio"] == round(data["context_tokens"] / 10000, 4)
        assert data["remaining_tokens"] == max(0, 10000 - data["context_tokens"])
        assert data["body_size"] > 0
        # 有效消息 3 条（失效 + 文件卡片被过滤）；纯文本 user 仅 1 条
        assert data["session"]["message_count"] == 3
        assert data["session"]["main_message_count"] == 3
        assert data["session"]["subagent_message_count"] == 0
        assert data["session"]["user_turn_count"] == 1
        assert data["session"]["created_at"] == "2026-11-12 10:00:00"
        # Anthropic 语义：300 / (100 + 300 + 50)
        assert data["usage"]["cache_hit_ratio"] == round(300 / 450, 4)
        # 没有 runner 也没有快照时，明细不可用
        assert data["overhead_estimated"] is False
        assert data["total_context_tokens"] is None

    def test_context_overhead_snapshot_used_without_runner(self, monkeypatch):
        """重启后使用上一回合落盘的 overhead 快照。"""
        cfg = _config()
        sm = _FakeSM(
            self._messages(),
            metadata={
                "created_at": "",
                "updated_at": "",
                "context_overhead": {
                    "system_prompt_tokens": 100,
                    "tool_schema_tokens": 50,
                    "overhead_tokens": 150,
                },
            },
        )
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        assert data["system_prompt_tokens"] == 100
        assert data["tool_schema_tokens"] == 50
        assert data["overhead_tokens"] == 150
        assert data["overhead_estimated"] is True
        assert data["total_context_tokens"] == data["context_tokens"] + 150
        assert data["total_ratio"] == round(data["total_context_tokens"] / 10000, 4)
        assert data["ratio"] == data["total_ratio"]
        assert data["remaining_tokens"] == max(
            0, 10000 - data["total_context_tokens"]
        )

    def test_stale_model_ref_uses_resolved_window(self, monkeypatch):
        """会话存的历史 model_ref 失效时，按实际回退模型窗口算主百分比。"""
        cfg = _config()
        sm = _FakeSM(
            [{"role": "user", "content": "hi"}],
            metadata={
                "model_ref": "p/missing",
                "created_at": "",
                "updated_at": "",
                "last_server_usage": {
                    "prompt_tokens": 8000,
                    "output_tokens": 500,
                    "total_tokens": 8500,
                    "captured_at": "2026-12-05 10:00:00",
                },
            },
        )
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        assert data["max_context_tokens"] == 10000  # 回退 master 默认
        # 主百分比按锚点/估算口径（消息只有 hi）；last_request 仅展示自身占比
        assert data["last_request"]["ratio"] == 0.85
        assert data["ratio"] == round(data["used_tokens"] / 10000, 4)
        assert data["remaining_tokens"] == 10000 - data["used_tokens"]

    def test_subagent_message_count_aggregated(self, monkeypatch, tmp_path):
        """会话消息数 = 主会话投影条数 + 各 exec meta 的 stats.message_count。"""
        exec_dir = tmp_path / "exec_1"
        exec_dir.mkdir()
        (exec_dir / "meta.json").write_text(
            '{"metadata": {"exec_id": "exec_1", "stats": {"message_count": 4}}}',
            encoding="utf-8",
        )
        cfg = _config()
        sm = _FakeSM([{"role": "user", "content": "hi"}], session_dir=tmp_path)
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        assert data["session"]["main_message_count"] == 1
        assert data["session"]["subagent_message_count"] == 4
        assert data["session"]["message_count"] == 5

    def test_model_override_changes_window(self, monkeypatch):
        cfg = _config(extra_models={"b": ModelSpec(name="Model B", max_context_tokens=200000)})
        sm = _FakeSM(
            self._messages(),
            metadata={
                "model_ref": "p/b",
                "created_at": "",
                "updated_at": "",
            },
        )
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        assert data["model"]["ref"] == "p/b"
        assert data["max_context_tokens"] == 200000
        # R_out=20000 → W_eff=180000，compact_line=180000-13000=167000
        assert data["compact_threshold_tokens"] == 167000

    def test_no_model_config_still_200(self, monkeypatch):
        cfg = Config()
        sm = _FakeSM(self._messages())
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        assert data["max_context_tokens"] == 0
        assert data["ratio"] == 0.0
        assert data["model"]["ref"] == ""

    def test_missing_session_404(self, monkeypatch):
        _patch(monkeypatch, _config(), sm=None, runner=None)

        with pytest.raises(HTTPException) as exc_info:
            _call()
        assert exc_info.value.status_code == 404


class TestRunnerPath:
    """有 runner：复用请求投影，且不读盘。"""

    def test_runner_fields_and_no_disk_read(self, monkeypatch):
        cfg = _config()
        sm = _FakeSM([{"role": "user", "content": "hi"}])
        runner = _FakeRunner(sm, [{"role": "user", "content": "hi"}], cfg, running=True)

        monkeypatch.setattr(routes_chat, "load_config", lambda: cfg)
        monkeypatch.setattr(
            routes_chat,
            "_get_session",
            lambda ws, sid: (_ for _ in ()).throw(AssertionError("不应读盘")),
        )
        monkeypatch.setattr(
            routes_chat, "registry", SimpleNamespace(get=lambda key: runner)
        )

        data = _call()

        assert data["estimated"] is False
        assert data["running"] is True
        assert data["context_tokens"] == 1234
        assert data["ratio"] == data["total_ratio"]
        assert data["ratio"] == round(data["total_context_tokens"] / 10000, 4)
        assert data["max_context_tokens"] == 10000
        assert data["system_prompt_tokens"] > 0
        assert data["tool_schema_tokens"] > 0
        assert data["overhead_estimated"] is True
        assert data["total_context_tokens"] == (
            1234 + data["system_prompt_tokens"] + data["tool_schema_tokens"]
        )
        assert data["total_ratio"] == round(data["total_context_tokens"] / 10000, 4)
        assert data["usage"]["api_calls"] == 1
        assert data["session"]["message_count"] == 1
        assert data["session"]["user_turn_count"] == 1
        assert data["last_request"] is None
        assert data["stale"] is False
        assert data["usage"]["main"]["api_calls"] == 1
        assert data["usage"]["subagent"]["api_calls"] == 0

    def test_last_request_kept_for_display(self, monkeypatch):
        """last_request 保留展示；主百分比/剩余按统一预算口径（不覆盖）。"""
        cfg = _config()
        sm = _FakeSM([{"role": "user", "content": "hi"}])
        runner = _FakeRunner(sm, [{"role": "user", "content": "hi"}], cfg)
        runner._last_server_usage = {
            "prompt_tokens": 8000, "output_tokens": 500, "total_tokens": 8500,
            "model": "Model A", "protocol": "anthropic",
            "captured_at": "2026-12-05 10:00:00",
        }
        _patch(monkeypatch, cfg, sm=sm, runner=runner)

        data = _call()

        assert data["last_request"]["total_tokens"] == 8500
        assert data["last_request"]["ratio"] == 0.85
        assert data["ratio"] == round(data["used_tokens"] / 10000, 4)
        assert data["ratio"] != 0.85
        assert data["remaining_tokens"] == 10000 - data["used_tokens"]
        assert data["context_tokens"] == 1234  # 投影明细仍保留


class TestCacheHitRatio:
    def test_anthropic_semantics(self):
        usage = {"input_tokens": 100, "cache_read_tokens": 300, "cache_creation_tokens": 100}
        assert _cache_hit_ratio(usage, "anthropic") == 0.6

    def test_openai_semantics(self):
        # OpenAI: input_tokens 即 prompt_tokens（缓存已含其中）
        usage = {"input_tokens": 1000, "cache_read_tokens": 250}
        assert _cache_hit_ratio(usage, "openai") == 0.25

    def test_empty_usage(self):
        assert _cache_hit_ratio({}, "anthropic") == 0.0
        assert _cache_hit_ratio({"input_tokens": 0}, "openai") == 0.0


class TestUnifiedContextBudget:
    """两条路径统一预算口径：锚点计量 + 阈值线。"""

    def test_fallback_uses_context_usage_anchor(self, monkeypatch):
        from core.compression import count_messages_tokens

        cfg = _config()
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok", "_meta": {"context_usage": {
                "version": 1, "epoch": 0, "total": 6000, "fingerprint": "fp",
            }}},
            {"role": "user", "content": "补充内容" * 20},
        ]
        sm = _FakeSM(messages, metadata={"created_at": "", "updated_at": ""})
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        delta = count_messages_tokens(messages[2:])
        assert data["used_tokens"] == 6000 + delta
        assert data["ratio"] == round((6000 + delta) / 10000, 4)
        assert data["remaining_tokens"] == 10000 - (6000 + delta)
        assert data["compact_threshold_tokens"] == 6900

    def test_fallback_uses_state_server_usage_anchor(self, monkeypatch):
        """新格式：无 runner 时用 state.context.usage 锚点（total 字段）。"""
        from core.compression import count_messages_tokens

        cfg = _config()
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "补充内容" * 20},
        ]

        class _StateSM(_FakeSM):
            def get_server_usage(self):
                return {
                    "version": 1, "epoch": 0, "total": 6000,
                    "prompt_tokens": 5000, "output_tokens": 1000,
                    "fingerprint": "fp",
                }

            def get_context_state(self):
                return {"epoch": 0, "invalidated_ids": []}

        sm = _StateSM(messages, metadata={"created_at": "", "updated_at": ""})
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        delta = count_messages_tokens(messages[2:])
        assert data["used_tokens"] == 6000 + delta
        assert data["ratio"] == round((6000 + delta) / 10000, 4)
        assert data["last_request"]["total_tokens"] == 6000

    def test_fallback_epoch_from_state_invalidates_usage(self, monkeypatch):
        """state.context.epoch 与 usage.epoch 不一致时退回估算。"""
        from core.compression import count_messages_tokens

        cfg = _config()
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok"},
        ]

        class _StateSM(_FakeSM):
            def get_server_usage(self):
                return {
                    "version": 1, "epoch": 0, "total": 6000, "fingerprint": "fp",
                }

            def get_context_state(self):
                return {"epoch": 1, "invalidated_ids": []}

        sm = _StateSM(messages, metadata={"created_at": "", "updated_at": ""})
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        assert data["used_tokens"] == count_messages_tokens(messages)

    def test_fallback_overhead_from_baseline_record(self, monkeypatch, tmp_path):
        """无 runner 时 overhead 从 baseline.jsonl 最后有效记录重算。"""
        from core.session import baseline

        rec = baseline.make_record({
            "system": ["S" * 40],
            "tools": [{"name": "x", "description": "tool x", "input_schema": {}}],
            "user_blocks": [],
        }, {})
        baseline.append_record(tmp_path / "baseline.jsonl", rec)
        expected = baseline.overhead_breakdown(rec["state"])
        cfg = _config()
        sm = _FakeSM([{"role": "user", "content": "hi"}], session_dir=tmp_path)
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        assert data["system_prompt_tokens"] == expected["system_prompt_tokens"]
        assert data["tool_schema_tokens"] == expected["tool_schema_tokens"]
        assert data["overhead_tokens"] == expected["overhead_tokens"]
        assert data["baseline_id"] == rec["id"]
        assert data["overhead_estimated"] is True
        assert data["total_context_tokens"] == (
            data["context_tokens"] + expected["overhead_tokens"]
        )

    def test_epoch_mismatch_falls_back_to_estimate(self, monkeypatch):
        from core.compression import count_messages_tokens

        cfg = _config()
        messages = [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok", "_meta": {"context_usage": {
                "version": 1, "epoch": 0, "total": 6000, "fingerprint": "fp",
            }}},
        ]
        sm = _FakeSM(messages, metadata={
            "created_at": "", "updated_at": "", "context_usage_epoch": 1,
        })
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        assert data["used_tokens"] == count_messages_tokens(messages)

    def test_runner_path_uses_executor_budget(self, monkeypatch):
        from core.context_budget import compute_budget

        cfg = _config()
        message = [{"role": "user", "content": "hi"}]
        sm = _FakeSM(message)
        runner = _FakeRunner(sm, message, cfg)
        runner.context_budget = lambda messages, record=None: compute_budget(
            6000, 10000, 128000, source="usage",
        )
        _patch(monkeypatch, cfg, sm=sm, runner=runner)

        data = _call()

        assert data["used_tokens"] == 6000
        assert data["ratio"] == 0.6
        assert data["remaining_tokens"] == 4000
        assert data["warn_threshold_tokens"] == 5625
        assert data["compact_threshold_tokens"] == 6900
        assert data["blocking_threshold_tokens"] == 7350
        assert data["output_reserve_tokens"] == 2500

    def test_small_window_thresholds_positive_and_ordered(self, monkeypatch):
        cfg = _config(max_ctx=16000)
        sm = _FakeSM([{"role": "user", "content": "hi"}])
        _patch(monkeypatch, cfg, sm=sm, runner=None)

        data = _call()

        # M=16k, max_output=128k → R_out=min(128k,20k,4k)=4k
        assert data["output_reserve_tokens"] == 4000
        assert 0 < data["warn_threshold_tokens"] < data["compact_threshold_tokens"] \
            < data["blocking_threshold_tokens"] < data["max_context_tokens"]
        assert data["thresholds"]["compact_threshold_tokens"] == data["compact_threshold_tokens"]
