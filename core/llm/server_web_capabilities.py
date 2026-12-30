"""模型能力判定：服务端联网工具（web_search / web_fetch）的方言与可见性。

不同的协议与模型需要使用不同的服务端工具方言：

- Anthropic Messages 协议：非 DeepSeek 模型优先 `web_search_20250305` / `web_fetch_20250910`；
  DeepSeek 模型（官方 host 优先、其他 host 兜底）用 `deepseek_web_search` / `deepseek_read_url`。
- OpenAI Responses 协议：`web_search`（非 DeepSeek 模型）或 DeepSeek 的 type-only 方言。
- Chat Completions 协议：只有 DeepSeek 模型可用 `deepseek_*` 方言。

上游没有能力查询接口，判定分两层：

- ``search_dialects`` / ``read_url_dialects``：按协议 + 模型给出候选订单（纯函数）。
- ``available_search_dialects`` / ``available_read_url_dialects``：过滤掉已被标记不支持
  ``(模型名, 方言, 工具)`` 的候选；``tool_visible`` / ``visible_server_tools`` 据此决定模型可见性。
- ``mark_unsupported``：某方言收到能力缺失错误后按 (模型, 方言, 工具) 记入进程级禁用集合，
  搜索与读页互不牵连。禁用带 TTL，到期后重新探测一次（上游可能随时段/网关切换恢复能力）。
"""

from __future__ import annotations

import threading
import time
from urllib.parse import urlparse

# 禁用缓存 TTL：同名模型背后的上游可能随时段/网关切换而变，到期后重新探测一次。
_DISABLED_TTL_SECONDS = 30 * 60

# 进程级降级缓存：(模型名小写, 方言, 工具) → 到期时间（time.monotonic）
_disabled: dict[tuple[str, str, str], float] = {}
_lock = threading.Lock()

# 方言标识
ANTHROPIC_WEB_SEARCH = "anthropic_web_search"
ANTHROPIC_WEB_FETCH = "anthropic_web_fetch"
DEEPSEEK_ANTHROPIC = "deepseek_anthropic"
DEEPSEEK_RESPONSES = "deepseek_responses"
DEEPSEEK_CHAT = "deepseek_chat"
RESPONSES_WEB_SEARCH = "responses_web_search"

# 工具维度（缓存键用）
TOOL_SEARCH = "search"
TOOL_FETCH = "fetch"
_SERVER_TOOL_ROLES = {"web_search": TOOL_SEARCH, "web_fetch": TOOL_FETCH}


def is_deepseek_model(model) -> bool:
    """模型是否属于 DeepSeek（模型名含 deepseek、预设 backend 或官方 host）。"""
    if model is None:
        return False
    backend = getattr(model, "backend", "")
    if isinstance(backend, str) and backend.lower() == "deepseek":
        return True
    name = getattr(model, "name", "")
    if isinstance(name, str) and "deepseek" in name.lower():
        return True
    return _is_official_deepseek_host(model)


def _is_official_deepseek_host(model) -> bool:
    base_url = getattr(model, "base_url", "")
    if not isinstance(base_url, str) or not base_url:
        return False
    host = urlparse(base_url).hostname or ""
    return host == "api.deepseek.com" or host.endswith(".deepseek.com")


def is_official_anthropic_host(model) -> bool:
    """base_url 是否指向官方 Anthropic / Bedrock / Vertex 端点。"""
    base_url = getattr(model, "base_url", "")
    if not isinstance(base_url, str) or not base_url:
        return False
    host = (urlparse(base_url).hostname or "").lower()
    if host == "anthropic.com" or host.endswith(".anthropic.com"):
        return True
    # Bedrock: bedrock-runtime.<region>.amazonaws.com / bedrock.<region>.amazonaws.com
    if host.startswith("bedrock") and host.endswith(".amazonaws.com"):
        return True
    # Vertex: <region>-aiplatform.googleapis.com / aiplatform.googleapis.com
    return host == "aiplatform.googleapis.com" or host.endswith("-aiplatform.googleapis.com")


def needs_claude_code_marker(model, dialect: str) -> bool:
    """Anthropic 原生方言在第三方网关上是否需要附带 Claude Code 标记。

    第三方 Anthropic 兼容网关（litellm 等）只在请求带 Claude Code 标记时
    才执行服务端 ``web_search_20250305`` / ``web_fetch_20250910``；官方
    Anthropic / Bedrock / Vertex 原生支持，不附加。
    """
    return (
        dialect in (ANTHROPIC_WEB_SEARCH, ANTHROPIC_WEB_FETCH)
        and not is_official_anthropic_host(model)
    )


def _protocol(model) -> str:
    protocol = getattr(model, "protocol", "")
    return protocol.lower() if isinstance(protocol, str) else ""


