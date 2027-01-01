"""Memory tool (v3) - delegate to MemoryStore/Journal.

Actions: store / find / read / update / delete / list / stat / consolidate / maintain.
Data model: entries/{type}/{name}.md + journal.jsonl/.cursor.
定位键是 name（slug，全局唯一），不再按 title 全目录搜索。
"""

from __future__ import annotations

import json
from typing import Any

from core.memory.memory_journal import Journal
from core.memory.memory_store import (
    MAX_DESCRIPTION_LEN,
    MEMORY_TYPES,
    SOURCES,
    MemoryStore,
)
from core.time_utils import now_str
from core.tools.base import UNTRUSTED_DATA_BEGIN, UNTRUSTED_DATA_END, Tool
from core.tools.result import ToolResult
from core.ws.workspace_layout import memory_session_state_dir
from core.ws.workspaces import get_workspace_data_dir


class MemoryTool(Tool):
    name = "memory"
    prompt_guidelines = (
        "Search memory first (find → read) when the task may depend on prior facts.",
        "Store only durable facts, preferences, techniques, or references; memory older than 30 days may be stale — verify before relying on it.",
        "When the user asks you to remember something, call memory(action='store', memory_type=..., ...) instead of only acknowledging; memory_type is REQUIRED for a new entry.",
    )
    description = (
        "**When the user asks you to remember something, call action='store' — do not only acknowledge.** "
        "For a new entry, action='store' REQUIRES memory_type (fact | preference | skill | reference).\n"
        "Long-term memory tool for storing, searching and managing the workspace's "
        "cross-session memory. Four memory types: fact (project facts/decisions), "
        "preference (user preferences/communication style), skill (reusable techniques), "
        "reference (external source leads). Each entry lives at entries/{type}/{name}.md "
        "with a globally-unique kebab-case 'name' (slug) as its locator. "
        "Use 'find' to list matching entries by frontmatter keyword, then 'read' to fetch "
        "the full body of an entry (marks it as used; usage is counted at most once per day)."
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["store", "find", "read", "update", "delete", "list", "stat",
                         "consolidate", "maintain", "archive", "restore"],
                "description": (
                    "Operation type. store (REQUIRES memory_type): create an entry, or merge into an existing "
                    "same-name entry (only passed fields are overwritten; omitted fields "
                    "keep their old values and are listed as 'Preserved'); find: list matching "
                    "entries by keyword; read: read an entry's full body; update: replace "
                    "content/metadata; delete: remove an entry; list: enumerate entries; "
                    "stat: memory statistics; consolidate: turn pending journal records "
                    "into entries for the current workspace only; maintain: run the monthly "
                    "dedupe/merge/archive pass now; archive/restore: move an entry to/from archive."
                ),
            },
            "memory_type": {
                "type": "string",
                "enum": list(MEMORY_TYPES),
                "description": (
                    "REQUIRED for action='store' on a new entry: fact, preference, skill, or reference "
                    "(when updating an existing entry by name, omitted type is inferred). "
                    "Optional filter for find/list."
                ),
            },
            "name": {
                "type": "string",
                "description": (
                    "Globally-unique kebab-case slug locator (e.g., 'rest-api-design'). "
                    "Required for read/update/delete; optional for store (derived from title "
                    "if omitted). Must be a meaningful ASCII slug, not a UUID."
                ),
            },
            "query": {
                "type": "string",
                "description": (
                    "Keywords for find. Split on whitespace/punctuation; a multi-word query "
                    "first requires all terms to match (case-insensitive substring on "
                    "name/title/description/tags/refs and body), then falls back to partial "
                    "matches. Prefer several keywords over a full sentence. Required for find."
                )
            },
            "status": {
                "type": "string",
                "enum": ["active", "stale", "archived"],
                "description": "Status filter for find/list."
            },
            "limit": {
                "type": "integer",
                "description": "Max items for find/list (default 20/100)."
            },
            "offset": {
                "type": "integer",
                "description": "Pagination offset for find/list."
            },
            "title": {
                "type": "string",
                "description": "Human-readable title (required for store unless name is provided)."
            },
            "description": {
                "type": "string",
                "description": f"One-sentence description (<= {MAX_DESCRIPTION_LEN} chars). The primary retrieval signal used by find and the index. Omit on store to keep the existing description."
            },
            "content": {
                "type": "string",
                "description": (
                    "Entry body (Markdown). Required when creating a new entry unless a "
                    "title-only entry is intended (e.g. a reference stub). For an existing "
                    "same-name entry, omit to keep the old body (pass \"\" to clear). "
                    "Must be complete, not truncated."
                )
            },
            "tags": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Tags for categorization and retrieval (replaces old 'topic')."
            },
            "source": {
                "type": "string",
                "enum": list(SOURCES),
                "description": "Where this memory came from: session, user, web, file, derived. Default user."
            },
            "refs": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Source references, e.g. ['file:E:/docs/x.md', 'session:abc123', 'web:https://...']."
            },
        },
        "required": ["action"],
    }

    def __init__(self, cwd: str = ".", workspace_uuid: str = "", session=None,
                 permission_rules=None):
        super().__init__(
            cwd, workspace_uuid, session,
            permission_rules=permission_rules,
        )
        self.memory_dir = str(get_workspace_data_dir(workspace_uuid) / "memory")
        self.store = MemoryStore(self.memory_dir)
        self.session_id = str(getattr(session, "session_id", "") or "")
        # 手动 store 也进当前会话的 runtime journal；无 session（测试/系统）回退旧目录。
        state_dir = (
            memory_session_state_dir(workspace_uuid, self.session_id)
            if workspace_uuid and self.session_id else self.memory_dir
        )
        self.journal = Journal(str(state_dir))

    # ─── public entry point ────────────────────────────

    def execute(self, **kwargs: Any) -> ToolResult:
        action = kwargs.get("action", "store")
        # name 是 slug：统一小写，避免 store 能存大写、read 却严格拒绝的不对称。
        if isinstance(kwargs.get("name"), str):
            kwargs["name"] = kwargs["name"].strip().lower()
        try:
            if action == "store":
                return self._store(kwargs)
            if action == "find":
                return self._find(kwargs)
            if action == "read":
                return self._read(kwargs)
            if action == "update":
                return self._update(kwargs)
            if action == "delete":
                return self._delete(kwargs)
            if action == "list":
                return self._list(kwargs)
            if action == "stat":
                return self._stat(kwargs)
            if action == "consolidate":
                return self._consolidate()
            if action == "maintain":
                return self._maintain()
            if action == "archive":
                return self._archive(kwargs)
            if action == "restore":
                return self._restore(kwargs)
            return ToolResult(f"Error: unknown action '{action}'", error=True)
        except Exception as e:
            return ToolResult(f"Error: {e}", error=True)

    # ─── store ─────────────────────────────────────────

    def _store(self, kwargs: dict) -> ToolResult:
        type_ = kwargs.get("memory_type")
        # 覆盖已有条目时类型可从现有条目推断；只有新建条目才必须显式给类型。
        if not type_ and kwargs.get("name"):
            try:
                existing, _ = self.store.peek(str(kwargs["name"]))
                type_ = existing.get("type")
            except ValueError:
                pass
        if not type_:
            return ToolResult(
                "Error: memory_type is required for store (fact | preference | skill | reference)",
                error=True,
            )
        if kwargs.get("status") is not None:
            return ToolResult(
                "Error: status is not supported for store; use update to change status",
                error=True,
            )
        result = self.store.store(
            type_=type_,
            name=kwargs.get("name"),
            title=kwargs.get("title") if "title" in kwargs else None,
            description=kwargs.get("description") if "description" in kwargs else None,
            content=kwargs.get("content") if "content" in kwargs else None,
            tags=kwargs.get("tags"),
            source=kwargs.get("source") if "source" in kwargs else None,
            refs=kwargs.get("refs"),
            # 同名 store 只有"传了的字段"被覆盖，没传的沿用旧值（见 P2-1）
            preserve_missing=True,
        )
        # 审计：手动写入也进 journal（integrated=true，整合时跳过但游标越过）
        try:
            self.journal.append(
                key=f"store:{result['name']}",
                session_key=self.session_id or self.workspace_uuid or "",
                type_guess=type_,
                title=str(kwargs.get("title") or ""),
                description=str(kwargs.get("description") or ""),
                content=f"[{type_}] {result['name']}: {kwargs.get('title', '')}",
                tags=kwargs.get("tags"),
                refs=kwargs.get("refs"),
                source=str(kwargs.get("source") or "user"),
                integrated=True,
            )
        except Exception:
            pass
        verb = "Updated" if result["replaced"] else "Stored"
        lines = [f"{verb} {result['type']} '{result['name']}' → {result['path']}"]
        if result.get("unarchived"):
            lines.append("Note: this entry was archived and has been moved back to active.")
        kept = result.get("preserved") or []
        if kept:
            lines.append(f"Preserved unchanged fields: {', '.join(kept)}")
        return ToolResult("\n".join(lines))

    # ─── find ──────────────────────────────────────────

    def _find(self, kwargs: dict) -> ToolResult:
        query = str(kwargs.get("query", "")).strip()
        if not query:
            return ToolResult("Error: query is required for find", error=True)
        limit_raw = kwargs.get("limit")
        limit = 20 if limit_raw in (None, "") else int(limit_raw)
        if limit <= 0:
            return ToolResult("Error: limit must be > 0", error=True)
        offset = max(0, int(kwargs.get("offset") or 0))
        results, total, partial = self.store.find_explained(
            query=query,
            type_=kwargs.get("memory_type"),
            status=kwargs.get("status"),
            limit=limit,
            offset=offset,
        )
        if not results:
            if offset:
                return ToolResult(
                    f"No memory matches for '{query}' at offset {offset}; "
                    "offset may be beyond the result set."
                )
            if kwargs.get("status") is None:
                archived = self.store.find(
                    query=query, type_=kwargs.get("memory_type"),
                    status="archived", limit=1, offset=0,
                )
                if archived:
                    return ToolResult(
                        f"No active memory matches for '{query}', but an archived entry "
                        f"'{archived[0]['name']}' exists. Use memory(action=\"restore\", "
                        f"name=\"{archived[0]['name']}\") to bring it back."
                    )
            return ToolResult(
                f"No memory matches for '{query}'. "
                "Use the 'store' action to create it if worth keeping."
            )
        if partial:
            lines = [
                f"No entry matched all terms in '{query}'; showing partial matches "
                f"({total} total, {len(results)} shown) — verify relevance:",
                "",
            ]
        else:
            lines = [f"Found {total} match(es) for '{query}' (showing {len(results)}):", ""]
        for entry in results:
            label = entry["type"]
            if entry.get("status") == "archived":
                label += "/archived"
            lines.append(f"[{label}] {entry.get('title', entry['name'])} — {entry.get('description', '')}")
            lines.append(f"  name: {entry['name']}")
            lines.append(f"  updated: {entry.get('updated', '')} | uses: {entry.get('usage_count', 0)}")
            tags = entry.get("tags")
            if tags:
                lines.append(f"  tags: [{', '.join(tags)}]")
            note = self.store.stale_note(entry)
            if note:
                lines.append(f"  {note}")
        if total > offset + len(results):
            lines.append("")
            lines.append(f"(showing {len(results)}; use limit/offset to see more)")
        lines.append("")
        lines.append('Hint: use memory(action="read", name="<name>") to read an entry\'s full body.')
        return ToolResult(UNTRUSTED_DATA_BEGIN + "\n".join(lines) + UNTRUSTED_DATA_END)

    # ─── read ──────────────────────────────────────────

    def _read(self, kwargs: dict) -> ToolResult:
        name = (kwargs.get("name") or "").strip()
        if not name:
            return ToolResult("Error: name is required for read", error=True)
        fm, body = self.store.read(name)
        from core.memory.memory_store import serialize_frontmatter
        text = "\n".join(serialize_frontmatter(fm)) + "\n\n" + body
        note = self.store.stale_note(fm)
        if note:
            text += f"\n\n{note}"
        return ToolResult(UNTRUSTED_DATA_BEGIN + text.strip("\n") + UNTRUSTED_DATA_END)

    # ─── update ────────────────────────────────────────

    def _update(self, kwargs: dict) -> ToolResult:
        name = (kwargs.get("name") or "").strip()
        if not name:
            return ToolResult("Error: name is required for update", error=True)
        if kwargs.get("memory_type") is not None:
            return ToolResult(
                "Error: memory_type cannot be changed by update; create a new entry instead",
                error=True,
            )
        if not any(k in kwargs for k in ("title", "description", "content", "tags", "refs", "source", "status")):
            return ToolResult("Error: no fields to update", error=True)
        result = self.store.update(
            name,
            title=kwargs.get("title"),
            description=kwargs.get("description"),
            content=kwargs.get("content"),
            tags=kwargs.get("tags"),
            refs=kwargs.get("refs"),
            source=kwargs.get("source"),
            status=kwargs.get("status"),
        )
        self._audit("update", name, "", kwargs)
        lines = [f"Updated '{name}' → {result['path']}"]
        return ToolResult("\n".join(lines))

    # ─── delete ────────────────────────────────────────

    def _delete(self, kwargs: dict) -> ToolResult:
        name = (kwargs.get("name") or "").strip()
        if not name:
            return ToolResult("Error: name is required for delete", error=True)
        result = self.store.delete(name)
        self._audit("delete", name, result.get("type", ""), {})
        return ToolResult(f"Deleted {result['type']} '{name}'")

    def _audit(self, action: str, name: str, type_: str, kwargs: dict) -> None:
        """update/delete 也写会话 journal，保持写操作可审计。"""
        try:
            self.journal.append(
                key=f"{action}:{name}:{now_str()}",
                session_key=self.session_id or self.workspace_uuid or "",
                type_guess=type_,
                title=str(kwargs.get("title") or ""),
                description=str(kwargs.get("description") or ""),
                content=f"[{action}] {name}",
                tags=kwargs.get("tags"),
                refs=kwargs.get("refs"),
                source="user",
                integrated=True,
            )
        except Exception:
            pass

    # ─── list ──────────────────────────────────────────

    def _list(self, kwargs: dict) -> ToolResult:
        all_results = self.store.list(type_=kwargs.get("memory_type"), status=kwargs.get("status"))
        if not all_results:
            return ToolResult("No memory entries.")
        limit_raw = kwargs.get("limit")
        limit = 100 if limit_raw in (None, "") else int(limit_raw)
        if limit <= 0:
            return ToolResult("Error: limit must be > 0", error=True)
        offset = max(0, int(kwargs.get("offset") or 0))
        results = all_results[offset:offset + max(0, limit)]
        lines = [f"{len(all_results)} memory entr{'y' if len(all_results) == 1 else 'ies'}:"]
        for entry in results:
            status = entry.get("status", "active")
            marker = f"[{entry['type']}/{status}]"
            lines.append(f"{marker} {entry.get('title', entry['name'])} — {entry.get('description', '')}")
            lines.append(f"  name: {entry['name']} | updated: {entry.get('updated', '')} | uses: {entry.get('usage_count', 0)}")
        if len(results) < len(all_results):
            lines.append(f"(showing {len(results)}; use limit/offset for more)")
        return ToolResult(UNTRUSTED_DATA_BEGIN + "\n".join(lines) + UNTRUSTED_DATA_END)

    def _archive(self, kwargs: dict) -> ToolResult:
        name = (kwargs.get("name") or "").strip()
        if not name:
            return ToolResult("Error: name is required for archive", error=True)
        self.store.archive(name)
        self._audit("archive", name, "", {})
        return ToolResult(f"Archived '{name}'")

    def _restore(self, kwargs: dict) -> ToolResult:
        name = (kwargs.get("name") or "").strip()
        if not name:
            return ToolResult("Error: name is required for restore", error=True)
        self.store.restore(name)
        self._audit("restore", name, "", {})
        return ToolResult(f"Restored '{name}'")

    # ─── stat ──────────────────────────────────────────

    def _stat(self, _kwargs: dict) -> ToolResult:
        stats = self.store.stat()
        pending = self.journal.pending_count()
        if self.workspace_uuid:
            from core.memory.memory_pipeline import _journal_dirs
            pending = sum(Journal(str(d)).pending_count() for d in _journal_dirs(self.workspace_uuid))
        by_type = "  ".join(f"{t}: {stats['by_type'][t]}" for t in MEMORY_TYPES)
        lines = [
            "Memory statistics:",
            f"- entries: {stats['total']} active/stale ({by_type})",
            f"- older than 30d: {stats['stale']} | status=stale: {stats.get('status_stale', 0)} | archived: {stats['archived']}",
            f"- journal: {pending} pending (all session journals); "
            f"this session cursor at {self.journal.cursor()}",
        ]
        if self.workspace_uuid:
            try:
                basic_path = (get_workspace_data_dir(self.workspace_uuid)
                              / "config" / "memory" / "basic-summary.json")
                basic = json.loads(basic_path.read_text(encoding="utf-8"))
                lines.append(
                    f"- basic summary: {basic.get('generated_at', '')} "
                    f"({str(basic.get('catalog_fingerprint', ''))[:19]})"
                )
            except (OSError, ValueError):
                lines.append("- basic summary: missing")
            try:
                from core.memory.memory_maintenance import load_state
                state = load_state(self.workspace_uuid)
                lines.append(
                    f"- maintenance: last {state.get('last_run_at') or 'never'} | "
                    f"next {state.get('next_due_at') or 'unscheduled'}"
                )
            except Exception:
                pass
        return ToolResult("\n".join(lines))

    def _maintain(self) -> ToolResult:
        """手动触发月度维护（去重/合并/归档 + 全量摘要）。"""
        from core.memory.memory_maintenance import run

        result = run(self.workspace_uuid, force=True)
        if result.get("skipped"):
            return ToolResult(f"Maintenance skipped: {result.get('reason')}")
        if result.get("error"):
            return ToolResult(f"Maintenance failed: {result['error']}", error=True)
        return ToolResult(
            f"Maintenance finished ({result.get('run_id')}): "
            f"{result.get('groups', 0)} candidate group(s), "
            f"{result.get('merged', 0)} merged, {result.get('archived', 0)} archived."
        )

    # ─── consolidate（cron / 手动触发整合）────────────────

    def _consolidate(self) -> ToolResult:
        """只整合当前工作区；跨工作区整合由 cron/显式服务触发。"""
        from core.memory.memory_pipeline import run_consolidation

        if not self.workspace_uuid:
            return ToolResult("No workspace context for consolidate.", error=True)
        r = run_consolidation(self.workspace_uuid)
        if not r:
            return ToolResult("No workspace memory to consolidate.")
        if r.get("error"):
            return ToolResult(f"Consolidation failed: {r['error']}")
        applied = r.get("applied", [])
        stores = sum(1 for a in applied if a["op"] == "store")
        updates = sum(1 for a in applied if a["op"] == "update")
        others = sum(1 for a in applied if a["op"] not in ("store", "update"))
        return ToolResult(
            f"Consolidated workspace {self.workspace_uuid}: "
            f"processed {r.get('processed', 0)} record(s), "
            f"{stores} stored, {updates} updated, {others} other, "
            f"{len(r.get('archived') or [])} archived, pending {r.get('pending_after', 0)}"
        )
