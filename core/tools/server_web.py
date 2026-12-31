"""全局服务端联网工具（客户端包装）：``web_search`` 与 ``web_fetch``。

服务端工具在模型供应商侧完成搜索 / 抓取，结果以服务端块随辅助响应返回。
这里把它们包装成普通客户端工具——工具内部另发一条辅助请求（只声明服务端工具，
不声明任何客户端工具），按当前模型与协议选择方言（Anthropic ``web_search_20250305`` /
``web_fetch_20250910``、OpenAI Responses ``web_search``、DeepSeek
``deepseek_web_search`` / ``deepseek_read_url`` 的三种协议形态），解析结构化结果，
再作为普通 ``tool_result`` 返回主模型。

这样主对话历史里不会出现服务端块，不需要改持久化 / 回放 / 压缩 / 跨模型清洗；
代价是每次工具调用多一次模型往返。

工具可见性由 ``core.llm.server_web_capabilities`` 按 (模型, 协议, 方言) 判定，runner 在
``_eligible_tools`` 中过滤；模型注入与能力缺失回调由 runner 在工具重建时接线。
"""

from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable
from urllib.parse import urlparse

from core.llm import Message, TextBlock, create_llm_client
from core.llm import server_web_capabilities as capabilities
from core.llm.server_web_capabilities import (
    ANTHROPIC_WEB_FETCH,
    ANTHROPIC_WEB_SEARCH,
    DEEPSEEK_ANTHROPIC,
    DEEPSEEK_CHAT,
    DEEPSEEK_RESPONSES,
    RESPONSES_WEB_SEARCH,
    TOOL_FETCH,
    TOOL_SEARCH,
)
from core.llm.thinking import resolve_level
from core.llm.types import ServerBlock
from core.tools.base import UNTRUSTED_DATA_BEGIN, UNTRUSTED_DATA_END, Tool
from core.tools.result import ToolResult

logger = logging.getLogger(__name__)

# 角色白名单 / runner 门控使用的模型可见工具名集合
SERVER_TOOL_NAMES = frozenset({"web_search", "web_fetch"})

# 第三方 Anthropic 兼容网关（litellm 等）只在请求像 Claude Code 时才执行服务端
# web_search / web_fetch：要求 system 是块列表且含该标记。用 cli 入口值网关返回
# 标准 server_tool_use + web_search_tool_result / web_fetch_tool_result 结构化块
# （claude-vscode 只把结果折进文本）。官方 Anthropic 端点不需要，由能力层按 host 排除。
CLAUDE_CODE_MARKER = "cc_entrypoint=cli;"

# 第三方网关（litellm）web_fetch 结果的占位字段：url 固定 about:blank、标题固定
# "Fetched content"、正文前缀固定。回传主模型前用请求 URL 顶替占位并去掉前缀。
_GATEWAY_FETCH_PLACEHOLDER_URLS = frozenset({"about:blank"})
_GATEWAY_FETCH_PLACEHOLDER_TITLE = "Fetched content"
_GATEWAY_FETCH_TEXT_PREFIX = "This is the vanilla extracted tool response: "

# 摘要被服务端输出上限截断时的 stop_reason（Anthropic: max_tokens；OpenAI 系: length）
_TRUNCATION_STOP_REASONS = frozenset({"max_tokens", "length"})

_DEEPSEEK_DIALECTS = frozenset({DEEPSEEK_ANTHROPIC, DEEPSEEK_RESPONSES, DEEPSEEK_CHAT})
_ANTHROPIC_PROTOCOL_DIALECTS = frozenset({
    ANTHROPIC_WEB_SEARCH, ANTHROPIC_WEB_FETCH, DEEPSEEK_ANTHROPIC,
})


def _exception_text(exc: BaseException) -> str:
    """异常文本：附上 HTTP 响应体（能力缺失错误在 body 里，不在 str(e) 里）。"""
    parts = [str(exc)]
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            parts.append(response.text)
        except Exception:  # noqa: BLE001 —— 读 body 失败不影响错误上报
            pass
    return "\n".join(p for p in parts if p)


