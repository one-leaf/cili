"""Browser web search tool - 使用本地浏览器进行网页搜索（browser_web_search）。

所有浏览器管理已委托给 BrowserService，本工具只负责：
1. 构建搜索 URL（支持 Bing 和 Google）
2. 调用 service 进行导航和提取
3. 解析和格式化搜索结果

Tab 管理：每个会话复用一个专用搜索 tab，连续搜索在它上面重新导航；
tab 来自 BrowserService 的固定页池（长期不活动会被原地回收为空闲页），
不再每次搜索临时开/关 tab。
"""

from __future__ import annotations

import json
from urllib.parse import quote_plus

from core.tools.base import UNTRUSTED_DATA_BEGIN, UNTRUSTED_DATA_END, Tool
from core.tools.result import ToolResult

# 搜索引擎配置
SEARCH_CONFIGS = {
    "bing": {
        "name": "Bing",
        "url_template": "https://cn.bing.com/search?q={query}",
        "wait_selector": ".b_algo",
        "error_domain": "Bing",
        # time_range 映射：OneDay/OneWeek/OneMonth/OneYear → Bing filters 参数
        "time_range_map": {
            "OneDay": 'ex1:"ez1"',
            "OneWeek": 'ex1:"ez2"',
            "OneMonth": 'ex1:"ez3"',
            "OneYear": 'ex1:"ez4"',
        },
    },
    "google": {
        "name": "Google",
        "url_template": "https://www.google.com/search?q={query}",
        "wait_selector": "#rso",
        "error_domain": "Google",
        # time_range 映射：OneDay/OneWeek/OneMonth/OneYear → Google tbs 参数
        "time_range_map": {
            "OneDay": "qdr:d",
            "OneWeek": "qdr:w",
            "OneMonth": "qdr:m",
            "OneYear": "qdr:y",
        },
    },
}


