"""调度引擎：事件驱动唤醒、槽位认领、错过触发、并发队列。"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from core.config import (
    SYSTEM_WORKSPACE_UUID,
    get_all_workspace_uuids,
    get_workspace_meta,
)
from core.cron import delivery, executor, schedule, store
from core.cron.model import CronValidationError, Job, JobState, RunResult, now_str
from core.inbox import MAX_SYSTEM_BODY_CHARS, get_inbox_store
from core.node_identity import get_node_identity

logger = logging.getLogger(__name__)

_POLL_FALLBACK_SECONDS = 60
_MAX_QUEUE_PER_WORKSPACE = 8
_MAX_GLOBAL_CONCURRENCY = 4


@dataclass
class LoadedJob:
    job: Job
    state: JobState
    next_ts: float | None = None


@dataclass
class _Dispatch:
    job: Job = field(repr=False)
    state: JobState = field(repr=False)
    slot: str = ""
    scheduled_iso: str = ""
    extra: bool = False


class CronEngine:
    def __init__(self) -> None:
        self._jobs: dict[tuple[str, str], LoadedJob] = {}
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._executors: dict[str, ThreadPoolExecutor] = {}
        self._queue_depth: dict[str, int] = {}
        self._global_sem = threading.BoundedSemaphore(_MAX_GLOBAL_CONCURRENCY)

    # ─── lifecycle ──────────────────────────────────────────────

    def start(self) -> None:
        if self._running:
            return
        self._load_all(recover_running=True)
        self._stop.clear()
        self._running = True
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="CronEngine"
        )
        self._thread.start()
        logger.info("[cron] engine started with %d task(s)", len(self._jobs))

    def stop(self) -> None:
        self._running = False
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        with self._lock:
            executors = list(self._executors.values())
            self._executors.clear()
        for pool in executors:
            pool.shutdown(wait=False, cancel_futures=True)
        executor.shutdown()
        logger.info("[cron] engine stopped")

    def reload(self) -> None:
        self._load_all()
        self._wake.set()

    def _load_all(self, *, recover_running: bool = False) -> None:
        interrupted: list[tuple[Job, JobState, str, str]] = []
        try:
            node = get_node_identity()
        except Exception:
            node = {"id": "", "name": ""}
        with self._lock:
            loaded: dict[tuple[str, str], LoadedJob] = {}
            for workspace_uuid in get_all_workspace_uuids():
                for job in store.list_jobs(workspace_uuid):
                    if job.owner_node_id and job.owner_node_id != node["id"]:
                        logger.debug(
                            "[cron] skip %s/%s: owner=%s current=%s",
                            workspace_uuid, job.id, job.owner_node_id, node["id"],
                        )
                        continue
                    if not job.owner_node_id and node["id"]:
                        # 旧任务没有 owner：由当前节点接管并持久化，避免多机重复执行。
                        job.owner_node_id = node["id"]
                        job.owner_name = node["name"]
                        try:
                            store.save_job(job)
                        except Exception:
                            logger.warning("[cron] 写入 owner 失败: %s/%s", workspace_uuid, job.id)
                    try:
                        state = store.load_state(workspace_uuid, job.id)
                        changed = self._recover_and_init(
                            workspace_uuid, job, state,
                            recover_running=recover_running,
                            interrupted=interrupted,
                        )
                        if changed:
                            store.save_state(workspace_uuid, job.id, state)
                        loaded[(workspace_uuid, job.id)] = LoadedJob(
                            job=job,
                            state=state,
                            next_ts=self._state_next_ts(job, state),
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.error(
                            "[cron] failed to load %s/%s: %s",
                            workspace_uuid,
                            job.id,
                            exc,
                        )
            self._jobs = loaded

        # 中断通知放到锁外（文件 I/O + 事件发布不占调度锁）。
        for job, state, workspace_uuid, slot in interrupted:
            self._notify_inbox(
                job,
                state,
                RunResult(
                    job_id=job.id,
                    slot=slot,
                    status="interrupted",
                    error="进程重启，运行被中断",
                ),
                _Dispatch(job=job, state=state, slot=slot),
                workspace_uuid,
                {"status": "interrupted"},
            )

    def _recover_and_init(
        self,
        workspace_uuid: str,
        job: Job,
        state: JobState,
        *,
        recover_running: bool = False,
        interrupted: list[tuple[Job, JobState, str, str]] | None = None,
    ) -> bool:
        changed = False
        if state.remaining is None:
            state.remaining = int(job.execution.get("max_executions", 9999))
            changed = True
        if state.running and recover_running:
            slot = str(state.running.get("slot") or "")
            state.push_history(
                {
                    "slot": slot,
                    "started_at": state.running.get("started_at"),
                    "duration_ms": None,
                    "status": "interrupted",
                    "error": "process exited while task was running",
                    "delivery": None,
                },
                int(job.execution.get("max_runs_kept", 20)),
            )
            state.running = None
            state.last_status = "interrupted"
            logger.warning("[cron] %s/%s: recovered interrupted slot %s", workspace_uuid, job.id, slot)
            if interrupted is not None:
                interrupted.append((job, state, workspace_uuid, slot))
            changed = True
        if state.next_run:
            try:
                schedule.parse_iso(state.next_run, schedule.timezone_for(job))
            except Exception:  # noqa: BLE001 —— 损坏的 next_run 重新计算
                logger.warning(
                    "[cron] %s/%s: invalid next_run %r, recomputing",
                    workspace_uuid,
                    job.id,
                    state.next_run,
                )
                state.next_run = None
                changed = True
        if state.next_run is None:
            try:
                base = (
                    schedule.parse_iso(state.last_run, schedule.timezone_for(job))
                    if state.last_run
                    else None
                )
            except Exception:  # noqa: BLE001
                base = None
            next_dt = self._next_run(job, base, state)
            state.next_run = next_dt.isoformat() if next_dt is not None else None
            changed = True
        return changed

    def _next_run(self, job: Job, base, state: JobState | None = None):
        """计算下一次触发；不可达表达式只停该任务，不能让整个调度循环中断。"""
        try:
            return schedule.compute_next_run(job, base)
        except CronValidationError as exc:
            if state is not None:
                state.last_error = str(exc)
            logger.error("[cron] %s/%s 调度不可达，停止后续排期：%s",
                         job.workspace_uuid, job.id, exc)
            return None

    def _state_next_ts(self, job: Job, state: JobState) -> float | None:
        if not state.next_run:
            return None
        try:
            return schedule.parse_iso(state.next_run, schedule.timezone_for(job)).timestamp()
        except Exception:  # noqa: BLE001
            logger.warning("[cron] invalid next_run %r for %s", state.next_run, job.id)
            return None

    # ─── loop ───────────────────────────────────────────────────

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            try:
                self._tick(now)
            except Exception:  # noqa: BLE001
                logger.exception("[cron] scheduler tick failed")
            timeout = self._sleep_timeout()
            self._wake.wait(timeout)
            self._wake.clear()

    def _sleep_timeout(self) -> float:
        with self._lock:
            future = [
                item.next_ts
                for item in self._jobs.values()
                if item.job.enabled and item.next_ts is not None
            ]
        if not future:
            return _POLL_FALLBACK_SECONDS
        delta = min(future) - time.time()
        return max(1.0, min(_POLL_FALLBACK_SECONDS, delta))

    def _tick(self, now: float) -> None:
        with self._lock:
            items = list(self._jobs.items())
        for key, loaded in items:
            if self._stop.is_set():
                return
            if not loaded.job.enabled or loaded.next_ts is None or loaded.next_ts > now:
                continue
            workspace_uuid, _ = key
            if executor.is_poisoned(workspace_uuid):
                logger.debug("[cron] skip %s: workspace poisoned", loaded.job.id)
                continue
            self._handle_due(key, loaded, now)

    def _handle_due(self, key: tuple[str, str], loaded: LoadedJob, now: float) -> None:
        job = loaded.job
        state = loaded.state
        grace = int(job.misfire.get("grace_minutes", 120)) * 60
        overdue = max(0.0, now - float(loaded.next_ts or now))

        policy = str(job.misfire.get("policy") or "once")
        if job.schedule.get("type") == "at" and (overdue > grace or policy == "skip"):
            with self._lock:
                missed_slot = str(state.next_run)
                job.enabled = False
                state.missed_count += 1
                state.last_status = "missed"
                state.next_run = None
                state.push_history(
                    {
                        "slot": missed_slot,
                        "started_at": None,
                        "duration_ms": 0,
                        "status": "missed",
                        "error": "one-shot task expired before execution",
                        "delivery": None,
                    },
                    int(job.execution.get("max_runs_kept", 20)),
                )
                store.save_job(job)
                store.save_state(job.workspace_uuid, job.id, state)
                loaded.next_ts = None
            logger.warning("[cron] one-shot task %s expired, disabled", job.id)
            return

        if overdue > grace or policy == "skip":
            with self._lock:
                state.missed_count += 1
                next_dt = self._next_run(job, schedule.ts_to_now_for(job), state)
                state.next_run = next_dt.isoformat() if next_dt is not None else None
                loaded.next_ts = next_dt.timestamp() if next_dt is not None else None
                store.save_state(job.workspace_uuid, job.id, state)
            logger.info(
                "[cron] %s missed a slot (overdue %.0fs), skipped", job.id, overdue
            )
            return

        if self._queue_depth.get((job.workspace_uuid or SYSTEM_WORKSPACE_UUID), 0) >= _MAX_QUEUE_PER_WORKSPACE:
            with self._lock:
                state.push_history(
                    {
                        "slot": str(state.next_run),
                        "started_at": None,
                        "duration_ms": 0,
                        "status": "skipped_busy",
                        "error": "workspace queue is full",
                        "delivery": None,
                    },
                    int(job.execution.get("max_runs_kept", 20)),
                )
                next_dt = self._next_run(job, schedule.ts_to_now_for(job), state)
                state.next_run = next_dt.isoformat() if next_dt is not None else None
                loaded.next_ts = next_dt.timestamp() if next_dt is not None else None
                store.save_state(job.workspace_uuid, job.id, state)
            return

        dispatch = self._claim(key, loaded)
        if dispatch is None:
            return
        self._submit(dispatch, now)

    def _claim(self, key: tuple[str, str], loaded: LoadedJob) -> _Dispatch | None:
        job = loaded.job
        state = loaded.state
        with self._lock:
            if state.running:
                return None
            scheduled_iso = str(state.next_run or now_str())
            try:
                scheduled_dt = schedule.parse_iso(
                    scheduled_iso, schedule.timezone_for(job)
                )
            except Exception:  # noqa: BLE001
                scheduled_dt = schedule.ts_to_now_for(job)
            slot = f"{job.id}@{scheduled_iso}"
            state.running = {"slot": slot, "started_at": now_str()}
            state.last_slot = slot
            if job.schedule.get("type") == "at":
                state.next_run = None
                loaded.next_ts = None
            else:
                next_dt = self._next_run(job, scheduled_dt, state)
                state.next_run = next_dt.isoformat() if next_dt is not None else None
                loaded.next_ts = next_dt.timestamp() if next_dt is not None else None
            store.save_state(job.workspace_uuid, job.id, state)
            return _Dispatch(
                job=job,
                state=state,
                slot=slot,
                scheduled_iso=scheduled_iso,
            )

    def _submit(self, dispatch: _Dispatch, now: float | None = None) -> None:
        workspace_uuid = dispatch.job.workspace_uuid or SYSTEM_WORKSPACE_UUID
        pool = self._executor_for(workspace_uuid)
        self._queue_depth[workspace_uuid] = self._queue_depth.get(workspace_uuid, 0) + 1

        def _run() -> None:
            try:
                with self._global_sem:
                    result = executor.execute(
                        dispatch.job,
                        dispatch.state,
                        dispatch.slot,
                        dispatch.scheduled_iso,
                        timeout_seconds=int(
                            dispatch.job.execution.get("timeout_seconds", 900)
                        ),
                    )
                self._finish(dispatch, result)
            finally:
                self._queue_depth[workspace_uuid] = max(
                    0, self._queue_depth.get(workspace_uuid, 1) - 1
                )

        try:
            pool.submit(_run)
        except Exception:
            # submit 失败时 _run 永远不会执行；必须在这里回滚计数，否则累计到上限
            # 后该工作区的所有定时任务会静默停摆。
            self._queue_depth[workspace_uuid] = max(
                0, self._queue_depth.get(workspace_uuid, 1) - 1
            )
            raise

    def _executor_for(self, workspace_uuid: str) -> ThreadPoolExecutor:
        with self._lock:
            pool = self._executors.get(workspace_uuid)
            if pool is None:
                pool = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix=f"Cron-{workspace_uuid or 'default'}",
                )
                self._executors[workspace_uuid] = pool
            return pool

    # ─── finish ─────────────────────────────────────────────────

    def _finish(self, dispatch: _Dispatch, result: RunResult) -> None:
        job = dispatch.job
        workspace_uuid = job.workspace_uuid or SYSTEM_WORKSPACE_UUID
        key = (workspace_uuid, job.id)
        delivery_receipt: dict[str, Any] = {}
        state: JobState | None = None
        with self._lock:
            loaded = self._jobs.get(key)
            if loaded is None:
                # run_now() 可以手动执行本节点未托管（owner 在别的节点）的任务：
                # 这类任务不在 _jobs 里，但结果仍必须落 state，否则 running 永远清不掉。
                if store.load_job(workspace_uuid, job.id) is None:
                    logger.info("[cron] %s removed during run, dropping result", job.id)
                    return
                state = store.load_state(workspace_uuid, job.id)
                state.running = None
                state.last_run = now_str()
                state.last_status = result.status
                state.last_error = result.error
                state.last_duration_ms = result.duration_ms
                delivery_receipt = delivery.deliver(job, state, result)
                state.last_delivery = delivery_receipt
                state.push_history(
                    {
                        "slot": dispatch.slot,
                        "started_at": (dispatch.state.running or {}).get("started_at"),
                        "duration_ms": result.duration_ms,
                        "status": result.status,
                        "error": result.error,
                        "delivery": delivery_receipt.get("status"),
                        "extra": dispatch.extra,
                    },
                    int(job.execution.get("max_runs_kept", 20)),
                )
                store.save_state(workspace_uuid, job.id, state)
                # 不在调度表里的手动任务也要进收件箱；这里是低频路径，
                # 直接调用避免再拆一套锁外收尾。
                self._notify_inbox(job, state, result, dispatch, workspace_uuid, delivery_receipt)
                logger.info("[cron] %s finished without loaded scheduler entry; state saved", job.id)
                return
            state = store.load_state(workspace_uuid, job.id)
            state.running = None
            state.last_run = now_str()
            state.last_status = result.status
            state.last_error = result.error
            state.last_duration_ms = result.duration_ms

            if result.status != "skipped" and not dispatch.extra:
                state.run_count += 1
                remaining = (
                    state.remaining
                    if state.remaining is not None
                    else int(job.execution.get("max_executions", 9999))
                )
                state.remaining = remaining - 1
                if state.remaining <= 0:
                    job.enabled = False
                    store.save_job(job)
                    logger.info("[cron] %s reached max_executions, disabled", job.id)

            delivery_receipt = delivery.deliver(job, state, result)
            state.last_delivery = delivery_receipt

            state.push_history(
                {
                    "slot": dispatch.slot,
                    "started_at": (dispatch.state.running or {}).get("started_at"),
                    "duration_ms": result.duration_ms,
                    "status": result.status,
                    "error": result.error,
                    "delivery": delivery_receipt.get("status"),
                    "extra": dispatch.extra,
                },
                int(job.execution.get("max_runs_kept", 20)),
            )
            store.save_state(workspace_uuid, job.id, state)
            loaded.state = state
            loaded.next_ts = self._state_next_ts(job, state)

            # 手动触发（extra）不消耗一次性任务：执行痕迹与 history 保留，
            # 否则用户看到「triggered」后任务连同记录一起消失。
            if job.one_time and result.status != "skipped" and not dispatch.extra:
                store.delete_job(workspace_uuid, job.id)
                self._jobs.pop(key, None)
                logger.info("[cron] one-time task %s deleted after run", job.id)

        # 收件箱写入放到引擎锁之外：文件 I/O 与事件发布不阻塞调度线程。
        if state is not None:
            self._notify_inbox(job, state, result, dispatch, workspace_uuid, delivery_receipt)

    def _notify_inbox(
        self,
        job: Job,
        state: JobState,
        result: RunResult,
        dispatch: _Dispatch,
        workspace_uuid: str,
        delivery_receipt: dict[str, Any],
    ) -> None:
        """把一次 cron 运行写进全局收件箱（best-effort，失败只记日志）。"""
        if job.managed or result.status == "skipped":
            return

        titles = {
            "ok": ("success", "执行完成"),
            "error": ("error", "执行失败"),
            "timeout": ("error", "执行超时"),
            "interrupted": ("warning", "执行中断"),
        }
        level, suffix = titles.get(result.status, ("info", "执行结束"))

        body = str(result.final_text or "").strip()
        if not body:
            body = str(result.error or "")
            if not body and result.status == "timeout":
                body = "执行超时"

        origin = job.origin if isinstance(job.origin, dict) else {}
        session_id = str(delivery_receipt.get("session_id") or "")
        if not session_id:
            session_id = str(origin.get("session_id") or "")

        try:
            workspace_name = str(
                get_workspace_meta(workspace_uuid).get("workspace_name") or ""
            )
        except Exception:  # noqa: BLE001
            workspace_name = ""

        slot = dispatch.slot or state.last_run
        try:
            get_inbox_store().add(
                f"定时任务「{job.name}」{suffix}",
                body,
                level=level,
                source_type="cron",
                workspace_uuid=workspace_uuid,
                workspace_name=workspace_name,
                session_id=session_id,
                dedupe_key=f"cron:{workspace_uuid}:{job.id}:{slot}",
                payload={
                    "job_id": job.id,
                    "slot": slot,
                    "status": result.status,
                    "delivery": delivery_receipt.get("status", ""),
                },
                max_body_chars=MAX_SYSTEM_BODY_CHARS,
            )
        except Exception:  # noqa: BLE001 —— 通知失败不影响任务终态
            logger.warning("[cron] 写收件箱失败: %s", job.id, exc_info=True)

    # ─── public API ─────────────────────────────────────────────

    def run_now(self, workspace_uuid: str, job_id: str) -> bool:
        """手动触发：extra fire，不消耗 remaining、不影响 next_run。

        非 owner 的任务不会进入定时调度表（避免多机重复执行），但用户显式
        手动运行时允许任意节点执行，因此这里按需从 store 加载。
        """
        key = (workspace_uuid, job_id)
        with self._lock:
            loaded = self._jobs.get(key)
            if loaded is None:
                job = store.load_job(workspace_uuid, job_id)
                if job is None:
                    return False
                loaded = LoadedJob(
                    job=job,
                    state=store.load_state(workspace_uuid, job_id),
                    next_ts=None,
                )
            if loaded.state.running:
                return False
            state = loaded.state
            state.running = {
                "slot": f"{job_id}@manual-{now_str()}",
                "started_at": now_str(),
                "extra": True,
            }
            store.save_state(workspace_uuid, job_id, state)
            dispatch = _Dispatch(
                job=loaded.job,
                state=state,
                slot=str(state.running["slot"]),
                scheduled_iso=now_str(),
                extra=True,
            )
        self._submit(dispatch)
        return True

    def history(self, workspace_uuid: str, job_id: str, limit: int = 20) -> list[dict[str, Any]]:
        state = store.load_state(workspace_uuid, job_id)
        return state.history[: max(1, min(int(limit), 100))]

    def any_running(self) -> bool:
        with self._lock:
            return any(item.state.running for item in self._jobs.values()) or executor.any_running()


_engine: CronEngine | None = None
_engine_lock = threading.Lock()


def get_engine() -> CronEngine:
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = CronEngine()
        return _engine