def _wrap_untrusted(text: str) -> str:
    return f"{UNTRUSTED_DATA_BEGIN}\n{text}\n{UNTRUSTED_DATA_END}"


def _is_local_host(host: str) -> bool:
    """本地/内网主机字面量（localhost、环回/私有/链路本地 IP）。"""
    if not host:
        return True
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return (
        ip.is_private or ip.is_loopback or ip.is_link_local
        or ip.is_reserved or ip.is_unspecified
    )


# ── 能力缺失错误识别 ─────────────────────────────────────────────

_CAPABILITY_MARKERS = (
    "unsupported server tool",
    "access denied for web search",
    "invalid tool type",
    "unsupported tool",
    "web search is not supported",
)
# 含这些词说明是请求体参数问题（模型/端点其实支持工具），不能误判为能力缺失
_PARAM_ERROR_HINTS = (
    "reasoning_effort",
    "max_tokens",
    "max_output_tokens",
    "allowed_domains",
    "blocked_domains",
    "user_location",
    "web_search_options",
    "tool_choice",
    "invalid parameter",
    "unsupported parameter",
    "extra inputs",
)
_CAPABILITY_TOOL_HINTS = (
    "server tool",
    "tool type",
    "deepseek_web_search",
    "deepseek_read_url",
    "web_search",
    "web_fetch",
)
_CAPABILITY_NEGATIVE = (
    "unsupported",
    "not supported",
    "not support",
    "does not support",
    "does not match",
    "not allowed",
    "unknown",
    "invalid",
    "not permitted",
    "unrecognized",
    "not recognized",
    "no such tool",
)


def _is_capability_missing(text: str) -> bool:
    """错误文本是否表示「当前模型/端点不支持该服务端工具」。"""
    lowered = (text or "").lower()
    if any(hint in lowered for hint in _PARAM_ERROR_HINTS):
        return False
    if any(marker in lowered for marker in _CAPABILITY_MARKERS):
        return True
    return (
        any(hint in lowered for hint in _CAPABILITY_TOOL_HINTS)
        and any(neg in lowered for neg in _CAPABILITY_NEGATIVE)
    )


# 主请求 400 里指向具体工具索引的写法：Anthropic / litellm JSON / 校验器
_TOOL_INDEX_PATTERNS = (
    re.compile(r"tools\[(\d+)\]"),
    re.compile(r"\btools\.(\d+)\b"),
)


def classify_rejected_server_tool(exc: BaseException, tool_schemas=None) -> str | None:
    """主请求 400 是否由服务端联网工具引起；是则返回工具名（web_search / web_fetch）。

    两类证据（都只在 HTTP 400 时生效）：
    - 错误按索引点名工具（``tools[18].type``）：索引映射回实际下发的 ``tool_schemas``，
      命中服务端联网工具即认定。典型场景：网关把普通 function 工具 ``web_search``
      误改写成内置 ``web_search_preview``，上游拒绝。
    - 错误文本按能力缺失判定（``_is_capability_missing``）且提到某个服务端工具名。
    """
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and status != 400:
        return None
    text = _exception_text(exc)
    lowered = text.lower()
    if not lowered:
        return None
    schemas = tool_schemas if isinstance(tool_schemas, list) else []
    for pattern in _TOOL_INDEX_PATTERNS:
        match = pattern.search(lowered)
        if not match:
            continue
        idx = int(match.group(1))
        if 0 <= idx < len(schemas):
            item = schemas[idx]
            name = item.get("name") if isinstance(item, dict) else None
            # 索引 authoritative：点名的不是服务端联网工具就不再按文本猜
            return name if name in SERVER_TOOL_NAMES else None
    if _is_capability_missing(text):
        hits = [n for n in ("web_search", "web_fetch") if n in lowered]
        if len(hits) == 1:
            return hits[0]
    return None


