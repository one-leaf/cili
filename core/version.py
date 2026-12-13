"""版本号解析与比较（唯一实现）。

两处调用方的需求不同，但都从同一份「取数字前缀」的分段逻辑出发：

- **升级包**（``updater``）比较 ``vYYYYMMDD`` 这类日期版本，要求空段/非数字段
  按 0 处理、长度不同按 0 补齐。
- **依赖版本**（``main``）比较 pip 安装的版本（``2.0.0.post1``、``7.7.1rc1``），
  只关心最低可接受版本，所以数字前缀之后的字母后缀直接忽略。
"""

from __future__ import annotations

import re

_SEGMENT_SPLIT = re.compile(r"[.\-+]")
_LEADING_DIGITS = re.compile(r"\d+")


def parse_version(version: str) -> tuple[int, ...]:
    """分段解析：只按 ``.`` 切段，每段剔除全部非数字字符；无数字按 0。

    ``"1.2.3"`` → ``(1, 2, 3)``，``"1.0.0-beta"`` → ``(1, 0, 0)``（后缀并入
    第三段后剔除），``"v2.0.0"`` → ``(2, 0, 0)``，``"1..3"`` → ``(1, 0, 3)``，
    ``"abc"`` → ``(0,)``。
    """
    parts: list[int] = []
    for seg in str(version or "").strip().split("."):
        digits = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def parse_version_prefix(version: str) -> tuple[int, ...]:
    """只取开头连续的数字段；遇到第一个无数字段即停止。

    ``"2.0.0.post1"`` → ``(2, 0, 0)``，``"7.7.1rc1"`` → ``(7, 7, 1)``，
    ``"1.62.0"`` → ``(1, 62, 0)``。用于「已装版本是否低于最低要求」这类比较：
    后缀（``.post1``/``rc1``）不参与判断。
    """
    parts: list[int] = []
    for seg in _SEGMENT_SPLIT.split(str(version or "").strip()):
        match = _LEADING_DIGITS.match(seg)
        if not match:
            break
        parts.append(int(match.group()))
    return tuple(parts)


def compare_versions(remote: str, local: str) -> int:
    """``remote`` 与 ``local`` 比较：1 更新、0 相同、-1 更旧（长度按 0 对齐）。"""
    rv, lv = parse_version(remote), parse_version(local)
    n = max(len(rv), len(lv))
    rv += (0,) * (n - len(rv))
    lv += (0,) * (n - len(lv))
    return (rv > lv) - (rv < lv)


def is_newer_version(remote: str, local: str) -> bool:
    """``remote`` 严格新于 ``local``。"""
    return compare_versions(remote, local) > 0
