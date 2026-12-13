"""LLM 错误语义 kind 常量（无依赖的叶子模块）。

``core.llm.errors`` 的码表与 ``core.llm.chatgpt_oauth.errors`` 的 SIWC 码表
都用这组常量；放在独立叶子模块，避免 oauth 反过来导入分类器成环。
"""

from __future__ import annotations

KIND_TIMEOUT = "timeout"
KIND_CONNECTION = "connection"
KIND_AUTH = "auth"
KIND_QUOTA = "quota"
KIND_RATE_LIMIT = "rate_limit"
KIND_SERVER = "server"
KIND_CONTEXT_LENGTH = "context_length"
KIND_BAD_REQUEST = "bad_request"
KIND_UNKNOWN = "unknown"
