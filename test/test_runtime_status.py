"""runtime_status 工具：只读报告、无服务端响应、无 provider 兜底。"""

from __future__ import annotations

import copy
from datetime import datetime, timedelta
from types import SimpleNamespace

from core.tools.runtime_status import RuntimeStatusTool


class _Session:
    def __init__(self):
        self.session_dir = None
        self.metadata = {"created_at": "2026-12-05 10:00:00"}

    def get_usage(self):
        return {}

    def get_valid_messages(self):
        return [{"role": "user", "content": "hi"}]


class _Runner:
    def __init__(self, *, server_usage=None):
        self.session = _Session()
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
    assert "Turn: 12 / 200 used" in text
    assert "elapsed 1h12m" in text
    assert "api calls 42" in text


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
