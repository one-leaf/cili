"""安全解压 ZIP：路径穿越、绝对路径、符号链接、解压炸弹的统一防线。

两处调用方（升级包、技能包）需求不同：

- **升级包**来自官方 Release，体积约 60MB、最深 10 层、单文件约 3.5MB，
  条目与总量都要按仓库实际规模放宽（见 ``updater._safe_extract`` 的入参）。
- **技能包**来自任意地址，按 1000 条目 / 20MB 单文件 / 50MB 总量严控。

所以阈值做成参数，校验逻辑只有一份。拒绝时抛 ``ArchiveRejected``（带
``reason`` 分类），调用方各自翻译成自己的错误类型/返回语义。
"""

from __future__ import annotations

import os
import shutil
import stat as stat_mod
import zipfile
from pathlib import Path

from core.fs_utils import WINDOWS_RESERVED_NAMES, is_path_within

# 默认值即技能包的严控口径；升级包显式放宽。
DEFAULT_MAX_ENTRIES = 1000
DEFAULT_MAX_FILE_BYTES = 20 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_DEPTH = 8


class ArchiveRejected(Exception):
    """压缩包被安全校验拒绝。``reason`` 供调用方决定错误码/文案。"""

    def __init__(self, message: str, *, reason: str = "invalid_archive") -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason


def _checked_parts(raw_name: str, *, max_depth: int, windows_safe: bool) -> list[str]:
    """校验条目路径，返回规范化分段（空表示目录项自身就是根）。

    ``windows_safe`` 才查 Windows 保留名与结尾空格/点：这两条只在目标文件
    系统是 Windows 时才成立，用在跨平台也要工作的归档上会误伤。
    """
    name = raw_name.replace("\\", "/")
    if "\x00" in name:
        raise ArchiveRejected("压缩包包含非法文件名（空字符）")
    if name.startswith("/") or (len(name) > 1 and name[1] == ":" and name[0].isalpha()):
        raise ArchiveRejected("压缩包包含绝对路径")

    parts = [p for p in name.split("/") if p not in ("", ".")]
    if len(parts) > max_depth:
        raise ArchiveRejected("压缩包目录层级过深", reason="too_large")
    for part in parts:
        if part == "..":
            raise ArchiveRejected("压缩包包含 ../ 路径穿越")
        if len(part) > 255:
            raise ArchiveRejected("压缩包包含过长文件名")
        if windows_safe:
            if part.endswith((" ", ".")):
                raise ArchiveRejected(f"压缩包包含 Windows 非法文件名：{part!r}")
            if part.split(".")[0].upper() in WINDOWS_RESERVED_NAMES:
                raise ArchiveRejected(f"压缩包包含 Windows 保留文件名：{part!r}")
    if any(part.lower() == ".git" for part in parts):
        raise ArchiveRejected("压缩包不能包含 .git 目录")
    return parts


def is_reparse_point(path: Path) -> bool:
    """Windows junction / 符号链接（``Path.is_symlink`` 对 junction 返回 False）。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    flag = getattr(stat_mod, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(attrs & flag)


def ensure_no_links(root: Path, *, label: str = "压缩包") -> None:
    """遍历已解压目录，发现符号链接/junction 即拒绝（平台差异的兜底）。"""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            if path.is_symlink() or is_reparse_point(path):
                raise ArchiveRejected(f"{label}包含链接：{name}")


def safe_extract_zip(
    zip_path: str | Path,
    dest_dir: str | Path,
    *,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_depth: int = DEFAULT_MAX_DEPTH,
    windows_safe: bool = True,
    label: str = "压缩包",
    reject_links: bool = True,
) -> None:
    """把 ``zip_path`` 安全解压到 ``dest_dir``；任何可疑条目抛 ``ArchiveRejected``。

    逐条目校验后再写盘，不用 ``extractall``：后者只做一次路径检查，
    对符号链接、大小写冲突、解压炸弹都不设防。
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    root = os.path.realpath(dest)
    seen: set[str] = set()
    total_bytes = 0
    entry_count = 0

    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                parts = _checked_parts(
                    info.filename, max_depth=max_depth, windows_safe=windows_safe,
                )
                if not parts:
                    continue
                # 大小写不敏感的平台（Windows/macOS）上 foo/SKILL.md 与 foo/skill.md
                # 会覆盖同一文件，先解出的内容被后解出的静默顶掉。
                key = "/".join(parts).casefold()
                if key in seen:
                    raise ArchiveRejected("压缩包包含重复路径（大小写冲突）")
                seen.add(key)

                entry_count += 1
                if entry_count > max_entries:
                    raise ArchiveRejected(f"{label}条目数超过 {max_entries} 上限", reason="too_large")
                if info.flag_bits & 0x1:
                    raise ArchiveRejected("不支持加密压缩包")
                mode = (info.external_attr >> 16) & 0xFFFF
                if stat_mod.S_ISLNK(mode):
                    raise ArchiveRejected(f"{label}包含符号链接")

                target = dest.joinpath(*parts)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                if info.file_size > max_file_bytes:
                    raise ArchiveRejected(
                        f"{label}内单个文件超过 {max_file_bytes // (1024 * 1024)} MB",
                        reason="too_large",
                    )
                total_bytes += info.file_size
                if total_bytes > max_total_bytes:
                    raise ArchiveRejected(
                        f"{label}解压后超过 {max_total_bytes // (1024 * 1024)} MB 上限",
                        reason="too_large",
                    )

                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)

                # 写盘后再核一次真实路径：entry 名已校验，这里防的是「上级目录
                # 本身是链接」这类点名的绕法。
                if not is_path_within(os.path.realpath(target), root):
                    raise ArchiveRejected(f"{label}解压路径越界")
    except zipfile.BadZipFile as e:
        raise ArchiveRejected(f"{label}损坏或格式不支持") from e
    except OSError as e:
        raise ArchiveRejected(f"{label}解压失败：{e}") from e

    if reject_links:
        ensure_no_links(dest, label=label)
