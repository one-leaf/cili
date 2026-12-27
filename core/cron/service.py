"""Cron 任务管理 API：工具与 REST 共用同一套校验和锁。"""

from __future__ import annotations

import logging
import re
from typing import Any

from core.cron import schedule, store
from core.cron.model import CronValidationError, Job, JobState, now_str
from core.ws.workspaces import (
    get_all_workspace_uuids,
    get_default_workspace_uuid,
)

logger = logging.getLogger(__name__)


class CronError(RuntimeError):
    """业务错误（可直接展示给用户）。"""


class CronForbiddenError(PermissionError):
    """不是创建者：只能查看与复制。"""


def _engine():
    """延迟导入 engine（engine 依赖 SessionRunner → tools，避免循环导入）。"""
    from core.cron.engine import get_engine

    return get_engine()


def _slugify(name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name.strip()).strip("-").lower()
    return slug[:64] or "task"


def _unique_id(workspace_uuid: str, base_id: str) -> str:
    candidate = base_id
    index = 2
    while store.job_path(workspace_uuid, candidate).exists():
        candidate = f"{base_id}-{index}"
        index += 1
    return candidate


def _ensure_not_managed(job: Job) -> None:
    if job.managed:
        raise CronError("受管任务只读：只能查看列表与历史")


def _ensure_owner(job: Job) -> None:
    from core.session.session_owner import is_mine, owner_label

    data = job.to_dict()
    if is_mine(data) is False:
        label = owner_label(data) or "其他节点"
        raise CronForbiddenError(f"这是 {label} 创建的任务，只能查看或复制")


def _enrich(workspace_uuid: str, job: Job, state: JobState) -> dict[str, Any]:
    from core.session.session_owner import owner_fields

    item = job.to_dict()
    item.update(owner_fields(item))   # 平坦归属字段 + owner_mine，与会话列表一致
    item["workspace_uuid"] = workspace_uuid
    item["schedule_summary"] = schedule.schedule_summary(job)
    item["state"] = {
        "next_run": state.next_run,
        "last_run": state.last_run,
        "last_status": state.last_status,
        "last_error": state.last_error,
        "last_duration_ms": state.last_duration_ms,
        "run_count": state.run_count,
        "remaining": state.remaining,
        "running": state.running,
        "missed_count": state.missed_count,
        "last_delivery": state.last_delivery,
        # list_jobs 的 state 是精简投影，不返回完整 history；手动运行次数
        # 单独投影给工具/UI，避免列表页携带全部历史。
        "manual_count": sum(
            1 for h in state.history if isinstance(h, dict) and h.get("extra")
        ),
    }
    return item


def list_jobs(workspaces: list[str] | None = None) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for workspace_uuid in workspaces or get_all_workspace_uuids():
        for job in store.list_jobs(workspace_uuid):
            result.append(
                _enrich(workspace_uuid, job, store.load_state(workspace_uuid, job.id))
            )
    return result


def get_job(workspace_uuid: str, job_id: str) -> Job:
    job = store.load_job(workspace_uuid, job_id)
    if job is None:
        raise CronError(f"task '{job_id}' not found in workspace '{workspace_uuid or 'default'}'")
    return job


def create_job(
    data: dict[str, Any],
    *,
    origin: dict[str, Any] | None = None,
) -> Job:
    workspace_uuid = str(
        data.get("workspace_uuid") or (origin or {}).get("workspace_uuid") or ""
    )
    if not workspace_uuid:
        workspace_uuid = get_default_workspace_uuid()
    name = str(data.get("name") or "").strip()
    if not name:
        raise CronValidationError("'name' is required")
    job_id = _unique_id(workspace_uuid, _slugify(str(data.get("id") or name)))
    data = dict(data)
    data["id"] = job_id
    data["workspace_uuid"] = workspace_uuid
    data["scope"] = "workspace"
    data["managed"] = False
    from core.session.session_owner import owner_metadata
    # 创建者一律取当前身份，忽略请求体里自带的 owner（防止伪造归属）。
    data.update(owner_metadata())
    if origin and not data.get("delivery"):
        data["delivery"] = {
            "mode": "origin",
            "workspace_uuid": origin.get("workspace_uuid"),
            "session_id": origin.get("session_id"),
            "interface": origin.get("interface"),
        }
    job = Job.from_dict(data, workspace_uuid=workspace_uuid)
    if job.schedule.get("type") == "at":
        job.one_time = True
    if job.delivery.get("mode") == "origin" and origin:
        job.origin = dict(origin)
    schedule.validate_schedule(job)
    job.created_at = job.created_at or now_str()
    job.updated_at = now_str()

    with store.store_lock():
        if store.job_path(workspace_uuid, job.id).exists():
            raise CronError(f"task '{job.id}' already exists")
        state = JobState(remaining=int(job.execution.get("max_executions", 9999)))
        next_dt = schedule.compute_next_run(job, None)
        state.next_run = next_dt.isoformat(timespec="seconds")
        store.save_job(job)
        store.save_state(workspace_uuid, job.id, state)
    _engine().reload()
    return job


