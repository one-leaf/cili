"""Memory ingestion pipeline (v3 §4.2 / §4.3).

Extraction (post-turn, background thread) appends structured or [RAW] records to
the journal; consolidation (cron every 2h or manual) turns pending journal
records into memory entries, refreshes summary.md, advances .cursor.

Exactly-once is guaranteed by two layers:
- append side: Journal dedups by key (`extract:{session}:{first_msg_id}:{i}`)
- consume side: monotonic .cursor (advanced only after a successful run)

Both stages call the LLM with NO tools (no bash/python/web) — a stronger sandbox
than the design's read-only agent, cheaper, and injectable for tests. The
extractor/consolidator callbacks may be replaced with full agent implementations
later without changing the storage contract.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from functools import partial
from pathlib import Path
from typing import Callable

from core.config import (
    get_workspace_data_dir,
    load_config,
)
from core.fs_utils import atomic_write_json, atomic_write_text
from core.llm import Message, create_llm_client
from core.memory_journal import Journal
from core.memory_store import (
    MAX_DESCRIPTION_LEN,
    MEMORY_TYPES,
    MemoryStore,
    now_str,
)
from core.text_extract import message_text

logger = logging.getLogger(__name__)


# ─── JSON schemas（结构化输出）──────────────────────────────────────

_MEMORY_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": list(MEMORY_TYPES)},
        "title": {"type": "string"},
        "description": {"type": "string"},
        "content": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "refs": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["type", "title", "description", "content"],
}

EXTRACTION_SCHEMA = {
    "type": "object",
    "properties": {
        "memories": {"type": "array", "items": _MEMORY_ITEM_SCHEMA},
    },
    "required": ["memories"],
}

CONSOLIDATION_SCHEMA = {
    "type": "object",
    "properties": {
        "ops": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "cursor": {"type": "integer", "description": "cursor id of the pending record this op resolves"},
                    "op": {"type": "string", "enum": ["store", "update", "archive", "delete", "skip"]},
                    "name": {"type": "string"},
                    "type": {"type": "string", "enum": list(MEMORY_TYPES)},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "content": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "refs": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                },
                "required": ["cursor", "op", "name", "reason"],
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["ops", "summary"],
}


# ─── 系统提示词（英文，发给 LLM）────────────────────────────────────

_WHAT_NOT_TO_SAVE = (
    "Do NOT save anything that:\n"
    "- can be derived from the code itself (structure, paths, obvious patterns) — reading the code is authoritative;\n"
    "- is git history or a changelog (`git log` / `git blame` are authoritative);\n"
    "- is a debugging fix recipe that now lives in the code or a commit;\n"
    "- is a temporary in-flight task detail.\n"
    "When the user says 'remember this PR list' or similar, do not copy it verbatim; "
    "instead note what was surprising or non-obvious about it."
)

EXTRACTION_SYSTEM_PROMPT = (
    "You extract durable, cross-session memory candidates from conversation turns. "
    "Return a JSON object: {\"memories\": [ {type, title, description, content, tags, refs} ]}.\n"
    "Four types, mutually exclusive — pick exactly one per memory:\n"
    "- fact: a durable project fact, decision, or configuration.\n"
    "- preference: a user preference, working style, or communication preference.\n"
    "- skill: a reusable technique or workflow.\n"
    "- reference: a lead to an external source (doc, URL, article).\n"
    "Rules:\n"
    "- Extract only NEW durable information present in these turns. If nothing worth keeping, return {\"memories\": []}.\n"
    f"- title: short human-readable phrase. description: one sentence (<= {MAX_DESCRIPTION_LEN} chars) — the primary retrieval signal.\n"
    "- content: complete Markdown body, not truncated.\n"
    "- refs: source references such as file:/web:/session:.\n"
    f"{_WHAT_NOT_TO_SAVE}\n"
    "Do not invent or extrapolate beyond what the turns actually say."
)

CONSOLIDATION_SYSTEM_PROMPT = (
    "You consolidate pending memory records into the workspace memory store. "
    "Return a JSON object: {\"ops\": [ {op, name, type, title, description, content, tags, refs, reason} ], \"summary\": \"...\"}.\n"
    "For each pending record (labelled [cursor N]) decide exactly one op against the existing entries:\n"
    "- store: genuinely new → provide full title/description/content/tags/refs (respect the record's type_guess when a type is missing).\n"
    "- update: duplicates or refines an existing entry (match by name) → merge, accumulate refs, provide the new content.\n"
    "- archive: outdated or low-value but worth keeping for history.\n"
    "- delete: wrong, superseded, or trivially derivable.\n"
    "- skip: keep pending for later (e.g. needs more context).\n"
    "Rules:\n"
    "- 'name' must be an existing entry name for update/archive/delete; for store it should be empty or a new kebab-case slug.\n"
    "- When a record contradicts an existing entry, the new fact wins: use update to replace the old content in place.\n"
    "- Classify by what the entry is for: fact = project state/decisions, skill = reusable how-to, "
    "reference = pointer to an external source, preference = user habits. If a record duplicates an "
    "existing entry under a different type, update that entry and correct its type instead of adding a duplicate.\n"
    f"{_WHAT_NOT_TO_SAVE}\n"
    "- summary: a refreshed global summary of the workspace memory, <= 1500 tokens, written in the language of the memory content.\n"
    "- Order items within each section by recency, newest first (use the entries' updated dates); "
    "put current state and recent decisions ahead of older history.\n"
    "- The summary MUST contain these exact headings in order: `## User Profile` (optional), "
    "`## User Preferences`, `## Project State`, `## Reusable Techniques`, `## References`. "
    "If a type has no entries, write `none` under its heading. Do not add other headings."
)


# ─── 秘密脱敏（§4.2 / §8.2）────────────────────────────────────────

# (pattern, keep_label)：keep_label=True 时保留 group(1) 标签（如 api_key=），
# 仅掩蔽取值；False 时整段为密钥，直接掩蔽。
_SECRET_PATTERNS = [
    (re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|secret|passwd|password)\s*[=:]\s*[\"']?)[A-Za-z0-9_\-\.]{8,}[\"']?"), True),
    (re.compile(r"(?i)((?:sk-(?:ant-)?|ghp_|gho_|xox[baprs]-|AKIA|AIza)[A-Za-z0-9_\-]{12,})"), False),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-_\.]{12,}"), True),
]


def redact_secrets(text: str) -> str:
    """入库前掩蔽疑似密钥（API key / token / password）。"""
    if not text:
        return text
    for pattern, keep_label in _SECRET_PATTERNS:
        text = pattern.sub(
            lambda m: (m.group(1) + "***REDACTED***") if keep_label else "***REDACTED***",
            text,
        )
    return text


# ─── 会话级提取游标（.extract/{session_id}.json）────────────────────

class _ExtractPointer:
    """每次提取后记录最后处理的消息 id；崩溃后重读 messages 仍能接续。"""

    def __init__(self, memory_dir: str, session_id: str):
        old = Path(memory_dir) / ".extract" / f"{session_id}.json"
        self.path = str(old) if old.is_file() else str(Path(memory_dir) / "pointer.json")

    def load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return {
                "last_msg_id": str(data.get("last_msg_id", "")),
                "last_extract_ts": str(data.get("last_extract_ts", "")),
            }
        except (OSError, ValueError):
            return {"last_msg_id": "", "last_extract_ts": ""}

    def save(self, last_msg_id: str, ts: str) -> None:
        atomic_write_json(
            self.path, {"last_msg_id": last_msg_id, "last_extract_ts": ts}
        )


_pointer_locks: dict[str, threading.Lock] = {}
_pointer_locks_guard = threading.Lock()


def _pointer_lock(memory_dir: str, session_id: str) -> threading.Lock:
    key = f"{memory_dir}|{session_id}"
    with _pointer_locks_guard:
        lock = _pointer_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _pointer_locks[key] = lock
        return lock


# ─── 消息格式化 ─────────────────────────────────────────────────────

def _msg_id(msg: dict) -> str:
    meta = msg.get("_meta") or {}
    return str(meta.get("id") or msg.get("id") or "")


def _extraction_text(msg: dict, limit: int = 4000) -> str:
    """记忆提取只取真实对话：user 用 real_user_text，assistant 取文本块。

    baseline / 项目指令 / 附件 / 动态注入等合成内容不进入提取，避免记忆自污染。
    """
    from core.session import is_real_user_input
    from core.text_extract import real_user_text

    role = msg.get("role", "")
    if role == "user":
        if not is_real_user_input(msg):
            return ""
        text = real_user_text(msg, join_all=True)
    elif role == "assistant":
        text = message_text(msg.get("content", ""))
    else:
        return ""
    text = text.strip()
    if len(text) > limit:
        text = text[:limit] + f"\n…(truncated, {len(text)} chars total)"
    return text


def _new_messages(messages: list[dict], last_id: str) -> list[dict]:
    """返回 last_id 之后的新增消息（含 last_id 之后全部，含无 id 消息）。"""
    if not messages:
        return []
    if not last_id:
        return list(messages)
    seen_last = False
    new_msgs = []
    for msg in messages:
        msg_id = _msg_id(msg)
        if seen_last:
            new_msgs.append(msg)
            continue
        if msg_id and msg_id == last_id:
            seen_last = True
    return new_msgs


def _advance_pointer(pointer: "_ExtractPointer", last_id: str) -> None:
    """推进会话级提取指针（只在拿到真实消息 id 时）。

    不能退化到 key_base：它要么是「本批首条消息 id」——会把游标停在已处理区间
    之前，下一轮重放整批（重复提取）；要么是无 id 时的 "b{n}"——_new_messages
    永远匹配不上，提取将永久停滞。
    """
    if last_id:
        pointer.save(last_id, now_str())


# ─── 提取（§4.2）───────────────────────────────────────────────────

def _build_extraction_input(messages: list[dict]) -> list[Message]:
    parts = [
        "Below are new conversation turns from a workspace session. "
        "Extract durable memory candidates from the turns."
    ]
    parts.append("\n## New conversation turns")
    shown = 0
    for msg in messages:
        text = _extraction_text(msg)
        if not text:
            continue
        parts.append(f"\n### {msg.get('role', '')}\n{text}")
        shown += 1
    if not shown:
        return []
    return [Message(role="user", content="\n".join(parts))]


def run_extraction(
    workspace_uuid: str,
    session_id: str,
    messages: list[dict],
    extractor: Callable | None = None,
) -> dict:
    """从会话新增消息中提取记忆候选，写入 journal。

    恰好一次：会话级指针（last_msg_id）只挑选新增消息；journal 按 key 去重，
    重试不会产生重复记录。提取失败退化为 [RAW] 原文（绝不丢内容）。
    """
    if not session_id:
        session_id = "session"
    from core.workspace_layout import memory_session_state_dir
    memory_dir = str(get_workspace_data_dir(workspace_uuid) / "memory")
    state_dir = str(memory_session_state_dir(workspace_uuid, session_id))
    fresh_state = not Path(state_dir).exists()
    journal = Journal(state_dir)
    pointer = _ExtractPointer(state_dir, session_id)
    state = pointer.load()

    # 首次在本机打开已有记忆的会话：从当前末尾开始，避免把整段历史重复提取。
    if fresh_state and not state.get("last_msg_id") and messages:
        store = MemoryStore(memory_dir)
        if store.list():
            last_id = _msg_id(messages[-1])
            if last_id:
                _advance_pointer(pointer, last_id)
            return {"appended": 0, "raw": 0, "extracted": 0, "skipped": True}

    with _pointer_lock(memory_dir, session_id):
        new_msgs = _new_messages(messages, state.get("last_msg_id", ""))
        if not new_msgs:
            return {"appended": 0, "raw": 0, "extracted": 0, "skipped": True}

        key_base = _msg_id(new_msgs[0]) or _msg_id(new_msgs[-1]) or f"b{len(new_msgs)}"
        last_id = _msg_id(new_msgs[-1]) or ""

        prompt = _build_extraction_input(new_msgs)
        if not prompt:
            _advance_pointer(pointer, last_id)
            return {"appended": 0, "raw": 0, "extracted": 0, "skipped": True}

        raw_records: list[dict] = []
        degraded = False
        extractor_fn = extractor or partial(default_extractor, workspace_uuid=workspace_uuid)
        try:
            result = extractor_fn(prompt, EXTRACTION_SYSTEM_PROMPT, EXTRACTION_SCHEMA)
            raw_records = (result or {}).get("memories") or []
            if not isinstance(raw_records, list):
                raw_records = []
        except Exception as e:
            logger.warning("memory extraction failed for session %s: %s", session_id, e)
            degraded = True

        if degraded:
            raw_text = redact_secrets("\n".join(_extraction_text(m) for m in new_msgs))
            journal.append(
                key=f"raw:{session_id}:{key_base}",
                session_key=session_id,
                content=raw_text,
                source="session",
                integrated=False,
                raw=True,
            )
            _advance_pointer(pointer, last_id)
            return {"appended": 1, "raw": 1, "extracted": 0}

        appended = 0
        for i, m in enumerate(raw_records):
            if not isinstance(m, dict):
                continue
            type_guess = str(m.get("type", "")).strip()
            if type_guess not in MEMORY_TYPES:
                type_guess = ""
            content = redact_secrets(str(m.get("content", "")).strip())
            if not content:
                continue
            title = redact_secrets(str(m.get("title", "")).strip())
            description = redact_secrets(str(m.get("description", "")).strip())
            tags = [redact_secrets(str(t).strip()) for t in (m.get("tags") or []) if str(t).strip()]
            refs = [str(r).strip() for r in (m.get("refs") or []) if str(r).strip()]
            journal.append(
                key=f"extract:{session_id}:{key_base}:{i}",
                session_key=session_id,
                type_guess=type_guess,
                title=title[:200],
                description=description[:MAX_DESCRIPTION_LEN],
                content=content,
                tags=tags,
                refs=refs,
                source="session",
                integrated=False,
                raw=False,
            )
            appended += 1

        _advance_pointer(pointer, last_id)
        return {"appended": appended, "raw": 0, "extracted": len(raw_records)}


# ─── 整合（§4.3）───────────────────────────────────────────────────

_RECORD_MAX_CHARS = 1000
_MAX_CONSOLIDATION_SPLIT = 3  # 整合分批最大递归深度：整批失败/截断时拆半重试


def _entries_context(store: MemoryStore, pending: list[dict], cap: int = 10) -> str:
    """按待整合记录的关键词匹配已有条目，作为冲突消解上下文（只读 frontmatter，不增 usage）。"""
    seen: dict[str, dict] = {}
    for rec in pending:
        haystack = f"{rec.get('title') or ''} {(rec.get('content') or '')[:200]}"
        keywords = [w for w in re.split(r"[^A-Za-z0-9一-鿿]+", haystack) if len(w) >= 2][:4]
        for kw in keywords:
            if not kw:
                continue
            for entry in store.find(query=kw, limit=3):
                if entry["name"] not in seen:
                    seen[entry["name"]] = entry
                if len(seen) >= cap:
                    break
            if len(seen) >= cap:
                break
        if len(seen) >= cap:
            break
    if not seen:
        return ""
    lines: list[str] = []
    for entry in seen.values():
        lines.append(f"- [{entry.get('type', '')}] {entry.get('title', entry['name'])}")
        lines.append(
            f"  name: {entry['name']} | updated: {entry.get('updated', '')} "
            f"| uses: {entry.get('usage_count', 0)} | status: {entry.get('status', 'active')}"
        )
        if entry.get("description"):
            lines.append(f"  description: {entry['description']}")
        if entry.get("tags"):
            lines.append(f"  tags: [{', '.join(entry['tags'])}]")
    return "\n".join(lines)


def _build_consolidation_input(pending: list[dict], catalog_text: str, entries_snapshot: str) -> list[Message]:
    parts = [
        "Below are the pending memory records from the workspace journal, together with the "
        "current memory catalog and matched existing entries. Decide an op for each record and "
        "produce a refreshed global summary."
    ]
    if catalog_text:
        parts.append("\n## Current memory catalog\n" + catalog_text)
    if entries_snapshot:
        parts.append("\n## Matched existing entries\n" + entries_snapshot)
    parts.append(f"\n## Pending records ({len(pending)})")
    for rec in pending:
        content = str(rec.get("content") or "")
        if len(content) > _RECORD_MAX_CHARS:
            content = content[:_RECORD_MAX_CHARS] + "\n…(truncated)"
        header = (
            f"[cursor {rec.get('cursor')}] type_guess={rec.get('type_guess') or ''} "
            f"source={rec.get('source') or ''} raw={bool(rec.get('raw'))} "
            f"session={rec.get('session_key') or ''}"
        )
        parts.append("\n" + header)
        if rec.get("title"):
            parts.append(f"title: {rec['title']}")
        if rec.get("tags"):
            parts.append(f"tags: [{', '.join(rec['tags'])}]")
        parts.append(content)
    return [Message(role="user", content="\n".join(parts))]


def _op_type(op: dict) -> str:
    """模型给出的 type 不在白名单则回退 fact（类型检查友好的窄化）。"""
    t = op.get("type")
    return t if isinstance(t, str) and t in MEMORY_TYPES else "fact"


def _store_with_retry(store: MemoryStore, op: dict, name: str | None) -> dict:
    """执行 store.store；name 与不同类型条目冲突时追加 -n 后缀重试，保留内容不丢。"""
    title = str(op.get("title") or "").strip()
    content = str(op.get("content") or "").strip()
    try:
        return store.store(
            type_=_op_type(op),
            name=name or None,
            title=title,
            description=str(op.get("description") or "")[:MAX_DESCRIPTION_LEN],
            content=content,
            tags=op.get("tags"),
            source="derived",
            refs=op.get("refs"),
        )
    except ValueError as e:
        if "name must be globally unique" not in str(e):
            raise
        # 护栏（审查 P1-6）：连续数百次命名碰撞已属异常，不无限循环
        max_attempts = 500
        for n in range(2, 2 + max_attempts):
            candidate = f"{name}-{n}"
            try:
                return store.store(
                    type_=_op_type(op),
                    name=candidate,
                    title=title,
                    description=str(op.get("description") or "")[:MAX_DESCRIPTION_LEN],
                    content=content,
                    tags=op.get("tags"),
                    source="derived",
                    refs=op.get("refs"),
                )
            except ValueError as e2:
                if "name must be globally unique" not in str(e2):
                    raise
        raise ValueError(f"name collision exhausted {max_attempts} suffix attempts for {name!r}")


def _apply_store(store: MemoryStore, op: dict) -> dict:
    """action=store：新建条目。返回 applied 条目。"""
    name = str(op.get("name") or "").strip()
    reason = op.get("reason", "")
    title = str(op.get("title") or "").strip()
    content = str(op.get("content") or "").strip()
    if not title and not content:
        # 模型未给出任何可存内容 → 视为完成，不阻塞队列
        return {"op": "store", "name": name, "reason": reason, "note": "empty op"}
    result = _store_with_retry(store, op, name)
    return {"op": "store", "name": result["name"], "reason": reason}


def _apply_update(store: MemoryStore, op: dict) -> dict | None:
    """action=update：更新条目；目标不存在（模型幻觉）时有内容则退化为新建。"""
    name = str(op.get("name") or "").strip()
    reason = op.get("reason", "")
    if not name:
        return None
    try:
        desc = op.get("description")
        type_ = op.get("type")
        store.update(
            name,
            title=op.get("title"),
            # 缺失 description 传 None（保持原值），不能转成空串把人工描述清掉。
            description=None if desc is None else str(desc)[:MAX_DESCRIPTION_LEN],
            content=op.get("content"),
            tags=op.get("tags"),
            refs=op.get("refs"),
            type_=type_ if type_ in MEMORY_TYPES else None,
            # 更新不改 source；只有新建条目才标记 derived。
        )
    except ValueError as e:
        if "no memory entry named" not in str(e):
            raise
        # 目标条目不存在（模型幻觉）→ 有内容则新建保留，否则视为完成
        title = str(op.get("title") or "").strip()
        content = str(op.get("content") or "").strip()
        if not title and not content:
            return {"op": "update", "name": name, "reason": reason,
                    "note": "target missing, no content"}
        _store_with_retry(store, op, name)
    return {"op": "update", "name": name, "reason": reason}


def _op_cursor(op: dict) -> int:
    """op 绑定的 journal cursor；缺失/非法返回 0。"""
    try:
        return int(op.get("cursor"))
    except (TypeError, ValueError):
        return 0


def _bind_op_cursors(ops: list[dict], records: list[dict]) -> list[dict]:
    """模型完全没给 cursor 时按顺序补；只缺一部分则保持未绑定，交给重试。

    混合情况下按顺序硬猜会把 op 绑到错误的记录，导致该记录被误标已整合。
    """
    cursors = [int(r.get("cursor", 0)) for r in records]
    valid = set(cursors)
    typed = [op for op in ops if isinstance(op, dict)]
    if any(_op_cursor(op) in valid for op in typed):
        return ops
    for op, cursor in zip(typed, cursors):
        if cursor:
            op["cursor"] = cursor
    return ops


def _covers_all(ops: list[dict], records: list[dict]) -> bool:
    """每条待整合记录都至少有一个 op 绑定它的 cursor。"""
    expected = {int(r.get("cursor", 0)) for r in records}
    covered = {_op_cursor(op) for op in ops if isinstance(op, dict)}
    return expected <= covered


def _apply_archive(store: MemoryStore, op: dict) -> dict | None:
    """action=archive：归档条目；目标不存在/已归档则视为完成。"""
    name = str(op.get("name") or "").strip()
    reason = op.get("reason", "")
    if not name:
        return None
    try:
        store.archive(name)
    except ValueError as e:
        if "no active memory entry named" not in str(e):
            raise
        # 目标不在活动条目中（不存在/已归档）→ 无需归档，视为完成
    return {"op": "archive", "name": name, "reason": reason}


def _apply_delete(store: MemoryStore, op: dict) -> dict | None:
    """action=delete：删除条目；目标不存在则视为完成。"""
    name = str(op.get("name") or "").strip()
    reason = op.get("reason", "")
    if not name:
        return None
    try:
        store.delete(name)
    except ValueError as e:
        if "no memory entry named" not in str(e):
            raise
        # 目标条目不存在 → 删除意图已满足，视为完成
    return {"op": "delete", "name": name, "reason": reason}


def apply_ops(store: MemoryStore, ops: list[dict]) -> dict:
    """确定性地应用整合 op，返回 {"applied": [...], "failed": [...]}。

    对模型常见的"目标错位"做容错，避免某条 op 确定性失败 → 整批不推游标 →
    同一批记录重跑又产生同样 op 的死锁：
    - delete/archive 目标条目不存在 → 已处于期望状态，视为完成
    - update 目标条目不存在（模型幻觉 name）→ 有内容则退化为 store 新建保留，
      否则视为完成
    - store 无 title 无 content → 无可保留内容，视为完成
    - store name 与不同类型条目冲突 → 追加 -n 后缀重试，保留内容不丢
    其余意外失败仍进 failed，由调用方决定是否推进游标（失败不消费记录，避免
    "已整合但未写入"的静默丢失）。description 截断到 store 的长度上限
    （journal 截断 300，直接透传会误报）。
    """
    applied: list[dict] = []
    failed: list[dict] = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        action = op.get("op")
        name = str(op.get("name") or "").strip()
        reason = op.get("reason", "")
        try:
            if action == "store":
                entry = _apply_store(store, op)
            elif action == "update":
                entry = _apply_update(store, op)
            elif action == "archive":
                entry = _apply_archive(store, op)
            elif action == "delete":
                entry = _apply_delete(store, op)
            elif action == "skip":
                entry = {"op": "skip", "name": name, "reason": reason}
            else:
                continue  # 未知 action：既不 applied 也不 failed
            if entry is not None:
                if isinstance(entry, dict):
                    entry["cursor"] = _op_cursor(op)
                applied.append(entry)
        except Exception as e:
            logger.warning("apply_ops %s(%s) failed: %s", action, name, e)
            failed.append({"cursor": _op_cursor(op), "op": action, "name": name,
                           "reason": reason, "error": str(e)})
    return {"applied": applied, "failed": failed}


# 类型 → 摘要必需章节（标题固定英文，正文跟随记忆内容语言）
_SUMMARY_SECTION_MAP = {
    "preference": "## User Preferences",
    "fact": "## Project State",
    "skill": "## Reusable Techniques",
    "reference": "## References",
}
_SUMMARY_OPTIONAL_SECTIONS = ("## User Profile",)


def _strip_basic_summary(text: str) -> str:
    """移除模型误写的 ## Basic Summary（基础摘要由代码生成，不接受模型版本）。"""
    lines: list[str] = []
    skipping = False
    for line in text.splitlines():
        if line.strip().lower().startswith("## basic summary"):
            skipping = True
            continue
        if skipping and line.startswith("## "):
            skipping = False
        if not skipping:
            lines.append(line)
    return "\n".join(lines).strip()