def search_dialects(model) -> list[str]:
    """按当前模型/协议给出搜索方言候选顺序（未过滤不支持缓存）。"""
    if model is None:
        return []
    protocol = _protocol(model)
    deep = is_deepseek_model(model)
    if protocol == "anthropic":
        if deep:
            if _is_official_deepseek_host(model):
                return [DEEPSEEK_ANTHROPIC, ANTHROPIC_WEB_SEARCH]
            return [ANTHROPIC_WEB_SEARCH, DEEPSEEK_ANTHROPIC]
        return [ANTHROPIC_WEB_SEARCH]
    if protocol == "openai-responses":
        if deep:
            return [DEEPSEEK_RESPONSES, RESPONSES_WEB_SEARCH]
        return [RESPONSES_WEB_SEARCH]
    if protocol in ("openai", "openai-compatible"):
        return [DEEPSEEK_CHAT] if deep else []
    return []


def read_url_dialects(model) -> list[str]:
    """按当前模型/协议给出读网页方言候选顺序（与搜索顺序规则一致；未过滤不支持缓存）。"""
    if model is None:
        return []
    protocol = _protocol(model)
    deep = is_deepseek_model(model)
    if protocol == "anthropic":
        if deep:
            if _is_official_deepseek_host(model):
                return [DEEPSEEK_ANTHROPIC, ANTHROPIC_WEB_FETCH]
            return [ANTHROPIC_WEB_FETCH, DEEPSEEK_ANTHROPIC]
        return [ANTHROPIC_WEB_FETCH]
    if protocol == "openai-responses":
        return [DEEPSEEK_RESPONSES] if deep else []
    if protocol in ("openai", "openai-compatible"):
        return [DEEPSEEK_CHAT] if deep else []
    return []


def _dialects_for_role(model, role: str) -> list[str]:
    if role == TOOL_SEARCH:
        return search_dialects(model)
    if role == TOOL_FETCH:
        return read_url_dialects(model)
    return []


def available_search_dialects(model) -> list[str]:
    """过滤掉已标记不支持的搜索候选方言。"""
    return _available(model, TOOL_SEARCH)


def available_read_url_dialects(model) -> list[str]:
    """过滤掉已标记不支持的读网页候选方言。"""
    return _available(model, TOOL_FETCH)


def _available(model, role: str) -> list[str]:
    if model is None:
        return []
    key = _model_key(model)
    return [
        d for d in _dialects_for_role(model, role)
        if not is_unsupported(key, d, role)
    ]


def visible_server_tools(model) -> frozenset[str]:
    """当前模型下模型可见的服务端工具名集合（候选中至少有一个未被禁用）。"""
    visible: set[str] = set()
    if available_search_dialects(model):
        visible.add("web_search")
    if available_read_url_dialects(model):
        visible.add("web_fetch")
    return frozenset(visible)


def tool_visible(name: str, model) -> bool:
    """指定服务端工具在当前模型下是否可见并允许调用（runner 单一入口）。"""
    role = _SERVER_TOOL_ROLES.get(name)
    if role is None:
        return False
    return bool(_available(model, role))


def mark_unsupported(model_name: str, dialect: str, tool: str) -> None:
    """记录某模型某方言某工具不支持（进程级，线程安全，带 TTL）。"""
    key = _cache_key(model_name, dialect, tool)
    if key is None:
        return
    with _lock:
        _disabled[key] = time.monotonic() + _DISABLED_TTL_SECONDS


def mark_tool_unsupported(model, tool_name: str) -> bool:
    """禁用某服务端联网工具在当前模型下的全部候选方言。

    主请求被网关拒绝时用（如 litellm 把普通 function 工具 ``web_search`` 误改写成
    内置 ``web_search_preview``）：模型/端点整体不认这个服务端工具，禁用全部候选，
    ``tool_visible`` 随即变 False。未命中的工具名或当前模型本就没有候选返回 False。
    """
    role = _SERVER_TOOL_ROLES.get(tool_name)
    if model is None or role is None:
        return False
    dialects = _dialects_for_role(model, role)
    if not dialects:
        return False
    for dialect in dialects:
        mark_unsupported(model.name, dialect, role)
    return True


def is_unsupported(model_name: str, dialect: str, tool: str) -> bool:
    """某 (模型, 方言, 工具) 是否已被标记为不支持（过期自动失效）。"""
    key = _cache_key(model_name, dialect, tool)
    if key is None:
        return False
    with _lock:
        expiry = _disabled.get(key)
        if expiry is None:
            return False
        if expiry > time.monotonic():
            return True
        _disabled.pop(key, None)
        return False


def reset_unsupported_cache() -> None:
    """清空降级缓存（测试用）。"""
    with _lock:
        _disabled.clear()


def _cache_key(model_name: str, dialect: str, tool: str) -> tuple[str, str, str] | None:
    name = (model_name or "").strip().lower()
    if not name or not dialect or not tool:
        return None
    return (name, dialect, tool)


def _model_key(model) -> str:
    name = getattr(model, "name", "")
    return name.strip().lower() if isinstance(name, str) else ""