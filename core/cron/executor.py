"""Cron 执行器：每任务独立会话 + 完整 agent 回合 + 超时。"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.config import load_config
from core.cron.model import Job, JobState, RunResult
from core.cron.runtime import cron_run_active
from core.cron.scripts import get_script
from core.cron.sessions import ensure_cron_session
from core.media.text_extract import message_text
from core.paths import SYSTEM_WORKSPACE_UUID
from core.ws.workspaces import get_workspace_cwd

if TYPE_CHECKING:  # 仅类型标注：SessionRunner 在装配点按需延迟导入
    from core.session.session_runner import SessionRunner

logger = logging.getLogger(__name__)

_MAX_FINAL_TEXT = 20_000
_STOP_GRACE_SECONDS = 10

_runner_lock = threading.Lock()
_runners: dict[str, "SessionRunner"] = {}
_poisoned: set[str] = set()

# 运行中的脚本任务线程（key = "{workspace_uuid}:{job_id}"）；超时被放弃的线程
# 在真正退出前也会留在这里，参与忙碌判断，避免下一轮叠跑或升级重启打断写盘。
_script_lock = threading.Lock()
_script_threads: dict[str, threading.Thread] = {}


def _script_alive() -> bool:
    with _script_lock:
        for key in [k for k, t in _script_threads.items() if not t.is_alive()]:
            _script_threads.pop(key, None)
        return bool(_script_threads)


def is_poisoned(workspace_uuid: str) -> bool:
    with _runner_lock:
        return workspace_uuid in _poisoned


def any_running() -> bool:
    with _runner_lock:
        runners = list(_runners.values())
    for runner in runners:
        try:
            if runner.is_running():
                return True
        except Exception:  # noqa: BLE001
            continue
    return _script_alive()


def any_running_for_workspace(workspace_uuid: str) -> bool:
    """指定工作区是否有运行中的 cron runner / 脚本任务（工作区数据迁移的空闲判定用）。"""
    with _runner_lock:
        runner = _runners.get(workspace_uuid)
    if runner is not None:
        try:
            if runner.is_running():
                return True
        except Exception:  # noqa: BLE001
            return True
    # 脚本任务可能跨工作区操作（memory-consolidation 即如此），保守视为所有工作区忙碌
    return _script_alive()


def _get_runner(workspace_uuid: str) -> "SessionRunner | None":
    # 延迟导入：SessionRunner 依赖 tools 全量注册，放在函数内避免启动期成环。
    from core.session.session_runner import SessionRunner

    try:
        from core.ws.workspace_migration_state import is_workspace_migrating

        if is_workspace_migrating(workspace_uuid):
            return None
    except Exception:  # noqa: BLE001
        pass
    with _runner_lock:
        if workspace_uuid in _poisoned:
            return None
        runner = _runners.get(workspace_uuid)
        if runner is not None:
            return None if runner.is_running() else runner
        try:
            runner = SessionRunner(
                load_config(),
                role="master",
                cwd=get_workspace_cwd(workspace_uuid),
                workspace_uuid=workspace_uuid,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("[cron-exec] failed to create runner for %s: %s", workspace_uuid, exc)
            return None
        _runners[workspace_uuid] = runner
        logger.info("[cron-exec] runner created for workspace %s", workspace_uuid or "default")
        return runner


def _content_items(content: Any, job: Job | None = None) -> list[dict[str, Any]]:
    if isinstance(content, dict):
        return [content]
    if isinstance(content, list):
        return [item for item in content if isinstance(item, dict)]
    if isinstance(content, str) and content.strip():
        text = content.strip()
        if job is not None and text.endswith(".py"):
            from core.cron import store

            path = store.job_dir(job.workspace_uuid or SYSTEM_WORKSPACE_UUID, job.id) / Path(text).name
            if path.exists():
                try:
                    import importlib.util

                    spec = importlib.util.spec_from_file_location(
                        f"cron_task_{job.id}", path
                    )
                    if spec and spec.loader:
                        module = importlib.util.module_from_spec(spec)
                        spec.loader.exec_module(module)
                        fn = getattr(module, "get_tasks", None)
                        if callable(fn):
                            result = fn()
                            items = result if isinstance(result, list) else [result]
                            normalized = [
                                item for item in items if isinstance(item, dict)
                            ]
                            if normalized:
                                return normalized
                except Exception as exc:  # noqa: BLE001
                    logger.error("[cron-exec] dynamic task file failed: %s", exc)
        return [{"task": text, "plan": []}]
    return []


def _build_prompt(
    job: Job,
    state: JobState,
    item: dict[str, Any],
    scheduled_iso: str,
    fallback_error: str = "",
) -> str:
    lines = [
        "[定时任务触发]",
        "",
        f"任务：{job.name}" + (f"（{job.description}）" if job.description else ""),
        f"计划时间：{scheduled_iso}",
        f"执行次数：第 {state.run_count + 1} 次",
        "",
        "## 任务",
        str(item.get("task") or item.get("description") or job.description or job.name),
    ]
    plan = item.get("plan") or []
    if plan:
        lines.extend(["", "## 执行计划"])
        for index, step in enumerate(plan, 1):
            lines.append(f"{index}. {step}")
    if fallback_error:
        lines.extend(
            [
                "",
                "## 脚本兜底说明",
                f"该任务的内置脚本执行失败：{fallback_error}",
                "请按上面的任务与执行计划人工完成本次工作并汇报；不要修改程序代码。",
            ]
        )
    lines.extend(
        [
            "",
            "## 输出约定",
            "- 完成后用一段简洁的中文总结本次结果（将作为通知投递给用户）。",
            "- 如果本次没有值得通知的内容，只输出 [SILENT]。",
            "- 如果任务失败，输出以 [CRON_FAILURE] 开头并说明原因。",
        ]
    )
    return "\n".join(lines)


def _message_text(message: dict[str, Any]) -> str:
    return message_text(message.get("content"), strip=False)


def _extract_final_text(runner: "SessionRunner", start_index: int) -> str:
    session = getattr(runner, "session", None)
    if session is None:
        return ""
    texts: list[str] = []
    for message in session.messages[start_index:]:
        if message.get("role") != "assistant":
            continue
        if message.get("_meta", {}).get("valid") is False:
            continue
        text = _message_text(message).strip()
        if text:
            texts.append(text)
    return "\n\n".join(texts)[:_MAX_FINAL_TEXT]


def _run_with_timeout(
    runner: "SessionRunner", prompt: str, timeout_seconds: int
) -> tuple[bool, BaseException | None]:
    """返回 (timed_out, error)。"""
    holder: dict[str, BaseException | None] = {"error": None}

    def _worker() -> None:
        token = cron_run_active.set(True)
        try:
            runner.run(prompt, streaming=False)
        except BaseException as exc:  # noqa: BLE001 —— 记录后交给主线程判断
            holder["error"] = exc
        finally:
            cron_run_active.reset(token)

    thread = threading.Thread(target=_worker, daemon=True, name="CronRun")
    thread.start()
    if timeout_seconds and timeout_seconds > 0:
        thread.join(timeout_seconds)
    else:
        thread.join()

    if thread.is_alive():
        logger.warning("[cron-exec] run exceeded %ss, stopping runner", timeout_seconds)
        try:
            runner.stop()
        except Exception:  # noqa: BLE001
            pass
        thread.join(_STOP_GRACE_SECONDS)
        if thread.is_alive():
            logger.error(
                "[cron-exec] runner did not stop after timeout; workspace poisoned"
            )
            with _runner_lock:
                _poisoned.add(runner.workspace_uuid)
                _runners.pop(runner.workspace_uuid, None)
            return True, RuntimeError("runner did not stop after timeout")
        return True, None

    return False, holder["error"]


def _workspace_migrating(workspace_uuid: str) -> bool:
    try:
        from core.ws.workspace_migration_state import is_workspace_migrating

        return is_workspace_migrating(workspace_uuid)
    except Exception:  # noqa: BLE001
        return False


def _call_with_timeout(
    fn, timeout_seconds: int, *, key: str = ""
) -> tuple[bool, str, BaseException | None]:
    """在后台线程执行脚本函数，返回 (timed_out, text, error)。

    Python 线程无法强杀：超时后只能放弃等待，工作线程在后台跑完为止。
    ``key`` 非空时登记线程，用于忙碌判断与防叠跑。
    """
    holder: dict[str, Any] = {"result": "", "error": None}

    def _worker() -> None:
        token = cron_run_active.set(True)
        try:
            holder["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 —— 记录后交给主线程判断
            holder["error"] = exc
        finally:
            cron_run_active.reset(token)
            if key:
                with _script_lock:
                    if _script_threads.get(key) is thread:
                        _script_threads.pop(key, None)

    thread = threading.Thread(target=_worker, daemon=True, name="CronScript")
    if key:
        with _script_lock:
            _script_threads[key] = thread
    thread.start()
    if timeout_seconds and timeout_seconds > 0:
        thread.join(timeout_seconds)
    else:
        thread.join()
    if thread.is_alive():
        logger.warning(
            "[cron-exec] 脚本执行超过 %ss，放弃等待工作线程", timeout_seconds
        )
        return True, "", None
    result = holder["result"]
    return False, "" if result is None else str(result), holder["error"]


def _write_script_report(
    workspace_uuid: str, job: Job, state: JobState, slot: str, text: str
) -> str:
    """把脚本摘要写进该任务的 [Cron] 会话，保留与 agent 任务一致的运行日志。"""
    try:
        session = ensure_cron_session(workspace_uuid, job, state)
        session.add_message(
            "assistant",
            text,
            meta={"cron_script": {"job_id": job.id, "slot": slot}},
            flush=True,
        )
        session.save()
        return session.session_id
    except Exception:  # noqa: BLE001 —— 报告写入失败不影响任务结果
        logger.warning(
            "[cron-exec] 写入脚本任务 %s 报告失败", job.id, exc_info=True
        )
        return ""


def _execute_script(
    job: Job,
    state: JobState,
    slot: str,
    timeout_seconds: int,
    started: float,
) -> RunResult:
    workspace_uuid = job.workspace_uuid or SYSTEM_WORKSPACE_UUID
    if _workspace_migrating(workspace_uuid):
        return RunResult(
            job_id=job.id,
            slot=slot,
            status="skipped",
            error="工作区正在数据迁移",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    key = f"{workspace_uuid}:{job.id}"
    with _script_lock:
        previous = _script_threads.get(key)
        if previous is not None and previous.is_alive():
            return RunResult(
                job_id=job.id,
                slot=slot,
                status="skipped",
                error="上一轮脚本任务仍在运行",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
    content = job.content if isinstance(job.content, dict) else {}
    script_name = str(content.get("script") or "")
    fn = get_script(script_name)
    if fn is None:
        return RunResult(
            job_id=job.id,
            slot=slot,
            status="error",
            error=f"未知脚本：{script_name!r}",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    timed_out, text, error = _call_with_timeout(fn, timeout_seconds, key=key)
    duration_ms = int((time.monotonic() - started) * 1000)
    if timed_out:
        return RunResult(
            job_id=job.id, slot=slot, status="timeout", duration_ms=duration_ms
        )
    if error is not None:
        logger.error(
            "[cron-exec] 脚本任务 %s 执行失败: %s",
            job.id,
            error,
            exc_info=(type(error), error, error.__traceback__),
        )
        return RunResult(
            job_id=job.id,
            slot=slot,
            status="error",
            error=str(error),
            duration_ms=duration_ms,
        )
    text = text.strip()
    session_id = ""
    if text:
        session_id = _write_script_report(workspace_uuid, job, state, slot, text)
    return RunResult(
        job_id=job.id,
        slot=slot,
        status="ok",
        final_text=text,
        duration_ms=duration_ms,
        session_id=session_id,
    )


def _has_fallback_text(job: Job) -> bool:
    return isinstance(job.content, dict) and bool(
        str(job.content.get("task") or "").strip()
    )


def _execute_agent(
    job: Job,
    state: JobState,
    slot: str,
    scheduled_iso: str,
    timeout_seconds: int,
    started: float,
    fallback_error: str = "",
) -> RunResult:
    workspace_uuid = job.workspace_uuid or SYSTEM_WORKSPACE_UUID

    runner = _get_runner(workspace_uuid)
    if runner is None:
        return RunResult(
            job_id=job.id,
            slot=slot,
            status="skipped",
            error="runner busy or poisoned",
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    try:
        session = ensure_cron_session(workspace_uuid, job, state)
        if runner.current_session_id != session.session_id:
            runner.switch_session(session.session_id)
        if runner.current_session_id != session.session_id:
            raise RuntimeError(f"failed to switch to cron session {session.session_id}")

        if str(job.execution.get("context") or "fresh") == "fresh":
            runner.invalidate_all_messages()

        items = _content_items(job.content, job)
        if not items:
            return RunResult(
                job_id=job.id,
                slot=slot,
                status="error",
                error="job content is empty",
                duration_ms=int((time.monotonic() - started) * 1000),
                session_id=session.session_id,
            )

        texts: list[str] = []
        error: BaseException | None = None
        timed_out = False
        for item in items:
            start_index = len(runner.session.messages)
            prompt = _build_prompt(job, state, item, scheduled_iso, fallback_error)
            timed_out, error = _run_with_timeout(runner, prompt, timeout_seconds)
            texts.append(_extract_final_text(runner, start_index))
            if timed_out or error is not None:
                break

        try:
            runner.session.save()
        except Exception:  # noqa: BLE001
            logger.exception("[cron-exec] session save failed")

        final_text = "\n\n".join(text for text in texts if text).strip()
        if final_text == "[SILENT]":
            final_text = ""
        status = "ok"
        if timed_out:
            status = "timeout"
        elif error is not None:
            status = "error"
        elif final_text.startswith("[CRON_FAILURE]"):
            status = "error"
            error = RuntimeError(final_text.splitlines()[0])
            final_text = final_text[len("[CRON_FAILURE]") :].strip()

        return RunResult(
            job_id=job.id,
            slot=slot,
            status=status,
            final_text=final_text,
            error=str(error) if error is not None else None,
            duration_ms=int((time.monotonic() - started) * 1000),
            session_id=session.session_id,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("[cron-exec] task %s failed", job.id)
        return RunResult(
            job_id=job.id,
            slot=slot,
            status="error",
            error=str(exc),
            duration_ms=int((time.monotonic() - started) * 1000),
        )


def execute(
    job: Job,
    state: JobState,
    slot: str,
    scheduled_iso: str,
    *,
    timeout_seconds: int,
) -> RunResult:
    started = time.monotonic()
    if str(job.execution.get("executor") or "agent") == "python":
        result = _execute_script(job, state, slot, timeout_seconds, started)
        # 脚本异常（非超时）且种子保留了任务说明时，退回 agent 兜底完成本次工作
        if result.status != "error" or not _has_fallback_text(job):
            return result
        logger.warning(
            "[cron-exec] 脚本任务 %s 执行失败（%s），退回 agent 兜底",
            job.id,
            result.error,
        )
        fallback = _execute_agent(
            job,
            state,
            slot,
            scheduled_iso,
            timeout_seconds,
            started,
            fallback_error=str(result.error or ""),
        )
        if fallback.status == "ok":
            return fallback
        fallback_reason = fallback.error or (
            "执行超时" if fallback.status == "timeout" else fallback.status
        )
        return RunResult(
            job_id=job.id,
            slot=slot,
            status=fallback.status,
            final_text=fallback.final_text,
            error=f"脚本：{result.error or result.status}；agent 兜底：{fallback_reason}",
            duration_ms=fallback.duration_ms,
            session_id=fallback.session_id,
        )
    return _execute_agent(job, state, slot, scheduled_iso, timeout_seconds, started)


def shutdown() -> None:
    with _runner_lock:
        runners = list(_runners.values())
        _runners.clear()
    for runner in runners:
        try:
            runner.stop()
        except Exception:  # noqa: BLE001
            pass