def _summary_sections(text: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        if line.startswith("## "):
            current = line.strip()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return {key: "\n".join(body).strip() for key, body in sections.items()}


def validate_summary(text: str) -> bool:
    """校验摘要结构：至少一节，且出现的章节不能是空壳（标题下无任何内容）。

    ``none`` 是合法内容（提示词要求无条目时写 `none`）。也不要求某类型
    「必须有章节」：截断会整节删除，缺章节是正常结果。
    """
    sections = _summary_sections(text)
    return bool(sections) and all(body for body in sections.values())


def _split_preamble(text: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """拆成「首个 ## 之前的开头行」与「(标题, 正文行) 章节列表」。

    章节正文去掉尾部空行（渲染时本来也会剥掉），否则预算结算会把它们算进
    长度，删掉真实内容后仍显示"未超限"。
    """
    preamble: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if line.startswith("## "):
            sections.append((line.strip(), []))
        elif sections:
            sections[-1][1].append(line)
        else:
            preamble.append(line)
    for _, body in sections:
        while body and not body[-1].strip():
            body.pop()
    return preamble, sections


def _render_summary(preamble: list[str],
                    sections: list[tuple[str, list[str]] | None]) -> str:
    """渲染；``None`` 表示该章节已被整体删除。"""
    out = list(preamble)
    for section in sections:
        if section is None:
            continue
        heading, body = section
        out.append(heading)
        out.extend(body)
    return "\n".join(out).strip()


def _cap_summary(text: str, limit: int) -> str:
    """把摘要压到 limit 字符以内，章节要么完整、要么整节删除。

    逐行从头截断会留下半行残句和空壳标题。这里按节删减：每轮从正文最多的
    章节尾部删一行，删空后连同标题整节移除。标题本身超限时只能整段截断。
    """
    if len(text) <= limit:
        return text
    preamble, raw_sections = _split_preamble(text)
    sections: list[tuple[str, list[str]] | None] = [
        (heading, list(body)) for heading, body in raw_sections
    ]
    total = len(_render_summary(preamble, sections))

    while total > limit:
        # 优先从正文最多的章节尾部删整行；只剩一行时改为截短这一行，
        # 避免把超长单行章节删成空壳或整节误删。
        best: tuple[int, int] | None = None       # (可删体积, 章节下标) —— 删整行
        longest_line: tuple[int, int] | None = None  # (行长度, 章节下标) —— 截短
        for index, section in enumerate(sections):
            if section is None:
                continue
            heading, body = section
            if len(body) > 1:
                size = sum(len(line) + 1 for line in body[:-1])
            elif body and len(body[0]) > 1:
                longest_line = max(longest_line or (0, 0), (len(body[0]), index))
                continue
            else:
                size = len(heading) + 1 if not body else 0
            if size and (best is None or size > best[0]):
                best = (size, index)
        if best is None and longest_line is not None:
            index = longest_line[1]
            line = sections[index][1][0]
            cut = min(len(line) - 1, total - limit)
            if cut <= 0:
                break
            sections[index][1][0] = line[:-cut].rstrip()
            total -= cut
            continue
        if best is None:
            break
        _, index = best
        heading, body = sections[index]
        if body:
            total -= len(body.pop()) + 1
        else:
            total -= len(heading) + 1
            sections[index] = None

    rendered = _render_summary(preamble, sections)
    if len(rendered) <= limit:
        return rendered
    # 兜底：只剩一边超长标题/单行时走到这里。切在行边界上，避免半行残句。
    kept: list[str] = []
    size = 0
    for line in rendered.splitlines():
        if size + len(line) + 1 > limit:
            break
        kept.append(line)
        size += len(line) + 1
    return "\n".join(kept).strip() or rendered[:limit]


def _write_summary(memory_dir: str, summary: str) -> bool:
    """写本机详细摘要 summary.md；结构不合法时保留旧内容并返回 False。"""
    from core.memory_store import MAX_SUMMARY_CHARS

    text = _strip_basic_summary(summary)
    if not text:
        return False
    text = _cap_summary(text, MAX_SUMMARY_CHARS)
    if not validate_summary(text):
        logger.warning("[memory] summary has empty sections; keeping old summary")
        return False
    from core.memory_paths import write_path
    path = write_path(memory_dir, "summary.md")
    atomic_write_text(path, text)
    return True


SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {"summary": {"type": "string"}},
    "required": ["summary"],
}

SUMMARY_SYSTEM_PROMPT = (
    "You refresh the workspace memory summary. Return {\"summary\": \"...\"}.\n"
    "The summary MUST contain these exact headings in order: `## User Profile` (optional), "
    "`## User Preferences`, `## Project State`, `## Reusable Techniques`, `## References`. "
    "If a type has no entries, write `none` under its heading. Do not add other headings.\n"
    "Order items within each section by recency, newest first (use the catalog's updated dates); "
    "put current state and recent decisions ahead of older history.\n"
    "Keep the whole summary <= 1500 tokens. Write in the language of the memory content. "
    "Summarize themes and current conclusions; do not copy entry bodies. "
    "Prefer preserving still-valid facts from the previous summary; update or remove ones "
    "that the catalog contradicts."
)

_SUMMARY_CATALOG_PER_TYPE = 40
_SUMMARY_CATALOG_MAX_CHARS = 24 * 1024


def _catalog_lines(store: MemoryStore, per_type: int = _SUMMARY_CATALOG_PER_TYPE,
                   max_chars: int = _SUMMARY_CATALOG_MAX_CHARS) -> str:
    """按类型双通道抽样，控制摘要输入预算。

    最近通道（updated 倒序）保证刚写入、还没被读过的条目进摘要；使用通道
    （last_used 倒序，usage_count 兜底）保证仍在反复使用的稳定知识不被新条目
    挤掉。合并去重后仍按 updated 倒序输出，最新在前。
    """
    limit = max(0, per_type)
    recent_n = min(limit, max(1, limit * 3 // 4)) if limit else 0
    used_n = limit - recent_n
    grouped: dict[str, list[dict]] = {t: [] for t in MEMORY_TYPES}
    for item in store.catalog():
        t = item.get("type") if item.get("type") in MEMORY_TYPES else "fact"
        grouped[t].append(item)
    lines: list[str] = []
    for t in MEMORY_TYPES:
        pool = grouped[t]
        recent = sorted(
            pool,
            key=lambda i: (str(i.get("updated", "")), i.get("usage_count", 0)),
            reverse=True,
        )[:recent_n]
        used = sorted(
            pool,
            key=lambda i: (str(i.get("last_used", "")), i.get("usage_count", 0)),
            reverse=True,
        )[:used_n]
        picked: dict[str, dict] = {}
        for item in recent + used:
            picked.setdefault(str(item.get("name", "")), item)
        items = sorted(
            picked.values(),
            key=lambda i: (str(i.get("updated", "")), i.get("usage_count", 0)),
            reverse=True,
        )[:limit]
        if not items:
            continue
        lines.append(f"### {t}")
        for item in items:
            tags = ",".join(item.get("tags") or [])
            lines.append(
                f"- {item.get('name')} | {item.get('title')} | tags:{tags} "
                f"| updated:{item.get('updated')} | uses:{item.get('usage_count', 0)}"
            )
    text = "\n".join(lines)
    if len(text) > max_chars:
        cut = text[:max_chars]
        newline = cut.rfind("\n")
        text = cut[:newline] if newline > 0 else cut
    return text


def _build_summary_input(store: MemoryStore, previous: str = "") -> list[Message]:
    basic = store.basic_summary()
    counts = " / ".join(
        f"{t} {int(basic['by_type'].get(t, 0) or 0)}" for t in MEMORY_TYPES
    )
    parts = [
        "Refresh the workspace memory summary from the catalog below.",
        f"\n## Catalog stats\nentries {basic['entries']} ({counts}); "
        f"stale {basic['stale']}; archived {basic['archived']}",
        "\n## Catalog sample\n" + _catalog_lines(store),
    ]
    if previous.strip():
        parts.append("\n## Previous summary\n" + previous.strip())
    return [Message(role="user", content="\n".join(parts))]


def run_summary_refresh(workspace_uuid: str, writer: Callable | None = None) -> dict:
    """只重建本机详细摘要，不消费 journal、不推游标。"""
    from core.memory_paths import read_text as read_memory_text

    memory_dir = str(get_workspace_data_dir(workspace_uuid) / "memory")
    store = MemoryStore(memory_dir)
    previous = read_memory_text(memory_dir, "summary.md")
    writer_fn = writer or partial(default_summary_writer, workspace_uuid=workspace_uuid)
    messages = _build_summary_input(store, previous)
    result = writer_fn(messages, SUMMARY_SYSTEM_PROMPT, SUMMARY_SCHEMA)
    summary = str((result or {}).get("summary") or "").strip()
    if not summary:
        return {"written": False, "reason": "empty summary"}
    basic = build_basic_summary(store, workspace_uuid)
    written = _write_summary(memory_dir, summary)
    return {
        "written": written,
        "summary_len": len(summary.encode("utf-8")),
        "entries": basic.get("entries", 0),
    }


def default_summary_writer(messages: list[Message], system: str, schema: dict,
                           workspace_uuid: str = "") -> dict:
    client = _lite_client(workspace_uuid)
    try:
        return client.chat_structured(messages, system=system, output_schema=schema)
    finally:
        client.close()


def build_basic_summary(store: MemoryStore, workspace_uuid: str = "") -> dict:
    """基础摘要：代码生成 + 元数据；同一份 entries 输出确定。"""
    data = store.basic_summary()
    data["version"] = 1
    data["generated_at"] = now_str()
    data["catalog_fingerprint"] = store.catalog_fingerprint()
    try:
        from core.node_identity import get_node_identity
        data["generated_by_node"] = str(get_node_identity().get("id", ""))
    except Exception:
        data["generated_by_node"] = ""
    return data


def write_basic_summary(store: MemoryStore, workspace_uuid: str = "") -> dict:
    """写共享基础摘要 config/memory/basic-summary.json。"""
    data = build_basic_summary(store, workspace_uuid)
    if workspace_uuid:
        path = get_workspace_data_dir(workspace_uuid) / "config" / "memory" / "basic-summary.json"
        atomic_write_json(path, data)
    return data


def _consolidate_pending(
    store: MemoryStore,
    records: list[dict],
    consolidator: Callable,
    depth: int = 0,
) -> tuple[list[dict], str]:
    """整合一批记录，返回 (ops, summary)。

    整批失败（异常）或输出明显不完整（op 数 < 记录数，常见于 max_tokens 截断
    丢尾部）时，拆半递归重试——小批次输出更短，截断概率骤降。深度受
    _MAX_CONSOLIDATION_SPLIT 限制；仍不完整则原样返回已解析的 ops，由调用方按
    计数决定是否推进游标（不推则记录保持 pending，绝不丢内容）。
    """
    prompt = _build_consolidation_input(
        records, _catalog_lines(store), _entries_context(store, records)
    )
    try:
        result = consolidator(prompt, CONSOLIDATION_SYSTEM_PROMPT, CONSOLIDATION_SCHEMA)
    except Exception:
        if depth >= _MAX_CONSOLIDATION_SPLIT or len(records) <= 1:
            raise
        return _split_consolidation(store, records, consolidator, depth)

    ops = (result or {}).get("ops") or []
    if not isinstance(ops, list):
        ops = []
    ops = _bind_op_cursors(ops, records)
    summary = str((result or {}).get("summary") or "").strip()
    if _covers_all(ops, records) or depth >= _MAX_CONSOLIDATION_SPLIT or len(records) <= 1:
        return ops, summary
    return _split_consolidation(store, records, consolidator, depth)


def _split_consolidation(
    store: MemoryStore,
    records: list[dict],
    consolidator: Callable,
    depth: int,
) -> tuple[list[dict], str]:
    """把记录拆成两半分别整合，合并 ops；summary 取后半（更新鲜）。"""
    mid = max(1, len(records) // 2)
    left_ops, left_summary = _consolidate_pending(store, records[:mid], consolidator, depth + 1)
    right_ops, right_summary = _consolidate_pending(store, records[mid:], consolidator, depth + 1)
    return left_ops + right_ops, right_summary or left_summary


def _run_consolidation_for_journal(
    workspace_uuid: str,
    journal_dir: str | Path,
    consolidator: Callable | None = None,
    limit: int = 20,
    max_batches: int = 1,
) -> dict:
    """整合一个工作区 journal 中的待处理记录。

    仅当整合正常完成（op 覆盖全部待处理记录且无应用失败）才推进 .cursor
    （崩溃可安全重跑）。op 数不足即视为截断/模型
    少输出，不推进游标，记录保持 pending 供重跑。

    max_batches>1 时循环整合（手动触发用）：每批最多 limit 条，直至待整合清零、
    到达批次上限，或某批失败/无进展。返回聚合各批计数（processed/applied/
    failed/archived 求和，ops/summary_len/error 取最后一批）。
    """
    memory_dir = str(get_workspace_data_dir(workspace_uuid) / "memory")
    store = MemoryStore(memory_dir)
    journal = Journal(journal_dir)
    consolidator_fn = consolidator or partial(default_consolidator, workspace_uuid=workspace_uuid)

    batch_results: list[dict] = []
    for _ in range(max(max_batches, 1)):
        pending = journal.read_pending(limit=limit)
        if not pending:
            break

        try:
            ops, summary = _consolidate_pending(store, pending, consolidator_fn)
        except Exception as e:
            logger.warning("memory consolidation failed for workspace %s: %s", workspace_uuid, e)
            batch_results.append({"processed": 0, "ops": [], "applied": [], "failed": [],
                                  "archived": [],
                                  "pending_after": journal.pending_count(), "error": str(e)})
            break

        if not isinstance(ops, list):
            ops = []
        ops = _bind_op_cursors(ops, pending)
        pending_cursors = {int(r.get("cursor", 0)) for r in pending}
        covered = {_op_cursor(op) for op in ops if _op_cursor(op) in pending_cursors}
        unhandled = sorted(pending_cursors - covered)
        skip_cursors = {
            _op_cursor(op) for op in ops if isinstance(op, dict) and op.get("op") == "skip"
        } & covered

        applied_res = apply_ops(store, ops)
        applied = applied_res["applied"]
        failed = applied_res["failed"]
        failed_cursors = {int(f.get("cursor") or 0) for f in failed} & pending_cursors
        handled = covered - failed_cursors - skip_cursors

        # 逐记录记账：成功的标 integrated；skip 标 pending（水位可越过，下轮仍会读到）。
        journal.mark_integrated(handled)
        journal.mark_pending(skip_cursors)

        # 基础摘要按应用后的真实 entries 重写（即使部分 op 失败也反映现状）。
        try:
            write_basic_summary(store, workspace_uuid)
        except Exception as e:  # noqa: BLE001 —— 基础摘要失败不阻塞整合
            logger.warning("write basic summary failed for workspace %s: %s", workspace_uuid, e)
        complete = not unhandled and not failed_cursors
        if summary and complete:
            _write_summary(memory_dir, summary)

        # 水位只推进到第一条未处理/失败记录之前，其余记录仍在游标之后可见。
        first_unhandled = min(set(unhandled) | failed_cursors, default=0)
        if first_unhandled:
            target = max((c for c in pending_cursors if c < first_unhandled),
                         default=journal.cursor())
        else:
            target = max(pending_cursors, default=journal.cursor())
        journal.advance(target)
        journal.compact(keep=500)
        archived = store.archive_stale()

        reason = ""
        if failed_cursors:
            reason = f"{len(failed_cursors)} op(s) failed to apply"
        if unhandled:
            detail = f"no op for record cursor(s) {', '.join(str(c) for c in unhandled)}"
            reason = f"{reason}; {detail}" if reason else detail
        batch_results.append({
            "processed": len(pending),
            "ops": ops,
            "applied": applied,
            "failed": failed,
            "archived": archived,
            "unhandled": unhandled,
            "pending_after": journal.pending_count(),
            "summary_len": len(summary.encode("utf-8")) if summary else 0,
        })
        if reason:
            batch_results[-1]["error"] = f"{reason}; processed records kept, others remain pending"
            break
        if batch_results[-1]["pending_after"] == 0:
            break

    if not batch_results:
        return {"processed": 0, "ops": [], "applied": [], "archived": [],
                "pending_after": 0, "summary_len": 0}

    final = dict(batch_results[-1])
    final["processed"] = sum(b["processed"] for b in batch_results)
    final["applied"] = [a for b in batch_results for a in b["applied"]]
    final["failed"] = [f for b in batch_results for f in b["failed"]]
    final["archived"] = [x for b in batch_results for x in b["archived"]]
    final["pending_after"] = journal.pending_count()
    return final


def _journal_dirs(workspace_uuid: str) -> list[Path]:
    """旧全局 journal + runtime 下各会话 journal（存在才处理）。"""
    memory_dir = Path(get_workspace_data_dir(workspace_uuid)) / "memory"
    dirs: list[Path] = [memory_dir]
    try:
        from core.workspace_layout import workspace_runtime_dir
        sessions = workspace_runtime_dir(workspace_uuid) / "memory" / "sessions"
        if sessions.is_dir():
            for child in sorted(sessions.iterdir()):
                if child.is_dir() and (child / "journal.jsonl").is_file():
                    dirs.append(child)
    except OSError:
        pass
    return dirs


def run_consolidation(
    workspace_uuid: str,
    consolidator: Callable | None = None,
    limit: int = 20,
    max_batches: int = 1,
) -> dict:
    """整合旧全局 journal 与所有会话 journal；返回聚合结果。"""
    results = [
        _run_consolidation_for_journal(
            workspace_uuid, d, consolidator=consolidator,
            limit=limit, max_batches=max_batches,
        )
        for d in _journal_dirs(workspace_uuid)
    ]
    if not results:
        return {"processed": 0, "ops": [], "applied": [], "archived": [],
                "pending_after": 0, "summary_len": 0}
    final = dict(results[-1])
    final["processed"] = sum(r.get("processed", 0) for r in results)
    final["ops"] = [x for r in results for x in (r.get("ops") or [])]
    final["applied"] = [x for r in results for x in (r.get("applied") or [])]
    final["failed"] = [x for r in results for x in (r.get("failed") or [])]
    final["archived"] = [x for r in results for x in (r.get("archived") or [])]
    final["pending_after"] = sum(r.get("pending_after", 0) for r in results)
    final["summary_len"] = sum(r.get("summary_len", 0) for r in results)
    errors = [r.get("error") for r in results if r.get("error")]
    if errors:
        final["error"] = "; ".join(errors)
    else:
        final.pop("error", None)
    return final


# ─── 默认 LLM 调用（lite model 控成本；测试注入回调替换）───────────


def _lite_client(workspace_uuid: str = ""):
    config = load_config()
    model = config.model_for_role("lite")
    sensitive_dir = get_workspace_data_dir(workspace_uuid) if workspace_uuid else None
    return create_llm_client(model, sensitive_dir=sensitive_dir)


def default_extractor(messages: list[Message], system: str, schema: dict,
                      workspace_uuid: str = "") -> dict:
    client = _lite_client(workspace_uuid)
    try:
        return client.chat_structured(messages, system=system, output_schema=schema)
    finally:
        client.close()


def default_consolidator(messages: list[Message], system: str, schema: dict,
                         workspace_uuid: str = "") -> dict:
    client = _lite_client(workspace_uuid)
    try:
        return client.chat_structured(messages, system=system, output_schema=schema)
    finally:
        client.close()
