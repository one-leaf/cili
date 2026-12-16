"""TextbookSearchTool — 跨教材全文检索（FTS trigram）。"""

from __future__ import annotations

from core.textbooks import pack_store
from core.tools.result import ToolResult
from core.tools.textbook_base import TextbookToolBase


class TextbookSearchTool(TextbookToolBase):
    name = "textbook_search"
    description = (
        "Full-text search across all textbook chapters (about 8,800 "
        "chapters), for knowledge-point lookup across books and editions, e.g. "
        "'which textbooks explain 勾股定理'. Supports metadata filters to narrow "
        "the scope. Returns ranked hits with book metadata, chapter number/title "
        "and an excerpt around the match. Queries should be at least 3 characters "
        "(2-character queries fall back to a slower scan)."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "检索词，建议 ≥3 个汉字"},
            "stage": {"type": "string", "description": "限定学段（可选）"},
            "subject": {"type": "string", "description": "限定学科（可选）"},
            "grade": {"type": "string", "description": "限定年级（可选）"},
            "edition": {"type": "string", "description": "限定版本（可选）"},
            "book": {"type": "string", "description": "限定教材（id 前缀或书名关键词，可选）"},
            "limit": {"type": "integer", "description": "返回条数，默认 20，最大 50"},
        },
        "required": ["query"],
    }

    def execute(self, query: str = "", stage: str = "", subject: str = "",
                grade: str = "", edition: str = "", book: str = "",
                limit: int = 20, **_kwargs) -> ToolResult:
        try:
            limit = max(1, min(int(limit or 20), 50))
            filters = {"stage": stage, "subject": subject, "grade": grade,
                       "edition": edition, "book": book}
            hits = pack_store.PackStore().search(query, limit=limit, **filters)
            note = ""
            if not hits:
                # 多词回退：整串没命中时按空格拆词逐个检索再合并去重。否则
                # 「函数零点 二分法」这类自然提问会被判成"教材里没有"，给出假否定。
                terms = [t for t in str(query).split() if len(t) >= 2]
                if len(terms) > 1:
                    merged: dict[tuple, dict] = {}
                    for term in terms:
                        for h in pack_store.PackStore().search(term, limit=limit, **filters):
                            merged.setdefault((h.get("cid"), h.get("idx")), h)
                    hits = list(merged.values())[:limit]
                    if hits:
                        note = (f"（整串「{query}」无命中，已按空格拆成 "
                                f"{'、'.join(terms)} 分别检索并合并去重）")
            if not hits:
                return ToolResult(
                    f"没有包含「{query}」的章节。可换更短的关键词或减少筛选条件。")
            lines = [f"「{query}」命中 {len(hits)} 条：", ""]
            if note:
                lines.append(note)
                lines.append("")
            for h in hits:
                meta = "·".join(x for x in (h.get("stage"), h.get("subject"),
                                            h.get("edition"), h.get("grade"),
                                            h.get("volume")) if x)
                lines.append(
                    f"- {h['title']} ({meta}) 第{h['idx']}章 {h.get('ch_title', '')}")
                lines.append(f"  {h.get('snip', '')}")
                lines.append(f"  → textbook_read(book=\"{h['cid'][:8]}\", chapter={h['idx']})")
            return ToolResult("\n".join(lines), meta={"num_hits": len(hits)})
        except pack_store.PackUnavailable as e:
            return ToolResult(str(e), error=True)
        except ValueError as e:
            return ToolResult(str(e), error=True)
        except Exception as e:  # noqa: BLE001
            return ToolResult(f"检索失败: {e}", error=True)
