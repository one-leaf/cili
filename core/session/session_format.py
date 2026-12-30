"""会话持久化格式：文件常量与「消息 ↔ jsonl 行 / 提交记录」转换。

从 ``core.session.session`` 拆出：会话的**格式**是迁移（core.migration）与会话存储
（core.session.session）共同遵循的契约，两边都要用它。放在这里后两边只依赖本模块，
``migration ↔ session`` 不再互相 import。

零 core 依赖（只用标准库），不会与任何模块成环。
"""

from __future__ import annotations

import json
import secrets
from typing import Any

from core.fs_utils import atomic_write_text
from core.media.image_pipeline import sanitize_images_for_persistence
from core.time_utils import now_str

MESSAGES_FILE = "messages.jsonl"
INDEX_FILE = "index.json"   # 模型提交视图（commits），不存消息正文
META_FILE = "meta.json"
BASELINE_FILE = "baseline.jsonl"  # 统一基线快照流（每行一条完整 baseline 记录）
SCHEMA_VERSION = 2

# 只在内存消息里存在、永不落盘的 _meta 键（值不是 JSON 原生类型）。
MEMORY_ONLY_META = frozenset({"conclusion"})

# 只属于 messages.jsonl 行、不写入 commits 的压缩元数据。
HISTORY_ONLY_META = frozenset({
    "summary", "persist_history", "compaction", "compaction_event",
})

# 行级 _meta 白名单：索引重建 / UI 回放 / 搜索仍要识别的注入标记。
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


def write_jsonl(path, lines: list[dict]) -> None:
    """整体重写 jsonl（原子；仅 revert/clear 等显式销毁操作使用）。"""
    atomic_write_text(
        path,
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
    )


def strip_block_meta(content: Any) -> Any:
    """深拷贝 content 并移除各 block 的 _meta（jsonl 只存内容历史）。"""
    if not isinstance(content, list):
        return content
    out = []
    for block in content:
        if not isinstance(block, dict):
            out.append(block)
            continue
        b = dict(block)
        b.pop("_meta", None)
        out.append(b)
    return out


def extract_block_meta(content: Any) -> dict:
    """从 content blocks 提取 block 级 _meta，键为 block id（tool_use_id/id）。"""
    blocks: dict = {}
    if not isinstance(content, list):
        return blocks
    for block in content:
        if not isinstance(block, dict):
            continue
        bm = block.get("_meta")
        if not bm:
            continue
        key = block.get("tool_use_id") or block.get("tool_call_id") or block.get("id")
        if key:
            # conclusion 是内存控制流信号（dataclass 实例），不可 JSON 序列化，
            # 也不该跨重启存活：恢复后的回合由审批卡/待答标记驱动。
            blocks[key] = {k: v for k, v in bm.items() if k not in MEMORY_ONLY_META}
    return blocks


def merge_block_meta(content: Any, blocks: dict | None) -> None:
    """把 commits 的 block 级 _meta 合并回消息的 blocks（原地）。"""
    if not isinstance(content, list) or not blocks:
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        key = block.get("tool_use_id") or block.get("tool_call_id") or block.get("id")
        if key and key in blocks:
            block["_meta"] = dict(blocks[key])


def jsonl_line(msg: dict, seq: int, image_mode: str = "full") -> dict:
    """把内存消息序列化为 jsonl 行（含 id + created_at，剥离 _meta）。

    ``image_mode=current_turn`` 时把图片块替换为引用文本；full 保持旧行为。
    """
    meta = msg.get("_meta") or {}
    content = msg.get("content")
    if image_mode == "current_turn":
        content = sanitize_images_for_persistence(content)
    line = {
        "seq": seq,
        "id": meta.get("id", ""),
        "role": msg.get("role"),
        "content": strip_block_meta(content),
    }
    # 压缩信息需要跨重载识别；只保存白名单键，避免把内部 _meta 写进 jsonl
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
        if "_meta" not in msg:
            msg["_meta"] = {}
        msg["_meta"]["created_at"] = created_at
    line["created_at"] = created_at
    return line


def message_from_line(line: dict, msg_meta: dict | None, seq: int) -> dict:
    """从 jsonl 行 + 消息级 _meta 重建内存消息。"""
    meta = dict(msg_meta or {})
    line_meta = line.get("meta")
    if isinstance(line_meta, dict):
        meta.update(line_meta)
    meta["id"] = line.get("id") or meta.get("id") or generate_short_id()
    meta["seq"] = seq
    created_at = line.get("created_at")
    if created_at:
        meta["created_at"] = created_at
    return {"role": line.get("role"), "content": line.get("content"), "_meta": meta}


def commit_for_message(msg: dict, seq: int) -> dict:
    """普通消息 → 提交记录（内容读 jsonl，_meta 内嵌）。

    压缩元数据只存 messages.jsonl 行，不写入 commits；重载时从行恢复。
    """
    meta = msg.get("_meta") or {}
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
    meta = msg.get("_meta") or {}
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
        "_meta": meta,
    }
