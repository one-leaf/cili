"""Cron 投递层：把结果写入目标会话，目标缺失时回落到该任务的 cron 会话。"""

from __future__ import annotations

import logging
from typing import Any

from core.cron import sessions
from core.cron.model import Job, JobState, RunResult
from core.event_bus import get_event_bus
from core.paths import SYSTEM_WORKSPACE_UUID
from core.session.session import SessionStore
from core.ws.workspaces import get_workspace_sessions_dir

logger = logging.getLogger(__name__)

# 目标会话运行中/等待卡片时暂存投递的 metadata 键（turn/end 安全边界冲刷）
PENDING_DELIVERIES_KEY = "pending_cron_deliveries"


def _failure_text(job: Job, result: RunResult) -> str:
    reason = result.error or ("执行超时" if result.status == "timeout" else "未知错误")
    return f"定时任务「{job.name}」执行失败：{reason}"


def _target(job: Job) -> tuple[str, str, str] | None:
    mode = str(job.delivery.get("mode") or "none")
    if mode == "origin":
        origin = job.origin if isinstance(job.origin, dict) else {}
        session_id = str(origin.get("session_id") or "")
        workspace_uuid = str(origin.get("workspace_uuid") or job.workspace_uuid)
        return (workspace_uuid, session_id, "origin") if session_id else None
    if mode == "session":
        session_id = str(job.delivery.get("session_id") or "")
        workspace_uuid = str(job.delivery.get("workspace_uuid") or job.workspace_uuid)
        return (workspace_uuid, session_id, "session") if session_id else None
    return None


def _hosted_live_session(workspace_uuid: str, session_id: str):
    """目标会话托管在 runner 池时返回 (registry, key, runner, 内存 SessionStore)。

    master runner 持有会话的唯一内存副本；cron 投递若再从磁盘另开一个
    SessionStore，两边会各自分配 seq 并互相覆盖 index.json（同一 seq 两行、
    提交视图丢失投递消息）。未托管返回 None，由调用方回退磁盘加载。
    """
    try:
        from core.session.session_registry import registry, session_key

        key = session_key(workspace_uuid, session_id)
        runner = registry.get(key)
    except Exception:  # noqa: BLE001 —— 注册表不可用时按未托管处理
        return None
    session = getattr(runner, "session", None) if runner is not None else None
    if session is None or getattr(session, "session_id", "") != session_id:
        return None
    return registry, key, runner, session


def _has_pending_ask_user(session) -> bool:
    """会话是否停在待答卡片上（ask_user / 审批 / 工作流表单）。"""
    try:
        from core.approval.approval_cards import find_pending_ask_user

        return bool(find_pending_ask_user(session))
    except Exception:  # noqa: BLE001 —— 判定失败按无待答处理
        return False


def _publish_delivery(workspace_uuid: str, session_id: str, meta: dict[str, Any]) -> None:
    """发布 cron_delivery + turn_complete，让前端重拉历史。"""
    info = meta.get("cron_delivery") or {}
    bus = get_event_bus()
    bus.publish(
        {
            "type": "cron_delivery",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
            "job_id": info.get("job_id"),
            "job_name": info.get("job_name"),
            "slot": info.get("slot"),
        }
    )
    bus.publish(
        {
            "type": "turn_complete",
            "workspace_uuid": workspace_uuid,
            "session_id": session_id,
        }
    )


def _queue_pending(session, text: str, meta: dict[str, Any]) -> None:
    pending = session.metadata.get(PENDING_DELIVERIES_KEY)
    if not isinstance(pending, list):
        pending = []
        session.metadata[PENDING_DELIVERIES_KEY] = pending
    pending.append({"text": text, "meta": meta})


def _claim_and_flush_pending(registry, key: str, runner, session, workspace_uuid: str) -> bool:
    """认领执行权并冲刷暂存投递（会话忙或有待答卡片时返回 False）。"""
    try:
        if not registry.claim(key):
            return False
    except Exception:  # noqa: BLE001
        return False
    try:
        if registry.get(key) is not runner:
            return False
        if _has_pending_ask_user(session):
            return False
        return flush_pending(session, workspace_uuid) > 0
    finally:
        try:
            registry.release(key)
        except Exception:  # noqa: BLE001
            pass


