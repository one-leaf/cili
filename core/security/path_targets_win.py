"""Windows 路径异常检测：字符串级规则可能被 NTFS 解析差异绕过的写法。

思路：在被判定路径进入规则匹配前，先看它是否含「人眼看到的路径」与
「内核实际解析的路径」不一致的构造。命中即按可疑处理（调用方决定 ask 还是 deny）。

覆盖：

- NTFS 备用数据流 ``file.txt:stream``（盘符冒号除外；``C:file`` 也视为相对盘符）；
- 尾随点 / 空格（Win32 层会剥离，导致校验路径 ≠ 实际路径）；
- DOS 设备名 ``CON`` / ``NUL`` / ``COM1`` / ``LPT1``，含扩展名形式 ``CON.txt``；
- 三个及以上连续点（``...`` 会被部分 API 折叠）；
- ``\\?\\`` 长路径前缀与 UNC 路径（``\\\\server\\share``）。

不覆盖：8.3 短名（需要查卷才能解析，成本过高）。
"""

from __future__ import annotations

import re

_DEVICE_NAMES = frozenset({
    "con", "prn", "aux", "nul", "conin$", "conout$",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})

_DRIVE_COLON = re.compile(r"^[A-Za-z]:(?:$|[\\/])")
_UNC_PREFIX = re.compile(r"^(?:\\\\|//)")


_PY_STRING_PREFIX = re.compile(r"^(?:[rRbBuUfF]{1,2})(?=['\"])")


def _strip_quotes(value: str) -> str:
    """剥一层包裹引号与 Python 字符串前缀；尾随空白保留——它就是要检测的异常。

    Python 目标收集器保留源码原文（``open(r"C:\\x", "w")`` 的 raw 是
    ``r"C:\\x"``），不先去掉前缀会把 ``r"C:`` 里的冒号误判成数据流。
    """
    text = value.lstrip()
    text = _PY_STRING_PREFIX.sub("", text)
    while len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1]
    return text


def suspicious_path_reason(path: str) -> str | None:
    """返回可疑原因（中文，供审批卡展示）；正常路径返回 None。

    纯字符串判定：不 stat、不 realpath，入参可以是原始 token。
    """
    if not path:
        return None
    raw = _strip_quotes(str(path))
    if not raw:
        return None

    if raw.startswith("\\\\?\\") or raw.startswith("\\\\.\\"):
        return "长路径/设备前缀"

    if _UNC_PREFIX.match(raw):
        return "UNC 网络路径"

    # 段末空格/点是 Win32 会剥离的写法，单独在原始串上判（split 会吃掉）
    if raw != raw.rstrip(" ") and not raw.endswith(("/", "\\")):
        return "尾随点或空格"

    # 去掉 UNC 前缀后按段检查；同时把两种分隔符统一
    parts = [p for p in raw.replace("\\", "/").split("/") if p]
    for idx, part in enumerate(parts):
        if part in (".", ".."):
            continue
        # 盘符段 C: 本身合法；C:file（无分隔符直接跟文件名）是相对盘符语义
        if len(part) == 2 and part[0].isalpha() and part[1] == ":":
            continue
        if _DRIVE_COLON.match(part):
            # C:\... 形式在 split 后不应出现（含分隔符），出现即异常
            return "路径段内含盘符分隔符"
        # 尾随点或空格（先判，否则尾部被 rstrip 掉后冒号/设备名检查会失准）
        # 注意：rstrip 包含空格，仅当段末是空格/点时命中
        if part != part.rstrip(" .") and not part.endswith(("/", "\\")):
            if part.rstrip(" .").endswith(":"):
                return "NTFS 备用数据流"
            return "尾随点或空格"
        # NTFS 备用数据流：非盘符段内出现冒号
        if ":" in part:
            return "NTFS 备用数据流"
        # 三个及以上连续点
        if "..." in part:
            return "连续三个及以上点"
        # DOS 设备名（含扩展名 / 带空格）
        stem = part.split(".", 1)[0].strip().lower()
        if stem in _DEVICE_NAMES:
            return "DOS 设备名"

    return None


def is_suspicious_path(path: str) -> bool:
    return suspicious_path_reason(path) is not None
