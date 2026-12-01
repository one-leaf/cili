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
                "required": ["op", "name", "reason"],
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
    f"{_WHAT_NOT_TO_SAVE}\n"
    "- summary: a refreshed global summary of the workspace memory, <= 2KB, written in the language of the memory content."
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


def _message_text(msg: dict, limit: int = 4000) -> str:
    text = message_text(msg.get("content", ""))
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


def _read_index_text(memory_dir: str) -> str:
    from core.memory_paths import read_text
    return read_text(memory_dir, "MEMORY.md").strip()


# ─── 提取（§4.2）───────────────────────────────────────────────────

def _build_extraction_input(messages: list[dict], index_text: str) -> list[Message]:
    parts = [
        "Below are new conversation turns from a workspace session, followed by the "
        "workspace's current memory index. Extract durable memory candidates from the turns."
    ]
    if index_text:
        parts.append("\n## Current memory index\n" + index_text)
    parts.append("\n## New conversation turns")
    shown = 0
    for msg in messages:
        role = msg.get("role", "")
        if role not in ("user", "assistant"):
            continue
        text = _message_text(msg)
        if not text:
            continue
        parts.append(f"\n### {role}\n{text}")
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

        prompt = _build_extraction_input(new_msgs, _read_index_text(memory_dir))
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
            raw_text = redact_secrets("\n".join(_message_text(m) for m in new_msgs))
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


def _build_consolidation_input(pending: list[dict], index_text: str, entries_snapshot: str) -> list[Message]:
    parts = [
        "Below are the pending memory records from the workspace journal, together with the "
        "current memory index and matched existing entries. Decide an op for each record and "
        "produce a refreshed global summary."
    ]
    if index_text:
        parts.append("\n## Current memory index\n" + index_text)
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
        store.update(
            name,
            title=op.get("title"),
            # 缺失 description 传 None（保持原值），不能转成空串把人工描述清掉。
            description=None if desc is None else str(desc)[:MAX_DESCRIPTION_LEN],
            content=op.get("content"),
            tags=op.get("tags"),
            refs=op.get("refs"),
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
                applied.append(entry)
        except Exception as e:
            logger.warning("apply_ops %s(%s) failed: %s", action, name, e)
            failed.append({"op": action, "name": name, "reason": reason, "error": str(e)})
    return {"applied": applied, "failed": failed}


_SUMMARY_MAX_BYTES = 2 * 1024


def _write_summary(memory_dir: str, summary: str) -> None:
    """写全局摘要 summary.md（≤2KB，超限按整行截断）。"""
    text = summary.strip()
    if len(text.encode("utf-8")) > _SUMMARY_MAX_BYTES:
        kept: list[str] = []
        size = 0
        for line in text.splitlines():
            line_size = len((line + "\n").encode("utf-8"))
            if size + line_size > _SUMMARY_MAX_BYTES:
                break
            kept.append(line)
            size += line_size
        text = "\n".join(kept)
    from core.memory_paths import resolve_existing
    path = resolve_existing(memory_dir, "summary.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, text)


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
        records, _read_index_text(str(store.memory_dir)), _entries_context(store, records)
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
    summary = str((result or {}).get("summary") or "").strip()
    if len(ops) >= len(records) or depth >= _MAX_CONSOLIDATION_SPLIT or len(records) <= 1:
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
        applied_res = apply_ops(store, ops)
        applied = applied_res["applied"]
        failed = applied_res["failed"]

        incomplete = len(ops) < len(pending)
        if summary and not (failed or incomplete):
            _write_summary(memory_dir, summary)

        if failed or incomplete:
            # 有 op 应用失败，或 op 未覆盖全部待整合记录（截断/模型少输出）：
            # 不推游标，记录保持 pending 供下次整合重跑。store 幂等（同名原地替换），
            # 重放已成功的 op 无副作用。
            reason = (f"{len(failed)} op(s) failed to apply" if failed
                      else f"consolidator returned {len(ops)} ops for {len(pending)} pending records")
            batch_results.append({
                "processed": len(pending),
                "ops": ops,
                "applied": applied,
                "failed": failed,
                "archived": [],
                "pending_after": journal.pending_count(),
                "summary_len": len(summary.encode("utf-8")) if summary else 0,
                "error": f"{reason}; journal cursor not advanced",
            })
            break

        max_cursor = max((int(r.get("cursor", 0)) for r in pending), default=0)
        journal.advance(max_cursor)
        journal.compact(keep=500)
        archived = store.archive_stale()

        batch_results.append({
            "processed": len(pending),
            "ops": ops,
            "applied": applied,
            "failed": failed,
            "archived": archived,
            "pending_after": journal.pending_count(),
            "summary_len": len(summary.encode("utf-8")) if summary else 0,
        })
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

_DEFAULT_EXTRACT_MAX_TOKENS = 8000
_DEFAULT_CONSOLIDATE_MAX_TOKENS = 16000


def _lite_client(workspace_uuid: str = ""):
    config = load_config()
    model = config.model_for_role("lite")
    sensitive_dir = get_workspace_data_dir(workspace_uuid) if workspace_uuid else None
    return create_llm_client(model, sensitive_dir=sensitive_dir)


def _output_limit(client, requested: int) -> int:
    """max_tokens 取请求值与模型配置上限的较小者，避免小模型被超上限拒绝。"""
    return min(requested, client.config.max_output_tokens)


def default_extractor(messages: list[Message], system: str, schema: dict,
                      max_tokens: int = _DEFAULT_EXTRACT_MAX_TOKENS,
                      workspace_uuid: str = "") -> dict:
    client = _lite_client(workspace_uuid)
    try:
        return client.chat_structured(messages, system=system, output_schema=schema,
                                      max_tokens=_output_limit(client, max_tokens))
    finally:
        client.close()


def default_consolidator(messages: list[Message], system: str, schema: dict,
                         max_tokens: int = _DEFAULT_CONSOLIDATE_MAX_TOKENS,
                         workspace_uuid: str = "") -> dict:
    client = _lite_client(workspace_uuid)
    try:
        return client.chat_structured(messages, system=system, output_schema=schema,
                                      max_tokens=_output_limit(client, max_tokens))
    finally:
        client.close()
