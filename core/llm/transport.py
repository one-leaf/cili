"""HTTP transport layer for LLM API communication.

This module provides a thin HTTP transport that handles:
- Connection pooling (httpx client)
- Request/response handling
- SSE streaming
- Network error formatting

The transport is provider-agnostic — adapters handle protocol-specific
serialization and deserialization.
"""

from __future__ import annotations

import json
import logging
import random
import time
from typing import Any, Callable, Iterable

import httpx

from core.llm.errors import StreamErrorEvent, _classify_429, classify_llm_error
from core.platform.updater import get_local_version

logger = logging.getLogger(__name__)

# 进程级静态版本号：模块导入时读一次，HttpTransport 构造不再做文件 I/O
_USER_AGENT_VERSION = get_local_version()

# Retry configuration
# 非流式调用（chat/压缩/兜底）由 transport 层重试；流式调用由 base_agent
# 统一管理（chat_stream 显式传 max_retries=0），避免双层重试。
_MAX_RETRIES = 2
_BASE_DELAY = 1.0  # seconds
_MAX_DELAY = 60.0  # seconds
_RETRY_STATUS_CODES = {429, 500, 502, 503, 504}


def _parse_sse_payload(payload: str, event_type: str | None) -> dict[str, Any]:
    """解析一条 SSE 事件（可能由多行 data: 累积而成）。

    错误事件或非法 JSON 一律抛出 StreamErrorEvent，让调用方把本次流视为
    失败并重试，而不是静默丢数据。
    """
    if event_type == "error":
        detail = payload[:200]
        try:
            err = json.loads(payload)
            msg = err.get("error", {}).get("message")
            if msg:
                detail = msg[:200]
        except (json.JSONDecodeError, AttributeError):
            pass
        logger.warning(f"[LLM] SSE error event: {detail}")
        raise StreamErrorEvent(f"SSE 流错误: {detail}")

    try:
        return json.loads(payload)
    except json.JSONDecodeError as e:
        logger.warning(f"[LLM] SSE 数据解析失败，中止流: {payload[:150]!r}")
        raise StreamErrorEvent(f"SSE JSON 解析失败: {e}") from e


