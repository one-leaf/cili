"""邮件 IMAP 游标与拦截记录（按账号分文件，读-改-写互不覆盖）。

文件：

- ``data/cili/tools/email/accounts/{id}.json``：UIDVALIDITY + last_uid（单条状态）；
- ``data/cili/tools/email/accounts/{id}.ignored.jsonl``：拦截事件，一行一条、
  追加写；超过大小上限时保留最近若干行；单行损坏只跳过该条，不影响其余记录与游标。

文件不存在 = 首次启动：轮询层据此跳过历史邮件（§3.7）。旧版把 ``ignored``
内嵌在游标 JSON 里，首次加载自动迁移到 JSONL。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from core.config import DATA_DIR
from core.fs_utils import atomic_write_json, atomic_write_text, load_json_or_backup

_MAX_IGNORED_BYTES = 5 * 1024 * 1024
_KEEP_IGNORED_LINES = 5000

logger = logging.getLogger(__name__)


@dataclass
class CursorData:
    """一个账号的传输层状态。"""

    uidvalidity: int = 0
    last_uid: int = 0
    # UID -> 连续下载失败次数；达到上限后跳过该毒消息，避免永久卡住整个账号。
    fetch_failures: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict | None) -> "CursorData":
        if not isinstance(data, dict):
            return cls()
        raw_failures = data.get("fetch_failures")
        failures: dict[str, int] = {}
        if isinstance(raw_failures, dict):
            for uid, count in raw_failures.items():
                uid_key = str(uid)
                if not uid_key.isdigit():
                    continue
                try:
                    failures[uid_key] = int(count)
                except (TypeError, ValueError):
                    continue
        return cls(
            uidvalidity=int(data.get("uidvalidity") or 0),
            last_uid=int(data.get("last_uid") or 0),
            fetch_failures=failures,
        )

    def to_dict(self) -> dict:
        return {
            "uidvalidity": self.uidvalidity,
            "last_uid": self.last_uid,
            "fetch_failures": dict(self.fetch_failures),
        }


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = str(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _LOCKS[key] = lock
        return lock


def cursor_path(account_id: str) -> Path:
    """游标文件路径（账号 id = 邮箱地址，已由配置层校验无路径分隔符）。"""
    from core.account_ids import validate_account_id

    return DATA_DIR / "tools" / "email" / "accounts" / f"{validate_account_id(account_id)}.json"


def ignored_events_path(account_id: str) -> Path:
    """拦截事件 JSONL 路径（与游标同目录，按账号分文件）。"""
    from core.account_ids import validate_account_id

    return DATA_DIR / "tools" / "email" / "accounts" / (
        f"{validate_account_id(account_id)}.ignored.jsonl"
    )


def load_cursor(account_id: str) -> CursorData | None:
    """读游标；文件不存在返回 None（= 首次启动，跳过历史）。"""
    path = cursor_path(account_id)
    if not path.exists():
        return None
    raw = load_json_or_backup(path, {})
    cursor = CursorData.from_dict(raw)
    # 旧版游标把拦截事件内嵌在 JSON 里：迁移到 JSONL 后重写去掉旧字段
    legacy = raw.get("ignored") if isinstance(raw, dict) else None
    if isinstance(legacy, list) and legacy:
        # 迁移成功才重写游标去掉旧字段：写 JSONL 失败时保留旧数据，下次再试
        if _migrate_legacy_ignored(account_id, legacy):
            save_cursor(account_id, cursor)
    return cursor


def save_cursor(account_id: str, cursor: CursorData, *, fsync: bool = True) -> bool:
    path = cursor_path(account_id)
    try:
        with _lock_for(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path, cursor.to_dict(), fsync=fsync)
        return True
    except OSError:
        return False


def _append_events(account_id: str, events: list[dict]) -> None:
    """追加拦截事件到 JSONL（一行一条；失败由调用方处理）。"""
    path = ignored_events_path(account_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _lock_for(path):
        with open(path, "a", encoding="utf-8", newline="") as f:
            for event in events:
                f.write(json.dumps(event, ensure_ascii=False) + "\n")
            f.flush()
        # 文件按时间追加；超限时只保留最近一段，避免长期运行无限增长。
        try:
            if path.stat().st_size > _MAX_IGNORED_BYTES:
                lines = path.read_text(encoding="utf-8").splitlines()
                atomic_write_text(
                    path, "\n".join(lines[-_KEEP_IGNORED_LINES:]) + "\n"
                )
        except OSError as e:
            logger.warning("[email] 轮转拦截记录失败: %s（%s）", e, path)


def _read_events(account_id: str) -> list[dict]:
    """读取全部拦截事件；坏行跳过（单行损坏不影响其它记录）。"""
    path = ignored_events_path(account_id)
    if not path.exists():
        return []
    events: list[dict] = []
    with _lock_for(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                for lineno, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        logger.warning("[email] 跳过损坏的拦截记录 %s:%s", path, lineno)
                        continue
                    if isinstance(event, dict):
                        events.append(event)
        except OSError as e:
            logger.warning("[email] 读取拦截记录失败: %s（%s）", e, path)
    return events


def _migrate_legacy_ignored(account_id: str, events: list) -> bool:
    """旧版内嵌 ignored 列表 → JSONL（保持原字段）。返回是否迁移成功。"""
    valid = [dict(e) for e in events if isinstance(e, dict)]
    if not valid:
        return True
    try:
        _append_events(account_id, valid)
        logger.info(
            "[email] 已迁移 %s 条旧版拦截记录到 %s",
            len(valid), ignored_events_path(account_id),
        )
        return True
    except OSError as e:
        logger.warning("[email] 迁移旧版拦截记录失败: %s", e)
        return False


def record_ignored(account_id: str, reason: str, sender: str) -> None:
    """记一条被拦截的入站（静默丢弃的观测点，§3.9）。失败只忽略。"""
    try:
        _append_events(account_id, [{
            "reason": reason,
            "from": sender,
            "at": time.time(),
        }])
    except OSError:
        return


def ignored_summary(account_id: str, *, window_seconds: float = 86400.0) -> dict:
    """最近窗口内的拦截汇总：总数、按原因分布、最近 5 条。"""
    # 顺带完成旧版游标内嵌记录的迁移
    load_cursor(account_id)
    cutoff = time.time() - window_seconds
    events = [
        e for e in _read_events(account_id)
        if float(e.get("at") or 0) >= cutoff
    ]
    by_reason: dict[str, int] = {}
    for e in events:
        reason = str(e.get("reason") or "unknown")
        by_reason[reason] = by_reason.get(reason, 0) + 1
    recent = [
        {
            "from": str(e.get("from") or ""),
            "reason": str(e.get("reason") or ""),
            "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(e.get("at") or 0))),
        }
        for e in events[-5:]
    ]
    return {"total": len(events), "by_reason": by_reason, "recent": recent}