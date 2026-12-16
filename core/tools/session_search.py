"""SessionSearchTool — 跨会话搜索历史消息。

在当前工作区（workspace_uuid）的所有会话目录里按关键词检索 messages.jsonl，
返回命中的会话及其消息片段。只读，不修改任何会话文件。
"""

from __future__ import annotations

from datetime import datetime

from core.media.text_extract import real_user_text
from core.session.session import (
    MESSAGES_FILE,
    USER_TEXT_SKIP_META,
    read_jsonl,
    read_meta,
)
from core.tools.base import Tool
from core.tools.result import ToolResult
from core.ws.workspaces import get_workspace_sessions_dir


class SessionSearchTool(Tool):
    name = "session_search"
    concurrency_safe = True
    description = (
        "Search historical messages across all sessions in the current workspace.\n"
        "Useful to recall what was discussed or done in past sessions: what files were "
        "changed, what decisions were made, what the user previously asked for.\n"
        "Returns matching sessions (most recently updated first) with message snippets, "
        "roles, and session names."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Keyword to search for in message text (case-insensitive substring).",
            },
            "max_results": {
                "type": "integer",
                "description": "Maximum number of sessions to report (default: 5).",
            },
            "per_session": {
                "type": "integer",
                "description": "Maximum matching messages to show per session (default: 3).",
            },
        },
        "required": ["query"],
    }

    MAX_MESSAGES_SCANNED = 200_000  # 防御：单次扫描消息总数上限

    def execute(self, query: str, max_results: int = 5, per_session: int = 3, **_kwargs) -> ToolResult:
        query = (query or "").strip()
        if not query:
            return ToolResult("Error: query is required", error=True)
        if len(query) > 200:
            return ToolResult("Error: query too long (max 200 chars)", error=True)
        if max_results < 1:
            max_results = 1
        if per_session < 1:
            per_session = 1

        sessions_root = get_workspace_sessions_dir(self.workspace_uuid)
        if not sessions_root.is_dir():
            return ToolResult(f"No sessions directory found at {sessions_root}")

        sessions = []
        for p in sessions_root.iterdir():
            if p.is_dir() and (p / MESSAGES_FILE).is_file():
                sessions.append((p, read_meta(p)))
        sessions.sort(key=lambda item: self._updated_at(item[1]), reverse=True)

        needle = query.lower()
        results = []
        scanned = 0
        for sdir, meta in sessions:
            # 扫描预算耗尽后必须跳出外层，否则内层 break 后仍空转遍历剩余会话
            if len(results) >= max_results or scanned >= self.MAX_MESSAGES_SCANNED:
                break
            matches = []
            for line in read_jsonl(sdir / MESSAGES_FILE):
                if scanned >= self.MAX_MESSAGES_SCANNED:
                    break
                scanned += 1
                role = line.get("role", "?")
                line_meta = line.get("meta") if isinstance(line.get("meta"), dict) else {}
                if role == "user" and any(line_meta.get(k) for k in USER_TEXT_SKIP_META):
                    continue
                if role == "user":
                    has_injection = any(
                        line_meta.get(k)
                        for k in ("injected_blocks", "user_layer_blocks", "summary_block")
                    )
                    text = real_user_text(
                        {"role": "user", "content": line.get("content"), "_meta": line_meta},
                        join_all=True,
                    )
                    if not text and not has_injection:
                        # 工具结果等非文本 user 消息仍按原逻辑递归提取
                        text = self._extract_text(line.get("content"))
                else:
                    text = self._extract_text(line.get("content"))
                if text and needle in text.lower():
                    matches.append({
                        "seq": line.get("seq"),
                        "role": role,
                        "text": self._clip(text),
                    })
                    if len(matches) >= per_session:
                        break
            if matches:
                results.append({
                    "session_id": meta.get("session_id") or sdir.name,
                    "name": meta.get("name") or sdir.name,
                    "updated_at": self._updated_at_str(meta),
                    "matches": matches,
                })

        if not results:
            return ToolResult(
                f"No historical messages matched '{query}' "
                f"(scanned {scanned} message(s) across {len(sessions)} session(s)).",
                meta={"num_sessions": 0},
            )

        from core.tools.base import UNTRUSTED_DATA_BEGIN, UNTRUSTED_DATA_END

        lines = [f"Found matches for '{query}' in {len(results)} session(s):", ""]
        for r in results:
            lines.append(f"## {r['name']} (id: {r['session_id']}, updated: {r['updated_at']})")
            for m in r["matches"]:
                # 命中内容可能是已包裹过的跨会话消息；先剥掉内层标记，外层统一包一次。
                text = str(m['text']).replace(UNTRUSTED_DATA_BEGIN, "").replace(UNTRUSTED_DATA_END, "")
                lines.append(f"- [{m['role']} #{m['seq']}] {text}")
            lines.append("")
        lines.append(f"Scanned {scanned} message(s) across {len(sessions)} session(s).")
        # SEC-18：跨会话消息属于外部不可信数据，与 message_bus 保持一致
        return ToolResult(
            UNTRUSTED_DATA_BEGIN + "\n".join(lines) + UNTRUSTED_DATA_END,
            meta={"num_sessions": len(results)},
        )

    @staticmethod
    def _extract_text(content: object) -> str:
        """从消息 content（字符串或 block 列表）提取可搜索文本。"""
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        parts = []
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    t = block.get("text")
                    if isinstance(t, str):
                        parts.append(t)
                elif btype == "tool_use":
                    name = block.get("name")
                    if name:
                        parts.append(f"[tool:{name}]")
                elif btype == "tool_result":
                    parts.append(SessionSearchTool._extract_text(block.get("content")))
        return "\n".join(parts)

    @staticmethod
    def _clip(text: str, limit: int = 300) -> str:
        text = " ".join(text.split())
        if len(text) <= limit:
            return text
        return text[:limit] + "…"

    @staticmethod
    def _updated_at(meta: dict) -> float:
        try:
            updated = (meta.get("metadata") or {}).get("updated_at", "")
            return datetime.strptime(updated, "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:
            return 0.0

    @staticmethod
    def _updated_at_str(meta: dict) -> str:
        return (meta.get("metadata") or {}).get("updated_at", "")
