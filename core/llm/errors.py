"""Unified LLM error taxonomy and retry policy.

错误分类唯一所有权：传输层 with_retry、Runner 流式/非流式循环共用
``classify_llm_error``，按 kind 决定「三态」中的放弃与否，并按
Retry-After（头或响应体）决定退避时长。

分类借鉴 nanobot providers/base.py：429 细分——配额/余额/欠费类
（insufficient_quota/billing...）不可重试；限流/过载类
（rate_limit_exceeded/too_many_requests/overloaded...）可重试；
未知 429 默认按限流重试。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# ---- 错误语义 kind ----
# 定义在 errors_kinds 里：chatgpt_oauth.errors 也要用它做码表，若留在此处，
# 本模块按需导入 lookup_error 就与它成环。
from core.llm.errors_kinds import (  # noqa: E402
    KIND_AUTH,
    KIND_BAD_REQUEST,
    KIND_CONNECTION,
    KIND_CONTEXT_LENGTH,
    KIND_QUOTA,
    KIND_RATE_LIMIT,
    KIND_SERVER,
    KIND_TIMEOUT,
    KIND_UNKNOWN,
)

# 429 细分：不可重试（配额/余额/欠费）——error.type / error.code token 标记
_NON_RETRYABLE_429_TOKENS = frozenset({
    "insufficient_quota", "quota_exceeded", "quota_exhausted",
    "billing_hard_limit_reached", "insufficient_balance", "credit_balance_too_low",
    "billing_not_active", "payment_required",
    "subscription_sharing_usage_limit_exceeded",
    "subscription_sharing_workplace_individual_usage_limit_exceeded",
})

# 429 细分：不可重试——响应体文本标记
_NON_RETRYABLE_429_TEXT = (
    "insufficient_quota", "insufficient quota", "quota exceeded", "quota exhausted",
    "billing hard limit", "billing_hard_limit_reached", "billing not active",
    "insufficient balance", "insufficient_balance", "credit balance too low",
    "payment required", "out of credits", "out of quota",
    "exceeded your current quota",
    "余额不足", "额度不足", "配额不足", "配额用尽", "欠费", "请充值",
)

# 429 细分：可重试（限流/过载）——token 标记
_RETRYABLE_429_TOKENS = frozenset({
    "rate_limit_exceeded", "rate_limit_error", "too_many_requests",
    "request_limit_exceeded", "requests_limit_exceeded", "overloaded_error",
})

# 429 细分：可重试——响应体文本标记
_RETRYABLE_429_TEXT = (
    "rate limit", "rate_limit", "too many requests", "retry after",
    "try again in", "temporarily unavailable", "overloaded",
    "concurrency limit",
    "速率限制", "访问量过大", "请求过于频繁", "频率限制",
)


class StreamErrorEvent(Exception):
    """Raised when the SSE stream carries an error event (e.g. model overloaded).

    The stream's partial response must be discarded and the call treated as a
    transient failure so the caller can retry.
    """
    pass


class LLMStreamFailedError(RuntimeError):
    """流内失败事件（response.failed / error），携带 provider 错误码供分类。"""

    def __init__(self, code: str = "", message: str = "LLM 流失败", status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class LLMErrorInfo:
    """结构化 LLM 错误分类，供重试策略与用户文案共用。"""

    kind: str = KIND_UNKNOWN
    status_code: int | None = None
    error_type: str | None = None  # provider 语义 token，如 insufficient_quota
    error_code: str | None = None  # provider 语义 code，如 rate_limit_exceeded
    message: str = "LLM 请求失败"
    retry_after_s: float | None = None
    should_retry: bool = False


def _normalize_token(value: Any) -> str | None:
    if value is None:
        return None
    token = str(value).strip().lower()
    return token or None


def _extract_type_code(text: str | None) -> tuple[str | None, str | None]:
    """从响应体文本提取 error.type / error.code（兼容 error 嵌套对象）。"""
    if not text:
        return None, None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    err = data.get("error")
    if isinstance(err, dict):
        return _normalize_token(err.get("type")), _normalize_token(err.get("code"))
    return _normalize_token(data.get("type")), _normalize_token(data.get("code"))


RETRY_AFTER_MIN = 1.0
RETRY_AFTER_MAX = 60.0


def _clamp_retry_after(value: float) -> float:
    """Retry-After 是不可信外部输入：下限 1s、上限 60s，避免 0 绕过退避或 86400 挂死。"""
    return min(RETRY_AFTER_MAX, max(RETRY_AFTER_MIN, value))


def _extract_retry_after(body_text: str | None, headers) -> float | None:
    """提取重试等待秒数：优先 Retry-After 头，其次响应体 retry_after 字段。"""
    if headers is not None:
        try:
            raw = headers.get("retry-after")
            if raw:
                return _clamp_retry_after(float(raw))
        except (ValueError, TypeError):
            pass
    if not body_text:
        return None
    try:
        data = json.loads(body_text)
        if not isinstance(data, dict):
            return None
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        for key in ("retry_after", "retry-after"):
            val = err.get(key) if isinstance(err, dict) else None
            if val is None:
                val = data.get(key)
            if val is not None:
                return _clamp_retry_after(float(val))
    except (ValueError, TypeError, json.JSONDecodeError):
        pass
    return None


def _classify_429(body_text: str | None) -> tuple[str, bool, str | None, str | None]:
    """429 语义细分。返回 (kind, should_retry, error_type, error_code)。

    未知 429 默认按限流处理（可重试），与 nanobot 一致。
    """
    error_type, error_code = _extract_type_code(body_text)
    tokens = {t for t in (error_type, error_code) if t}
    if tokens & _NON_RETRYABLE_429_TOKENS:
        return KIND_QUOTA, False, error_type, error_code
    lowered = (body_text or "").lower()
    if any(m in lowered for m in _NON_RETRYABLE_429_TEXT):
        return KIND_QUOTA, False, error_type, error_code
    if tokens & _RETRYABLE_429_TOKENS:
        return KIND_RATE_LIMIT, True, error_type, error_code
    if any(m in lowered for m in _RETRYABLE_429_TEXT):
        return KIND_RATE_LIMIT, True, error_type, error_code
    return KIND_RATE_LIMIT, True, error_type, error_code


def _extract_error_message(body_text: str | None) -> str:
    """从响应体提取人类可读的上游错误消息。

    优先级：error.message > message > _raw（非 JSON 响应包装）> 原文，
    截断 200 字符（与 5xx 分支的 body_text[:200] 一致）。
    """
    if not body_text:
        return ""
    text = body_text.strip()
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        data = None
    if isinstance(data, dict):
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        for source in (err, data):
            msg = source.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg.strip()[:200]
        raw = data.get("_raw")
        if isinstance(raw, str) and raw.strip():
            text = raw.strip()
    return text[:200]


def _safe_response_text(response) -> str:
    try:
        text = response.text
    except Exception:
        return ""
    return text or ""


_IMAGE_REJECTION_HINTS = (
    "image exceeds",
    "image dimensions",
    "too many images",
    "maximum number of images",
    "many-image",
    "invalid image",
    "image is too large",
    "image size",
    "image format",
    "could not process image",
    "unsupported image",
    "image content",
    "image data",
)


def _looks_like_image_rejection(text: str) -> bool:
    lowered = (text or "").lower()
    return any(hint in lowered for hint in _IMAGE_REJECTION_HINTS)


# 不支持中途 system 的模型：provider 400 文案（角色相关的否定表述）
_MID_SYSTEM_HINTS = (
    "role 'system'", 'role "system"', "role=system", "role: system",
    "system role", "system message", "system messages",
    "mid-conversation system", "middle system",
)
_MID_SYSTEM_NEGATIVE_HINTS = (
    "not supported", "unsupported", "not allowed", "does not support",
    "must be the first", "must be first", "must be at the beginning",
    "only support", "invalid", "不支持", "不允许", "无效",
)


def _looks_like_mid_system_rejection(text: str) -> bool:
    lowered = (text or "").lower()
    if (
        any(hint in lowered for hint in _MID_SYSTEM_HINTS)
        and any(hint in lowered for hint in _MID_SYSTEM_NEGATIVE_HINTS)
    ):
        return True
    # pydantic / vLLM 形状：role 枚举只接受 user/assistant，input 为 system
    return (
        ("'system'" in lowered or '"system"' in lowered)
        and (
            "'user' or 'assistant'" in lowered
            or "'input': 'system'" in lowered
            or '"input": "system"' in lowered
        )
    )


def classify_llm_error(e: Exception, base_url: str = "") -> LLMErrorInfo:
    """把任意 LLM 调用异常分类为结构化 LLMErrorInfo（三态重试的输入）。

    kind 决定是否瞬态：timeout/connection/server/rate_limit 可重试；
    auth/quota/context_length/bad_request 不可重试。
    """
    # SIWC 流内失败：按 provider 错误码分类，未知码按服务端瞬态处理
    if isinstance(e, LLMStreamFailedError):
        from core.llm.chatgpt_oauth.errors import lookup_error

        entry = lookup_error(e.code)
        if entry is not None:
            kind, should_retry, message = entry
            return LLMErrorInfo(
                kind=kind, status_code=e.status, error_code=e.code or None,
                message=message, should_retry=should_retry,
            )
        return LLMErrorInfo(
            kind=KIND_SERVER, status_code=e.status, error_code=e.code or None,
            message=e.message, should_retry=True,
        )

    # SIWC 管理器异常（登录失效 / 刷新瞬态）
    siwc_kind = getattr(e, "oauth_kind", "") or getattr(e, "siwc_kind", "")
    if siwc_kind == "auth":
        return LLMErrorInfo(kind=KIND_AUTH, message=str(e))
    if siwc_kind == "transient":
        return LLMErrorInfo(kind=KIND_CONNECTION, message=str(e), should_retry=True)

    # 流内 error 事件：瞬态
    if isinstance(e, StreamErrorEvent):
        return LLMErrorInfo(
            kind=KIND_SERVER,
            message=f"LLM 流错误: {e}",
            should_retry=True,
        )
    if isinstance(e, httpx.ConnectTimeout):
        return LLMErrorInfo(
            kind=KIND_TIMEOUT,
            message=f"LLM 连接超时，请检查网络或 API 地址是否正确 ({base_url})",
            should_retry=True,
        )
    if isinstance(e, httpx.ReadTimeout):
        return LLMErrorInfo(
            kind=KIND_TIMEOUT,
            message=f"LLM 读取超时，服务器响应过慢 ({base_url})",
            should_retry=True,
        )
    if isinstance(e, httpx.TimeoutException):
        return LLMErrorInfo(
            kind=KIND_TIMEOUT,
            message=f"LLM 请求超时，请检查网络连接 ({base_url})",
            should_retry=True,
        )
    if isinstance(e, httpx.ConnectError):
        return LLMErrorInfo(
            kind=KIND_CONNECTION,
            message=f"LLM 连接失败: {e}，请检查 API 地址和网络",
            should_retry=True,
        )
    if isinstance(e, httpx.NetworkError):
        return LLMErrorInfo(
            kind=KIND_CONNECTION,
            message=f"LLM 网络错误: {e}",
            should_retry=True,
        )
    if isinstance(e, httpx.TransportError):
        return LLMErrorInfo(
            kind=KIND_CONNECTION,
            message=f"LLM 传输错误: {e}",
            should_retry=True,
        )
    if isinstance(e, httpx.HTTPStatusError):
        status = e.response.status_code
        body_text = _safe_response_text(e.response)
        error_type, error_code = _extract_type_code(body_text)
        retry_after = _extract_retry_after(body_text, e.response.headers)
        from core.llm.chatgpt_oauth.errors import lookup_error

        siwc_entry = lookup_error(error_code or error_type)
        if siwc_entry is not None:
            kind, should_retry, message = siwc_entry
            info = LLMErrorInfo(
                kind=kind, status_code=status, message=message,
                error_type=error_type, error_code=error_code,
                should_retry=should_retry,
            )
            if retry_after is not None:
                info.retry_after_s = retry_after
            return info
        if status in (401, 403):
            info = LLMErrorInfo(
                kind=KIND_AUTH, status_code=status,
                message=f"LLM API 认证失败 (HTTP {status})，请检查 API Key 是否正确",
                error_type=error_type, error_code=error_code,
            )
        elif status == 402:
            info = LLMErrorInfo(
                kind=KIND_QUOTA, status_code=status,
                message="LLM API 余额不足 (HTTP 402)，请充值或更换 API Key",
                error_type=error_type, error_code=error_code,
            )
        elif status == 413:
            info = LLMErrorInfo(
                kind=KIND_CONTEXT_LENGTH, status_code=status,
                message="LLM 请求体过大 (HTTP 413)，上下文过长",
                error_type=error_type, error_code=error_code,
            )
        elif status == 429:
            kind, should_retry, _, _ = _classify_429(body_text)
            detail = _extract_error_message(body_text)
            if kind == KIND_QUOTA:
                message = (
                    f"LLM API 配额/余额不足（{error_type or error_code or 'HTTP 429'}），"
                    "请充值或更换 API Key"
                )
            else:
                message = "LLM API 请求过于频繁 (HTTP 429)，上游限流"
            if detail:
                message = f"{message}: {detail}"
            info = LLMErrorInfo(
                kind=kind, status_code=status, message=message,
                error_type=error_type, error_code=error_code,
                should_retry=should_retry,
            )
        elif status >= 500:
            info = LLMErrorInfo(
                kind=KIND_SERVER, status_code=status,
                message=f"LLM 服务器错误 (HTTP {status}): {body_text[:200]}",
                error_type=error_type, error_code=error_code,
                should_retry=True,
            )
        elif status == 400 and _looks_like_mid_system_rejection(body_text):
            # 已决定：直接报错，不做运行时降级（见上下文注入设计 5.10.11）
            info = LLMErrorInfo(
                kind=KIND_BAD_REQUEST, status_code=status,
                message=(
                    "该模型不支持中途 system 消息（动态环境/事件需要），"
                    "请更换模型。"
                    f"原始错误: {body_text[:300]}"
                ),
                error_type="mid_system_unsupported", error_code=error_code,
            )
        elif status == 400 and _looks_like_image_rejection(body_text):
            info = LLMErrorInfo(
                kind=KIND_BAD_REQUEST, status_code=status,
                message=(
                    "LLM 拒绝了请求中的图片 (HTTP 400)：单图 base64 需 ≤5MB，"
                    "多图时单边尺寸与图片数量也有上限。"
                    "请减少单次图片数量或降低分辨率。"
                    f"原始错误: {body_text[:300]}"
                ),
                error_type=error_type, error_code=error_code,
            )
        else:
            info = LLMErrorInfo(
                kind=KIND_BAD_REQUEST, status_code=status,
                message=f"LLM 错误 {status}: {body_text[:200]}",
                error_type=error_type, error_code=error_code,
            )
        if retry_after is not None:
            info.retry_after_s = retry_after
        return info
    return LLMErrorInfo(kind=KIND_UNKNOWN, message=f"LLM 请求失败: {e}")


def format_llm_error(e: Exception, base_url: str = "") -> str:
    """Format an LLM API exception into a short, actionable Chinese message.

    Shared by agent loop and runner to avoid duplicating the isinstance chain.
    """
    return classify_llm_error(e, base_url).message
