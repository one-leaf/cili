"""待答交互数据模型（纯数据，无 IO、无其它 core 依赖）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

KIND_APPROVAL = "approval"
KIND_QUESTION = "question"
KIND_WORKFLOW_INPUTS = "workflow_inputs"
KINDS = frozenset({KIND_APPROVAL, KIND_QUESTION, KIND_WORKFLOW_INPUTS})

STATE_PENDING = "pending"
STATE_RESOLVING = "resolving"
STATE_RESOLVED = "resolved"

# 审批闭合结果词表（定稿见总纲 §3.9）
APPROVAL_OUTCOMES = frozenset({
    "approved",
    "remembered",
    "denied",
    "aborted",
    "expired",
    "cancelled",
    "interrupted",
    "auto_allowed",
})
QUESTION_OUTCOMES = frozenset({"answered", "cancelled", "interrupted"})
TERMINAL_OUTCOMES = APPROVAL_OUTCOMES | QUESTION_OUTCOMES
DECISIONS = frozenset({"approve", "remember", "deny", "abort"})


class PendingError(RuntimeError):
    """待答中心异常基类。"""


class PendingNotFound(PendingError):
    """请求不存在（或已从活动队列移除）。"""


class AlreadyHandled(PendingError):
    """请求已被其它提交 / 取消 / 超时抢先结算。"""


class PendingExpired(PendingError):
    """请求已过期。"""


class HandlerFailed(PendingError):
    """resolution handler 执行失败；记录保持待答可重试。"""


@dataclass
class PendingCard:
    """给前端 / IM 的稳定卡片投影（不含内部权限载荷）。"""

    kind: str
    request_id: str
    tool_use_id: str
    interface: str = ""
    deadline_ts: float = 0.0
    timeout_seconds: int = 0
    questions: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "request_id": self.request_id,
            "tool_use_id": self.tool_use_id,
            "interface": self.interface,
            "deadline_ts": self.deadline_ts,
            "timeout_seconds": self.timeout_seconds,
            "questions": self.questions,
        }


@dataclass
class PendingResolution:
    """一次决议的结果。"""

    outcome: str
    decision: str | None = None
    answers: list[dict] | None = None
    text: str | None = None
    source: str = "user"  # user / timeout / cancel / restart / auto
    error: str | None = None
    # handler 执行后可写入格式化后的答案 / 结果文本（供等待线程与恢复使用）
    answer_text: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "decision": self.decision,
            "answers": self.answers,
            "text": self.text,
            "source": self.source,
            "error": self.error,
            "answer_text": self.answer_text,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "PendingResolution | None":
        if not isinstance(data, dict):
            return None
        return cls(
            outcome=str(data.get("outcome") or ""),
            decision=data.get("decision"),
            answers=data.get("answers"),
            text=data.get("text"),
            source=str(data.get("source") or "user"),
            error=data.get("error"),
            answer_text=data.get("answer_text"),
        )


@dataclass
class PendingInteraction:
    """一条待答记录。内存对象额外持有等待原语 / handler（见 hub）。"""

    request_id: str
    session_key: str
    turn_id: str
    tool_use_id: str
    tool_name: str
    call_index: int
    kind: str
    interface: str = ""
    created_at: float = 0.0
    deadline_ts: float = 0.0
    timeout_seconds: int = 0
    state: str = STATE_PENDING
    decision: str | None = None
    outcome: str | None = None
    card: dict[str, Any] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)
    result_text: str | None = None

    def sort_key(self) -> tuple:
        return (
            str(self.turn_id or ""),
            int(self.call_index or 0),
            float(self.created_at or 0.0),
            str(self.request_id or ""),
        )

    def to_card(self) -> PendingCard:
        card = self.card if isinstance(self.card, dict) else {}
        return PendingCard(
            kind=self.kind,
            request_id=self.request_id,
            tool_use_id=self.tool_use_id,
            interface=self.interface,
            deadline_ts=float(self.deadline_ts or 0.0),
            timeout_seconds=int(self.timeout_seconds or 0),
            questions=list(card.get("questions") or []),
        )

    def to_record(self) -> dict[str, Any]:
        """持久化记录（不保存等待原语 / 回调 / handler）。"""
        return {
            "request_id": self.request_id,
            "session_key": self.session_key,
            "turn_id": self.turn_id,
            "tool_use_id": self.tool_use_id,
            "tool_name": self.tool_name,
            "call_index": self.call_index,
            "kind": self.kind,
            "interface": self.interface,
            "created_at": self.created_at,
            "deadline_ts": self.deadline_ts,
            "timeout_seconds": self.timeout_seconds,
            "state": self.state,
            "decision": self.decision,
            "outcome": self.outcome,
            "card": self.card,
            "payload": self.payload,
            "result_text": self.result_text,
        }

    @classmethod
    def from_record(cls, data: dict[str, Any]) -> "PendingInteraction":
        return cls(
            request_id=str(data.get("request_id") or ""),
            session_key=str(data.get("session_key") or ""),
            turn_id=str(data.get("turn_id") or ""),
            tool_use_id=str(data.get("tool_use_id") or ""),
            tool_name=str(data.get("tool_name") or ""),
            call_index=int(data.get("call_index") or 0),
            kind=str(data.get("kind") or KIND_APPROVAL),
            interface=str(data.get("interface") or ""),
            created_at=float(data.get("created_at") or 0.0),
            deadline_ts=float(data.get("deadline_ts") or 0.0),
            timeout_seconds=int(data.get("timeout_seconds") or 0),
            state=str(data.get("state") or STATE_PENDING),
            decision=data.get("decision"),
            outcome=data.get("outcome"),
            card=data.get("card") if isinstance(data.get("card"), dict) else {},
            payload=data.get("payload") if isinstance(data.get("payload"), dict) else {},
            result_text=data.get("result_text"),
        )
