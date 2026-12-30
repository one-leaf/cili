"""LLM 调用的重试策略：413 判定、去图降级、用量结算、错误文案。

原实现在 ``TurnExecutor`` 的 ``_call_llm_streaming`` / ``_call_llm_non_streaming``
两个方法里各写一遍，重复的是「怎么判、怎么降、怎么记账」，不重复的是「循环本身」。

**拆分边界**（P2 第 1 步）：

- 搬出：``is_413_error`` / ``demote_images`` / ``track_usage`` / ``format_error``
  —— 纯判定、纯记账，与调用点无关。
- 留在 executor：重试循环、退避等待、流式 text_parts 清空、停止检查。
  这些是控制流，塞进钩子会把「什么时候重试」藏起来。

``llm/error`` 钩子暂不接（与 ``persistence`` 口径一致）：等真有监听器
（例如按供应商覆盖退避策略）再让提供者接管判定，避免建空转的钩子。
"""

from __future__ import annotations

import logging
import re

import httpx

from core.kernel.turn_context import as_turn_context
from core.llm import classify_llm_error

logger = logging.getLogger(__name__)

# 重试上限与退避（秒）；单次 413 去图只做一次，由调用方的 images_stripped 控制
MAX_RETRIES = 3
RETRY_DELAYS = (5, 10, 20)

# _is_413_error 的文本兜底：词边界匹配，避免 "toolu_413..." 之类的 id 子串
# 被误判成 413（会触发无谓的去图压缩）
_413_TEXT_RE = re.compile(r"\b413\b")


def is_413_error(e: Exception) -> bool:
    """请求体过大（413 Entity Too Large）。"""
    if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 413:
        return True
    text = str(e)
    return _413_TEXT_RE.search(text) is not None or "Entity Too Large" in text


def demote_images(runner) -> int:
    """413 应急：把图片降级成引用，下一轮请求体才能通过。

    ``current_turn`` 模式只降当前回合图片（历史图本来就是引用）；
    ``full`` 模式全部失效。返回降级/替换的图片张数（无法统计时为 0）。
    """
    runner = as_turn_context(runner)
    if runner.image_history_mode() == "current_turn":
        demoted = runner.demote_all_current_turn_images()
    else:
        demoted = runner.mark_all_images_invalid()
    return demoted if isinstance(demoted, int) else 0


def format_error(runner, e: Exception, info=None) -> str:
    """统一错误文案；不支持中途 system 时补上模型引用（设计 5.10.11）。"""
    runner = as_turn_context(runner)
    client = runner.client
    base_url = client.base_url if client else ""
    if info is None:
        info = classify_llm_error(e, base_url)
    if info.error_type != "mid_system_unsupported":
        return info.message
    ref = runner.model_ref
    if not ref and client is not None:
        ref = str(getattr(client, "model_name", "") or "")
    return f"{info.message}（模型：{ref}）" if ref else info.message


def track_usage(runner, response, *, duration: float, ttft: float | None = None) -> None:
    """单次请求的用量与缓存统计；无 usage 时为空操作。

    流式与非流式共用：差异只有 duration/ttft 的取法，由调用方算好传进来。
    """
    runner = as_turn_context(runner)
    usage = getattr(response, "usage", None)
    if not usage:
        return
    runner.update_usage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        api_calls=1,
        cache_read_tokens=usage.cache_read_tokens,
        cache_creation_tokens=usage.cache_write_tokens,
        duration=duration,
        ttft=ttft,
        model=response.model,
    )
    runner.cache_state.on_llm_response(
        cache_read=usage.cache_read_tokens,
        cache_write=usage.cache_write_tokens,
        input_tokens=usage.input_tokens,
    )

