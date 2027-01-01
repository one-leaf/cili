"""权限运行时状态：会话批准存储与审批审计。

归属 ``core/security``（权限子系统），工具层只保留给 LLM 的门面与卡片文案。
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from core.time_utils import now_str

logger = logging.getLogger(__name__)

# 多工具线程并发结算审批时串行化审计追加（行级写入原子性 + 顺序稳定）
_AUDIT_LOCK = threading.RLock()


_ACTION_HEAD = 300
_ACTION_TAIL = 120


def audit_action_fields(command: Any) -> dict[str, Any]:
    """审计里的动作字段：控体积但保留结尾（重定向/管道常在末尾）。

    截断到 300 字符会丢「2>/dev/null」「| head」这类结尾信息，复原时看不到
    真正的写法；尾部单独存一份，长度另存，避免再次按长度猜截断。
    """
    text = str(command or "")
    fields: dict[str, Any] = {"action": text[:_ACTION_HEAD], "action_len": len(text)}
    if len(text) > _ACTION_HEAD:
        fields["action_tail"] = text[-_ACTION_TAIL:]
    return fields


def append_permission_audit(session_dir, event: str, data: dict[str, Any]) -> bool:
    """审计事件追加到 ``{session_dir}/approval_audit.jsonl``；返回是否写入成功。"""
    try:
        if not session_dir:
            return False
        d = Path(session_dir)
        record = {"ts": now_str(), "event": event, **data}
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with _AUDIT_LOCK:
            d.mkdir(parents=True, exist_ok=True)
            with open(d / "approval_audit.jsonl", "a", encoding="utf-8") as f:
                f.write(line)
        return True
    except Exception:  # noqa: BLE001
        logger.debug("[permission-audit] 写审计事件失败", exc_info=True)
        return False


def approve_targets(store, permission: dict[str, Any] | None) -> None:
    """把审批载荷携带的路径目标 decision_id 一并记为会话批准。

    路径门按目标自己的 decision_id 查会话批准（``PermissionResolver.path_verdict``）；
    工作区内的危险路径（.cili 数据/.git 等）同样只认目标 decision_id，只批准命令的
    decision_id 不够，重执行会再次弹卡。用户已在这张卡上看过整条命令，批准它就
    等于批准其命中的目标；越界与区内危险目标一视同仁。
    """
    if store is None or not isinstance(permission, dict):
        return
    for t in permission.get("targets") or []:
        if not isinstance(t, dict) or not t.get("decision_id"):
            continue
        op = t.get("op")
        t_kind = "path:read" if op == "read" else (
            "path:delete" if op == "delete" else "path:write"
        )
        store.approve(t["decision_id"], str(t.get("raw") or ""), kind=t_kind)


class PermissionStore:
    """会话级批准存储：decision_id → {command, kind}，批准不消费；单槽 pending。"""

    def __init__(self) -> None:
        self._approved: dict[str, dict[str, str]] = {}
        self.pending: dict[str, Any] | None = None

    def is_approved(self, decision_id: str) -> bool:
        return decision_id in self._approved

    def approve(self, decision_id: str, command: str, kind: str = "command") -> None:
        self._approved[decision_id] = {"command": command, "kind": kind}

    def approved_commands(self) -> list[str]:
        return [v["command"] for v in self._approved.values() if v["kind"] == "command"]

    def approved_navigations(self) -> list[str]:
        return [v["command"] for v in self._approved.values() if v["kind"] == "browser:navigate"]

    def approved_path_rules(self) -> list[dict[str, str]]:
        return [
            {"kind": v["kind"], "command": v["command"]}
            for v in self._approved.values() if v["kind"].startswith("path:")
        ]

    def set_pending(self, permission: dict[str, Any]) -> None:
        self.pending = permission

    def clear_pending(self) -> None:
        self.pending = None

    def reset(self) -> None:
        """清空全部会话级批准与待决审批（切换会话时调用）。

        就地清空而非换新对象：工具 / 裁决器 / 判定器都持有同一个 store 引用。
        """
        self._approved.clear()
        self.pending = None
