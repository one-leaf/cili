"""pending.json 原子读写（路径由调用方注入；纯 stdlib）。"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from .model import PendingInteraction

logger = logging.getLogger(__name__)

PENDING_FILE = "pending.json"
PENDING_VERSION = 1


def pending_path(session_dir: Path | str) -> Path:
    return Path(session_dir) / PENDING_FILE


def build_payload(session_id: str, items: list[PendingInteraction], updated_at: str = "") -> dict[str, Any]:
    return {
        "version": PENDING_VERSION,
        "session_id": session_id,
        "updated_at": updated_at,
        "items": [item.to_record() for item in items],
    }


def write_pending_file(path: Path | str, payload: dict[str, Any]) -> None:
    """原子写 pending.json（同目录临时文件 + os.replace）。失败向上抛。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".pending.", suffix=".tmp", dir=str(target.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_pending_file(path: Path | str) -> list[dict[str, Any]]:
    """读取 pending.json 原始记录；缺失返回 []，损坏告警并返回 []。"""
    target = Path(path)
    if not target.exists():
        return []
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 —— 损坏文件按空处理
        logger.warning("[pending] 读取 %s 失败（按空处理）: %s", target, exc)
        return []
    if not isinstance(raw, dict):
        logger.warning("[pending] %s 顶层不是对象（按空处理）", target)
        return []
    items = raw.get("items")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def load_pending_items(path: Path | str) -> list[PendingInteraction]:
    items: list[PendingInteraction] = []
    for record in read_pending_file(path):
        try:
            item = PendingInteraction.from_record(record)
        except Exception:  # noqa: BLE001 —— 单条损坏跳过
            logger.warning("[pending] 跳过损坏记录", exc_info=True)
            continue
        if item.request_id and item.tool_use_id:
            items.append(item)
    return items