# ── 响应解析 ─────────────────────────────────────────────────────


@dataclass
class _Collected:
    """从辅助响应中提取的结构化内容。"""

    hits: list[dict] = field(default_factory=list)
    fetched: list[dict] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    error: str = ""
    seen_blocks: set[str] = field(default_factory=set)
    invoked_tools: set[str] = field(default_factory=set)
    citations: list[dict] = field(default_factory=list)
    calls: list[dict] = field(default_factory=list)


def _citation_fields(citation: dict) -> dict:
    """url_citation 既可能是扁平字段，也可能嵌在 ``url_citation`` 子对象里。"""
    nested = citation.get("url_citation")
    if isinstance(nested, dict):
        return nested
    return citation


def _collect_call(call: dict, out: _Collected) -> None:
    """消费归一化的 ``server_tool_call``（Responses web_search_call / Chat calls[]）。"""
    action = call.get("action") if isinstance(call.get("action"), dict) else {}
    kind = str(call.get("kind") or action.get("type") or "")
    status = str(call.get("status") or "")
    if status == "failed":
        err = call.get("error")
        if isinstance(err, dict):
            code = err.get("code") or err.get("message") or ""
        else:
            code = err or ""
        out.error = out.error or str(code or "failed")
        return

    sources = call.get("sources")
    if not isinstance(sources, list) or not sources:
        action_sources = action.get("sources")
        sources = action_sources if isinstance(action_sources, list) else []
    for source in sources:
        if isinstance(source, dict):
            out.hits.append(source)

    # page 可能在 call 顶层（DeepSeek Chat calls[]）或 action 内（Responses action.page）
    page = call.get("page")
    if not isinstance(page, dict) or not page.get("url"):
        action_page = action.get("page")
        page = action_page if isinstance(action_page, dict) else None
    if (not isinstance(page, dict) or not page.get("url")) and isinstance(action.get("url"), str):
        page = {"url": action["url"]}
    if isinstance(page, dict) and page.get("url"):
        title = str(page.get("title") or "")
        out.fetched.append({
            "url": page.get("url"),
            "title": title,
            "published_at": page.get("published_at"),
            "content": {"title": title},
            "signature": call.get("signature") or action.get("signature") or "",
            "kind": kind,
        })
        if kind != "read_link":
            # deep_search 的 open_page / find_in_page 页面也算搜索命中
            out.hits.append({"url": page.get("url"), "title": title})


def _collect(response) -> _Collected:
    """提取搜索结果、抓取结果、文本摘要、错误码、结构化块类型与调用过的工具名。

    结构化结果块是判断「上游到底有没有执行服务端工具」的唯一可靠信号；
    ``server_tool_use`` / ``server_tool_call`` 则用于区分「模型没调工具」与
    「调了但没拿到结果」。
    """
    out = _Collected()
    for block in response.content:
        if isinstance(block, TextBlock):
            if block.text:
                out.texts.append(block.text)
            continue
        if not isinstance(block, ServerBlock):
            continue
        raw = block.raw if isinstance(block.raw, dict) else {}
        block_type = raw.get("type")
        content = raw.get("content")
        if block_type == "server_tool_use":
            name = str(raw.get("name") or "")
            if name:
                out.invoked_tools.add(name)
        elif block_type == "web_search_tool_result":
            out.seen_blocks.add(block_type)
            # 成功时 content 是数组；失败时是错误对象（HTTP 仍 200）
            if isinstance(content, list):
                out.hits.extend(item for item in content if isinstance(item, dict))
            elif isinstance(content, dict):
                out.error = out.error or str(content.get("error_code") or "")
        elif block_type == "web_fetch_tool_result":
            out.seen_blocks.add(block_type)
            if isinstance(content, dict):
                if content.get("type") == "web_fetch_result":
                    out.fetched.append(content)
                elif content.get("error_code"):
                    out.error = out.error or str(content["error_code"])
        elif block_type == "server_tool_call":
            out.seen_blocks.add(block_type)
            out.calls.append(raw)
            _collect_call(raw, out)
        elif block_type == "url_citations":
            out.seen_blocks.add(block_type)
            for citation in raw.get("citations") or []:
                if isinstance(citation, dict):
                    out.citations.append(citation)
    return out


