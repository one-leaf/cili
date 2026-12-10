"""llm_retry 提供者：413 判定、去图降级、用量结算、错误文案。

原实现是 TurnExecutor 两条 LLM 路径里各写一遍的重复块（P2 第 1 步）。
这里只测搬出来的纯函数；重试循环本身仍由 test_llm_errors 覆盖。
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from core.runtime.providers import llm_retry


def _http_error(status: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "http://x")
    resp = httpx.Response(status_code=status, request=req)
    return httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)


# ─── is_413_error ────────────────────────────────────────────────────


def test_413_by_status_code():
    assert llm_retry.is_413_error(_http_error(413)) is True


def test_413_by_text():
    assert llm_retry.is_413_error(Exception("413 Request Entity Too Large")) is True
    assert llm_retry.is_413_error(Exception("Entity Too Large")) is True


def test_413_word_boundary():
    """toolu_413abc 是 id 子串，不是 413，不能触发去图。"""
    assert llm_retry.is_413_error(Exception("toolu_413abc not found")) is False


def test_other_status_not_413():
    assert llm_retry.is_413_error(_http_error(500)) is False
    assert llm_retry.is_413_error(Exception("boom")) is False


# ─── demote_images ───────────────────────────────────────────────────


def test_demote_current_turn_mode():
    runner = SimpleNamespace(_image_history_mode=lambda: "current_turn")
    runner.runner = SimpleNamespace(
        _demote_all_current_turn_images=MagicMock(),
        _mark_all_images_invalid=MagicMock(),
    )
    llm_retry.demote_images(runner)
    runner.runner._demote_all_current_turn_images.assert_called_once()
    runner.runner._mark_all_images_invalid.assert_not_called()


def test_demote_full_mode():
    runner = SimpleNamespace(_image_history_mode=lambda: "full")
    runner.runner = SimpleNamespace(
        _demote_all_current_turn_images=MagicMock(),
        _mark_all_images_invalid=MagicMock(),
    )
    llm_retry.demote_images(runner)
    runner.runner._mark_all_images_invalid.assert_called_once()
    runner.runner._demote_all_current_turn_images.assert_not_called()


# ─── track_usage ─────────────────────────────────────────────────────


def _usage(**kw):
    base = dict(
        input_tokens=10, output_tokens=5, cache_read_tokens=3,
        cache_write_tokens=2,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_track_usage_forwards_and_reports_cache():
    runner = SimpleNamespace(
        _update_usage=MagicMock(),
        cache_state=SimpleNamespace(on_llm_response=MagicMock()),
    )
    response = SimpleNamespace(usage=_usage(), model="m1")
    llm_retry.track_usage(runner, response, duration=1.5, ttft=0.25)

    kwargs = runner._update_usage.call_args.kwargs
    assert kwargs["input_tokens"] == 10
    assert kwargs["output_tokens"] == 5
    assert kwargs["api_calls"] == 1
    assert kwargs["cache_read_tokens"] == 3
    assert kwargs["cache_creation_tokens"] == 2
    assert kwargs["duration"] == 1.5
    assert kwargs["ttft"] == 0.25
    assert kwargs["model"] == "m1"
    runner.cache_state.on_llm_response.assert_called_once_with(
        cache_read=3, cache_write=2, input_tokens=10,
    )


def test_track_usage_noop_without_usage():
    runner = SimpleNamespace(
        _update_usage=MagicMock(),
        cache_state=SimpleNamespace(on_llm_response=MagicMock()),
    )
    llm_retry.track_usage(runner, SimpleNamespace(usage=None), duration=1.0)
    runner._update_usage.assert_not_called()
    runner.cache_state.on_llm_response.assert_not_called()


# ─── format_error ────────────────────────────────────────────────────


def test_format_error_plain():
    runner = SimpleNamespace(client=SimpleNamespace(base_url="http://x"))
    msg = llm_retry.format_error(runner, _http_error(500))
    assert msg


def test_format_error_adds_model_ref_for_mid_system():
    info = SimpleNamespace(error_type="mid_system_unsupported", message="不支持中途 system")
    runner = SimpleNamespace(
        client=SimpleNamespace(base_url="http://x", model_name="m1"),
        model_ref="ref-x",
    )
    assert llm_retry.format_error(runner, Exception("x"), info) == "不支持中途 system（模型：ref-x）"


def test_format_error_falls_back_to_client_model():
    info = SimpleNamespace(error_type="mid_system_unsupported", message="msg")
    runner = SimpleNamespace(
        client=SimpleNamespace(base_url="http://x", model_name="m1"),
        model_ref="",
    )
    assert llm_retry.format_error(runner, Exception("x"), info) == "msg（模型：m1）"


def test_format_error_without_ref():
    info = SimpleNamespace(error_type="mid_system_unsupported", message="msg")
    runner = SimpleNamespace(
        client=SimpleNamespace(base_url="http://x", model_name=""),
        model_ref="",
    )
    assert llm_retry.format_error(runner, Exception("x"), info) == "msg"


# ─── 常量与注册 ──────────────────────────────────────────────────────


def test_retry_policy_constants():
    assert llm_retry.MAX_RETRIES == 3
    assert llm_retry.RETRY_DELAYS == (5, 10, 20)


def test_register_is_noop():
    bus = MagicMock()
    llm_retry.register(bus)
    bus.on.assert_not_called()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
