"""接入端账号 id 校验：账号 id 会被拼进数据目录与凭证文件名。

QQ / 微信 / 邮件的 Web 登录路由、配置加载与落盘路径共用同一套规则，
不允许路径分隔符、``..`` 或空白。
"""

from __future__ import annotations

import re

_ACCOUNT_ID_RE = re.compile(r"(?!\.{1,2}$)[A-Za-z0-9_.@+-]{1,128}")


def is_valid_account_id(account_id: str | None) -> bool:
    return bool(_ACCOUNT_ID_RE.fullmatch(str(account_id or "")))


def validate_account_id(account_id: str | None) -> str:
    text = str(account_id or "")
    if not _ACCOUNT_ID_RE.fullmatch(text):
        raise ValueError(f"invalid account id: {account_id!r}")
    return text