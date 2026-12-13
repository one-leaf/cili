"""记忆摘要的布局兼容。

旧布局：``{workspace}/.cili/memory/summary.md``
新布局：``{workspace}/.cili/cache/memory/summary.md``
读取优先新路径；写入仍由调用方决定。
"""

from __future__ import annotations

from pathlib import Path


def _cache_dir(memory_dir: str | Path) -> Path:
    return Path(memory_dir).parent / "cache" / "memory"


def resolve_existing(memory_dir: str | Path, name: str) -> Path:
    """返回优先的新路径（存在时）或旧路径。"""
    old = Path(memory_dir) / name
    new = _cache_dir(memory_dir) / name
    return new if new.is_file() else old


def write_path(memory_dir: str | Path, name: str) -> Path:
    """本机缓存文件的写入路径（cache/memory/），避免进入共享 Git。"""
    path = _cache_dir(memory_dir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def read_text(memory_dir: str | Path, name: str) -> str:
    """读取摘要；旧/新路径都不存在时返回空串。"""
    path = resolve_existing(memory_dir, name)
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""