def flush_pending(session, workspace_uuid: str = "") -> int:
    """把暂存的 cron 投递写入会话（turn/end 安全边界 / 下一次空闲投递时调用）。

    运行中的 runner 正在工具批里改写 messages，此时追加 assistant 会插在
    assistant(tool_use) 与 user(tool_result) 之间、破坏配对；暂存到
    ``metadata.pending_cron_deliveries``，等回合结束（且无待答卡片）再落盘。
    返回写入条数。
    """
    pending = session.metadata.get(PENDING_DELIVERIES_KEY)
    if not isinstance(pending, list) or not pending:
        return 0
    if _has_pending_ask_user(session):
        return 0
    # 先摘除再写：save() 会把 metadata 一并落盘，写失败的条目放回，避免
    # 「消息已写入但 metadata 仍留着待发项」导致下次重复投递
    session.metadata.pop(PENDING_DELIVERIES_KEY, None)
    written = 0
    rest: list[dict[str, Any]] = []
    for idx, item in enumerate(pending):
        item = item if isinstance(item, dict) else {}
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        meta = dict(item.get("meta") or {})
        try:
            session.add_message("assistant", text, meta=meta, flush=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[cron-delivery] flush pending failed: %s", exc)
            rest = [dict(it) for it in pending[idx:] if isinstance(it, dict)]
            break
        _publish_delivery(workspace_uuid, session.session_id, meta)
        written += 1
    if rest:
        session.metadata[PENDING_DELIVERIES_KEY] = rest
    if written:
        session.save()
    return written


def deliver(job: Job, state: JobState, result: RunResult) -> dict[str, Any]:
    """执行一次投递，返回回执字段（写入 state.last_delivery）。"""
    mode = str(job.delivery.get("mode") or "none")

    text = result.final_text.strip()
    if result.status != "ok" and not text:
        text = _failure_text(job, result)
    if not text:
        return {"status": "empty", "mode": mode}

    if mode == "none":
        return {"status": "local", "mode": mode}

    target = _target(job)
    if target is None:
        return _fallback(job, state, mode)

    workspace_uuid, session_id, kind = target
    if workspace_uuid == (job.workspace_uuid or SYSTEM_WORKSPACE_UUID) and session_id == state.cron_session_id:
        return {"status": "local", "mode": mode}

    meta = {
        "cron_delivery": {
            "job_id": job.id,
            "job_name": job.name,
            "slot": result.slot,
            "scheduled_ts": state.last_run,
        }
    }
    receipt = {
        "status": "delivered",
        "mode": kind,
        "workspace_uuid": workspace_uuid,
        "session_id": session_id,
    }

    hosted = _hosted_live_session(workspace_uuid, session_id)
    if hosted is not None:
        registry, key, runner, live_session = hosted
        if _has_pending_ask_user(live_session):
            _queue_pending(live_session, text, meta)
            # 等待卡片时消息列表稳定：把暂存元数据落盘，重启不丢
            try:
                live_session.mark_dirty()
                live_session.save()
            except Exception as exc:  # noqa: BLE001
                logger.debug("[cron-delivery] persist pending failed: %s", exc)
            return {**receipt, "status": "queued"}
        try:
            claimed = registry.claim(key)
        except Exception:  # noqa: BLE001
            claimed = False
        if not claimed:
            # 会话正在执行：投递暂存，由 turn/end 安全边界冲刷，
            # 避免插在 assistant(tool_use) 与 user(tool_result) 之间。
            _queue_pending(live_session, text, meta)
            # 回合可能刚好结束：再试一次认领并冲刷，避免暂存滞留到下一回合
            if _claim_and_flush_pending(
                    registry, key, runner, live_session, workspace_uuid):
                return receipt
            return {**receipt, "status": "queued"}
        try:
            # 认领与取值之间可能被 LRU 淘汰：此时 live_session 已不是池中
            # 共享副本，释放认领后走磁盘路径，不能往旧副本写
            if registry.get(key) is runner:
                try:
                    flush_pending(live_session, workspace_uuid)
                    live_session.add_message("assistant", text, meta=meta, flush=True)
                    live_session.save()
                except Exception as exc:  # noqa: BLE001 —— 重试一次
                    logger.warning("[cron-delivery] write failed, retrying once: %s", exc)
                    try:
                        live_session.add_message("assistant", text, meta=meta, flush=True)
                        live_session.save()
                    except Exception as exc2:  # noqa: BLE001
                        logger.exception("[cron-delivery] write failed: %s", exc2)
                        return {**receipt, "status": "failed"}
                _publish_delivery(workspace_uuid, session_id, meta)
                return receipt
        finally:
            try:
                registry.release(key)
            except Exception:  # noqa: BLE001
                pass

    sessions_dir = get_workspace_sessions_dir(workspace_uuid)
    target_session = SessionStore.load_session(session_id, sessions_dir)
    if target_session is None:
        logger.warning(
            "[cron-delivery] target session missing: ws=%s sid=%s (job %s)",
            workspace_uuid,
            session_id,
            job.id,
        )
        return _fallback(job, state, mode)

    try:
        flush_pending(target_session, workspace_uuid)
        target_session.add_message("assistant", text, meta=meta, flush=True)
        target_session.save()
    except Exception as exc:  # noqa: BLE001 —— 重试一次
        logger.warning("[cron-delivery] write failed, retrying once: %s", exc)
        try:
            target_session.add_message("assistant", text, meta=meta, flush=True)
            target_session.save()
        except Exception as exc2:  # noqa: BLE001
            logger.exception("[cron-delivery] write failed: %s", exc2)
            return {**receipt, "status": "failed"}

    _publish_delivery(workspace_uuid, session_id, meta)
    return receipt


def _fallback(job: Job, state: JobState, mode: str) -> dict[str, Any]:
    """目标缺失：确保该任务自己的 cron 会话存在（结果已在其中）。"""
    try:
        session = sessions.ensure_cron_session(
            job.workspace_uuid or SYSTEM_WORKSPACE_UUID, job, state
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cron-delivery] failed to ensure cron session: %s", exc)
        return {"status": "failed", "mode": mode}
    return {
        "status": "fallback",
        "mode": mode,
        "workspace_uuid": job.workspace_uuid or SYSTEM_WORKSPACE_UUID,
        "session_id": session.session_id,
    }