# ── 工具基类 ─────────────────────────────────────────────────────


class ServerWebToolBase(Tool):
    """服务端联网工具包装基类：按方言候选顺序发辅助请求并解析结果。"""

    is_server_web_tool = True
    tool_role = ""  # "search" / "fetch"
    system_prompt = ""
    max_snippet_chars = 500
    # 摘要回传主对话前的字符上限：输出 token 上限交给模型配置后，这里是
    # 唯一约束，防止啰嗦摘要把几万字符塞进主上下文
    max_summary_chars = 4000
    # 结果整体输出上限（搜索结果列表 / 抓取正文）
    max_total_chars = 12000

    def __init__(
        self,
        *,
        model_provider: Callable[[], Any] | None = None,
        capability_missing_handler: Callable[[], None] | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._model_provider = model_provider
        self._capability_missing_handler = capability_missing_handler

    # ── runner 接线 ──────────────────────────────────────────────

    def set_model_provider(self, provider: Callable[[], Any]) -> None:
        """注入「当前实时模型」读取器（runner 切模型后立即生效）。"""
        self._model_provider = provider

    def set_capability_missing_handler(self, handler: Callable[[], None]) -> None:
        """注入能力缺失回调：runner 收到后重算工具可见性，后续轮次不再下发。"""
        self._capability_missing_handler = handler

    # ── 方言钩子 ────────────────────────────────────────────────

    def _wire_tools(self, dialect: str, gateway_marker: bool = False) -> list[dict]:  # pragma: no cover - 子类实现
        raise NotImplementedError

    def _request_extra(self, dialect: str) -> dict[str, Any]:
        """方言专属的辅助请求参数（如 Responses 的 include）。"""
        return {}

    def _system_prompt(self, dialect: str) -> str:
        return self.system_prompt

    def _request_system(self, dialect: str, gateway_marker: bool = False) -> str | list[str]:
        """辅助请求的 system：第三方网关原生方言需带 Claude Code 标记块列表。"""
        prompt = self._system_prompt(dialect)
        if gateway_marker:
            return [CLAUDE_CODE_MARKER, prompt]
        return prompt

    def _format_response(self, response, dialect: str, **kwargs) -> ToolResult:  # pragma: no cover
        raise NotImplementedError

    # ── 执行 ────────────────────────────────────────────────────

    def execute(self, **kwargs) -> ToolResult:  # pragma: no cover - 子类实现
        raise NotImplementedError

    def _candidates(self, model) -> list[str]:
        if self.tool_role == TOOL_SEARCH:
            return capabilities.available_search_dialects(model)
        return capabilities.available_read_url_dialects(model)

    def _refresh_visibility(self) -> None:
        handler = self._capability_missing_handler
        if callable(handler):
            try:
                handler()
            except Exception:  # noqa: BLE001
                logger.exception(f"[{self.name}] 刷新工具可见性失败")

    def _aux_reasoning(self, model, dialect: str, gateway_marker: bool) -> str:
        """辅助请求的思考档位：默认 off；网关 web_fetch 需开启思考。

        辅助调用只消费摘要文本，思考没有消费者：默认关闭 thinking（普通搜索，
        避免每次调用都触发最多约 20 步的深度搜索）。第三方网关的 web_extractor
        在关闭思考时返回 400（Normal mode does not support web_extractor），
        此时沿用模型档位（配置为 off 时升到 low）。
        """
        if gateway_marker and dialect == ANTHROPIC_WEB_FETCH:
            level = resolve_level(model, getattr(model, "reasoning", None))
            return "low" if level == "off" else level
        return "off"

    def _run(self, user_text: str, **format_kwargs) -> ToolResult:
        model = self._model_provider() if callable(self._model_provider) else None
        if model is None:
            return ToolResult("Error: no model is available for the current session", error=True)
        candidates = self._candidates(model)
        if not candidates:
            return ToolResult(
                "Error: server-side web tools are not available for the current model/protocol.",
                error=True,
            )

        last_error: ToolResult | None = None
        for dialect in candidates:
            gateway_marker = capabilities.needs_claude_code_marker(model, dialect)
            reasoning = self._aux_reasoning(model, dialect, gateway_marker)
            try:
                client = create_llm_client(replace(model, reasoning=reasoning))
            except Exception as e:  # noqa: BLE001
                return ToolResult(f"Error: failed to create LLM client: {e}", error=True)
            try:
                try:
                    response = client.chat(
                        messages=[Message(role="user", content=user_text)],
                        system=self._request_system(dialect, gateway_marker),
                        tools=self._wire_tools(dialect, gateway_marker),
                        session_id=getattr(self.session, "session_id", "") or "",
                        **self._request_extra(dialect),
                    )
                except Exception as e:  # noqa: BLE001 —— 统一转成工具错误结果，不打断回合
                    text = _exception_text(e)
                    if _is_capability_missing(text):
                        capabilities.mark_unsupported(
                            model.name, dialect, self.tool_role,
                            base_url=getattr(model, "base_url", "") or "",
                        )
                        logger.warning(
                            f"[{self.name}] 模型 {model.name!r} 不支持服务端联网方言 {dialect}，已禁用: "
                            f"{text[:300]}"
                        )
                        self._refresh_visibility()
                        last_error = ToolResult(
                            f"Error: model {model.name!r} does not support server-side web tools "
                            f"(dialect {dialect}). Switch to a supported model, or use "
                            "browser_web_search / browser tools instead.",
                            error=True,
                        )
                        continue
                    return self._error_result(e, text)
                return self._format_response(response, dialect=dialect, **format_kwargs)
            finally:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
        return last_error or ToolResult("Error: server-side web tools failed", error=True)

    def _error_result(self, exc: BaseException, text: str) -> ToolResult:
        lowered = text.lower()
        if "no fallback model group" in lowered:
            # 网关侧配置问题（上游模型组缺 fallback），不是模型能力缺失：
            # 不标记不支持（那会掩盖「配置没配好」，30 分钟后重探仍是同一错）。
            logger.warning(
                f"[{self.name}] 网关未给上游模型组配置 fallback: {text[:300]}"
            )
            return ToolResult(
                "Error: the gateway has no fallback model group configured for this "
                "model (upstream routing error, not a tool/parameter problem). "
                "Use browser_web_search / browser tools instead, or ask the gateway "
                f"administrator to add a fallback. Details: {text[:400]}",
                error=True,
            )
        logger.warning(f"[{self.name}] 服务端联网请求失败: {text[:300]}")
        return ToolResult(f"Error: server-side web request failed: {text[:800]}", error=True)

    def _summary(self, texts: list[str]) -> str:
        text = "\n\n".join(t.strip() for t in texts if t.strip()).strip()
        if len(text) > self.max_summary_chars:
            text = text[: self.max_summary_chars].rstrip() + "\n\n[summary truncated]"
        return text


def _is_invoked(collected: _Collected) -> bool:
    return bool(collected.invoked_tools or collected.calls)


# ── 搜索工具 ─────────────────────────────────────────────────────


class ServerWebSearchTool(ServerWebToolBase):
    """全局服务端联网搜索（客户端包装）。"""

    name = "web_search"
    tool_role = TOOL_SEARCH
    prompt_guidelines = (
        "For web search, prefer this tool when available: it runs server-side and is faster than browser-based search. "
        "If it is unavailable or returns an error, fall back to browser_web_search / browser tools.",
    )
    system_prompt = (
        "You are an assistant performing a web search tool use. "
        "Use the available web search tool for the query instead of answering "
        "from prior knowledge, then answer concisely, grounded in the search results."
    )
    description = (
        "Search the live web with the model provider's server-side search. "
        "Returns result titles, URLs and snippets plus a short summary. "
        "Cite sources as markdown links when using the results."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search query string.",
            },
        },
        "required": ["query"],
    }
    concurrency_safe = True

    def _wire_tools(self, dialect: str, gateway_marker: bool = False) -> list[dict]:
        if dialect == ANTHROPIC_WEB_SEARCH:
            return [{"type": "web_search_20250305", "name": "web_search"}]
        if dialect == DEEPSEEK_ANTHROPIC:
            return [{"type": "deepseek_web_search", "name": "deepseek_web_search"}]
        if dialect in (DEEPSEEK_RESPONSES, DEEPSEEK_CHAT):
            return [{"type": "deepseek_web_search"}]
        if dialect == RESPONSES_WEB_SEARCH:
            return [{"type": "web_search"}]
        raise ValueError(f"unknown search dialect: {dialect}")

    def _request_extra(self, dialect: str) -> dict[str, Any]:
        if dialect == RESPONSES_WEB_SEARCH:
            return {"include": ["web_search_call.action.sources"]}
        return {}

    def execute(self, query: str = "", **kwargs) -> ToolResult:
        query = (query or "").strip()
        if not query:
            return ToolResult("Error: query is required", error=True)
        return self._run(f"Perform a web search for the query: {query}", query=query)

    def _format_response(self, response, dialect: str = "", query: str = "", **kwargs) -> ToolResult:
        collected = _collect(response)
        if collected.error:
            return ToolResult(f"Error: server-side web search failed: {collected.error}", error=True)

        if dialect in _ANTHROPIC_PROTOCOL_DIALECTS:
            has_result = "web_search_tool_result" in collected.seen_blocks
        else:
            has_result = (
                "server_tool_call" in collected.seen_blocks or bool(collected.citations)
            )
        if not has_result:
            # 只有文本、没有结构化结果：不能当成功。区分「没调工具」与「调了没结果」。
            reason = (
                "the assistant started the search but no structured result came back"
                if _is_invoked(collected)
                else "the assistant did not invoke the server-side search"
            )
            return ToolResult(
                f"Error: server-side web search returned no structured result ({reason}). "
                "The endpoint may be unreachable or temporarily failing; "
                "retry or use browser_web_search / browser instead.",
                error=True,
            )

        raw_hits = list(collected.hits)
        for citation in collected.citations:
            fields = _citation_fields(citation)
            url = str(fields.get("url") or "").strip()
            if url:
                raw_hits.append({"url": url, "title": fields.get("title") or ""})

        unique: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for item in raw_hits:
            url = str(item.get("url") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            title = str(item.get("title") or "").strip() or "(untitled)"
            snippet = str(item.get("snippet") or "").strip()
            if len(snippet) > self.max_snippet_chars:
                snippet = snippet[: self.max_snippet_chars] + "..."
            unique.append((title, url, snippet))

        lines: list[str] = []
        total = 0
        for idx, (title, url, snippet) in enumerate(unique, 1):
            block = f"{idx}. {title}\n   {url}"
            if snippet:
                block += f"\n   {snippet}"
            if lines and total + len(block) + 1 > self.max_total_chars:
                omitted = len(unique) - (idx - 1)
                lines.append(f"... [{omitted} more results omitted: output length limit]")
                break
            lines.append(block)
            total += len(block) + 1

        summary = self._summary(collected.texts)
        if getattr(response, "stop_reason", "") in _TRUNCATION_STOP_REASONS and summary:
            summary += "\n\n[summary truncated by server-side output limit]"
        if not lines and not summary:
            return ToolResult("Error: server-side web search returned no content", error=True)

        parts = [
            f"Search results for: {query}\n\n" + "\n".join(lines)
            if lines
            else "No search result links were returned by the server."
        ]
        if summary:
            # 摘要由服务端模型生成，可能引用未列出的页面；零命中时它就是模型的直接回答
            if lines:
                parts.append(
                    "Summary (server-side; may cite pages not listed above):\n" + summary
                )
            else:
                parts.append("Assistant answer without search results:\n" + summary)
        return ToolResult(
            _wrap_untrusted("\n\n".join(parts)),
            meta={"num_results": len(unique)},
        )


# ── 读网页工具 ───────────────────────────────────────────────────


class ServerWebFetchTool(ServerWebToolBase):
    """全局服务端网页读取（客户端包装）。"""

    name = "web_fetch"
    tool_role = TOOL_FETCH
    prompt_guidelines = (
        "For reading a specific URL, prefer this tool when available. "
        "If it is unavailable or fails, use browser tools (e.g. browser_navigate + browser_extract).",
    )
    system_prompt = (
        "You are an assistant that reads web pages. When asked to read a URL, "
        "you must use the available web fetch tool instead of answering from prior "
        "knowledge, then summarize the page content concisely."
    )
    description = (
        "Read a specific URL with the model provider's server-side fetcher. "
        "Anthropic models return the page text; DeepSeek models return the page title plus a "
        "short summary (raw page text is not returned). Some pages (anti-bot, JS-rendered, "
        "PDF, or unreachable) may fail; fall back to browser tools."
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "Absolute http(s) URL to read.",
            },
        },
        "required": ["url"],
    }
    concurrency_safe = True

    # Anthropic web_fetch 请求的正文 token 上限
    max_content_tokens = 8000

    # 上游错误码 → 可能原因（同一码背后有多种现实，只做提示不做断言）
    _ERROR_HINTS = {
        "url_not_allowed": "blocked by the server-side fetcher's policy",
        "url_not_accessible": (
            "not accessible from the fetcher: 404, anti-bot, binary, too large, "
            "or unreachable from its network"
        ),
        "url_not_in_prior_context": "the URL must appear in the prior conversation context",
        "url_too_long": "the URL exceeds the server-side length limit (250 characters)",
        "too_many_requests": "rate limited by the server-side fetcher; retry later",
        "unsupported_content_type": "the page is not text/HTML/PDF (or requires JavaScript)",
        "content_too_large": "the page content exceeds the server-side size limit",
        "invalid_tool_input": "the URL was rejected as invalid",
        "max_uses_exceeded": "the server-side fetch limit was reached",
        "unavailable": "the server-side fetcher is temporarily unavailable",
    }

    def _wire_tools(self, dialect: str, gateway_marker: bool = False) -> list[dict]:
        if dialect == ANTHROPIC_WEB_FETCH:
            tools = [{
                "type": "web_fetch_20250910",
                "name": "web_fetch",
                "max_uses": 1,
                "max_content_tokens": self.max_content_tokens,
            }]
            if gateway_marker:
                # 网关上游要求 web_extractor 与 web_search 在同一请求中声明，否则 400
                tools.insert(0, {"type": "web_search_20250305", "name": "web_search"})
            return tools
        if dialect == DEEPSEEK_ANTHROPIC:
            return [{"type": "deepseek_read_url", "name": "deepseek_read_url"}]
        if dialect in (DEEPSEEK_RESPONSES, DEEPSEEK_CHAT):
            return [{"type": "deepseek_read_url"}]
        raise ValueError(f"unknown fetch dialect: {dialect}")

    def execute(self, url: str = "", **kwargs) -> ToolResult:
        url = (url or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ToolResult("Error: url must be an absolute http(s) URL", error=True)
        # 抓取在第三方服务端进行：凭证会外发，内网地址对方也到不了
        if parsed.username or parsed.password:
            return ToolResult("Error: url must not contain credentials (user:pass@)", error=True)
        if _is_local_host((parsed.hostname or "").strip("[]").lower()):
            return ToolResult(
                "Error: url points to a local/private address; use browser instead",
                error=True,
            )
        return self._run(
            f"Use the available web fetch tool to read this URL and summarize the page: {url}",
            url=url,
        )

    @staticmethod
    def _pick_page(fetched: list[dict]) -> dict:
        for entry in fetched:
            if str(entry.get("kind") or "") == "read_link":
                return entry
        return fetched[0] if fetched else {}

    def _format_response(self, response, dialect: str = "", url: str = "", **kwargs) -> ToolResult:
        collected = _collect(response)
        if collected.error:
            hint = self._ERROR_HINTS.get(collected.error.lower(), "")
            suffix = f" ({hint})" if hint else ""
            return ToolResult(
                f"Error: server-side read URL failed: {collected.error}{suffix}",
                error=True,
            )

        if dialect in _ANTHROPIC_PROTOCOL_DIALECTS:
            has_result = "web_fetch_tool_result" in collected.seen_blocks
        else:
            has_result = "server_tool_call" in collected.seen_blocks
        if not has_result:
            # 自述“工具不可用/我读不到”不是抓取结果；区分“没发起抓取”与
            # “发起了但没拿到结构化结果”。
            if _is_invoked(collected):
                reason = (
                    "the fetch was started but the endpoint returned no "
                    "structured fetch result (it may have answered in plain text)"
                )
            else:
                reason = (
                    "the model answered in text instead of starting the "
                    "server-side fetch, so there is no fetch result; this "
                    "does not prove the page is unreachable"
                )
            return ToolResult(
                f"Error: server-side read URL failed: {reason}. "
                "Retry, or use browser for JS-rendered or blocked pages.",
                error=True,
            )

        page = self._pick_page(collected.fetched)
        page_url = str(page.get("url") or "").strip()
        if not page_url or page_url.lower() in _GATEWAY_FETCH_PLACEHOLDER_URLS:
            # 网关返回的 url 是 about:blank 占位时，回退到请求的 URL
            page_url = url
        content = page.get("content") if isinstance(page.get("content"), dict) else {}
        title = str(content.get("title") or page.get("title") or "").strip()
        if title == _GATEWAY_FETCH_PLACEHOLDER_TITLE:
            title = ""

        # Anthropic web_fetch 直接返回文档正文（text）；PDF(base64) v1 不解析
        source = content.get("source") if isinstance(content.get("source"), dict) else {}
        page_text = ""
        if source:
            if source.get("type") == "base64" or "pdf" in str(source.get("media_type") or "").lower():
                return ToolResult(
                    "Error: the fetched page is a PDF (base64 document); web_fetch does not "
                    "parse PDF content in this version. Use browser/pdf2markdown instead.",
                    error=True,
                )
            page_text = str(source.get("data") or "").strip()
            if page_text.startswith(_GATEWAY_FETCH_TEXT_PREFIX):
                page_text = page_text[len(_GATEWAY_FETCH_TEXT_PREFIX):].strip()
            if len(page_text) > self.max_total_chars:
                page_text = (
                    page_text[: self.max_total_chars].rstrip()
                    + "\n\n[page text truncated: output length limit]"
                )

        summary = self._summary(collected.texts)
        if getattr(response, "stop_reason", "") in _TRUNCATION_STOP_REASONS and summary:
            summary += "\n\n[summary truncated by server-side output limit]"
        if not summary and not collected.fetched and not page_text:
            return ToolResult("Error: the server could not read the URL", error=True)

        parts = [f"URL: {page_url}"]
        if title:
            parts.append(f"Title: {title}")
        if page_text:
            parts.append("Content:\n" + page_text)
        elif summary and dialect in _DEEPSEEK_DIALECTS:
            parts.append(
                "Summary (server-side model summary; raw page text not returned):\n" + summary
            )
        elif summary:
            parts.append("Summary (server-side; page text was not returned):\n" + summary)
        else:
            parts.append("(No page text was returned; only metadata is available.)")
        return ToolResult(_wrap_untrusted("\n".join(parts)))