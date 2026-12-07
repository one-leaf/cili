"""MemoryStore + Journal — cili v3 记忆存储引擎。

纯文件操作、无 LLM 依赖、确定性可测。承担两部分职责：
- MemoryStore: entries/{type}/{slug}.md 条目读写、老化/归档
- Journal:     journal.jsonl 摄入日志 + .cursor 游标（恰好一次消费的可靠载体）

命名约定：name 是全局唯一定位键（slug），跨类型不重复。store 按 name 原地替换。
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import threading
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from core import time_utils
from core.fs_utils import atomic_write_text
from core.time_utils import now_str

logger = logging.getLogger(__name__)

# ── 常量 ─────────────────────────────────────────────
MEMORY_TYPES = ("fact", "preference", "skill", "reference")
SOURCES = ("session", "user", "web", "file", "python", "derived")
STATUS_ACTIVE = "active"
STATUS_STALE = "stale"
STATUS_ARCHIVED = "archived"

# description 存储上限（memory_pipeline 也复用，勿单独改）
MAX_DESCRIPTION_LEN = 1024

# 详细摘要（summary.md）唯一上限：生成侧截断与注入侧裁剪共用同一个数。
# 提示词要求 <= 1500 token；中文实测约 2.5 字符/token，故取 3750 字符。
MAX_SUMMARY_CHARS = 3750

# 老化阈值（天）
STALE_AFTER_DAYS = 30
ARCHIVE_AFTER_DAYS = 90

_EPOCH = datetime(1970, 1, 1, 0, 0, 0)

_FM_ORDER = ("type", "name", "title", "description", "tags", "source", "refs",
             "created", "updated", "usage_count", "last_used", "status",
             "previous_status")

# 跨线程文件锁：多 agent 并发写同一 memory 目录时串行化（设计 §14.2 风险 6 兜底）
_STORE_LOCKS: dict[str, threading.Lock] = {}
_STORE_LOCKS_GUARD = threading.Lock()


def _dir_lock(memory_dir: str) -> threading.Lock:
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(memory_dir)
        if lock is None:
            lock = threading.Lock()
            _STORE_LOCKS[memory_dir] = lock
        return lock


# ── 检索分词 ──────────────────────────────────────────

# 查询按空白与中英文标点切词；不切连字符，保留 diagram-design 这类 slug 的匹配。
_TERM_SPLIT_RE = re.compile(r"[\s,;，；、/\\|（）()\[\]【】{}<>《》\"'“”‘’!！?？:：]+")


def split_terms(query: str) -> list[str]:
    """把查询切成去重、保序的小写词；空串返回 []。"""
    terms: list[str] = []
    seen: set[str] = set()
    for term in _TERM_SPLIT_RE.split((query or "").strip().lower()):
        term = term.strip()
        if term and term not in seen:
            seen.add(term)
            terms.append(term)
    return terms


def _entry_haystack(fm: dict) -> str:
    """条目可检索文本：name/title/description/tags/refs/正文，统一小写。"""
    return " ".join([
        str(fm.get("name", "")), str(fm.get("title", "")),
        str(fm.get("description", "")),
        " ".join(str(t) for t in (fm.get("tags") or [])),
        " ".join(str(r) for r in (fm.get("refs") or [])),
        str(fm.get("_body", "")),
    ]).lower()


# ── 时间与格式化 ──────────────────────────────────────

def parse_ts(value: Any) -> datetime:
    """解析 frontmatter 时间戳；解析失败返回 epoch。"""
    return time_utils.parse_ts(value, _EPOCH) or _EPOCH


def _fm_scalar(value: Any) -> str:
    """清理用于 frontmatter 双引号标量值：frontmatter 逐行解析无转义，须内联替换引号/换行。"""
    return str(value).replace('"', "'").replace("\r", " ").replace("\n", " ").strip()


def slugify(title: str) -> str:
    """标题 → slug：ASCII→kebab-case，中文→memory-{md5[:8]}（沿用 v2 算法，去掉扩展名）。"""
    title = (title or "").strip()
    if title.isascii():
        name = re.sub(r"[^a-z0-9\s-]", "", title.lower())
        name = re.sub(r"[\s-]+", "-", name).strip("-")
        if not name:
            name = "untitled"
    else:
        h = hashlib.md5(title.encode("utf-8")).hexdigest()[:12]
        name = f"memory-{h}"
    if len(name) > 96:
        h = hashlib.md5(name.encode("utf-8")).hexdigest()[:12]
        name = f"{name[:88]}-{h}"
    return name


_UUID_RE = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
_SKILL_UUID_RE = re.compile(r"^skill-[0-9a-f]{8}$")


def validate_name(name: str) -> None:
    """校验 slug：非空、路径安全、拒绝绝对路径与 UUID 样式的无意义名字。"""
    if not name:
        raise ValueError("name is required")
    if name in (".", "..") or "/" in name or "\\" in name or os.path.isabs(name):
        raise ValueError(f"Invalid name: {name!r}")
    if not name.isascii():
        raise ValueError(
            "name must be an ASCII kebab-case slug (e.g., 'rest-api-design'); "
            "for non-ASCII titles, omit 'name' and it will be derived from title"
        )
    if "." in name:
        raise ValueError(
            f"name must not contain dots (use hyphens): {name!r}"
        )
    if re.search(r"\s", name) or "_" in name or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise ValueError(
            "name must be a lowercase kebab-case slug (letters/digits separated by single hyphens), "
            f"got {name!r}"
        )
    if _UUID_RE.match(name) or _SKILL_UUID_RE.match(name):
        raise ValueError(
            f"name must be a meaningful kebab-case slug (e.g., 'python-async'), not a UUID: {name!r}"
        )


# ── frontmatter 序列化 / 解析 ─────────────────────────

def serialize_frontmatter(fm: dict) -> list[str]:
    """条目 frontmatter 规范序列化（块状列表，标量双引号）。"""
    lines = ["---"]
    for key in _FM_ORDER:
        if key not in fm or fm[key] is None:
            continue
        value = fm[key]
        if key in ("tags", "refs"):
            if isinstance(value, str):
                value = [value]
            if not value:
                continue
            lines.append(f"{key}:")
            for item in value:
                lines.append(f'  - "{_fm_scalar(item)}"')
        elif key == "usage_count":
            lines.append(f"{key}: {int(value)}")
        else:
            lines.append(f'{key}: "{_fm_scalar(value)}"')
    lines.append("---")
    return lines


def _parse_frontmatter(content: str) -> dict:
    """逐行解析 frontmatter（标量、内联数组、块状列表），无 frontmatter 时返回 {}。"""
    if not content.startswith("---"):
        return {}
    end = content.find("---", 3)
    if end == -1:
        return {}
    result: dict = {}
    lines = content[3:end].splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        elif value.startswith("'") and value.endswith("'"):
            value = value[1:-1]
        elif value.startswith("[") and value.endswith("]"):
            value = [t.strip().strip('"').strip("'") for t in value[1:-1].split(",") if t.strip()]
        elif value == "":
            items = []
            while i < len(lines):
                item_line = lines[i].strip()
                if item_line.startswith("- "):
                    item = item_line[2:].strip()
                    if item.startswith('"') and item.endswith('"'):
                        item = item[1:-1]
                    elif item.startswith("'") and item.endswith("'"):
                        item = item[1:-1]
                    items.append(item)
                    i += 1
                else:
                    break
            value = items
        result[key] = value
    if "usage_count" in result:
        try:
            result["usage_count"] = int(result["usage_count"])
        except (TypeError, ValueError):
            result["usage_count"] = 0
    return result


# ── memory 目录 git 清理（升级时调用，清理历史遗留 .git 目录）──

def cleanup_memory_git(memory_dir: str | Path) -> int:
    """删除 memory 目录下的 .git 目录（历史版本曾为每个工作区 memory 建立独立 git 仓库）。

    共享工作区场景下 memory 不再使用 git 做版本控制，残留的 .git 目录浪费空间
    且可能在多用户并发写入时引发锁冲突。本函数仅删除 .git 目录本身，不影响条目文件。

    Returns:
        int: 删除的 .git 目录数量
    """
    md = Path(memory_dir)
    removed = 0
    gitdir = md / ".git"
    if gitdir.exists():
        # ignore_errors=True 已吞异常，外层 try/except 是死代码（审查 P2）
        shutil.rmtree(gitdir, ignore_errors=True)
        removed += 1
    # 也清理旧的 .git.bak.* 备份目录
    for item in md.iterdir():
        if item.name.startswith(".git.bak."):
            shutil.rmtree(item, ignore_errors=True)
            removed += 1
    return removed


# ── MemoryStore ──────────────────────────────────────

def cleanup_all_memory_git() -> int:
    """扫描所有工作区 memory 目录并清理残留 .git（历史版本产物）。

    共享工作区场景下 memory 不再用 git 做版本控制；残留目录浪费空间且可能
    引发并发锁冲突。返回删除的目录总数。
    """
    from core.config import (
        SYSTEM_DATA_DIR,
        SYSTEM_WORKSPACE_UUID,
        get_workspace_data_dir,
        load_workspaces_index,
    )

    removed = 0
    system_memory = SYSTEM_DATA_DIR / "memory"
    if system_memory.is_dir():
        # 单目录失败（权限/占用）只告警：清理是尽力而为，不能中断升级收尾
        try:
            removed += cleanup_memory_git(system_memory)
        except Exception as e:  # noqa: BLE001
            logger.warning("[memory] 清理系统 memory/.git 失败: %s", e)
    try:
        entries = load_workspaces_index()
    except Exception:  # noqa: BLE001 —— 索引读不出时只清系统工作区
        entries = []
    for entry in entries:
        uuid = entry.get("uuid", "")
        if uuid == SYSTEM_WORKSPACE_UUID:
            continue
        try:
            mem_dir = get_workspace_data_dir(uuid) / "memory"
            if mem_dir.is_dir():
                removed += cleanup_memory_git(mem_dir)
        except Exception as e:  # noqa: BLE001
            logger.warning("[memory] 清理工作区 memory/.git 失败 (%s): %s", uuid, e)
            continue
    return removed
class MemoryStore:
    """条目存储 + 老化/归档。公共方法线程安全，变更原子写。"""

    def __init__(self, memory_dir: str | Path):
        self.memory_dir = Path(memory_dir).resolve()
        self.entries_dir = self.memory_dir / "entries"
        self.archive_dir = self.memory_dir / "archive"
        self._lock = _dir_lock(str(self.memory_dir))

    # ── 内部定位 / 读写 ──

    def _entry_path(self, type_: str, name: str) -> Path:
        return self.entries_dir / type_ / f"{name}.md"

    def _archive_entry_path(self, type_: str, name: str) -> Path:
        return self.archive_dir / type_ / f"{name}.md"

    def _load_file(self, path: Path) -> tuple[dict, str]:
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            return {}, ""
        if content.startswith("---"):
            end = content.find("---", 3)
            body = content[end + 3:].lstrip("\n") if end != -1 else ""
        else:
            end = -1
            body = content
        fm = _parse_frontmatter(content)
        if fm and end != -1:
            fm["_body"] = body
        return fm, body

    def _save_file(self, path: Path, fm: dict, body: str) -> None:
        content = "\n".join(serialize_frontmatter(fm))
        if body:
            content += "\n\n" + body
        if not content.endswith("\n"):
            content += "\n"
        atomic_write_text(path, content)

    def _locate(self, name: str) -> tuple[Path, dict, str] | None:
        """按 name 在 entries/ 与 archive/ 全类型下定位条目，返回 (path, fm, body)。"""
        validate_name(name)
        for base in (self.entries_dir, self.archive_dir):
            for type_ in MEMORY_TYPES:
                path = base / type_ / f"{name}.md"
                if path.is_file():
                    fm, body = self._load_file(path)
                    fm.setdefault("type", type_)
                    fm.setdefault("name", name)
                    return path, fm, body
        return None

    def _locate_in(self, name: str, base: Path) -> tuple[Path, dict, str] | None:
        validate_name(name)
        for type_ in MEMORY_TYPES:
            path = base / type_ / f"{name}.md"
            if path.is_file():
                fm, body = self._load_file(path)
                fm.setdefault("type", type_)
                fm.setdefault("name", name)
                return path, fm, body
        return None

    def _iter_entries(self, type_: str | None = None, *, include_body: bool = False) -> list[dict]:
        """遍历 entries/ 下所有条目 frontmatter；需要正文时带 _body。不包含 archive/。"""
        results: list[dict] = []
        types = [type_] if type_ else list(MEMORY_TYPES)
        for t in types:
            if t not in MEMORY_TYPES:
                raise ValueError(f"Unknown memory type: {t!r} (allowed: {', '.join(MEMORY_TYPES)})")
            tdir = self.entries_dir / t
            if not tdir.is_dir():
                continue
            for f in tdir.iterdir():
                if not f.name.endswith(".md") or f.name.endswith(".tmp"):
                    continue
                fm, body = self._load_file(f)
                if not fm:
                    continue
                fm.setdefault("type", t)
                fm["_path"] = str(f)
                if include_body:
                    fm["_body"] = body
                results.append(fm)
        return results

    def _iter_archived(self, type_: str | None = None, *, include_body: bool = False) -> list[dict]:
        results: list[dict] = []
        types = [type_] if type_ else list(MEMORY_TYPES)
        for t in types:
            if t not in MEMORY_TYPES:
                continue
            tdir = self.archive_dir / t
            if not tdir.is_dir():
                continue
            for f in tdir.iterdir():
                if not f.name.endswith(".md") or f.name.endswith(".tmp"):
                    continue
                fm, body = self._load_file(f)
                if not fm:
                    continue
                fm.setdefault("type", t)
                fm["_path"] = str(f)
                if include_body:
                    fm["_body"] = body
                results.append(fm)
        return results

    @staticmethod
    def _cleanup_empty_dirs(path: Path, stop: Path) -> None:
        """自 path 父目录起向上删除空目录，直到 stop（不含）。"""
        current = path.parent
        while current != stop and stop in current.parents:
            try:
                if current.is_dir() and not any(current.iterdir()):
                    current.rmdir()
                else:
                    break
            except OSError:
                break
            current = current.parent

    def _public(self, fm: dict) -> dict:
        # previous_status 是 archive/restore 的内部字段，不对外暴露。
        return {k: v for k, v in fm.items()
                if not k.startswith("_") and k != "previous_status"}

    # ── store ──

    def store(self, *, type_: str, name: str | None = None, title: str | None = None,
              description: str | None = None, content: str | None = None, tags: list[str] | None = None,
              source: str | None = None, refs: list[str] | None = None,
              preserve_missing: bool = False) -> dict:
        """新建或原地替换条目（按 name 定位）。name 缺省时由 title 派生。

        ``preserve_missing=True`` 时，未传（None）的字段沿用既有条目的值而不是清空，
        回执里通过 ``preserved`` 列出被保留的字段（避免"只改正文"顺手抹掉
        description/tags/refs/source/title/body）。

        派生 name 与既有不同标题条目冲突时自动加 -2/-3 后缀，避免误覆盖。
        返回 {name, type, path, created, updated, replaced, preserved}。
        """
        if type_ not in MEMORY_TYPES:
            raise ValueError(f"Unknown memory type: {type_!r} (allowed: {', '.join(MEMORY_TYPES)})")
        source_given = source is not None
        if not source_given:
            source = "user"
        if source not in SOURCES:
            raise ValueError(f"Unknown source: {source!r} (allowed: {', '.join(SOURCES)})")
        if len(description or "") > MAX_DESCRIPTION_LEN:
            raise ValueError(f"description must be {MAX_DESCRIPTION_LEN} characters or less")

        name_param = (name or "").strip().lower()
        title_given = title is not None
        title = (title or "").strip() or name_param
        with self._lock:
            name, existing = self._resolve_store_target(type_, name_param, title)
            preserved: list[str] = []
            if preserve_missing and existing:
                ex_fm, ex_body = existing[1], existing[2]
                if description is None:
                    description = str(ex_fm.get("description") or "")
                    preserved.append("description")
                if tags is None:
                    tags = list(ex_fm.get("tags") or [])
                    preserved.append("tags")
                if refs is None:
                    refs = list(ex_fm.get("refs") or [])
                    preserved.append("refs")
                if not title_given:
                    title = str(ex_fm.get("title") or "") or title
                    preserved.append("title")
                if not source_given:
                    source = str(ex_fm.get("source") or "user")
                    preserved.append("source")
                if content is None:
                    content = ex_body
                    preserved.append("content")
            if description is None:
                description = ""
            if content is None:
                content = ""
            if not (title or "").strip() and not (content or "").strip():
                raise ValueError("title or content is required for store")
            now = now_str()
            created = existing[1].get("created") or now if existing else now
            usage_count = int(existing[1].get("usage_count", 0)) if existing else 0
            last_used = existing[1].get("last_used") if existing else ""
            path = self._entry_path(type_, name)
            unarchived = False
            if existing and existing[0] != path:
                # 存在于 archive 且同类型 → 移回 entries（自动解除归档）
                old_path = existing[0]
                unarchived = self.archive_dir in old_path.parents
                path.parent.mkdir(parents=True, exist_ok=True)
                os.replace(old_path, path)
                if unarchived:
                    self._cleanup_empty_dirs(old_path, self.archive_dir)
            fm = {
                "type": type_,
                "name": name,
                "title": title,
                "description": (description or "").strip(),
                "tags": [str(t).strip() for t in (tags or []) if str(t).strip()],
                "source": source,
                "refs": [str(r).strip() for r in (refs or []) if str(r).strip()],
                "created": created,
                "updated": now,
                "usage_count": usage_count,
                "last_used": last_used,
                "status": STATUS_ACTIVE,
            }
            self._save_file(path, fm, content or "")
        return {"name": name, "type": type_, "path": str(path),
                "created": created, "updated": now, "replaced": existing is not None,
                "unarchived": unarchived, "preserved": preserved}

    def _find_by_title(self, type_: str, title: str) -> tuple[Path, dict, str] | None:
        """同类型下按标题（去空白、忽略大小写）查找已有条目。"""
        target = (title or "").strip().casefold()
        if not target:
            return None
        for fm in self._iter_entries(type_, include_body=True):
            if str(fm.get("title", "")).strip().casefold() == target:
                return Path(fm["_path"]), fm, fm.get("_body", "")
        return None

    def _resolve_store_target(self, type_: str, name_param: str, title: str) -> tuple[str, tuple[Path, dict, str] | None]:
        """解析 store 落点：(最终 name, 既有条目 or None)。"""
        derived = not name_param
        name = name_param or slugify(title)
        existing = self._locate(name)
        if derived and existing is None:
            # 同类型同标题已存在（历史名字不同/显式命名）→ 原地更新，避免近重复条目。
            existing = self._find_by_title(type_, title)
            if existing:
                name = str(existing[1].get("name") or name)
        if derived and existing:
            existing_title = str(existing[1].get("title", "")).strip()
            if existing_title and existing_title.casefold() != title.strip().casefold():
                n = 2
                while n < 1000:  # 护栏：碰撞风暴不无限循环（审查 P2）
                    candidate = f"{name}-{n}"
                    ex = self._locate(candidate)
                    if ex is None:
                        name = candidate
                        break
                    n += 1
                else:
                    raise ValueError(f"name collision exhausted for {name!r}")
                existing = self._locate(name)
        if existing and existing[1].get("type") and existing[1]["type"] != type_:
            raise ValueError(
                f"name '{name}' is already used by a {existing[1]['type']} entry; "
                "name must be globally unique, pick a different name"
            )
        return name, existing

    # ── find / read / update / delete / list / stat ──

    def find(self, query: str, type_: str | None = None, status: str | None = None,
             limit: int | None = 20, offset: int = 0) -> list[dict]:
        """描述/正文召回；见 find_explained。"""
        page, _total, _partial = self.find_explained(
            query, type_=type_, status=status, limit=limit, offset=offset)
        return page

    def find_explained(self, query: str, type_: str | None = None, status: str | None = None,
                       limit: int | None = 20, offset: int = 0) -> tuple[list[dict], int, bool]:
        """召回并返回 (当前页, 总命中数, 是否降级为部分匹配)。

        status=stale 按年龄动态判断（与 stat 的“older than 30d”一致），
        不是 frontmatter 字面值。
        """
        query = (query or "").strip().lower()
        if not query:
            raise ValueError("query is required for find")
        offset = max(0, int(offset or 0))
        if status == STATUS_ARCHIVED:
            with self._lock:
                entries = self._iter_archived(type_, include_body=True)
        else:
            with self._lock:
                entries = self._iter_entries(type_, include_body=True)

        terms = split_terms(query) or [query]
        min_full = len(terms)
        min_partial = max(1, (len(terms) * 3 + 4) // 5)

        def status_match(fm: dict) -> bool:
            s = fm.get("status", STATUS_ACTIVE)
            if status is None:
                return s != STATUS_ARCHIVED
            if status == STATUS_STALE:
                return s != STATUS_ARCHIVED and (s == STATUS_STALE or self.is_stale(fm))
            return s == status

        def collect(min_hits: int) -> list[tuple[int, int, str, dict]]:
            out: list[tuple[int, int, str, dict]] = []
            for fm in entries:
                if not status_match(fm):
                    continue
                hay = _entry_haystack(fm)
                hits = sum(1 for term in terms if term in hay)
                if hits >= min_hits:
                    out.append((hits, int(fm.get("usage_count", 0) or 0),
                                str(fm.get("updated", "")), fm))
            return out

        matched = collect(min_full)
        partial = False
        # 全部命中为空且是多词查询：允许部分命中，按命中数排序并标记降级。
        if not matched and len(terms) > 1:
            matched = collect(min_partial)
            partial = bool(matched)

        matched.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        total = len(matched)
        sliced = matched[offset:] if limit is None else matched[offset:offset + max(0, int(limit))]
        return [self._public(item[3]) for item in sliced], total, partial

    def read(self, name: str) -> tuple[dict, str]:
        """读条目全文，返回 (fm, body)。

        使用计数按天节流：同一天内重复读同一条目不再写盘（否则"只读"操作会每次
        改写 frontmatter 的 usage_count / mtime）。跨天首次读取仍 +1 并刷新
        last_used——archive_stale 靠它判断"最近是否还在用"。
        """
        with self._lock:
            found = self._locate(name)
            if not found:
                raise ValueError(f"no memory entry named '{name}'")
            path, fm, body = found
            today = datetime.now().strftime("%Y-%m-%d")
            if not str(fm.get("last_used") or "").startswith(today):
                fm["usage_count"] = int(fm.get("usage_count", 0)) + 1
                fm["last_used"] = now_str()
                fm.pop("_body", None)
                self._save_file(path, fm, body)
        return self._public(fm), body

    def peek(self, name: str) -> tuple[dict, str]:
        """只读条目全文，不递增 usage（供 UI / 迁移等非召回场景）。返回 (fm, body)。"""
        with self._lock:
            found = self._locate(name)
            if not found:
                raise ValueError(f"no memory entry named '{name}'")
            _path, fm, body = found
            fm.pop("_body", None)
            return self._public(fm), body

    def update(self, name: str, *, title: str | None = None, description: str | None = None,
               content: str | None = None, tags: list[str] | None = None,
               refs: list[str] | None = None, source: str | None = None,
               status: str | None = None, type_: str | None = None) -> dict:
        """原地更新条目：preserve created/usage_count/last_used；refs 累积去重。

        ``type_`` 与原类型不同且条目在 entries/ 下时，移动到新类型目录（分类纠偏）。
        """
        if source is not None and source not in SOURCES:
            raise ValueError(f"Unknown source: {source!r}")
        if status is not None and status not in (STATUS_ACTIVE, STATUS_STALE):
            raise ValueError(f"Invalid status: {status!r} (allowed: active, stale)")
        if type_ is not None and type_ not in MEMORY_TYPES:
            raise ValueError(f"Unknown memory type: {type_!r}")
        with self._lock:
            found = self._locate(name)
            if not found:
                raise ValueError(f"no memory entry named '{name}'")
            path, fm, body = found
            if type_ and type_ != fm.get("type"):
                if self.entries_dir in path.parents:
                    dest = self._entry_path(type_, name)
                    if dest.exists():
                        raise ValueError(f"entry '{name}' already exists under type {type_!r}")
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(path, dest)
                    path = dest
                fm["type"] = type_
            if content is not None:
                body = content
            if title is not None:
                fm["title"] = (title or "").strip() or name
            if description is not None:
                if len(description) > MAX_DESCRIPTION_LEN:
                    raise ValueError(f"description must be {MAX_DESCRIPTION_LEN} characters or less")
                fm["description"] = (description or "").strip()
            if tags is not None:
                fm["tags"] = [str(t).strip() for t in tags if str(t).strip()]
            if refs is not None:
                merged = list(fm.get("refs") or [])
                for r in refs:
                    r = str(r).strip()
                    if r and r not in merged:
                        merged.append(r)
                # 显式传空列表 = 清空 refs；非空 = 追加去重。
                fm["refs"] = merged if refs else []
            if source is not None:
                fm["source"] = source
            if status is not None:
                fm["status"] = status
            fm["updated"] = now_str()
            fm.pop("_body", None)
            self._save_file(path, fm, body)
        return {"name": name, "updated": fm["updated"], "path": str(path)}

    def delete(self, name: str) -> dict:
        with self._lock:
            found = self._locate(name)
            if not found:
                raise ValueError(f"no memory entry named '{name}'")
            path, fm, _ = found
            path.unlink()
            stop = self.entries_dir if self.entries_dir in path.parents else self.archive_dir
            self._cleanup_empty_dirs(path, stop)
        return {"name": name, "type": fm.get("type"), "removed": True}

    def archive(self, name: str) -> dict:
        """移入 archive/（从索引移除，不再参与 find）。"""
        with self._lock:
            found = self._locate_in(name, self.entries_dir)
            if not found:
                raise ValueError(f"no active memory entry named '{name}'")
            path, fm, body = found
            dest = self._archive_entry_path(fm.get("type") or "fact", name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, dest)
            fm["previous_status"] = fm.get("status") or STATUS_ACTIVE
            fm["status"] = STATUS_ARCHIVED
            fm["updated"] = now_str()
            fm.pop("_body", None)
            self._save_file(dest, fm, body)
            self._cleanup_empty_dirs(path, self.entries_dir)
        return {"name": name, "archived": True}

    def restore(self, name: str, type_: str | None = None) -> dict:
        """从 archive/ 恢复回 entries/（status 置 active）。"""
        with self._lock:
            found = self._locate_in(name, self.archive_dir)
            if not found:
                if self._locate_in(name, self.entries_dir):
                    raise ValueError(f"entry '{name}' is already active; nothing to restore")
                raise ValueError(f"no archived memory entry named '{name}'")
            path, fm, body = found
            fm_type = type_ or fm.get("type") or "fact"
            if fm_type not in MEMORY_TYPES:
                raise ValueError(f"Unknown memory type: {fm_type!r}")
            dest = self._entry_path(fm_type, name)
            if dest.exists():
                raise ValueError(f"active entry '{name}' already exists, can't restore")
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(path, dest)
            fm["type"] = fm_type
            previous = str(fm.pop("previous_status", "") or "")
            fm["status"] = previous if previous in (STATUS_ACTIVE, STATUS_STALE) else STATUS_ACTIVE
            fm["updated"] = now_str()
            fm.pop("_body", None)
            self._save_file(dest, fm, body)
            self._cleanup_empty_dirs(path, self.archive_dir)
        return {"name": name, "restored": True}

    def list(self, type_: str | None = None, status: str | None = None) -> list[dict]:
        """列条目（默认 active+stale，按 updated 倒序；status 可过滤含 archived）。"""
        with self._lock:
            if status == STATUS_ARCHIVED:
                entries = self._iter_archived(type_)
            else:
                entries = self._iter_entries(type_)
        result = []
        for fm in entries:
            s = fm.get("status", STATUS_ACTIVE)
            if status == STATUS_STALE:
                if s == STATUS_ARCHIVED or not (s == STATUS_STALE or self.is_stale(fm)):
                    continue
            elif status is not None and s != status:
                continue
            if status is None and s == STATUS_ARCHIVED:
                continue
            result.append(self._public(fm))
        result.sort(key=lambda e: str(e.get("updated", "")), reverse=True)
        return result

    def stat(self) -> dict:
        with self._lock:
            entries = self._iter_entries()
            archived = self._iter_archived()
        by_type = {t: 0 for t in MEMORY_TYPES}
        for fm in entries:
            by_type[fm.get("type", "fact")] += 1
        stale = sum(1 for fm in entries if self.is_stale(fm))
        status_stale = sum(1 for fm in entries if fm.get("status") == "stale")
        return {
            "total": len(entries),
            "archived": len(archived),
            "stale": stale,
            "status_stale": status_stale,
            "by_type": by_type,
        }

    # ── 目录 / 基础摘要 ──

    def catalog(self) -> list[dict]:
        """活跃条目的轻量目录（frontmatter，不含正文）；供摘要/维护/降级视图使用。"""
        with self._lock:
            entries = self._iter_entries()
        return [
            {
                "name": str(fm.get("name", "")),
                "type": str(fm.get("type", "fact")),
                "title": str(fm.get("title", "")),
                "tags": [str(t) for t in (fm.get("tags") or [])],
                "updated": str(fm.get("updated", "")),
                "last_used": str(fm.get("last_used", "")),
                "usage_count": int(fm.get("usage_count", 0) or 0),
            }
            for fm in entries
        ]

    def catalog_fingerprint(self) -> str:
        """目录指纹：条目数 + 最大 updated + 排序后的 name 列表。"""
        items = self.catalog()
        latest = max((i["updated"] for i in items), default="")
        names = "\n".join(sorted(i["name"] for i in items))
        raw = f"{len(items)}\n{latest}\n{names}"
        return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def basic_summary(self, recent: int = 10, top_tags: int = 6) -> dict:
        """代码生成的基础摘要数据（不含 generated_at / node，由调用方补）。"""
        items = self.catalog()
        by_type = {t: 0 for t in MEMORY_TYPES}
        stale = 0
        tags_by_type: dict[str, Counter] = {t: Counter() for t in MEMORY_TYPES}
        for item in items:
            t = item["type"] if item["type"] in MEMORY_TYPES else "fact"
            by_type[t] += 1
            if self.is_stale(item):
                stale += 1
            for tag in item["tags"]:
                if tag:
                    tags_by_type[t][tag] += 1
        with self._lock:
            archived = len(self._iter_archived())
        latest = sorted(items, key=lambda i: i["updated"], reverse=True)[:max(0, recent)]
        return {
            "entries": len(items),
            "by_type": by_type,
            "stale": stale,
            "archived": archived,
            "top_tags": {
                t: [tag for tag, _ in sorted(
                    tags_by_type[t].items(), key=lambda kv: (-kv[1], kv[0])
                )[:max(0, top_tags)]]
                for t in MEMORY_TYPES
            },
            "recent": [
                {"name": i["name"], "title": i["title"], "type": i["type"]}
                for i in latest
            ],
        }

    # ── 老化 / 归档 ──

    def is_stale(self, fm: dict) -> bool:
        return (datetime.now() - parse_ts(fm.get("updated"))).days > STALE_AFTER_DAYS

    def stale_note(self, fm: dict) -> str | None:
        """>30 天未更新 → "请验证" 时效标注。"""
        if self.is_stale(fm):
            return "⚠ 此为历史观察（>30 天未更新），使用前请对照当前代码/事实验证"
        return None

    def archive_stale(self) -> list[str]:
        """自动归档：updated >90 天，且从未使用或最近使用也超过 90 天 → 移 archive/。

        只看 ``usage_count == 0`` 会让「读过一次」的条目永久免疫归档；改为参考
        ``last_used``，按「最近 90 天未使用」判定（cron 每日调用）。
        """
        archived: list[str] = []
        with self._lock:
            for fm in self._iter_entries(include_body=True):
                if fm.get("status") == STATUS_ARCHIVED:
                    continue
                age_days = (datetime.now() - parse_ts(fm.get("updated"))).days
                if age_days <= ARCHIVE_AFTER_DAYS:
                    continue
                if int(fm.get("usage_count", 0)) == 0:
                    unused = True
                else:
                    last_used = str(fm.get("last_used") or "").strip()
                    unused = bool(
                        last_used
                        and (datetime.now() - parse_ts(last_used)).days > ARCHIVE_AFTER_DAYS
                    )
                if unused:
                    path = Path(fm["_path"])
                    body = fm.get("_body", "")
                    dest = self._archive_entry_path(fm.get("type") or "fact", fm["name"])
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(path, dest)
                    fm["previous_status"] = fm.get("status") or STATUS_ACTIVE
                    fm["status"] = STATUS_ARCHIVED
                    fm["updated"] = now_str()
                    fm.pop("_body", None)
                    self._save_file(dest, fm, body)
                    self._cleanup_empty_dirs(path, self.entries_dir)
                    archived.append(fm["name"])
        return archived


# ── Journal（摄入日志 + 游标）─────────────────────────

from core.memory_journal import Journal  # noqa: E402,F401 —— 兼容从 memory_store 导入
