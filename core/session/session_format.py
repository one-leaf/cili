"""会话持久化格式：文件常量与「消息 ↔ jsonl 行 / 提交记录」转换。

从 ``core.session.session`` 拆出：会话的**格式**是迁移（core.migration）与会话存储
（core.session.session）共同遵循的契约，两边都要用它。放在这里后两边只依赖本模块，
``migration ↔ session`` 不再互相 import。

零 core 依赖（只用标准库），不会与任何模块成环。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Any

from core.fs_utils import atomic_write_json, atomic_write_text
from core.media.image_pipeline import sanitize_images_for_persistence
from core.time_utils import now_str

logger = logging.getLogger(__name__)

MESSAGES_FILE = "messages.jsonl"
INDEX_FILE = "index.json"   # 旧格式模型提交视图（commits），新会话不写
META_FILE = "meta.json"
BASELINE_FILE = "baseline.jsonl"  # 统一基线快照流（每行一条完整 baseline 记录）
CHECKPOINTS_FILE = "checkpoints.jsonl"  # 新格式上下文检查点（append-only）
STATE_FILE = "state.json"   # 新格式当前态（原子覆盖，只留最新）
ATTACHMENTS_DIR = "attachments"
TOOL_RESULTS_DIR = "tool-results"
SCHEMA_VERSION = 2          # 旧格式 index.json schema 版本
FORMAT_VERSION = 1          # 新格式 meta.json.format_version
STATE_VERSION = 1           # state.json schema 版本
CHECKPOINT_VERSION = 1      # checkpoints.jsonl checkpoint 版本
REPLY_VERSION = 1           # tool-results/*.json 回复文件版本

# 新格式消息行消息级 meta 白名单（总纲 §3.1，22 键）。
PERSIST_MSG_META_KEYS = (
    "attachment", "separate", "time_context", "background_notification",
    "agent_wrapup", "handoff", "fork", "pinned", "scope", "workflow_run",
    "summary", "persist_history", "compaction", "compaction_event",
    "error_notice", "file_card", "delivery_notice", "context_warning",
    "loop_warning", "budget", "thinking_duration_ms", "after_id",
)

# 新格式块级 meta 白名单（总纲 §3.1，35 键）。
PERSIST_BLOCK_META_KEYS = (
    "turn_id", "tool_name", "file_size", "truncated", "outcome", "url",
    "kind", "awaiting_approval", "pending_approval", "workflow_inputs",
    "workflow_link", "ask_user_completed",
    "duration_ms", "exit_code", "lines", "lines_shown", "total_lines",
    "pages", "replacements", "num_matches", "num_files", "total_files",
    "num_results", "num_hits", "num_sessions", "todos", "counts",
    "exec_id", "status", "phase", "stats", "background", "task_id",
    "attachment", "file_mention",
)

_PERSIST_MSG_META_SET = frozenset(PERSIST_MSG_META_KEYS)
_PERSIST_BLOCK_META_SET = frozenset(PERSIST_BLOCK_META_KEYS)

REPLY_KINDS = frozenset({"question", "approval", "workflow_inputs"})
REPLY_OUTCOMES = frozenset({
    "answered", "approved", "remembered", "denied", "aborted", "expired",
})

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_PRUNED_IMAGES_DEFAULT = {"demoted_until": None}
_STATE_KNOWN_KEYS = frozenset({
    "version", "session_id", "updated_at", "preview", "message_count",
    "last_message_id", "agent_count", "usage", "context", "turn_user_intent",
    "time_context", "model_ref", "exec",
})
_UNSET = object()

# 只在内存消息里存在、永不落盘的 meta 键（值不是 JSON 原生类型）。
MEMORY_ONLY_META = frozenset({"conclusion"})

# 只属于 messages.jsonl 行、不写入 commits 的压缩元数据。
HISTORY_ONLY_META = frozenset({
    "summary", "persist_history", "compaction", "compaction_event",
})

# 行级 meta 白名单：索引重建 / UI 回放 / 搜索仍要识别的注入标记。
LINE_META_KEYS = (
    "scope", "dynamic_context", "dynamic_kind",
    "injected_blocks", "user_layer_blocks", "real_input_block", "summary_block",
    "attachment", "separate", "agent_wrapup", "context_warning",
    "loop_warning", "budget", "mode_change", "approval_change", "todo_stale",
    "background_notification", "time_context",
    "context_usage",
)


def generate_short_id() -> str:
    """生成 8 位十六进制短 ID。"""
    return secrets.token_hex(4)


def _migrate_legacy_meta_key(mapping: dict) -> bool:
    """旧版 `_meta` 键并入 `meta`（两者同存时新键优先）；返回是否改动。"""
    if "_meta" not in mapping:
        return False
    legacy = mapping.pop("_meta")
    if isinstance(legacy, dict):
        current = mapping.get("meta")
        if isinstance(current, dict):
            merged = dict(legacy)
            merged.update(current)
            mapping["meta"] = merged
        else:
            mapping["meta"] = legacy
    elif "meta" not in mapping and legacy is not None:
        mapping["meta"] = legacy
    return True


def _normalize_legacy_block_meta(block: dict) -> bool:
    changed = _migrate_legacy_meta_key(block)
    if block.get("type") == "tool_result":
        nested = block.get("content")
        if isinstance(nested, list):
            for sub in nested:
                if isinstance(sub, dict) and _normalize_legacy_block_meta(sub):
                    changed = True
    return changed


def normalize_legacy_message_meta(msg: dict) -> bool:
    """兼容旧会话/旧导出：把消息级与块级 `_meta` 迁到 `meta`（原地）。

    只处理消息顶层与 content/content.tool_result.content 里的 content block；
    不递归 tool_use 的 input 参数，避免误改用户数据里的同名键。
    """
    if not isinstance(msg, dict):
        return False
    changed = _migrate_legacy_meta_key(msg)
    content = msg.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and _normalize_legacy_block_meta(block):
                changed = True
    return changed


def write_jsonl(path, lines: list[dict]) -> None:
    """整体重写 jsonl（原子；仅 revert/clear 等显式销毁操作使用）。"""
    atomic_write_text(
        path,
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
    )


def strip_block_meta(content: Any) -> Any:
    """深拷贝 content 并移除各 block 的 meta（jsonl 只存内容历史）。"""
    if not isinstance(content, list):
        return content
    out = []
    for block in content:
        if not isinstance(block, dict):
            out.append(block)
            continue
        b = dict(block)
        b.pop("meta", None)
        b.pop("_meta", None)
        out.append(b)
    return out


def extract_block_meta(content: Any) -> dict:
    """从 content blocks 提取 block 级 meta，键为 block id（tool_use_id/id）。"""
    blocks: dict = {}
    if not isinstance(content, list):
        return blocks
    for block in content:
        if not isinstance(block, dict):
            continue
        bm = block.get("meta")
        if not isinstance(bm, dict) or not bm:
            legacy_bm = block.get("_meta")
            bm = legacy_bm if isinstance(legacy_bm, dict) else None
        if not bm:
            continue
        key = block.get("tool_use_id") or block.get("tool_call_id") or block.get("id")
        if key:
            # conclusion 是内存控制流信号（dataclass 实例），不可 JSON 序列化，
            # 也不该跨重启存活：恢复后的回合由审批卡/待答标记驱动。
            blocks[key] = {k: v for k, v in bm.items() if k not in MEMORY_ONLY_META}
    return blocks


def merge_block_meta(content: Any, blocks: dict | None) -> None:
    """把 commits 的 block 级 meta 合并回消息的 blocks（原地）。"""
    if not isinstance(content, list) or not blocks:
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        key = block.get("tool_use_id") or block.get("tool_call_id") or block.get("id")
        if key and key in blocks:
            block["meta"] = dict(blocks[key])


def jsonl_line(msg: dict, seq: int, image_mode: str = "full") -> dict:
    """把内存消息序列化为 jsonl 行（含 id + created_at，剥离 meta）。

    ``image_mode=current_turn`` 时把图片块替换为引用文本；full 保持旧行为。
    """
    meta = msg.get("meta")
    if not isinstance(meta, dict):
        legacy_meta = msg.get("_meta")
        meta = legacy_meta if isinstance(legacy_meta, dict) else {}
    content = msg.get("content")
    if image_mode == "current_turn":
        content = sanitize_images_for_persistence(content)
    line = {
        "seq": seq,
        "id": meta.get("id", ""),
        "role": msg.get("role"),
        "content": strip_block_meta(content),
    }
    # 压缩信息需要跨重载识别；只保存白名单键，避免把内部 meta 写进 jsonl
    line_meta: dict[str, Any] = {}
    event_meta = meta.get("compaction_event")
    if isinstance(event_meta, dict):
        line_meta["compaction_event"] = event_meta
    if isinstance(meta.get("compaction"), dict):
        line_meta["compaction"] = meta["compaction"]
    if meta.get("summary"):
        line_meta["summary"] = True
    if meta.get("persist_history"):
        line_meta["persist_history"] = True
    for key in LINE_META_KEYS:
        value = meta.get(key)
        if value is None or value is False or value == "":
            continue
        if isinstance(value, (list, tuple, dict)) and not value:
            continue
        line_meta[key] = value
    if line_meta:
        line["meta"] = line_meta
    created_at = meta.get("created_at")
    if not created_at:
        # 兜底注入（agent.add_message 等未走 session.add_message 的路径）
        created_at = now_str()
        if not isinstance(msg.get("meta"), dict):
            msg["meta"] = meta if isinstance(meta, dict) else {}
        msg["meta"]["created_at"] = created_at
    line["created_at"] = created_at
    return line


def message_from_line(line: dict, msg_meta: dict | None, seq: int) -> dict:
    """从 jsonl 行 + 消息级 meta 重建内存消息（兼容旧版 `_meta` 键）。"""
    meta = dict(msg_meta or {})
    line_meta = line.get("meta")
    if isinstance(line_meta, dict):
        meta.update(line_meta)
    legacy_line_meta = line.get("_meta")
    if isinstance(legacy_line_meta, dict):
        merged = dict(legacy_line_meta)
        merged.update(meta)
        meta = merged
    meta["id"] = line.get("id") or meta.get("id") or generate_short_id()
    meta["seq"] = seq
    created_at = line.get("created_at")
    if created_at:
        meta["created_at"] = created_at
    msg = {"role": line.get("role"), "content": line.get("content"), "meta": meta}
    normalize_legacy_message_meta(msg)
    return msg


def commit_for_message(msg: dict, seq: int) -> dict:
    """普通消息 → 提交记录（内容读 jsonl，meta 内嵌）。

    压缩元数据只存 messages.jsonl 行，不写入 commits；重载时从行恢复。
    """
    meta = msg.get("meta") or {}
    msg_meta = {
        k: v for k, v in meta.items()
        if k not in ("id", "seq") and k not in HISTORY_ONLY_META
    }
    # 新写入不再保留空的 injected_blocks 标记（旧格式读取兼容仍保留该键）
    if "injected_blocks" in msg_meta and not msg_meta["injected_blocks"]:
        msg_meta.pop("injected_blocks")
    return {
        "seq": seq,
        "msg_meta": msg_meta,
        "blocks": extract_block_meta(msg.get("content")),
    }


def summary_commit(msg: dict) -> dict:
    """压缩摘要消息 → 内嵌 summary 提交记录（不进 jsonl）。"""
    meta = msg.get("meta") or {}
    return {
        "summary": msg.get("content"),
        "role": msg.get("role"),
        "msg_meta": {k: v for k, v in meta.items() if k != "id"},
        "blocks": {},
    }


def message_from_summary_commit(commit: dict) -> dict:
    """摘要提交记录 → 内存消息。"""
    meta = dict(commit.get("msg_meta") or {})
    meta["id"] = meta.get("id") or generate_short_id()
    return {
        "role": commit.get("role", "user"),
        "content": commit.get("summary", ""),
        "meta": meta,
    }


# =====================================================================
# 新格式原语（总纲 §3.1 / §3.4 / §3.6）
# =====================================================================


def is_new_format_dir(session_dir: Path | str) -> bool:
    """目录是否为新格式（state.json / checkpoints.jsonl 存在）。"""
    root = Path(session_dir)
    return (root / STATE_FILE).exists() or (root / CHECKPOINTS_FILE).exists()


def is_session_dir(session_dir: Path | str) -> bool:
    """目录是否是会话目录（新格式或旧 index.json/messages.jsonl 任一存在）。"""
    root = Path(session_dir)
    if not root.is_dir():
        return False
    return any(
        (root / name).exists()
        for name in (INDEX_FILE, MESSAGES_FILE, STATE_FILE)
    )


def _filter_meta(meta: Any, allowed: frozenset[str]) -> dict:
    """按白名单裁剪 meta：存在且非 None 的值原样保留（含 False/0/[]/{}）。"""
    if not isinstance(meta, dict):
        return {}
    return {
        key: copy.deepcopy(value)
        for key, value in meta.items()
        if key in allowed and value is not None
    }


def filter_msg_meta(meta: Any) -> dict:
    """消息级 meta 白名单裁剪（新格式落盘用）。"""
    return _filter_meta(meta, _PERSIST_MSG_META_SET)


def filter_block_meta(meta: Any) -> dict:
    """块级 meta 白名单裁剪（新格式落盘用）。"""
    return _filter_meta(meta, _PERSIST_BLOCK_META_SET)


def format_message_line(msg: dict, seq: int) -> dict:
    """新格式自描述消息行：{seq,id,role,content,created_at,meta?}。

    ``content`` 顶层块保留裁剪后的块级 ``meta``；消息级 meta 按白名单裁剪；
    ``False``/``0``/空列表/空对象不会被当作无值跳过。不修改入参。
    缺少 created_at 时补当前时间并回写 msg['meta']（沿用旧 jsonl_line 行为）。
    """
    meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else {}
    legacy_meta = msg.get("_meta")
    if isinstance(legacy_meta, dict):
        if meta:
            merged = dict(legacy_meta)
            merged.update(meta)
            meta = merged
        else:
            meta = legacy_meta
    if not isinstance(msg.get("meta"), dict):
        msg["meta"] = meta
    created_at = meta.get("created_at")
    if not created_at:
        created_at = now_str()
        meta["created_at"] = created_at

    content = msg.get("content")
    if isinstance(content, list):
        blocks: list[Any] = []
        for block in content:
            if not isinstance(block, dict):
                blocks.append(copy.deepcopy(block))
                continue
            copied = copy.deepcopy(block)
            bm = copied.pop("meta", None)
            legacy_bm = copied.pop("_meta", None)
            if isinstance(legacy_bm, dict):
                merged_bm = dict(legacy_bm)
                if isinstance(bm, dict):
                    merged_bm.update(bm)
                bm = merged_bm
            elif bm is None and legacy_bm is not None:
                bm = legacy_bm
            filtered = filter_block_meta(bm)
            if filtered:
                copied["meta"] = filtered
            blocks.append(copied)
        content = blocks
    else:
        content = copy.deepcopy(content)

    line: dict[str, Any] = {
        "seq": seq,
        "id": meta.get("id") or generate_short_id(),
        "role": msg.get("role"),
        "content": content,
        "created_at": created_at,
    }
    line_meta = filter_msg_meta(meta)
    if line_meta:
        line["meta"] = line_meta
    return line


def safe_filename(tool_use_id: str) -> str:
    """按 tool_use_id 生成确定性安全文件名。

    合法 ``[A-Za-z0-9_-]+`` 原样；否则 ``t_{sha256[:16]}``。
    """
    raw = str(tool_use_id or "")
    if _SAFE_FILENAME_RE.fullmatch(raw):
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"t_{digest}"


def derive_tool_result_path(session_dir: Path | str, tool_use_id: str,
                            ext: str = "txt") -> Path:
    """按 tool_use_id 推导 ``{session_dir}/tool-results/{safe}.{ext}``。"""
    suffix = str(ext or "txt").lstrip(".").lower()
    if not _SAFE_FILENAME_RE.fullmatch(suffix):
        raise ValueError(f"Invalid tool result extension: {ext!r}")
    return Path(session_dir) / TOOL_RESULTS_DIR / f"{safe_filename(tool_use_id)}.{suffix}"


def reply_json_path(session_dir: Path | str, tool_use_id: str) -> Path:
    """回复 JSON 路径：``{session_dir}/tool-results/{safe}.json``。"""
    return derive_tool_result_path(session_dir, tool_use_id, "json")


def _block_meta_dict(block: dict) -> dict:
    """读取块级 meta（兼容旧版 `_meta` 键）。"""
    meta = block.get("meta")
    if isinstance(meta, dict):
        return meta
    legacy = block.get("_meta")
    return legacy if isinstance(legacy, dict) else {}


def image_carrier_ids(content: Any) -> list[str]:
    """按出现顺序提取消息 content 里的图片载体 id。

    载体 = 含图 tool_result（id 取 ``tool_use_id``，旧格式 ``tool_call_id`` 兜底，
    再兜底块 id）或旧会话顶层图片块（id 取块 id/``meta.id``）。新会话顶层
    不产生图片块，仅旧格式兼容读取。
    """
    carriers: list[str] = []
    if not isinstance(content, list):
        return carriers
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_result":
            nested = block.get("content")
            meta = _block_meta_dict(block)
            has_nested_image = isinstance(nested, list) and any(
                isinstance(sub, dict) and sub.get("type") == "image"
                for sub in nested
            )
            # 旧格式兼容：多模态结果 content=None + output_path .json / image_refs
            legacy_image = bool(meta.get("image_refs")) or (
                not has_nested_image
                and str(meta.get("output_path") or "").lower().endswith(".json")
            )
            if has_nested_image or legacy_image:
                cid = str(
                    block.get("tool_use_id") or block.get("tool_call_id")
                    or meta.get("id") or block.get("id") or ""
                )
                if cid:
                    carriers.append(cid)
        elif block.get("type") == "image":
            meta = _block_meta_dict(block)
            source = block.get("source") if isinstance(block.get("source"), dict) else {}
            cid = str(
                block.get("id") or meta.get("id")
                or meta.get("attachment_id") or source.get("path") or meta.get("path") or ""
            )
            if cid:
                carriers.append(cid)
    return carriers


def expand_session_rel(
    session_dir: Path | str, rel: str | Path, *, workspace_dir: str | Path | None = None,
) -> str:
    """会话相对路径 → 运行时展开路径（工作区相对 POSIX，无法相对时绝对路径）。

    仅接受会话内相对路径；绝对路径/``..`` 逃逸原样返回空串之外的值（调用方
    应先经 ``resolve_inside_session`` 校验，或依赖本函数的空返回）。
    """
    if not isinstance(rel, (str, Path)):
        return ""
    raw = str(rel)
    if not raw:
        return ""
    resolved = resolve_inside_session(session_dir, raw)
    if resolved is None:
        return raw
    if workspace_dir is not None:
        try:
            ws = Path(workspace_dir).resolve()
            return resolved.relative_to(ws).as_posix()
        except (ValueError, OSError):
            pass
    return resolved.as_posix()


def resolve_inside_session(session_dir: Path | str, rel: str | Path) -> Path | None:
    """把会话相对路径解析为绝对路径；绝对路径/``..`` 逃逸返回 None。"""
    try:
        base = Path(session_dir).resolve()
        rel_path = Path(rel)
        if rel_path.is_absolute():
            return None
        candidate = (base / rel_path).resolve()
        if not candidate.is_relative_to(base):
            return None
        return candidate
    except Exception:  # noqa: BLE001 —— 非法路径按不可解析处理
        return None


# ─── sidecar 孤儿清理（revert / clear 后调用） ─────────────────────────


def _path_after_segment(value: str, segment: str) -> str:
    """取路径中最后一个 ``segment`` 之后的相对部分（找不到返回空串）。"""
    parts = [p for p in str(value or "").replace("\\", "/").split("/") if p and p != "."]
    for idx in range(len(parts) - 1, -1, -1):
        if parts[idx] == segment:
            rest = parts[idx + 1:]
            if rest and ".." not in rest:
                return "/".join(rest)
            return ""
    return ""


def _collect_sidecar_refs(
    node: Any,
    attachments: set[str],
    tool_results: set[str],
    tool_ids: set[str],
) -> None:
    """递归收集节点里引用的附件相对路径、工具输出路径与 tool id。"""
    if isinstance(node, dict):
        btype = node.get("type")
        if btype in ("tool_use", "tool_call"):
            tid = node.get("id")
            if isinstance(tid, str) and tid:
                tool_ids.add(tid)
        elif btype == "tool_result":
            for key in ("tool_use_id", "tool_call_id"):
                tid = node.get(key)
                if isinstance(tid, str) and tid:
                    tool_ids.add(tid)
        for key, value in node.items():
            if isinstance(value, str):
                if key in ("tool_use_id", "tool_call_id") and value:
                    tool_ids.add(value)
                elif key == "output_path" and value:
                    rel = _path_after_segment(value, TOOL_RESULTS_DIR)
                    if rel:
                        tool_results.add(rel)
                    name = value.replace("\\", "/").rsplit("/", 1)[-1]
                    if name:
                        tool_results.add(name)
                elif key in ("path", "rel_path", "file_path", "image_path") and value:
                    rel_a = _path_after_segment(value, ATTACHMENTS_DIR)
                    if rel_a:
                        attachments.add(rel_a)
                    rel_t = _path_after_segment(value, TOOL_RESULTS_DIR)
                    if rel_t:
                        tool_results.add(rel_t)
            elif isinstance(value, (dict, list)):
                _collect_sidecar_refs(value, attachments, tool_results, tool_ids)
    elif isinstance(node, list):
        for item in node:
            if isinstance(item, (dict, list)):
                _collect_sidecar_refs(item, attachments, tool_results, tool_ids)


def prune_orphan_sidecars(
    session_dir: Path | str,
    rows: list[dict] | None,
    *,
    commits: list[dict] | None = None,
) -> list[Path]:
    """删除不再被剩余消息引用的 ``attachments/`` 与 ``tool-results/`` 文件。

    ``rows`` 为剩余 messages.jsonl 行；旧格式另传 ``commits`` 以收集
    blocks 级 ``output_path`` / ``image_refs`` 引用。仅处理会话目录内
    这两个 sidecar 目录，不动逻辑文件、``compacted/`` 备份与 ``exec_*``；
    ``compacted/`` 备份里的旧引用不计入保留集合。删除失败只记日志，
    不影响已完成的截断。
    """
    root = Path(session_dir)
    attachments_keep: set[str] = set()
    tool_results_keep: set[str] = set()
    tool_ids: set[str] = set()
    for row in rows or []:
        _collect_sidecar_refs(row, attachments_keep, tool_results_keep, tool_ids)
    for commit in commits or []:
        if not isinstance(commit, dict):
            continue
        blocks = commit.get("blocks")
        if isinstance(blocks, dict):
            for key in blocks:
                if isinstance(key, str) and key:
                    tool_ids.add(key)
        _collect_sidecar_refs(commit, attachments_keep, tool_results_keep, tool_ids)

    for tid in tool_ids:
        safe = safe_filename(tid)
        for ext in ("txt", "json"):
            tool_results_keep.add(f"{safe}.{ext}")
        if "/" not in tid and "\\" not in tid and tid not in (".", ".."):
            for ext in ("txt", "json"):
                tool_results_keep.add(f"{tid}.{ext}")

    def _iter_files(base: Path):
        if not base.is_dir():
            return
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames.sort()
            for name in sorted(filenames):
                path = Path(dirpath) / name
                if path.is_file():
                    rel = path.relative_to(base).as_posix()
                    yield path, rel

    removed: list[Path] = []
    targets = (
        (root / ATTACHMENTS_DIR, lambda rel: rel in attachments_keep),
        (root / TOOL_RESULTS_DIR,
         lambda rel: rel in tool_results_keep or rel.rsplit("/", 1)[-1] in tool_results_keep),
    )
    for base, is_kept in targets:
        for path, rel in _iter_files(base):
            if is_kept(rel):
                continue
            try:
                path.unlink()
                removed.append(path)
            except OSError as exc:
                logger.warning("[session] 清理孤儿 sidecar 失败 %s: %s", path, exc)
    return removed


# ─── checkpoints.jsonl ───────────────────────────────────────────────


def _checkpoints_path(session_dir_or_file: Path | str) -> Path:
    path = Path(session_dir_or_file)
    if path.name == CHECKPOINTS_FILE:
        return path
    return path / CHECKPOINTS_FILE


def _valid_jsonl_raw_lines(path: Path) -> tuple[list[str], bool]:
    """读取 jsonl 的有效前缀原始行，返回 (raw_lines, needs_repair)。

    逐行解码/解析，遇坏行（含非法字节）即停止（忽略坏尾及其后内容）；
    合法行保留原始文本（去掉行尾换行）。需要修复＝存在坏尾或末行无换行。
    """
    if not path.exists():
        return [], False
    try:
        data = path.read_bytes()
    except OSError:
        return [], False
    if not data:
        return [], False

    raw_lines: list[str] = []
    had_bad = False
    for raw in data.splitlines():
        try:
            text = raw.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            had_bad = True
            break
        if not text:
            continue
        try:
            json.loads(text)
        except (TypeError, ValueError):
            had_bad = True
            break
        raw_lines.append(text)
    needs_repair = had_bad or not data.endswith(b"\n")
    return raw_lines, needs_repair


def repair_jsonl_tail(path: Path | str) -> bool:
    """截断 jsonl 坏尾（半写行/无换行末行），保留有效前缀；返回是否修复。

    仅当末行可疑时做全量校验，避免正常大文件加载时重复解析。
    """
    path = Path(path)
    if not path.exists():
        return False
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if not data:
        return False
    suspicious = not data.endswith(b"\n")
    if not suspicious:
        tail = data[:-1]
        nl = tail.rfind(b"\n")
        last = tail[nl + 1:] if nl >= 0 else tail
        if last.strip():
            try:
                json.loads(last.decode("utf-8-sig").strip())
            except (UnicodeDecodeError, TypeError, ValueError):
                suspicious = True
    if not suspicious:
        return False
    raw_lines, _ = _valid_jsonl_raw_lines(path)
    atomic_write_text(path, "".join(line + "\n" for line in raw_lines))
    return True


def _parse_checkpoint(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    if raw.get("type") != "checkpoint":
        return None
    if raw.get("version") != CHECKPOINT_VERSION:
        return None
    reason = raw.get("reason")
    if reason not in ("compaction", "revert", "clear"):
        return None
    kept_ids = raw.get("kept_ids")
    if not isinstance(kept_ids, list):
        return None
    if any(not isinstance(x, str) or not x for x in kept_ids):
        return None
    summary_id = raw.get("summary_id")
    if summary_id is not None and (not isinstance(summary_id, str) or not summary_id):
        return None
    anchor_id = raw.get("anchor_id")
    if anchor_id is not None and (not isinstance(anchor_id, str) or not anchor_id):
        return None
    generation = raw.get("generation", 0)
    if isinstance(generation, bool) or not isinstance(generation, int):
        generation = 0
    compaction = raw.get("compaction")
    parsed = {
        "type": "checkpoint",
        "version": CHECKPOINT_VERSION,
        "id": str(raw.get("id") or ""),
        "generation": generation,
        "timestamp": str(raw.get("timestamp") or ""),
        "reason": reason,
        "summary_id": summary_id,
        "kept_ids": list(kept_ids),
    }
    if summary_id is None and "anchor_id" in raw:
        parsed["anchor_id"] = anchor_id
    if isinstance(compaction, dict):
        parsed["compaction"] = copy.deepcopy(compaction)
    return parsed


def read_checkpoints(session_dir_or_file: Path | str) -> list[dict]:
    """读取全部有效 checkpoint 记录（坏尾忽略；非 checkpoint/非法记录跳过）。"""
    path = _checkpoints_path(session_dir_or_file)
    raw_lines, _ = _valid_jsonl_raw_lines(path)
    records: list[dict] = []
    for text in raw_lines:
        try:
            parsed = _parse_checkpoint(json.loads(text))
        except (TypeError, ValueError):
            continue
        if parsed is not None:
            records.append(parsed)
    return records


def read_latest_checkpoint(session_dir_or_file: Path | str) -> dict | None:
    """最新一条有效 checkpoint；没有返回 None。"""
    records = read_checkpoints(session_dir_or_file)
    return records[-1] if records else None


def append_checkpoint(session_dir: Path | str, record: dict) -> None:
    """追加一条 checkpoint；坏尾先截断修正再追加，保留全部旧行。"""
    path = _checkpoints_path(session_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw_lines, needs_repair = _valid_jsonl_raw_lines(path)
    if needs_repair:
        atomic_write_text(path, "".join(line + "\n" for line in raw_lines))
    with open(path, "a", encoding="utf-8", newline="") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _line_id(line: dict) -> str:
    value = line.get("id")
    if isinstance(value, str) and value:
        return value
    meta = line.get("meta")
    if isinstance(meta, dict):
        value = meta.get("id")
        if isinstance(value, str) and value:
            return value
    return ""


def _line_meta(line: dict) -> dict:
    meta = line.get("meta")
    if isinstance(meta, dict):
        return meta
    legacy = line.get("_meta")
    return legacy if isinstance(legacy, dict) else {}


def _is_summary_line(line: dict) -> bool:
    return bool(_line_meta(line).get("summary"))


def _is_compaction_event_line(line: dict) -> bool:
    return bool(_line_meta(line).get("compaction_event"))


def _full_valid_lines(lines: list[dict], invalidated: set[str]) -> list[dict]:
    """无 checkpoint 全有效行视图：文件序，排除孤立摘要/compaction_event/失效 id。"""
    result = []
    for line in lines:
        if not isinstance(line, dict):
            continue
        lid = _line_id(line)
        if not lid or lid in invalidated:
            continue
        if _is_summary_line(line) or _is_compaction_event_line(line):
            continue
        result.append(line)
    return result


def build_context_from_checkpoint(
    lines: list[dict],
    checkpoint: dict | None,
    invalidated_ids: set[str] | list[str] | None = None,
    warnings: list[str] | None = None,
) -> list[dict]:
    """按总纲 §3.4 重建模型逻辑视图（返回内存消息列表）。

    - 无 checkpoint / checkpoint 无效 / 锚点缺失：回退全有效行视图（排除孤立摘要、
      compaction_event 与 invalidated_ids），记 warning；
    - 有 checkpoint：``[summary_id] + kept_ids + anchor 之后行``，排除未被引用的
      摘要行、compaction_event 与失效 id；
    - ``after_id``：按原始文件序处理每条带 after_id 的行，仅当目标已在当前序列且
      位于该行之前时移到目标之后；目标缺失/自引用/未来行忽略，不成环。
    """
    line_list = [line for line in (lines or []) if isinstance(line, dict)]
    invalidated = {
        str(x) for x in (invalidated_ids or []) if isinstance(x, str) and x
    }
    issues = warnings if warnings is not None else []

    def _warn(msg: str) -> None:
        issues.append(msg)
        logger.warning("[session-format] %s", msg)

    def _fallback(reason: str) -> list[dict]:
        _warn(f"checkpoint 不可用（{reason}），回退全有效行视图")
        return _full_valid_lines(line_list, invalidated)

    parsed = _parse_checkpoint(checkpoint) if checkpoint is not None else None
    id_index: dict[str, int] = {}
    for idx, line in enumerate(line_list):
        lid = _line_id(line)
        if lid and lid not in id_index:
            id_index[lid] = idx

    if checkpoint is None:
        base_lines = _full_valid_lines(line_list, invalidated)
    elif parsed is None:
        base_lines = _fallback("字段非法")
    else:
        summary_id = parsed.get("summary_id")
        kept_ids = parsed.get("kept_ids") or []
        anchor_id = parsed.get("anchor_id")

        if summary_id is not None:
            summary_idx = id_index.get(summary_id)
            if summary_idx is None:
                base_lines = _fallback(f"summary_id 缺失: {summary_id}")
            else:
                base_lines = [line_list[summary_idx]]
                seen_ids = {summary_id}
                for kid in kept_ids:
                    kidx = id_index.get(kid)
                    if kidx is None or kid in seen_ids:
                        continue
                    kid_line = line_list[kidx]
                    if _is_summary_line(kid_line) or _is_compaction_event_line(kid_line):
                        continue
                    seen_ids.add(kid)
                    base_lines.append(kid_line)
                for line in line_list[summary_idx + 1:]:
                    lid = _line_id(line)
                    if not lid or lid in seen_ids:
                        continue
                    if _is_summary_line(line) or _is_compaction_event_line(line):
                        continue
                    seen_ids.add(lid)
                    base_lines.append(line)
        else:
            if anchor_id is None:
                tail_lines = line_list
                anchor_ok = True
            else:
                anchor_idx = id_index.get(anchor_id)
                anchor_ok = anchor_idx is not None
                tail_lines = line_list[anchor_idx + 1:] if anchor_ok else []
            if not anchor_ok:
                base_lines = _fallback(f"anchor_id 缺失: {anchor_id}")
            else:
                base_lines = []
                seen_ids = set()
                for kid in kept_ids:
                    kidx = id_index.get(kid)
                    if kidx is None or kid in seen_ids:
                        continue
                    kid_line = line_list[kidx]
                    if _is_compaction_event_line(kid_line) or _is_summary_line(kid_line):
                        continue
                    seen_ids.add(kid)
                    base_lines.append(kid_line)
                for line in tail_lines:
                    lid = _line_id(line)
                    if not lid or lid in seen_ids:
                        continue
                    if _is_summary_line(line) or _is_compaction_event_line(line):
                        continue
                    seen_ids.add(lid)
                    base_lines.append(line)

        # 失效 id 排除（summary_id 若被列入 invalidated 也排除）
        base_lines = [
            line for line in base_lines
            if _line_id(line) and _line_id(line) not in invalidated
        ]

    # after_id 重排：按原始文件序处理（摘要/kept 中的目标也在当前序列中）
    if base_lines:
        base_ids = {_line_id(line) for line in base_lines}
        moved_after: dict[str, str] = {}
        for orig in line_list:
            own_id = _line_id(orig)
            if own_id not in base_ids:
                continue
            after_id = _line_meta(orig).get("after_id")
            if not isinstance(after_id, str) or not after_id or after_id == own_id:
                continue
            ordered = [_line_id(x) for x in base_lines]
            if own_id not in ordered:
                continue
            cur_pos = ordered.index(own_id)
            target_pos = ordered.index(after_id) if after_id in ordered else -1
            if target_pos < 0 or target_pos >= cur_pos:
                continue  # 目标缺失或在当前行之后（未来行/自身）→ 忽略
            item = base_lines.pop(cur_pos)
            insert_pos = target_pos + 1
            # 同一目标已有先前移动的行时排在其后，保持文件顺序
            while insert_pos < len(base_lines):
                prev_id = _line_id(base_lines[insert_pos])
                if moved_after.get(prev_id) != after_id:
                    break
                insert_pos += 1
            base_lines.insert(insert_pos, item)
            moved_after[own_id] = after_id

    messages: list[dict] = []
    for idx, line in enumerate(base_lines):
        seq = line.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool):
            seq = idx
        msg = message_from_line(copy.deepcopy(line), None, seq)
        messages.append(msg)
    return messages


# ─── state.json ──────────────────────────────────────────────────────


def default_state(session_id: str = "") -> dict:
    """空/损坏 state.json 的默认结构（权威字段全部缺省）。"""
    return {
        "version": STATE_VERSION,
        "session_id": str(session_id or ""),
        "updated_at": "",
        "preview": "",
        "message_count": 0,
        "last_message_id": "",
        "agent_count": 0,
        "usage": {},
        "context": {
            "epoch": 0,
            "usage": None,
            "invalidated_ids": [],
            "pruned_images": {"demoted_until": None},
        },
        "turn_user_intent": {},
        "time_context": {},
        "model_ref": "",
        "exec": {},
    }


def _int_or_zero(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


def _normalize_context(raw: Any) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    usage = raw.get("usage")
    usage = copy.deepcopy(usage) if isinstance(usage, dict) else None
    invalidated: list[str] = []
    seen: set[str] = set()
    raw_ids = raw.get("invalidated_ids")
    if isinstance(raw_ids, list):
        for item in raw_ids:
            if isinstance(item, str) and item and item not in seen:
                seen.add(item)
                invalidated.append(item)
    pruned = raw.get("pruned_images")
    demoted = None
    if isinstance(pruned, dict):
        value = pruned.get("demoted_until")
        if isinstance(value, str) and value:
            demoted = value
    return {
        "epoch": _int_or_zero(raw.get("epoch", 0)),
        "usage": usage,
        "invalidated_ids": invalidated,
        "pruned_images": {"demoted_until": demoted},
    }


def normalize_state(raw: Any, session_id: str = "") -> dict:
    """补齐 state 字段并规整类型；保留未知顶层运行态键（深拷贝）。"""
    raw = raw if isinstance(raw, dict) else {}
    sid = str(session_id or raw.get("session_id") or "")
    state: dict[str, Any] = {
        "version": STATE_VERSION,
        "session_id": sid,
        "updated_at": str(raw.get("updated_at") or ""),
        "preview": str(raw.get("preview") or ""),
        "message_count": _int_or_zero(raw.get("message_count", 0)),
        "last_message_id": str(raw.get("last_message_id") or ""),
        "agent_count": _int_or_zero(raw.get("agent_count", 0)),
        "usage": copy.deepcopy(raw["usage"]) if isinstance(raw.get("usage"), dict) else {},
        "context": _normalize_context(raw.get("context")),
        "turn_user_intent": (
            copy.deepcopy(raw["turn_user_intent"])
            if isinstance(raw.get("turn_user_intent"), dict) else {}
        ),
        "time_context": (
            copy.deepcopy(raw["time_context"])
            if isinstance(raw.get("time_context"), dict) else {}
        ),
        "model_ref": str(raw.get("model_ref") or ""),
        "exec": copy.deepcopy(raw["exec"]) if isinstance(raw.get("exec"), dict) else {},
    }
    for key, value in raw.items():
        if key in _STATE_KNOWN_KEYS or key in DROPPED_METADATA_KEYS:
            continue
        state[key] = copy.deepcopy(value)
    return state


def read_state(
    session_dir: Path | str,
    *,
    session_id: str | None = None,
    actual_message_count: Any = _UNSET,
    actual_last_message_id: Any = _UNSET,
) -> tuple[dict, list[str]]:
    """读取并校验 state.json，返回 (state, issues)。

    issues 为英文代码列表：missing / invalid_json / unsupported_version /
    session_id_mismatch / cache_stale。前四种回退默认 state（权威字段缺省）；
    cache_stale 仅重算列表缓存字段，保留其余权威字段。
    """
    root = Path(session_dir)
    sid = str(session_id or root.name)
    path = root / STATE_FILE
    if not path.exists():
        return default_state(sid), ["missing"]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 —— 损坏按默认处理
        return default_state(sid), ["invalid_json"]
    if not isinstance(raw, dict):
        return default_state(sid), ["invalid_json"]
    if raw.get("version") != STATE_VERSION:
        return default_state(sid), ["unsupported_version"]
    if raw.get("session_id") != sid:
        return default_state(sid), ["session_id_mismatch"]

    state = normalize_state(raw, sid)
    issues: list[str] = []
    stale = False
    if actual_message_count is not _UNSET:
        if actual_message_count != state["message_count"]:
            stale = True
    if actual_last_message_id is not _UNSET:
        actual_last = "" if actual_last_message_id is None else str(actual_last_message_id)
        if actual_last != state["last_message_id"]:
            stale = True
    if stale:
        issues.append("cache_stale")
        if actual_message_count is not _UNSET:
            state["message_count"] = _int_or_zero(actual_message_count)
        if actual_last_message_id is not _UNSET:
            state["last_message_id"] = (
                "" if actual_last_message_id is None else str(actual_last_message_id)
            )
        state["preview"] = ""
        state["agent_count"] = 0
        state["updated_at"] = ""
    return state, issues


def write_state_atomic(session_dir: Path | str, state: dict) -> None:
    """原子写 state.json（tmp + replace）。"""
    root = Path(session_dir)
    sid = str(state.get("session_id") or root.name) if isinstance(state, dict) else root.name
    normalized = normalize_state(state, sid)
    atomic_write_json(root / STATE_FILE, normalized)


# ─── 回复 JSON（ask_user / 审批 / 工作流表单） ─────────────────────────


def write_reply_json(
    session_dir: Path | str,
    tool_use_id: str,
    *,
    kind: str,
    outcome: str,
    text: str,
    settled_at: str | None = None,
    permission_outcome: str | None = None,
    workflow_link: dict | None = None,
) -> Path:
    """原子写入回复 JSON（tmp + replace），返回写入路径。

    写失败向上抛异常，由调用方视为未结算（保持待答）。
    """
    if kind not in REPLY_KINDS:
        raise ValueError(f"invalid reply kind: {kind!r}")
    if outcome not in REPLY_OUTCOMES:
        raise ValueError(f"invalid reply outcome: {outcome!r}")
    if not isinstance(text, str):
        raise TypeError("reply text must be str")
    payload: dict[str, Any] = {
        "version": REPLY_VERSION,
        "tool_use_id": str(tool_use_id),
        "kind": kind,
        "outcome": outcome,
        "settled_at": settled_at or now_str(),
        "text": text,
    }
    if isinstance(permission_outcome, str) and permission_outcome:
        payload["permission_outcome"] = permission_outcome
    if isinstance(workflow_link, dict) and workflow_link:
        payload["workflow_link"] = copy.deepcopy(workflow_link)
    path = reply_json_path(session_dir, tool_use_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, payload)
    return path


def read_reply_json(session_dir: Path | str, tool_use_id: str) -> dict | None:
    """读取并校验回复 JSON；缺失/损坏/字段不符/旧多模态返回 None。"""
    path = reply_json_path(session_dir, tool_use_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    if data.get("type") == "multimodal":
        return None
    if data.get("version") != REPLY_VERSION:
        return None
    if data.get("tool_use_id") != tool_use_id:
        return None
    if data.get("kind") not in REPLY_KINDS:
        return None
    if not isinstance(data.get("text"), str):
        return None
    outcome = data.get("outcome")
    if outcome is not None and not isinstance(outcome, str):
        return None
    return data


def apply_reply_overlay(messages: list[dict], session_dir: Path | str) -> int:
    """把有效回复 JSON 叠加到占位 tool_result 与对应 tool_use 块（原地）。

    返回叠加的占位块数量。旧会话行内结算字段不受影响（无回复文件时不改）。
    """
    if not messages:
        return 0
    matched: dict[str, str] = {}
    applied = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tid = block.get("tool_use_id")
            if not isinstance(tid, str) or not tid:
                continue
            reply = read_reply_json(session_dir, tid)
            if reply is None:
                continue
            outcome = reply.get("outcome")
            if not isinstance(outcome, str) or not outcome:
                outcome = ""
            block["content"] = reply["text"]
            bm = block.setdefault("meta", {})
            bm["ask_user_completed"] = True
            if outcome:
                bm["outcome"] = outcome
            if isinstance(reply.get("settled_at"), str) and reply["settled_at"]:
                bm["settled_at"] = reply["settled_at"]
            if isinstance(reply.get("permission_outcome"), str) and reply["permission_outcome"]:
                bm["permission_outcome"] = reply["permission_outcome"]
            if isinstance(reply.get("workflow_link"), dict):
                bm["workflow_link"] = copy.deepcopy(reply["workflow_link"])
            if isinstance(reply.get("kind"), str) and reply["kind"]:
                bm["kind"] = reply["kind"]
            matched[tid] = outcome
            applied += 1
    if matched:
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict) or block.get("type") != "tool_use":
                    continue
                tid = block.get("id")
                if tid in matched:
                    bm = block.setdefault("meta", {})
                    bm["answered"] = True
                    if matched[tid]:
                        bm["answered_outcome"] = matched[tid]
    return applied


# ─── meta.json / state.json 字段分派 ────────────────────────────────


# 静态身份/属性：只写 meta.json；其余运行态键进 state.json。
STATIC_META_KEYS = frozenset({
    "created_at", "hidden", "workflow_panel", "workflow", "forked_from",
    "initial_preview", "title_source", "session_id", "model",
    "owner_node_id", "owner_node_name", "owner_user_id", "owner_user_label",
    "channel", "channel_account", "channel_chat",
    # 子代理静态身份
    "exec_id", "task", "role", "parent_session_id", "relation",
    "source_exec_id", "owner_task_id", "max_epochs", "max_iterations",
    "started_at",
})

# 子代理运行态：进 state.json.exec（读取时摊平回内存 metadata）。
EXEC_STATE_KEYS = frozenset({
    "status", "phase", "exit_reason", "ended_at", "duration_seconds",
    "current_tool", "epoch", "stats", "summary",
})

# 不落盘的派生/旧字段（读取后可由 checkpoint/baseline 重新推导）。
DROPPED_METADATA_KEYS = frozenset({
    "preview", "message_count", "last_message_id", "context_overhead",
    "last_server_usage", "last_compact_at", "baseline_id", "patches",
    "context_usage_epoch", "updated_at", "usage", "agent_count",
    "turn_user_intent", "time_context", "model_ref", "exec",
})


def build_meta_payload(session_id: str, name: str, metadata: dict | None) -> dict:
    """新格式 meta.json：只含静态身份/属性。"""
    metadata = metadata if isinstance(metadata, dict) else {}
    static_md = {
        key: copy.deepcopy(value)
        for key, value in metadata.items()
        if key in STATIC_META_KEYS and value is not None
    }
    return {
        "session_id": str(session_id),
        "name": str(name or ""),
        "format_version": FORMAT_VERSION,
        "metadata": static_md,
    }


def build_state_payload(
    session_id: str,
    metadata: dict | None,
    *,
    preview: str = "",
    message_count: int = 0,
    last_message_id: str = "",
    context: dict | None = None,
) -> dict:
    """由内存 metadata + 列表缓存 + context 当前态构造 state.json。"""
    metadata = metadata if isinstance(metadata, dict) else {}
    ctx = copy.deepcopy(context) if isinstance(context, dict) else {}
    if "epoch" not in ctx and "context_usage_epoch" in metadata:
        ctx["epoch"] = metadata.get("context_usage_epoch")
    state: dict[str, Any] = {
        "version": STATE_VERSION,
        "session_id": str(session_id),
        "updated_at": str(metadata.get("updated_at") or ""),
        "preview": str(preview or ""),
        "message_count": message_count,
        "last_message_id": str(last_message_id or ""),
        "agent_count": metadata.get("agent_count", 0),
        "usage": copy.deepcopy(metadata.get("usage"))
        if isinstance(metadata.get("usage"), dict) else {},
        "context": ctx,
        "turn_user_intent": copy.deepcopy(metadata.get("turn_user_intent"))
        if isinstance(metadata.get("turn_user_intent"), dict) else {},
        "time_context": copy.deepcopy(metadata.get("time_context"))
        if isinstance(metadata.get("time_context"), dict) else {},
        "model_ref": str(metadata.get("model_ref") or ""),
        "exec": {},
    }
    exec_state = state["exec"]
    if isinstance(metadata.get("exec"), dict):
        exec_state.update(copy.deepcopy(metadata["exec"]))
    for key in EXEC_STATE_KEYS:
        if key in metadata:
            exec_state[key] = copy.deepcopy(metadata[key])
    mapped = STATIC_META_KEYS | EXEC_STATE_KEYS | DROPPED_METADATA_KEYS | frozenset({
        "context_usage_epoch", "agent_count", "usage", "updated_at",
        "turn_user_intent", "time_context", "model_ref", "exec",
        "subagent_count",
    })
    for key, value in metadata.items():
        if key in mapped:
            continue
        state[key] = copy.deepcopy(value)
    return normalize_state(state, session_id)


def merge_state_into_metadata(meta_metadata: dict | None, state: dict) -> dict:
    """把 meta.json 的静态 metadata 与 state.json 当前态合并成内存 metadata 视图。"""
    md = copy.deepcopy(meta_metadata) if isinstance(meta_metadata, dict) else {}
    md["updated_at"] = str(state.get("updated_at") or "")
    md["usage"] = copy.deepcopy(state.get("usage")) if isinstance(state.get("usage"), dict) else {}
    md["agent_count"] = state.get("agent_count", 0)
    if state.get("model_ref"):
        md["model_ref"] = str(state["model_ref"])
    else:
        md.pop("model_ref", None)
    for key in ("turn_user_intent", "time_context"):
        value = state.get(key)
        if isinstance(value, dict) and value:
            md[key] = copy.deepcopy(value)
        else:
            md.pop(key, None)
    exec_state = state.get("exec")
    if isinstance(exec_state, dict):
        for key, value in exec_state.items():
            md[key] = copy.deepcopy(value)
    for key, value in state.items():
        if key in _STATE_KNOWN_KEYS:
            continue
        md[key] = copy.deepcopy(value)
    return md