def update_job(workspace_uuid: str, job_id: str, updates: dict[str, Any]) -> Job:
    with store.store_lock(), store.job_lock(workspace_uuid, job_id):
        job = get_job(workspace_uuid, job_id)
        _ensure_not_managed(job)
        _ensure_owner(job)
        allowed = {
            "name",
            "description",
            "schedule",
            "misfire",
            "content",
            "execution",
            "delivery",
            "one_time",
        }
        changed: list[str] = []
        schedule_changed = False
        for key, value in updates.items():
            if key not in allowed or value is None:
                continue
            if key in ("schedule", "misfire", "execution", "delivery"):
                current = dict(getattr(job, key) or {})
                current.update(value)
                setattr(job, key, current)
            else:
                setattr(job, key, value)
            changed.append(key)
            if key == "schedule":
                schedule_changed = True
        if not changed:
            raise CronError("no fields to update")
        if job.schedule.get("type") == "at":
            job.one_time = True
        job.updated_at = now_str()
        job.validate()
        schedule.validate_schedule(job)
        store.save_job(job)
        if schedule_changed:
            state = store.load_state(workspace_uuid, job_id)
            state.next_run = schedule.compute_next_run(job, None).isoformat(timespec="seconds")
            store.save_state(workspace_uuid, job_id, state)
    _engine().reload()
    return job


_COPY_SUFFIX_RE = re.compile(r"（副本(?: \d+)?）$")


def _copy_name(base: str, existing: set[str]) -> str:
    """副本名：去掉已有副本后缀，再追加「（副本）」「（副本 2）」直到不重名。"""
    stem = _COPY_SUFFIX_RE.sub("", base).strip() or base
    index = 1
    while True:
        suffix = "（副本）" if index == 1 else f"（副本 {index}）"
        candidate = f"{stem}{suffix}"
        if candidate not in existing:
            return candidate
        index += 1


def copy_job(workspace_uuid: str, job_id: str) -> Job:
    """复制一份到自己名下：停用、不投递到原会话，可在副本上继续改。"""
    import copy as _copy

    source = get_job(workspace_uuid, job_id)
    existing = {job.name for job in store.list_jobs(workspace_uuid)}
    name = _copy_name(source.name, existing)
    content = _copy.deepcopy(source.content)
    execution = _copy.deepcopy(source.execution)
    if str(execution.get("executor") or "agent") == "python":
        # 脚本执行器仅限受管任务；副本退化为 agent 任务，保留任务说明作 prompt
        execution.pop("executor", None)
        if isinstance(content, dict):
            content.pop("script", None)
            if not content:
                content["task"] = source.description or source.name
    return create_job({
        "name": name,
        "description": source.description,
        "schedule": _copy.deepcopy(source.schedule),
        "misfire": _copy.deepcopy(source.misfire),
        "content": content,
        "execution": execution,
        "delivery": {"mode": "none"},
        "one_time": source.one_time,
        "enabled": False,
        "workspace_uuid": workspace_uuid,
    })


def delete_job(workspace_uuid: str, job_id: str) -> None:
    with store.store_lock(), store.job_lock(workspace_uuid, job_id):
        job = get_job(workspace_uuid, job_id)
        _ensure_not_managed(job)
        _ensure_owner(job)
        store.delete_job(workspace_uuid, job_id)
    _engine().reload()


def set_enabled(workspace_uuid: str, job_id: str, enabled: bool) -> Job:
    with store.store_lock(), store.job_lock(workspace_uuid, job_id):
        job = get_job(workspace_uuid, job_id)
        _ensure_not_managed(job)
        _ensure_owner(job)
        job.enabled = bool(enabled)
        job.updated_at = now_str()
        store.save_job(job)
        state = store.load_state(workspace_uuid, job_id)
        if enabled:
            state.remaining = int(job.execution.get("max_executions", 9999))
            state.next_run = schedule.compute_next_run(job, None).isoformat(timespec="seconds")
        store.save_state(workspace_uuid, job_id, state)
    _engine().reload()
    return job


def run_now(workspace_uuid: str, job_id: str) -> str:
    """手动触发一次；返回本次 slot（可在 history 里定位）。"""
    job = get_job(workspace_uuid, job_id)
    _ensure_not_managed(job)
    _ensure_owner(job)
    slot = _engine().run_now(workspace_uuid, job_id)
    if not slot:
        raise CronError("任务正在运行或调度器未就绪，无法立即执行")
    return slot


def history(workspace_uuid: str, job_id: str, limit: int = 20) -> list[dict[str, Any]]:
    get_job(workspace_uuid, job_id)
    return _engine().history(workspace_uuid, job_id, limit)


def running_slot(workspace_uuid: str, job_id: str) -> str:
    """当前正在跑的那一轮 slot；没在跑返回空串。

    记录在 state.running 里：run_now 写入、_finish 清空。history 立即读为空
    多半就是这一轮还没跑完，回执可据此说明原因。
    """
    running = store.load_state(workspace_uuid, job_id).running
    return str((running or {}).get("slot") or "")
