"""TextbookReadTool — 读取教材某一章的正文。"""

from __future__ import annotations

from core.textbooks import pack_store
from core.tools.result import ToolResult
from core.tools.textbook_base import TextbookToolBase


class TextbookReadTool(TextbookToolBase):
    name = "textbook_read"
    concurrency_safe = True
    description = (
        "Read one chapter's full text from a textbook. Locate the chapter "
        "by its number (from textbook_outline) or by a keyword in its title. "
        "Content is returned verbatim; very long chapters are truncated with a "
        "note (raise max_chars to read more)."
    )
    parameters = {
        "type": "object",
        "properties": {
            "book": {"type": "string",
                     "description": "教材 id（8 位前缀即可）或书名关键词"},
            "chapter": {"type": "string",
                        "description": "章节文件序号（textbook_outline 输出里方括号的 [N]，"
                                       "不等于正文『第N章』的章号）或章节标题关键词（如 勾股）"},
            "max_chars": {"type": "integer", "minimum": 1000, "maximum": 60000,
                          "default": 8000,
                          "description": "正文最大字符数（1000–60000，默认 8000，超出按上限钳制；"
                                         "避免超过 1 万字符被落盘）；"
                                         "整章较长时建议先用 textbook_outline(chapter=...) "
                                         "定位小节，或用 textbook_search 取精确段落"},
        },
        "required": ["book", "chapter"],
    }

    def execute(self, book: str = "", chapter: str = "",
                max_chars: int = 8000, **_kwargs) -> ToolResult:
        try:
            store = self._store()
            found, error = self._resolve_book(book)
            if error:
                return error
            max_chars = max(1000, min(int(max_chars or 8000), 60000))
            title, body = store.read_chapter(found["cid"], chapter, max_chars)
            meta = "·".join(x for x in (found.get("stage"), found.get("subject"),
                                        found.get("edition"), found.get("grade"),
                                        found.get("volume")) if x)
            # 展示正文里的真实章标题；索引标题可能不带章号，不能用文件序号
            # 伪造「第N章」（文件 003.md 的正文可能是「第 11 章」）。
            heading = ""
            for line in body.splitlines():
                if line.startswith("# "):
                    heading = line[2:].strip()
                    break
            chapter_text = str(chapter or "").strip()
            looks_like_chapter = bool(
                heading
                and (title in heading
                     or (heading.startswith("第") and "章" in heading[:10]))
            )
            # 数字是章节文件序号，不是正文章号；looks_like_chapter 显示正文标题时
            # 也要带上文件序号，避免「chapter=3 → 第 11 章」被当成读错了章。
            file_no = f"（文件 #{chapter_text}）" if chapter_text.isdigit() else ""
            if looks_like_chapter:
                display = f"{heading}{file_no}"
            elif chapter_text.isdigit():
                display = f"章节文件 #{chapter_text} · {title}"
            else:
                display = title
            return ToolResult(
                f"【{found['title']}】({meta}) {display}\n\n{body}")
        except pack_store.PackUnavailable as e:
            return ToolResult(str(e), error=True)
        except ValueError as e:
            return ToolResult(str(e), error=True)
        except Exception as e:  # noqa: BLE001
            return ToolResult(f"读取章节失败: {e}", error=True)
