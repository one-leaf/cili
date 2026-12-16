"""教材数据包同步状态（内存共享）。

`pack_sync` 写入、`pack_store` 在数据包缺失时读取当前同步状态，用于提示用户
「正在后台同步」还是「尚未就绪」。独立成不依赖任何模块的小文件，避免
`pack_store` 反向 import `pack_sync` 形成循环。
"""

from __future__ import annotations

from typing import Any

STATE: dict[str, Any] = {"status": "idle", "progress": 0.0, "message": ""}


def state() -> dict[str, Any]:
    return dict(STATE)
