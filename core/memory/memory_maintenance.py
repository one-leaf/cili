"""记忆月度维护：去重/合并/归档 + 全量摘要 + 分布式认领。

共享状态文件 ``{workspace}/.cili/config/memory-maintenance.json`` 是跨机判据；
lease 只是"本次 run 的持有者"，过期可被其他机器接管。没有固定 owner。
"""

from __future__ import annotations

import difflib
import json
import logging
import random
import re
import shutil
import threading
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Callable

from core import paths
from core.fs_utils import atomic_write_json
from core.llm.types import Message
from core.platform.node_identity import get_node_id
from core.time_utils import now_str
from core.workspace.workspaces import get_workspace_data_dir

from .memory_pipeline import (
    default_summary_writer,
    run_summary_refresh,
    write_basic_summary,
)
from .memory_store import MAX_DESCRIPTION_LEN, MemoryStore, parse_ts

logger = logging.getLogger(__name__)

MAINTENANCE_INTERVAL_DAYS = 30
LEASE_HOURS = 2
JITTER_HOURS = 72
STATE_VERSION = 1

# 同进程内多个触发源（启动检查 / 手动 maintain）串行化认领读改写。
_CLAIM_LOCK = threading.Lock()

_MAINTENANCE_SYSTEM_PROMPT = (
    "You deduplicate a workspace memory store. You receive candidate groups of entries "
    "that may describe the same thing. Return a JSON object "
    "{\"merges\": [{keep, archive, title, description, content, tags, refs, reason}]}.\n"
    "- Only merge entries that are genuinely the same durable fact/technique/reference. "
    "Different facts that merely share words must be left alone.\n"
    "- keep: name of the entry to preserve (prefer higher usage, newer updated, source=user).\n"
    "- archive: names of duplicate entries to move to archive. Never archive the keep entry.\n"
    "- content: merged Markdown body that preserves every unique detail from the group.\n"
    "- tags/refs: union, deduplicated.\n"
    "- If a group should not be merged, omit it from merges."
)

MAINTENANCE_SCHEMA = {
    "type": "object",
    "properties": {
        "merges": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "keep": {"type": "string"},
                    "archive": {"type": "array", "items": {"type": "string"}},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "content": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "refs": {"type": "array", "items": {"type": "string"}},
                    "reason": {"type": "string"},
                },
                "required": ["keep", "archive", "reason"],
            },
        },
    },
    "required": ["merges"],
}


# ── 状态文件 ──────────────────────────────────────────────

def state_path(workspace_uuid: str) -> Path:
    return get_workspace_data_dir(workspace_uuid) / "config" / "memory-maintenance.json"


def load_state(workspace_uuid: str) -> dict:
    path = state_path(workspace_uuid)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(workspace_uuid: str, state: dict) -> None:
    state["version"] = STATE_VERSION
    atomic_write_json(state_path(workspace_uuid), state)


def _lease_valid(state: dict, now: datetime) -> bool:
    lease = state.get("lease") or {}
    if not lease.get("owner_node_id"):
        return False
    return parse_ts(lease.get("expires_at")) > now


def _next_due(now: datetime) -> str:
    jitter = timedelta(hours=random.randint(0, JITTER_HOURS))
    return (now + timedelta(days=MAINTENANCE_INTERVAL_DAYS) + jitter).strftime(
        "%Y-%m-%d %H:%M:%S")


def ensure_schedule(workspace_uuid: str) -> None:
    """首次见到工作区时写入 next_due_at；已有状态不动。"""
    state = load_state(workspace_uuid)
    if state.get("next_due_at"):
        return
    state["next_due_at"] = _next_due(datetime.now())
    state["last_run_at"] = ""
    save_state(workspace_uuid, state)


# ── 认领 / 收尾 ───────────────────────────────────────────

def _sync_remote(workspace_uuid: str) -> None:
    try:
        from core.workspace.workspace_git import git_pull, is_git_initialized
        if is_git_initialized(workspace_uuid):
            git_pull(workspace_uuid)
    except Exception:
        logger.debug("memory maintenance pull failed", exc_info=True)


