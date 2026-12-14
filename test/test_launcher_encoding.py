"""启动脚本编码约束：Windows PowerShell 5.1 必须能正确解析它们。

PowerShell 5.1 对没有 BOM 的 .ps1 按系统 ANSI（中文 Windows 为 GBK）解码。
含中文的 UTF-8 脚本一旦无 BOM，中文字节被当成 GBK 双字节字符会吞掉后一个
字节——行尾是 CRLF 时吞掉 \\r（无害），是 LF 时吞掉换行符本身，注释与下一行
合并，紧邻的 @( ... ) 闭合括号变成「意外的标记」。

2026-12-14 的升级事故即由此触发：GitHub 打包的归档（升级包来源）是 LF，
而本地 git 检出经 core.autocrlf 转成 CRLF，本机自测正常，其他电脑升级后
start.ps1 直接失败：

    start.ps1:46 char:1  Unexpected token ')' in expression or statement.

约束因此定为纯 ASCII：ASCII 逐字节解码没有歧义，与行尾和 BOM 都无关，
是最省心的一条线。
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# 用户直接执行的启动/升级脚本（内部辅助脚本不在其列）
PS1_FILES = [ROOT / "start.ps1", ROOT / "scripts" / "upgrade.ps1"]


@pytest.mark.parametrize("path", PS1_FILES, ids=lambda p: p.name)
def test_ps1_is_pure_ascii(path: Path) -> None:
    """启动脚本必须是纯 ASCII（含非 ASCII 时改用 UTF-8 BOM，或干脆写成英文）。"""
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[len(b"\xef\xbb\xbf"):]
    assert raw.isascii(), (
        f"{path.name} 含非 ASCII 字符；PowerShell 5.1 对无 BOM 脚本按系统 ANSI "
        "解码，升级包（LF 行尾）里会吞掉换行符导致解析失败。"
        "请改写成英文，或加 UTF-8 BOM"
    )
