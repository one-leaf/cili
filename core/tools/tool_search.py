"""ToolSearchTool — search and activate deferred tools on demand.

Deferred tools are fully instantiated but their schemas are hidden from the LLM
by default. This tool returns their full schemas when the model queries for them
and triggers activation so the schemas are included in subsequent API calls.
"""

from __future__ import annotations

import difflib
import json
import re
from typing import Any

from core.tools.base import Tool
from core.tools.result import ToolResult

_CJK_ONLY_RE = re.compile(r"^[一-鿿]+$")
# 命中这些词时按工具组整组激活（而不是按 max_results 截断）
_GROUP_QUERIES = {"browser", "browser tools", "浏览器", "网页"}


def _term_variants(term: str) -> list[str]:
    """中文词组按 2 字切块（新增提单 → 新增/提单），英文/短词保持原样。"""
    if len(term) <= 2 or not _CJK_ONLY_RE.match(term):
        return [term]
    return [term[i:i + 2] for i in range(0, len(term), 2)]


class ToolSearchTool(Tool):
    name = "tool_search"
    description = (
        "Search or load tools and return their full schemas.\n"
        "Query forms:\n"
        "- \"select:Name\" or \"select:Name1,Name2\": load exact tools by name; "
        "\"select:browser_*\" loads every tool with that prefix.\n"
        "- Keywords: space-separated, OR'ed against tool name, aliases, and description; "
        "tools matching more keywords rank higher.\n"
        "- Group queries such as \"browser\" / \"browser tools\" / \"浏览器\" load the whole browser tool group.\n"
        "Deferred tools are activated on first load and stay active for the rest of the session; "
        "already-active tools are returned too. Use this to discover a tool before calling it "
        "or to remind yourself of a tool's parameters.\n"
        "Batch every tool you expect to need into one query (e.g. `select:a,b,c` or a "
        "prefix/group query) instead of loading tools one call at a time: each load changes "
        "the tool set, which invalidates the prompt cache for the next request."
    )

    # Injected by Agent._rebuild_tools after instantiation
    on_load: Any = None  # Callable[[list[str]], None] | None

    def __init__(self, cwd: str = ".", workspace_uuid: str = "", session=None, **_kwargs):
        super().__init__(cwd, workspace_uuid, session)
        # 实例级：类级可变默认值会被所有实例共享
        self.deferred_tools: list[Tool] = []
        # 当前接口/模型下所有可见工具（active + deferred）；未注入时回退 deferred
        self.searchable_tools: list[Tool] = []

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": (
                        "Keyword to search for (matched against tool name, search aliases, "
                        "and description). Space-separated keywords are OR'ed."
                    ),
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of results to return (default: 5).",
                },
            },
            "required": ["query"],
        }

    def execute(self, query: str, max_results: int = 5, **_kwargs) -> ToolResult:
        """Search deferred tools and activate matches."""
        if not query:
            return ToolResult("Error: query is required", error=True)

        raw_query = query.strip()
        tools = self.searchable_tools or self.deferred_tools
        unmatched: list[str] = []
        matches: list[Tool] = []

        if raw_query.lower().startswith("select:"):
            # 每个 token 都容忍重复的 select: 前缀（模型偶尔写成
            # "select:a,b,select:c"，把第二个 select: 当工具名）
            requested = [
                re.sub(r"^select:", "", p, flags=re.IGNORECASE)
                for p in re.split(r"[,\s]+", raw_query[len("select:"):].strip())
            ]
            requested = [p for p in requested if p]
            if not requested:
                return ToolResult("Error: query is required", error=True)
            seen: set[str] = set()
            for token in requested:
                if token.endswith("*"):
                    prefix = token[:-1].lower()
                    found = [t for t in tools if t.name.lower().startswith(prefix)]
                else:
                    found = [t for t in tools if t.name.lower() == token.lower()]
                if not found:
                    unmatched.append(token)
                    continue
                for tool in found:
                    if tool.name not in seen:
                        seen.add(tool.name)
                        matches.append(tool)
        else:
            # 多词查询按空白/下划线/连字符拆成 term，任一 term 命中 name /
            # search_keywords / description 即可（OR，命中越多排序越靠前）；中文长词
            # 再按 2 字切块，例如“新增提单”拆成“新增”+“提单”，避免整串子串匹配不到。
            terms = [t for t in re.split(r"[\s_\-/]+", raw_query.lower()) if t]
            if not terms:
                return ToolResult("Error: query is required", error=True)

            scored: list[tuple[int, int, Tool]] = []

            def _score(tok: str, name_lower: str, name_parts: list[str],
                       keywords: str, desc_first_line: str, desc: str) -> int:
                score = 0
                if tok == name_lower:
                    score = 100
                elif tok in name_lower:
                    score = 50
                elif any(tok in part for part in name_parts):
                    score = 30
                elif keywords and tok in keywords:
                    score = 25
                if tok in desc_first_line:
                    score = max(score, 20)
                elif tok in desc:
                    score = max(score, 10)
                return score

            for tool in tools:
                name_lower = tool.name.lower()
                name_parts = [p for p in name_lower.replace("_", " ").split()]
                desc = tool.description.lower()
                desc_first_line = tool.description.split("\n")[0].lower()
                keywords = " ".join(getattr(tool, "search_keywords", ()) or ()).lower()

                term_scores: list[int] = []
                for term in terms:
                    score = _score(term, name_lower, name_parts, keywords,
                                   desc_first_line, desc)
                    if not score:
                        chunks = _term_variants(term)
                        if len(chunks) > 1:
                            chunk_scores = [
                                _score(c, name_lower, name_parts, keywords,
                                       desc_first_line, desc)
                                for c in chunks
                            ]
                            if all(s > 0 for s in chunk_scores):
                                score = sum(chunk_scores) + 5
                    if score:
                        term_scores.append(score)

                if term_scores:
                    scored.append((len(term_scores), sum(term_scores), tool))

            # 命中关键词越多越靠前，其次按单工具得分
            scored.sort(key=lambda x: (-x[0], -x[1]))
            if raw_query.lower() in _GROUP_QUERIES:
                matches = [tool for tool in tools if getattr(tool, "group", "") == "browser"]
            else:
                matches = [tool for _, _, tool in scored[:max_results]]

        if not matches:
            available = [t.name for t in tools]
            hint = ""
            if unmatched:
                suggestions = difflib.get_close_matches(
                    unmatched[0], available, n=3, cutoff=0.4
                )
                if suggestions:
                    hint = f" Did you mean: {', '.join(suggestions)}?"
            return ToolResult(
                f"No tools matched query '{query}'.{hint} "
                "该工具可能已激活，可直接调用；否则换一个工具名或中文别名。 "
                f"Available tools: {', '.join(available)}"
            )

        # Build result with full schemas
        schemas = [tool.to_schema() for tool in matches]
        matched_names = [tool.name for tool in matches]
        deferred_names = {tool.name for tool in self.deferred_tools}
        newly = [name for name in matched_names if name in deferred_names]
        already = [name for name in matched_names if name not in deferred_names]

        # Activate only deferred matches; active matches are returned as-is
        if newly and self.on_load:
            self.on_load(newly)

        result_lines = [
            f"Found {len(matches)} tool(s) matching '{query}':",
            "",
        ]
        if unmatched:
            result_lines.append(f"Not found: {', '.join(unmatched)}")
            result_lines.append("")
        for schema in schemas:
            result_lines.append(f"### {schema['name']}")
            result_lines.append(f"Description: {schema['description']}")
            result_lines.append(f"Parameters: {json.dumps(schema['input_schema'], ensure_ascii=False, indent=2)}")
            result_lines.append("")

        if newly:
            result_lines.append(f"Tool(s) activated: {', '.join(newly)}")
        if already:
            result_lines.append(f"Already active: {', '.join(already)}")
        result_lines.append("You can now use these tools directly.")

        return ToolResult("\n".join(result_lines))
