"""会话变更事件：普通会话的创建/重命名/删除广播。

Web 页面按工作区订阅全局事件流；会话列表与会话视图据此增删条目。
工作流面板会话沿用同一事件类型（``core/workflows/sessions.py``，不带 action）。
"""

from __future__ import annotations

import logging

from core.event_bus import get_event_bus

logger = logging.getLogger(__name__)


def publish_session_changed(workspace_uuid: str, session_id: str, action: str) -> None:
    """广播会话变更；``action`` 为 created / renamed / deleted。"""
    try:
        get_event_bus().publish({
            "type": "session_changed",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
            "action": action,
        })
    except Exception:  # noqa: BLE001 —— 广播失败不影响会话操作本身
        logger.debug("[session-events] session_changed 广播失败", exc_info=True)