def _commit_state(workspace_uuid: str, message: str, paths: list[str] | None = None) -> bool:
    try:
        from core.workspace.workspace_git import commit_paths, is_git_initialized
        if not is_git_initialized(workspace_uuid):
            return True
        targets = paths or [str(state_path(workspace_uuid))]
        ok, msg = commit_paths(workspace_uuid, targets, message)
        if not ok:
            logger.warning("memory maintenance state commit failed: %s", msg)
        return ok
    except Exception:
        logger.warning("memory maintenance state commit failed", exc_info=True)
        return False


def claim(workspace_uuid: str, force: bool = False) -> str | None:
    """认领本次维护；返回 run_id，条件不满足或竞争失败返回 None。"""
    with _CLAIM_LOCK:
        return _claim_locked(workspace_uuid, force)


def _claim_locked(workspace_uuid: str, force: bool) -> str | None:
    from core.workspace.workspaces import memory_enabled

    if not workspace_uuid or not memory_enabled(workspace_uuid):
        return None
    state = load_state(workspace_uuid)
    if not state.get("next_due_at"):
        ensure_schedule(workspace_uuid)
        state = load_state(workspace_uuid)
    now = datetime.now()
    if not force and parse_ts(state.get("next_due_at")) > now:
        return None

    store = MemoryStore(str(get_workspace_data_dir(workspace_uuid) / "memory"))
    if store.stat()["total"] == 0:
        # 空工作区不拉网络；把计划推到下个月，避免每 6 小时重复检查。
        state["next_due_at"] = _next_due(now)
        save_state(workspace_uuid, state)
        return None

    # 只有本机认为到期才拉取共享状态，避免每 6 小时都做一次 Git 网络操作。
    _sync_remote(workspace_uuid)
    state = load_state(workspace_uuid)
    if not force and parse_ts(state.get("next_due_at")) > now:
        return None
    if not force:
        if state.get("catalog_fingerprint") == store.catalog_fingerprint():
            # 目录没变：无需合并，直接把计划推到下个月（不占用 lease）。
            state["last_run_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
            state["last_run_node"] = get_node_id()
            state["next_due_at"] = _next_due(now)
            save_state(workspace_uuid, state)
            _commit_state(workspace_uuid, "memory: no-op maintenance check")
            return None
    lease = state.get("lease") or {}
    if _lease_valid(state, now) and lease.get("owner_node_id") != get_node_id():
        return None

    run_id = f"maint-{now:%Y%m%d%H%M%S}-{get_node_id()[:6]}"
    state["lease"] = {
        "owner_node_id": get_node_id(),
        "run_id": run_id,
        "acquired_at": now.strftime("%Y-%m-%d %H:%M:%S"),
        "expires_at": (now + timedelta(hours=LEASE_HOURS)).strftime("%Y-%m-%d %H:%M:%S"),
    }
    save_state(workspace_uuid, state)
    if not _commit_state(workspace_uuid, f"memory: claim maintenance {run_id}"):
        release(workspace_uuid, run_id)
        return None
    return run_id


def release(workspace_uuid: str, run_id: str) -> None:
    state = load_state(workspace_uuid)
    lease = state.get("lease") or {}
    if lease.get("run_id") != run_id:
        return
    state.pop("lease", None)
    save_state(workspace_uuid, state)
    _commit_state(workspace_uuid, f"memory: release maintenance {run_id}")


def finish(workspace_uuid: str, run_id: str, stats: dict) -> None:
    state = load_state(workspace_uuid)
    lease = state.get("lease") or {}
    if lease.get("run_id") != run_id:
        return
    now = datetime.now()
    state["last_run_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
    state["last_run_node"] = get_node_id()
    state["next_due_at"] = _next_due(now)
    state["stats"] = stats
    state["catalog_fingerprint"] = stats.get("catalog_fingerprint", "")
    state.pop("lease", None)
    save_state(workspace_uuid, state)
    # 合并后的条目、归档、共享基础摘要与状态一起提交，避免脏工作树让 pull 失败。
    data_dir = get_workspace_data_dir(workspace_uuid)
    paths = [str(state_path(workspace_uuid))]
    for sub in ("memory/entries", "memory/archive", "config/memory/basic-summary.json"):
        path = data_dir / sub
        if path.exists():
            paths.append(str(path))
    _commit_state(workspace_uuid, f"memory: finish maintenance {run_id}", paths)


# ── 候选与合并 ───────────────────────────────────────────

def _norm_title(title: str) -> str:
    return re.sub(r"\s+", "", (title or "")).casefold()


def find_candidates(store: MemoryStore) -> list[list[str]]:
    """同名/同标题/高相似标题的候选组（每组 ≥2 个 name）。"""
    catalog = store.catalog()
    # 标题分组跨类型：同一事实被误分到不同类别时也应进入候选。
    by_title: dict[str, list[str]] = {}
    for item in catalog:
        title = _norm_title(item.get("title", ""))
        if title:
            by_title.setdefault(title, []).append(item["name"])
    groups = [names for names in by_title.values() if len(names) > 1]

    # 同类型高相似标题：长度接近且前缀相同才比较，避免全量 O(n²)。
    by_type: dict[str, list[dict]] = {}
    for item in catalog:
        by_type.setdefault(item.get("type", "fact"), []).append(item)
    grouped = {name for group in groups for name in group}
    for items in by_type.values():
        for i, left in enumerate(items):
            if left["name"] in grouped:
                continue
            left_title = _norm_title(left.get("title", ""))
            if len(left_title) < 4:
                continue
            for right in items[i + 1:]:
                if right["name"] in grouped:
                    continue
                right_title = _norm_title(right.get("title", ""))
                if abs(len(left_title) - len(right_title)) > 4:
                    continue
                if left_title[:2] != right_title[:2]:
                    continue
                if difflib.SequenceMatcher(None, left_title, right_title).ratio() >= 0.88:
                    groups.append([left["name"], right["name"]])
                    grouped.update((left["name"], right["name"]))
                    break
    return groups


def _group_prompt(store: MemoryStore, groups: list[list[str]]) -> str:
    lines = ["Candidate groups (names are stable ids):"]
    for index, names in enumerate(groups, 1):
        lines.append(f"\n### Group {index}")
        for name in names:
            try:
                fm, body = store.peek(name)
            except ValueError:
                continue
            lines.append(
                f"- name: {name} | type: {fm.get('type', '')} | title: {fm.get('title', '')} "
                f"| uses: {fm.get('usage_count', 0)} | updated: {fm.get('updated', '')} "
                f"| source: {fm.get('source', '')}"
            )
            if fm.get("description"):
                lines.append(f"  description: {fm['description']}")
            if fm.get("tags"):
                lines.append(f"  tags: {', '.join(str(t) for t in fm['tags'])}")
            if body:
                lines.append("  body:")
                lines.append("  " + body[:800].replace("\n", "\n  "))
    return "\n".join(lines)


def apply_merges(store: MemoryStore, merges: list[dict]) -> dict:
    """执行合并：保留 keep、更新内容、归档其余（source=user 不自动归档）。"""
    merged = archived = 0
    for item in merges:
        if not isinstance(item, dict):
            continue
        keep = str(item.get("keep") or "").strip()
        names = [str(n).strip() for n in (item.get("archive") or []) if str(n).strip()]
        if not keep or keep in names:
            continue
        try:
            store.peek(keep)
        except ValueError:
            continue
        dropped: list[str] = []
        for name in names:
            try:
                fm, _ = store.peek(name)
            except ValueError:
                continue
            if str(fm.get("source") or "") == "user":
                continue
            try:
                store.archive(name)
                dropped.append(name)
            except ValueError:
                continue
        if not dropped:
            continue
        update: dict = {}
        for key in ("title", "description", "content"):
            value = item.get(key)
            if isinstance(value, str) and value.strip():
                update[key] = value.strip()
        if isinstance(update.get("description"), str):
            update["description"] = update["description"][:MAX_DESCRIPTION_LEN]
        if isinstance(item.get("tags"), list):
            update["tags"] = [str(t) for t in item["tags"] if str(t).strip()]
        if isinstance(item.get("refs"), list):
            update["refs"] = [str(r) for r in item["refs"] if str(r).strip()]
        try:
            if update:
                store.update(keep, **update)
            merged += 1
            archived += len(dropped)
        except ValueError:
            continue
    return {"merged": merged, "archived": archived}


# ── 运行 ─────────────────────────────────────────────────

def _backup(workspace_uuid: str, run_id: str) -> Path | None:
    memory_dir = get_workspace_data_dir(workspace_uuid) / "memory"
    dest = paths.data_dir() / "backup" / "memory-maintenance" / run_id
    try:
        for sub in ("entries", "archive"):
            src = memory_dir / sub
            if src.is_dir():
                shutil.copytree(src, dest / sub, dirs_exist_ok=True)
        return dest
    except OSError:
        logger.warning("memory maintenance backup failed", exc_info=True)
        return None


def _chunks(items: list, size: int) -> list[list]:
    return [items[i:i + size] for i in range(0, len(items), size)]


def run(workspace_uuid: str, merger: Callable | None = None, force: bool = False) -> dict:
    """执行一次维护；未认领到则返回 {"skipped": True, "reason": ...}。"""
    run_id = claim(workspace_uuid, force=force)
    if not run_id:
        return {"skipped": True, "reason": "not due, busy, or empty"}
    try:
        store = MemoryStore(str(get_workspace_data_dir(workspace_uuid) / "memory"))
        baseline = store.catalog_fingerprint()
        _backup(workspace_uuid, run_id)

        # 开工前基线校验：认领后目录若已变化（其他会话写入/同步）则放弃。
        _sync_remote(workspace_uuid)
        if store.catalog_fingerprint() != baseline:
            release(workspace_uuid, run_id)
            return {"skipped": True, "reason": "catalog changed after claim", "run_id": run_id}

        groups = find_candidates(store)
        merger_fn = merger or partial(default_summary_writer, workspace_uuid=workspace_uuid)
        merges: list[dict] = []
        for batch in _chunks(groups, 15):
            result = merger_fn(
                [Message(role="user", content=_group_prompt(store, batch))],
                _MAINTENANCE_SYSTEM_PROMPT, MAINTENANCE_SCHEMA,
            )
            found = (result or {}).get("merges") or []
            if isinstance(found, list):
                merges.extend(found)

        merged = apply_merges(store, merges)
        archived_stale = store.archive_stale()
        summary_error = ""
        try:
            run_summary_refresh(workspace_uuid)
        except Exception as e:  # noqa: BLE001 —— 摘要是维护的一部分，但不应回滚已合并内容
            summary_error = str(e)
            logger.warning("maintenance summary refresh failed: %s", e)
        basic = write_basic_summary(store, workspace_uuid)

        stats = {
            "groups": len(groups),
            "merged": merged["merged"],
            "archived": merged["archived"] + len(archived_stale),
            "archived_stale": len(archived_stale),
            "entries": basic.get("entries", 0),
            "catalog_fingerprint": store.catalog_fingerprint(),
        }
        if summary_error:
            stats["summary_error"] = summary_error
        finish(workspace_uuid, run_id, stats)
        _write_report(workspace_uuid, run_id, stats, merges)
        return {"skipped": False, "run_id": run_id, **stats}
    except Exception as e:  # noqa: BLE001
        logger.exception("memory maintenance failed")
        release(workspace_uuid, run_id)
        return {"skipped": False, "run_id": run_id, "error": str(e)}


def run_if_due(workspace_uuid: str, force: bool = False) -> dict:
    try:
        from core.workspace.workspaces import memory_enabled
        if not memory_enabled(workspace_uuid):
            return {"skipped": True, "reason": "disabled"}
        ensure_schedule(workspace_uuid)
        return run(workspace_uuid, force=force)
    except Exception as e:  # noqa: BLE001
        logger.warning("memory maintenance check failed: %s", e)
        return {"skipped": True, "reason": str(e)}


def _write_report(workspace_uuid: str, run_id: str, stats: dict, merges: list[dict]) -> None:
    try:
        from core.workspace.workspace_layout import workspace_runtime_dir
        path = workspace_runtime_dir(workspace_uuid) / "memory" / "maintenance" / f"{run_id}.json"
        atomic_write_json(path, {"run_id": run_id, "at": now_str(), "stats": stats,
                                 "merges": merges})
    except Exception:
        logger.debug("memory maintenance report failed", exc_info=True)