class WebSearchTool(Tool):
    name = "browser_web_search"
    # 归入浏览器工具组，tool_search("browser") 整组激活时一并加载
    group = "browser"
    prompt_guidelines = (
        "Use this when server-side web_search is unavailable or its results are insufficient.",
    )
    description = (
        "Search the web using a local browser with Bing or Google. Returns search result snippets "
        "(titles, URLs, and brief descriptions) — NOT full page content. "
        "To read the full content of a specific page, use the browser tool "
        "to visit the URL directly. "
        "Search results are extracted from a reusable tab in the browser's fixed tab pool; use the browser tool on a result URL for full content. "
        "The search engine is configured in system settings (default: Bing). "
        "Use time_range to filter results by recency."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search query string.",
            },
            "max_results": {
                "type": "integer",
                "description": "Maximum number of results to return (default: 30).",
            },
            "time_range": {
                "type": "string",
                "enum": ["OneDay", "OneWeek", "OneMonth", "OneYear"],
                "description": "Filter results by time range: 'OneDay' (past 24h), 'OneWeek', 'OneMonth', 'OneYear'. Omit for all results.",
            },
        },
        "required": ["query"],
    }

    def __init__(self, *args, config=None, **kwargs):
        super().__init__(*args, **kwargs)
        # 注册表注入的全局配置；独立构造（测试）时退回默认搜索源
        self._config = config

    def _session_key(self) -> str:
        """实时读取会话标识（runner 可在构造后 attach/切换会话）。"""
        session = getattr(self, "session", None)
        sid = getattr(session, "session_id", "") if session is not None else ""
        if not sid:
            sid = getattr(self, "workspace_uuid", "") or ""
        return str(sid) or "default"

    def _engine(self) -> str:
        system = getattr(self._config, "system", None) if self._config else None
        return getattr(system, "search_engine", "bing") or "bing"

    def execute(
        self,
        query: str,
        max_results: int = 30,
        time_range: str | None = None,
    ) -> ToolResult:
        """使用浏览器访问搜索引擎进行搜索（在所属会话的作用域内）。"""
        if not query:
            return ToolResult("Error: query is required", error=True)

        from core.browser.browser_service import get_service

        service = get_service()
        scope = getattr(service, "session_scope", None)
        if scope is None:
            return self._execute_search(service, query, max_results, time_range)
        # 搜索 tab 与 browser 工具一样按会话隔离：不同会话的搜索各自排队、
        # 各自开 tab，不再全部挤在 default worker 上互相踩踏。
        with scope(self._session_key()):
            return self._execute_search(service, query, max_results, time_range)

    def _execute_search(
        self,
        service,
        query: str,
        max_results: int,
        time_range: str | None,
    ) -> ToolResult:
        """执行搜索（调用方已标注会话作用域）。"""

        # 限制结果数量（强制转int，防止LLM传字符串）
        try:
            max_results = int(max_results)
        except (ValueError, TypeError):
            max_results = 30
        max_results = min(max(1, max_results), 30)

        # 验证 time_range
        valid_time_ranges = {"OneDay", "OneWeek", "OneMonth", "OneYear"}
        if time_range and time_range not in valid_time_ranges:
            return ToolResult(
                f"Error: invalid time_range '{time_range}'. Must be one of: {', '.join(sorted(valid_time_ranges))}",
                error=True,
            )

        if not service.is_running():
            return ToolResult("Error: Browser service not available", error=True)

        # 获取搜索引擎配置
        engine = self._engine()
        search_config = SEARCH_CONFIGS.get(engine, SEARCH_CONFIGS["bing"])
        engine_name = search_config["name"]
        error_domain = search_config["error_domain"]

        # 构建搜索 URL
        search_url = search_config["url_template"].format(query=quote_plus(query))

        # 添加时间范围过滤
        if time_range:
            time_range_map = search_config.get("time_range_map", {})
            time_filter = time_range_map.get(time_range)
            if time_filter:
                if engine == "bing":
                    search_url += f"&filters={time_filter}"
                elif engine == "google":
                    search_url += f"&tbs={time_filter}"

        # reuse_tab：浏览器服务从固定页池按轮询顺序借一个辅助 tab 抓取搜索结果
        # （不占用会话当前浏览页），不自己缓存索引——池回收后旧索引可能已分配
        # 给别的会话。搜索页的广告/统计子资源经常永远不结束，等 load 会白烧 60s；
        # 用 domcontentloaded + 20s，随后仍由 wait_for(.b_algo/#rso) 判定结果页。
        nav_result = service.navigate(
            search_url, wait_until="domcontentloaded", timeout_ms=20000,
            reuse_tab=True,
        )
        if nav_result.error:
            return ToolResult(f"Error: failed to access {error_domain}: {nav_result.output}", error=True)

        tab_index = nav_result.meta.get("tab_index") if nav_result.meta else None

        # 等待搜索结果加载（使用同一个 tab）
        wait_result = service.wait_for(search_config["wait_selector"], timeout=15000, tab_index=tab_index)
        if wait_result.error:
            # 偶发未渲染（反爬拦截/慢加载）：reload 后重等一次，仍失败才报错。
            # reload 本身失败就直接返回，不再白等一个 15 秒周期。
            reload_result = service.reload(tab_index=tab_index)
            if reload_result.error:
                return ToolResult(
                    f"Error: search page failed to load (reload failed): {reload_result.output}",
                    error=True,
                )
            wait_result = service.wait_for(search_config["wait_selector"], timeout=15000, tab_index=tab_index)
        if wait_result.error:
            # 结果页没加载出来（反爬拦截/超时），明确报错而非让 LLM 看到 "Found 0 results"
            return ToolResult(
                f"Error: search page failed to load (possibly blocked by anti-bot or timeout): {wait_result.output}",
                error=True,
            )

        # 根据搜索引擎使用不同的 JS 提取代码
        if engine == "google":
            js_code = self._get_google_js(max_results)
        else:
            js_code = self._get_bing_js(max_results)

        # 执行 JS（使用同一个 tab）
        extract_result = service.execute_script(js_code, tab_index=tab_index)

        if extract_result.error:
            return ToolResult(f"Error: failed to extract results: {extract_result.output}", error=True)

        # 解析 JSON 结果
        try:
            output = extract_result.output
            if output.startswith("JavaScript result:"):
                output = output[len("JavaScript result:"):].strip()
            if '{' in output:
                json_start = output.index('{')
                output = output[json_start:]
            data = json.loads(output)
        except (json.JSONDecodeError, ValueError) as e:
            return ToolResult(f"Error: failed to parse results: {e}\n\nRaw output: {extract_result.output[:500]}", error=True)

        # 格式化输出
        num_results = len(data.get("results", []))
        output_lines = [
            f"Search results for: {query}",
            f"Engine: {engine_name}",
            f"URL: {data.get('url', '')}",
            f"Found {num_results} results",
        ]

        output_lines.append("")

        for i, result in enumerate(data.get('results', []), 1):
            output_lines.append(f"{i}. {result.get('title', 'No title')}")
            output_lines.append(f"   {result.get('url', '')}")
            if result.get('snippet'):
                output_lines.append(f"   {result['snippet']}")
            output_lines.append("")

        # 如果结果为 0 且有调试信息，附加到输出
        debug = data.get('_debug')
        if not data.get('results') and debug:
            output_lines.append("[Debug Info]")
            output_lines.append(f"  #rso exists: {debug.get('rsoExists', 'N/A')}")
            output_lines.append(f"  .g elements: {debug.get('gCount', 'N/A')}")
            body_text = debug.get('bodyText', '')[:300]
            if body_text:
                output_lines.append(f"  Page text preview: {body_text}")

        # 提示：以上为搜索结果摘要，如需完整内容请用 browser 工具访问
        if data.get('results'):
            urls_hint = (
                "\n提示：以上仅为搜索摘要（snippet）。如需获取某页面的完整内容，"
                "请使用 browser 工具直接访问对应的 URL。"
            )
            output_lines.append(urls_hint.strip())

        return ToolResult(
            UNTRUSTED_DATA_BEGIN + "\n".join(output_lines) + UNTRUSTED_DATA_END,
            meta={"num_results": num_results},
        )

    def _get_bing_js(self, max_results: int) -> str:
        """Generate JavaScript for extracting Bing search results."""
        return f"""
        (() => {{
            const results = [];
            const items = document.querySelectorAll('.b_algo');

            for (let i = 0; i < Math.min(items.length, {max_results}); i++) {{
                const item = items[i];
                const titleElem = item.querySelector('h2 a');
                const title = titleElem ? titleElem.textContent.trim() : '';
                const url = titleElem ? titleElem.href : '';
                const snippetElem = item.querySelector('.b_caption p');
                const snippet = snippetElem ? snippetElem.textContent.trim() : '';

                if (title && url) {{
                    results.push({{
                        title: title,
                        url: url,
                        snippet: snippet
                    }});
                }}
            }}

            return {{
                url: window.location.href,
                results: results,
                totalFound: items.length
            }};
        }})()
        """

    def _get_google_js(self, max_results: int) -> str:
        """Generate JavaScript for extracting Google search results."""
        return f"""
        (() => {{
            const results = [];

            // Method 1: standard .g class selector
            let items = document.querySelectorAll('#rso > div.g, #rso .g, div[data-hveid] > div.g');

            // Method 2: fallback - find all h3 in #rso and trace up to their result container
            if (items.length === 0) {{
                const rso = document.querySelector('#rso');
                if (rso) {{
                    // Each direct child div of #rso that contains an h3 is likely a result
                    items = rso.querySelectorAll(':scope > div');
                    items = Array.from(items).filter(el => el.querySelector('h3'));
                }}
            }}

            for (let i = 0; i < Math.min(items.length, {max_results}); i++) {{
                const item = items[i];

                // Title: always in h3
                const titleElem = item.querySelector('h3');
                if (!titleElem) continue;
                const title = titleElem.textContent.trim();
                if (!title) continue;

                // URL: anchor containing h3, or first non-google link
                let url = '';
                const anchorContainingH3 = titleElem.closest('a');
                if (anchorContainingH3) {{
                    url = anchorContainingH3.href;
                }} else {{
                    const allLinks = item.querySelectorAll('a[href]');
                    for (const link of allLinks) {{
                        if (link.href && !link.href.includes('google.com')) {{
                            url = link.href;
                            break;
                        }}
                    }}
                }}

                if (!url || url.includes('google.com/search')) continue;

                // Snippet: try multiple known selectors
                let snippet = '';
                const snippetSelectors = [
                    '[data-sncf]', '.VwiC3b', '.IsZvec', '.lEBKkf',
                    'span.aCOpRe', 'div[style*="-webkit-line-clamp"]'
                ];
                for (const sel of snippetSelectors) {{
                    const el = item.querySelector(sel);
                    if (el) {{
                        snippet = el.textContent.trim();
                        break;
                    }}
                }}

                results.push({{ title, url, snippet }});
            }}

            // Debug info when no results found
            const debugInfo = results.length === 0 ? {{
                rsoExists: !!document.querySelector('#rso'),
                gCount: document.querySelectorAll('.g').length,
                h3Count: document.querySelectorAll('#rso h3').length,
                bodyText: document.body.innerText.substring(0, 600)
            }} : null;

            return {{
                url: window.location.href,
                results: results,
                totalFound: results.length,
                _debug: debugInfo
            }};
        }})()
        """
