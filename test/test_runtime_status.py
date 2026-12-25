"""runtime_status 工具：只读报告、无服务端响应、无 provider 兜底。"""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from core.tools.runtime_status import RuntimeStatusTool


class _Session:
    def __init__(self, session_dir=None):
        self.session_id = "sess123"
        self.session_dir = session_dir
        self.metadata = {"created_at": "2026-12-05 10:00:00"}

    def get_usage(self):
        return {}

    def get_valid_messages(self):
        return [{"role": "user", "content": "hi"}]


class _Runner:
    def __init__(self, *, server_usage=None, session=None):
        self.role = "master"
        self.session = session or _Session()
        self.model = SimpleNamespace(
            max_context_tokens=10000, protocol="anthropic", name="m"
        )
        self._last_server_usage = server_usage
        self._turn_iterations = 12
        self.max_iterations = 200
        self._started_at = datetime.now() - timedelta(hours=1, minutes=12)
        self._usage = {
            "input_tokens": 12000,
            "output_tokens": 340,
            "api_calls": 42,
            "cache_read_tokens": 8000,
            "cache_creation_tokens": 0,
        }

    def get_usage(self):
        return copy.deepcopy(self._usage)


def _tool(runner):
    tool = RuntimeStatusTool()
    tool.set_runtime_provider(lambda: runner)
    return tool


def test_reports_last_request_and_turn():
    runner = _Runner(server_usage={
        "prompt_tokens": 1000, "output_tokens": 500, "total_tokens": 1500,
        "model": "m", "protocol": "anthropic",
        "captured_at": "2026-12-05 11:00:00",
    })
    result = _tool(runner).execute()
    assert result.is_error is False
    text = result.output
    assert "prompt 1,000 + output 500 = 1,500 / 10,000 (15.0%)" in text
    assert "remaining ~8,500" in text
    assert "Agent: master (session sess123)" in text
    assert "Model: m" in text
    assert "last response from" not in text
    assert "Iterations this turn: 12 / 200 used" in text
    assert "elapsed 1h12m" in text
    assert (
        "Usage main: input 12,000, output 340, cache read 8,000, api calls 42" in text
    )
    assert "Usage subagents" not in text


def test_anchor_fallback_when_no_server_usage():
    runner = _Runner()
    runner._last_usage_anchor = {"total": 1500, "output_tokens": 500, "model": "m"}
    text = _tool(runner).execute().output
    assert "prompt 1,000 + output 500 = 1,500" in text
    assert "no response yet" not in text


def test_model_switch_noted():
    """换模型后旧服务端值仍展示，但注明来自旧模型（开发设计 5.7）。"""
    runner = _Runner(server_usage={
        "prompt_tokens": 1000, "output_tokens": 500, "total_tokens": 1500,
        "model": "old-model", "protocol": "anthropic",
    })
    text = _tool(runner).execute().output
    assert "last response from old-model" in text


def test_no_response_yet_does_not_estimate():
    text = _tool(_Runner()).execute().output
    assert "Context (last request): no response yet" in text


def test_missing_provider_returns_error():
    result = RuntimeStatusTool().execute()
    assert result.is_error is True
    assert "runtime unavailable" in result.output


def test_usage_separates_self_and_subagents(tmp_path):
    """主会话回执只报自身用量；子代理用量单列，不再并入自身。"""
    exec_dir = tmp_path / "exec_1"
    exec_dir.mkdir()
    (exec_dir / "meta.json").write_text(json.dumps({
        "metadata": {
            "exec_id": "exec_1",
            "usage": {"input_tokens": 7, "output_tokens": 3, "api_calls": 1},
        },
    }), encoding="utf-8")
    runner = _Runner(session=_Session(session_dir=tmp_path))

    text = _tool(runner).execute().output

    assert "Usage main: input 12,000, output 340, cache read 8,000, api calls 42" in text
    assert "Usage subagents: input 7, output 3, cache read 0, api calls 1" in text
    assert "Usage total" not in text


def test_usage_compact_bucket_listed_separately():
    """压缩摘要用量从 main 桶拆出后单独一行，不漏报。"""
    runner = _Runner()
    runner._usage = {
        "input_tokens": 120,
        "output_tokens": 34,
        "api_calls": 5,
        "cache_read_tokens": 80,
        "cache_creation_tokens": 0,
        "kinds": {
            "main": {
                "input_tokens": 100, "output_tokens": 30, "api_calls": 4,
                "cache_read_tokens": 80, "cache_creation_tokens": 0,
            },
            "compact": {
                "input_tokens": 20, "output_tokens": 4, "api_calls": 1,
                "cache_read_tokens": 0, "cache_creation_tokens": 0,
            },
        },
    }

    text = _tool(runner).execute().output

    assert "Usage main: input 100, output 30, cache read 80, api calls 4" in text
    assert "Usage compact: input 20, output 4, cache read 0, api calls 1" in text
