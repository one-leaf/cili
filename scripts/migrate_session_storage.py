"""一次性迁移旧会话工具输出到新布局 ``tool-results/``。

把旧 v4 数据里的以下产物收拢到各自 session（含 ``exec_*`` 子代理）的
``tool-results/``，旧 cache 附件复制到会话 ``attachments/``（源文件保留，
旧 ``image_refs`` 缓存路径仍可读）：

- ``.cili/cache/tool_output/{session|exec}/*.txt|*.json``
- 会话根 / ``exec_*`` 根的 ``*.txt|*.json``（排除 index/meta/state 等逻辑文件）
- 旧 ask_user 根答案 txt

幂等、可重复运行：目标已存在且内容一致则删除源；不一致保留源并记 warning。
用法：

    python scripts/migrate_session_storage.py
    python scripts/migrate_session_storage.py --data-dir path/to/.cili
"""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

logger = logging.getLogger("session_storage_migration")

_LOGICAL_FILES = frozenset({
    "index.json", "meta.json", "state.json", "goal.json",
})
_MOVE_SUFFIXES = (".txt", ".json")


def _result() -> dict:
    return {
        "sessions": 0,
        "files_moved": 0,
        "attachments_copied": 0,
        "skipped": 0,
        "conflicts": 0,
    }


def _move_file(src: Path, dst_dir: Path, stats: dict, *, dry_run: bool = False) -> None:
    if not src.is_file():
        return
    dst = dst_dir / src.name
    if dst.exists():
        try:
            same = dst.read_bytes() == src.read_bytes()
        except OSError:
            same = False
        if same:
            if not dry_run:
                src.unlink(missing_ok=True)
            stats["skipped"] += 1
        else:
            stats["conflicts"] += 1
            logger.warning("[session-storage-migrate] 目标已存在且内容不同，保留源: %s -> %s", src, dst)
        return
    if not dry_run:
        dst_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
    stats["files_moved"] += 1


def _copy_attachments(src_dir: Path, dst_dir: Path, stats: dict, *,
                      dry_run: bool = False) -> None:
    """复制旧 cache attachments 到会话 attachments（保留 cache 源以兼容旧路径）。"""
    if not src_dir.is_dir():
        return
    for src in sorted(src_dir.rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(src_dir)
        dst = dst_dir / rel
        if dst.exists():
            continue
        if not dry_run:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        stats["attachments_copied"] += 1


def _migrate_root_outputs(root: Path, target: Path, stats: dict, *,
                          dry_run: bool = False) -> None:
    if not root.is_dir():
        return
    for f in sorted(root.iterdir()):
        if not f.is_file():
            continue
        if f.name in _LOGICAL_FILES or f.name.startswith("."):
            continue
        if f.suffix.lower() in _MOVE_SUFFIXES:
            _move_file(f, target, stats, dry_run=dry_run)


def _migrate_cache_dir(cache_dir: Path, target: Path, attachments_dir: Path | None,
                       stats: dict, *, dry_run: bool = False) -> None:
    if not cache_dir.is_dir():
        return
    if attachments_dir is not None:
        _copy_attachments(
            cache_dir / "attachments", attachments_dir, stats, dry_run=dry_run,
        )
    for f in sorted(cache_dir.iterdir()):
        if not f.is_file():
            continue
        if f.name.startswith("."):
            continue
        if f.suffix.lower() in _MOVE_SUFFIXES:
            _move_file(f, target, stats, dry_run=dry_run)


def _migrate_exec_dir(exec_dir: Path, cache_root: Path, stats: dict, *,
                      dry_run: bool = False) -> int:
    before = stats["files_moved"] + stats["attachments_copied"] + stats["skipped"]
    tool_results = exec_dir / "tool-results"
    _migrate_root_outputs(exec_dir, tool_results, stats, dry_run=dry_run)
    keys = [exec_dir.name]
    alt_key = exec_dir.name.removeprefix("exec_")
    if alt_key and alt_key not in keys:
        keys.append(alt_key)
    for key in keys:
        cache_dir = cache_root / key
        if cache_dir.is_dir():
            _migrate_cache_dir(
                cache_dir, tool_results, exec_dir / "attachments", stats,
                dry_run=dry_run,
            )
    return stats["files_moved"] + stats["attachments_copied"] + stats["skipped"] - before


def migrate_data_dir(data_dir: str | Path, *, dry_run: bool = False) -> dict:
    """迁移单个工作区数据目录（``{workspace}/.cili`` 或 ``data/.cili``）。"""
    data_dir = Path(data_dir)
    stats = _result()
    sessions_dir = data_dir / "sessions"
    if not sessions_dir.is_dir():
        return stats
    cache_root = data_dir / "cache" / "tool_output"
    for session_dir in sorted(sessions_dir.iterdir()):
        if not session_dir.is_dir() or session_dir.name.startswith("."):
            continue
        stats["sessions"] += 1
        before = (_stats_sum(stats))
        tool_results = session_dir / "tool-results"
        _migrate_root_outputs(session_dir, tool_results, stats, dry_run=dry_run)
        _migrate_cache_dir(
            cache_root / session_dir.name, tool_results,
            session_dir / "attachments", stats, dry_run=dry_run,
        )
        for exec_dir in sorted(session_dir.glob("exec_*")):
            if exec_dir.is_dir():
                _migrate_exec_dir(exec_dir, cache_root, stats, dry_run=dry_run)
        changed = _stats_sum(stats) - before
        if changed:
            logger.info(
                "[session-storage-migrate] %s: 迁移 %d 项", session_dir.name, changed,
            )
    return stats


def _stats_sum(stats: dict) -> int:
    return (
        stats["files_moved"] + stats["attachments_copied"]
        + stats["skipped"] + stats["conflicts"]
    )


def _iter_default_data_dirs() -> list[Path]:
    from core.ws.layout_migration import _data_dirs

    return _data_dirs()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="迁移旧会话工具输出到 tool-results/")
    parser.add_argument(
        "--data-dir", action="append", default=None,
        help="指定工作区数据目录（.cili），可重复；缺省迁移所有已登记工作区与 System",
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计不落盘")
    parser.add_argument("--verbose", action="store_true", help="输出详细日志")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(message)s",
    )
    data_dirs = [Path(p) for p in args.data_dir] if args.data_dir else _iter_default_data_dirs()
    totals = _result()
    for data_dir in data_dirs:
        if not data_dir.is_dir():
            logger.warning("[session-storage-migrate] 跳过不存在的目录: %s", data_dir)
            continue
        logger.info("[session-storage-migrate] 扫描 %s", data_dir)
        stats = migrate_data_dir(data_dir, dry_run=args.dry_run)
        for key in totals:
            totals[key] += stats[key]
    logger.info(
        "[session-storage-migrate] 完成: sessions=%d files_moved=%d "
        "attachments_copied=%d skipped=%d conflicts=%d%s",
        totals["sessions"], totals["files_moved"], totals["attachments_copied"],
        totals["skipped"], totals["conflicts"],
        " (dry-run)" if args.dry_run else "",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
