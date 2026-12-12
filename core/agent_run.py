"""AgentRun records and lifecycle helpers.

An AgentRun is the durable identity of a worker/lite execution. It can span
multiple epochs when a worker exhausts its iteration budget: the same exec_id
continues with a new epoch and a fresh handoff context. Master session forks
are session-level relations and are stored in SessionStore metadata, not here.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from core.agent_stats import AgentStats
from core.exec_state import is_terminal
from core.fs_utils import atomic_write_json, atomic_write_text
from core.time_utils import now_str

logger = logging.getLogger(__name__)

RUN_FILE = "run.json"
EPOCHS_DIR = "epochs"


def _write_messages_jsonl(path: Path, messages: list[dict]) -> None:
    """epoch 消息写入独立 JSONL（一行一条，单行损坏不影响其它消息）。"""
    atomic_write_text(
        path,
        "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages),
    )


def root_session_dir(workspace_uuid: str, session: Any) -> Path | None:
    """Resolve the root master session directory for an AgentTool session.

    Master SessionStore: ``session.session_dir`` is already the root.
    Worker/lite SessionIdentity: only has ``master_session_id`` and its own exec
    directory; derive the root from workspace data.
    """
    if session is None:
        return None
    from core.session import SessionIdentity

    if not isinstance(session, SessionIdentity):
        # master 的 SessionStore：session_dir 已是根目录。
        # 允许鸭子类型的会话对象：没有 session_dir 时走下方 master_sid 推导。
        session_dir = getattr(session, "session_dir", None)
        if session_dir is not None:
            return Path(session_dir)
    master_sid = (
        getattr(session, "master_session_id", "")
        or getattr(session, "session_id", "")
    )
    if not master_sid:
        return None
    from core.workspaces import get_workspace_sessions_dir
    return get_workspace_sessions_dir(workspace_uuid) / master_sid


@dataclass
class AgentEpoch:
    epoch: int
    status: str = "running"
    exit_reason: str = ""
    truncated: bool = False
    stats: AgentStats = field(default_factory=AgentStats)
    max_iterations: int = 0
    summary: str = ""
    started_at: str = ""
    ended_at: str = ""
    context_ref: dict[str, Any] = field(default_factory=dict)
    messages_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AgentRunRecord:
    exec_id: str
    root_session_id: str
    role: str
    task: str
    parent_exec_id: str | None = None
    owner_task_id: str | None = None
    relation: str = "delegate"
    source_exec_id: str | None = None
    owns: list[str] = field(default_factory=list)
    context_ref: dict[str, Any] = field(default_factory=dict)
    max_epochs: int = 1
    status: str = "created"
    delivery_state: str = "pending"
    exit_reason: str = ""
    truncated: bool = False
    started_at: str = ""
    ended_at: str = ""
    summary: str = ""
    epochs: list[AgentEpoch] = field(default_factory=list)
    schema_version: int = 1

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["epochs"] = [e.to_dict() if isinstance(e, AgentEpoch) else e for e in self.epochs]
        return data

    @property
    def stats(self) -> AgentStats:
        """整个 AgentRun 的累计统计：各 epoch 原始值之和。"""
        total = AgentStats()
        for epoch in self.epochs:
            total = total + epoch.stats
        return total


@dataclass
class ContinuationRequest:
    """Worker -> parent request to continue the same AgentRun in a new epoch."""

    exec_id: str
    epoch: int
    exit_reason: str
    truncated: bool
    document: str
    next_steps: str
    summary: str
    max_iterations: int
    stats: AgentStats = field(default_factory=AgentStats)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AgentRunStore:
    """Persist AgentRun metadata under ``{root_session}/exec_{id}/run.json``."""

    def __init__(self, session_dir: Path | str):
        self.session_dir = Path(session_dir)

    def run_dir(self, exec_id: str) -> Path:
        return self.session_dir / exec_id

    def run_path(self, exec_id: str) -> Path:
        return self.run_dir(exec_id) / RUN_FILE

    def epoch_dir(self, exec_id: str) -> Path:
        return self.run_dir(exec_id) / EPOCHS_DIR

    def epoch_path(self, exec_id: str, epoch: int) -> Path:
        return self.epoch_dir(exec_id) / f"{epoch}.json"

    def create(self, record: AgentRunRecord) -> None:
        self.run_dir(record.exec_id).mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.run_path(record.exec_id), record.to_dict())

    def get(self, exec_id: str) -> AgentRunRecord | None:
        path = self.run_path(exec_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return self._from_dict(data)
        except Exception as e:
            logger.warning(f"[agent_run] load run.json failed: {exec_id}: {e}")
            return None

    @staticmethod
    def _from_dict(data: dict[str, Any]) -> AgentRunRecord:
        epochs: list[AgentEpoch] = []
        for raw in data.pop("epochs", []):
            if not isinstance(raw, dict):
                epochs.append(raw)
                continue
            raw = dict(raw)
            raw["stats"] = AgentStats.from_dict(raw.get("stats"))
            epochs.append(AgentEpoch(**raw))
        return AgentRunRecord(**data, epochs=epochs)

    def update(self, exec_id: str, **fields: Any) -> AgentRunRecord | None:
        record = self.get(exec_id)
        if record is None:
            return None
        for key, value in fields.items():
            if hasattr(record, key):
                setattr(record, key, value)
        atomic_write_json(self.run_path(exec_id), record.to_dict())
        return record

    def archive_epoch(
        self,
        exec_id: str,
        *,
        epoch: int,
        status: str,
        exit_reason: str,
        truncated: bool,
        stats: AgentStats,
        max_iterations: int,
        summary: str,
        messages: list[dict],
        context_ref: dict[str, Any] | None = None,
        started_at: str = "",
    ) -> AgentEpoch:
        epoch_dir = self.epoch_dir(exec_id)
        epoch_dir.mkdir(parents=True, exist_ok=True)
        record = AgentEpoch(
            epoch=epoch,
            status=status,
            exit_reason=exit_reason,
            truncated=truncated,
            stats=stats,
            max_iterations=max_iterations,
            summary=summary,
            started_at=started_at,
            ended_at=now_str(),
            context_ref=context_ref or {},
            messages_path=f"epochs/{epoch}.messages.jsonl",
        )
        # 消息独立写 JSONL；epoch JSON 只留元数据（旧布局的 messages 字段
        # 读取侧仍兼容）
        _write_messages_jsonl(epoch_dir / f"{epoch}.messages.jsonl", messages)
        atomic_write_json(
            self.epoch_path(exec_id, epoch),
            {
                "epoch": epoch,
                "status": status,
                "exit_reason": exit_reason,
                "truncated": truncated,
                "stats": stats.to_dict(),
                "max_iterations": max_iterations,
                "summary": summary,
                "context_ref": context_ref or {},
                "started_at": started_at,
                "ended_at": record.ended_at,
            },
        )
        run = self.get(exec_id)
        if run is not None:
            run.epochs = [e for e in run.epochs if e.epoch != epoch] + [record]
            run.epochs.sort(key=lambda e: e.epoch)
            run.status = status
            run.exit_reason = exit_reason
            run.truncated = truncated
            run.summary = summary
            # 只有终态才记结束时间：running 表示还有 epoch 在跑
            if is_terminal(status):
                run.ended_at = record.ended_at
            atomic_write_json(self.run_path(exec_id), run.to_dict())
        return epoch

    def list(self) -> list[AgentRunRecord]:
        runs: list[AgentRunRecord] = []
        if not self.session_dir.exists():
            return runs
        for d in sorted(self.session_dir.glob("exec_*")):
            if not d.is_dir():
                continue
            record = self.get(d.name)
            if record is not None:
                runs.append(record)
        return runs


class AgentRunManager(AgentRunStore):
    """AgentTool/SessionRunner 使用的高层入口（记录创建/轮次归档/投递状态）。

    目录读写继承 AgentRunStore；runner 执行本身仍在 SessionRunner。
    """

    def create(
        self,
        *,
        exec_id: str,
        root_session_id: str,
        role: str,
        task: str,
        parent_exec_id: str | None = None,
        owner_task_id: str | None = None,
        relation: str = "delegate",
        source_exec_id: str | None = None,
        max_epochs: int = 1,
        context_ref: dict[str, Any] | None = None,
    ) -> AgentRunRecord:
        record = AgentRunRecord(
            exec_id=exec_id,
            root_session_id=root_session_id,
            role=role,
            task=task,
            parent_exec_id=parent_exec_id,
            owner_task_id=owner_task_id,
            relation=relation,
            source_exec_id=source_exec_id,
            max_epochs=max_epochs,
            status="created",
            started_at=now_str(),
            context_ref=context_ref or {"kind": "task"},
        )
        AgentRunStore.create(self, record)
        return record

    def start(self, exec_id: str, *, epoch: int = 1) -> None:
        self.update(exec_id, status="running", started_at=now_str())
        run = self.get(exec_id)
        if run is not None:
            run.epochs = [e for e in run.epochs if e.epoch != epoch] + [
                AgentEpoch(epoch=epoch, status="running", started_at=now_str())
            ]
            run.epochs.sort(key=lambda e: e.epoch)
            atomic_write_json(self.run_path(exec_id), run.to_dict())

    def archive_epoch(self, exec_id: str, **kwargs: Any) -> AgentEpoch:
        return AgentRunStore.archive_epoch(self, exec_id, **kwargs)

    def complete(
        self,
        exec_id: str,
        *,
        status: str,
        exit_reason: str,
        truncated: bool,
        summary: str,
        delivery_state: str = "pending",
    ) -> None:
        self.update(
            exec_id,
            status=status,
            exit_reason=exit_reason,
            truncated=truncated,
            summary=summary,
            delivery_state=delivery_state,
            ended_at=now_str(),
        )

    def delivered(self, exec_id: str) -> None:
        self.update(exec_id, delivery_state="delivered")

    def dropped(self, exec_id: str) -> None:
        self.update(exec_id, delivery_state="dropped")