class HttpTransport:
    """HTTP transport for LLM API calls.

    Handles connection pooling, streaming, and retry logic.
    Provider-agnostic — adapters handle serialization.
    """

    def __init__(
        self,
        timeout: float = 600.0,
        connect_timeout: float = 30.0,
    ):
        """Initialize transport.

        Args:
            timeout: Default request timeout in seconds
            connect_timeout: Connection timeout in seconds
        """
        # 各阶段单独设超时（httpx 0.28 无 total 概念）：连接短、读写长，
        # 不设整体上限，避免长思考/长输出被总体超时打断。
        self._timeout = httpx.Timeout(
            connect=connect_timeout,
            read=timeout,
            write=timeout,
            pool=timeout,
        )
        self._client = httpx.Client(
            timeout=self._timeout,
            headers={"User-Agent": f"cili-agent/{_USER_AGENT_VERSION}"},
        )

    def post(
        self,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        timeout: httpx.Timeout | None = None,
    ) -> tuple[int, dict[str, str], dict[str, Any], bytes]:
        """Send a POST request and return response.

        Args:
            url: API endpoint URL
            headers: HTTP headers
            body: Request body (JSON)
            timeout: Optional timeout override

        Returns:
            (status_code, response_headers, response_body, raw_body)。status >= 400
            时不抛异常，由调用方（client.do_request）用 raw_body 构造并抛
            HTTPStatusError（保留供应商原始错误体）。
        """
        # timeout=None 在 httpx 里表示「不设超时」（Timeout(None)），会覆盖
        # client 默认的 connect/read 超时；null 时必须不传该参数。
        extra = {} if timeout is None else {"timeout": timeout}
        resp = self._client.post(
            url,
            headers=headers,
            json=body,
            **extra,
        )

        # Parse response body；同时把原始 bytes 交给 client，错误路径不能再把
        # 非 JSON 文本重新序列化成 {"_raw": ...}（否则错误分类/Retry-After 失效）。
        try:
            body_data = resp.json()
        except json.JSONDecodeError:
            body_data = {"_raw": resp.text}

        return resp.status_code, dict(resp.headers), body_data, resp.content

    def stream(
        self,
        url: str,
        headers: dict[str, str],
        body: dict[str, Any],
        stop_check: Callable[[], bool] | None = None,
        timeout: httpx.Timeout | None = None,
    ) -> Iterable[dict[str, Any]]:
        """Stream SSE events from API.

        Args:
            url: API endpoint URL
            headers: HTTP headers
            body: Request body (JSON)
            stop_check: Optional callable; if returns True, stream is interrupted
            timeout: Optional per-phase timeout override

        Yields:
            Parsed JSON events from the stream

        Raises:
            httpx.HTTPStatusError: If response status >= 400
            InterruptedError: If stop_check returns True
            StreamErrorEvent: On error events or malformed JSON (aborts the stream)
        """
        # 同 post：timeout=None 会关掉 client 默认超时，未指定时不传。
        extra = {} if timeout is None else {"timeout": timeout}
        with self._client.stream("POST", url, headers=headers, json=body, **extra) as resp:
            if resp.status_code >= 400:
                try:
                    error_body = resp.read().decode("utf-8", errors="replace")
                    logger.error(f"[LLM] API 错误 {resp.status_code}: {error_body[:500]}")
                except Exception:
                    pass
                resp.raise_for_status()

            current_event = None
            data_lines: list[str] = []

            def flush():
                """将累积的多行 data 作为一条事件产出（SSE 规范：按空行分事件）。"""
                nonlocal current_event, data_lines
                if not data_lines:
                    current_event = None
                    return
                payload = "\n".join(data_lines)
                data_lines = []
                ev_type = current_event
                current_event = None
                yield _parse_sse_payload(payload, ev_type)

            for line in resp.iter_lines():
                # Check for interruption
                if stop_check and stop_check():
                    raise InterruptedError("流已被用户中断")

                line = line.strip()
                if not line:
                    # 空行 = 事件终止符，刷新累积的 data
                    yield from flush()
                    continue

                # Parse SSE event type
                if line.startswith("event:"):
                    current_event = line[6:].strip()
                    continue

                # Accumulate SSE data lines (multiple data: lines = one event)
                if line.startswith("data:"):
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        yield from flush()  # 先刷新之前的累积，再结束
                        break
                    if payload:
                        # 空的 data: 行（心跳/网关填充）不参与累积：若成为该事件
                        # 唯一内容，flush 时 json.loads("") 抛错会中断整条流
                        data_lines.append(payload)
                    continue

                # Ignore other SSE fields (id:, retry:, comments)

            # End of stream: flush any remaining accumulated data
            yield from flush()

    def close(self) -> None:
        """Close the HTTP client and release resources."""
        self._client.close()

    # ========== Retry logic ==========

    @staticmethod
    def should_retry(status_code: int, body: str | None = None) -> bool:
        """Return True if this status code is retryable.

        429 走语义细分：配额/余额不足（quota/billing）不可重试，
        限流/过载可重试，未知 429 默认可重试（body 提供响应体文本时生效）。
        """
        if status_code not in _RETRY_STATUS_CODES:
            return False
        if status_code == 429:
            return _classify_429(body or "")[1]
        return True

    @staticmethod
    def _retry_after_delay(seconds: float) -> float:
        """Retry-After 秒数 → 退避延迟：与指数退避共用上限，加 0~0.5s 抖动。"""
        return min(_MAX_DELAY, max(0.0, seconds)) + random.uniform(0, 0.5)

    @staticmethod
    def retry_delay(attempt: int, retry_after: str | None = None) -> float:
        """Compute delay for exponential backoff with jitter.

        If the server provided a Retry-After header, respect it (with small jitter).
        Otherwise use exponential backoff: 1s, 2s, 4s, 8s ... capped at _MAX_DELAY.
        """
        if retry_after:
            try:
                return HttpTransport._retry_after_delay(float(retry_after))
            except (ValueError, TypeError):
                pass
        delay = min(_BASE_DELAY * (2 ** attempt), _MAX_DELAY)
        # Add jitter: ±25%
        return delay * random.uniform(0.75, 1.25)

    @staticmethod
    def format_network_error(e: httpx.TransportError) -> str:
        """Format a network error into a short, actionable Chinese message."""
        if isinstance(e, httpx.ConnectTimeout):
            return "连接超时 (connect timeout)"
        if isinstance(e, httpx.ReadTimeout):
            return "读取超时 (read timeout)"
        if isinstance(e, httpx.WriteTimeout):
            return "写入超时 (write timeout)"
        if isinstance(e, httpx.TimeoutException):
            return "请求超时 (timeout)"
        if isinstance(e, httpx.ConnectError):
            return f"连接失败: {e}"
        if isinstance(e, httpx.NetworkError):
            return f"网络错误: {e}"
        return f"传输错误: {e}"

    def interruptible_sleep(
        self,
        duration: float,
        stop_check: Callable[[], bool] | None = None,
    ) -> None:
        """Sleep for duration seconds, checking stop_check every 0.5s."""
        elapsed = 0.0
        interval = 0.5
        while elapsed < duration:
            if stop_check and stop_check():
                raise InterruptedError("重试等待期间用户已停止")
            sleep_time = min(interval, duration - elapsed)
            time.sleep(sleep_time)
            elapsed += sleep_time

    def with_retry(
        self,
        operation: Callable[[], Any],
        total_timeout: float | None = None,
        stop_check: Callable[[], bool] | None = None,
        max_retries: int | None = None,
    ) -> Any:
        """Execute an operation with automatic retry on transient errors.

        Args:
            operation: Callable that performs the HTTP request
            total_timeout: Optional total time limit in seconds
            stop_check: Optional callable; if returns True, retry is aborted
            max_retries: Override retry count (defaults to _MAX_RETRIES).
                Stream callers should pass 0 since base_agent owns stream retries.

        Returns:
            Result of the operation

        Raises:
            The last exception if all retries fail
            InterruptedError: If stop_check returns True
        """
        if max_retries is None:
            max_retries = _MAX_RETRIES
        start_time = time.time()
        retry_count = 0

        for attempt in range(max_retries + 1):
            # Check stop before each attempt
            if stop_check and stop_check():
                raise InterruptedError("重试期间用户已停止")

            try:
                return operation()

            except httpx.HTTPStatusError as e:
                status = e.response.status_code
                retry_count = attempt + 1

                # 统一 taxonomy：非瞬态（quota/auth/context_length/bad_request）立即放弃
                info = classify_llm_error(e)
                if not info.should_retry or attempt == max_retries:
                    raise

                if info.retry_after_s is not None:
                    delay = self._retry_after_delay(info.retry_after_s)
                else:
                    delay = self.retry_delay(attempt, e.response.headers.get("retry-after"))

                if total_timeout and time.time() - start_time + delay > total_timeout:
                    raise RuntimeError(
                        f"重试超时：{total_timeout}s 内重试 {retry_count} 次仍失败。"
                        f"最后错误: HTTP {status}"
                    ) from e

                logger.warning(f"[LLM] {info.kind} 错误 (HTTP {status})，{delay:.0f}s 后重试 ({attempt + 1}/{max_retries})")
                self.interruptible_sleep(delay, stop_check)

            except httpx.TransportError as e:
                retry_count = attempt + 1

                if attempt == max_retries:
                    raise

                delay = self.retry_delay(attempt)

                if total_timeout and time.time() - start_time + delay > total_timeout:
                    raise RuntimeError(
                        f"重试超时：{total_timeout}s 内重试 {retry_count} 次仍失败。"
                        f"最后错误: {e}"
                    ) from e

                logger.warning(f"[LLM] {self.format_network_error(e)}，{delay:.0f}s 后重试 ({attempt + 1}/{max_retries})")
                self.interruptible_sleep(delay, stop_check)
