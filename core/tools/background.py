"""后台 shell 任务：BackgroundTask/BackgroundTaskManager + 后台命令 mixin。

进程注册表与 shell 后台方法（以 BackgroundMixin 继承到 Tool）。
后台子代理 Runner 的方法在 ``core.tools.agent_background``。
"""

from __future__ import annotations

import logging
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from core.tools.result import ToolResult
from core.tools.shell import _GIT_BASH_PATH, _PWSH_PATH, _VENV_DIR, _VENV_SCRIPTS

logger = logging.getLogger(__name__)


def owner_session_id(session: Any) -> str:
    """后台任务归属的根会话 id。

    master 的 SessionStore 只有 ``session_id``；worker/lite 的 SessionIdentity
    另外带 ``master_session_id``。嵌套子代理（及其后台 shell）必须归到根会话，
    否则主会话的 /status 聚合不到。
    """
    if session is None:
        return ""
    return (
        getattr(session, "master_session_id", "")
        or getattr(session, "session_id", "")
        or ""
    )


# 用 subprocess 跑的任务类型：bash/pwsh 命令与 python 脚本。
# 两者共享 process 状态轮询逻辑，只在列表展示的 kind 上区分。
_PROCESS_KINDS = ("shell", "python")


@dataclass
class BackgroundTask:
    """A background task (shell command or SessionRunner).

    Supports two task types:
    - "shell"/"python": subprocess.Popen (command execution)
    - "session": SessionRunner instance (autonomous runner loop)
    """
    task_id: str
    command: str = ""  # For shell tasks
    process: subprocess.Popen | None = None  # For shell tasks
    output_queue: queue.Queue[str | None] = field(default_factory=queue.Queue)
    # 已读输出留存：完成后再 read 仍能拿到全量，而不是只剩最后一次增量。
    output_log: list[str] = field(default_factory=list)
    status: str = "running"  # running, stopping, completed, killed, stopped, error
    exit_code: int | None = None
    created_at: float = field(default_factory=time.time)

    # 会话归属（/status 聚合与后台停止按 workspace+session 过滤）
    workspace_uuid: str = ""
    session_id: str = ""  # root master session id
    kind: str = ""  # "agent" | "shell" | "python"
    label: str = ""

    # 停止意图：UI 停后台后置位；run_runner 收尾时据此抑制自动恢复
    stop_requested: bool = False
    suppress_auto_resume: bool = False

    # Runner-specific fields
    runner: Any = None  # SessionRunner instance
    result: dict | None = None  # Runner execution result
    exec_id: str | None = None  # Runner execution ID for UI card rendering


_MAX_OUTPUT_LOG_CHARS = 2_000_000


class BackgroundTaskManager:
    """Manages background tasks (shell commands and Runners) across all tool instances.

    Thread-safe singleton that maintains a registry of background processes.
    """
    _tasks: dict[str, BackgroundTask] = {}
    _counter: int = 0
    _lock = threading.Lock()
    # 已完成任务的保留上限：read/kill 是唯一的移除路径，不设上限时完成的任务
    # （各自持有 runner 引用与输出缓冲）会随进程生命周期持续累积
    _MAX_COMPLETED_RETAINED = 50

    @classmethod
    def allocate_task_id(cls, prefix: str = "bg") -> str:
        """Allocate a unique task ID with prefix."""
        with cls._lock:
            cls._counter += 1
            return f"{prefix}-{cls._counter}"

    @classmethod
    def register(cls, task: BackgroundTask) -> None:
        """Register a background task."""
        with cls._lock:
            cls._tasks[task.task_id] = task
            cls._evict_completed_locked()

    @staticmethod
    def _is_finished(task: BackgroundTask) -> bool:
        """任务是否已结束（不依赖 list_tasks 的轮询刷新）。"""
        if task.status in ("completed", "killed", "stopped", "error"):
            return True
        if task.kind in _PROCESS_KINDS and task.process is not None:
            return task.process.poll() is not None
        if task.kind == "agent":
            return task.result is not None
        return False

    @classmethod
    def is_active(cls, task: BackgroundTask) -> bool:
        """任务是否仍占用后台槽位（running / stopping）。

        不修改任务状态；供 /status 与 stop_background 做只读快照。
        """
        if task.status in ("completed", "killed", "stopped", "error"):
            return False
        if task.kind in _PROCESS_KINDS and task.process is not None:
            return task.process.poll() is None
        if task.kind == "agent":
            return task.result is None
        return task.status in ("running", "stopping")

    @classmethod
    def session_tasks(cls, workspace_uuid: str, session_id: str,
                      *, active_only: bool = True) -> list[BackgroundTask]:
        """按 workspace + 根会话过滤后台任务（线程安全快照）。"""
        with cls._lock:
            tasks = [
                task for task in cls._tasks.values()
                if task.workspace_uuid == workspace_uuid
                and task.session_id == session_id
            ]
        if active_only:
            tasks = [task for task in tasks if cls.is_active(task)]
        return tasks

    @classmethod
    def workspace_tasks(cls, workspace_uuid: str, *,
                        active_only: bool = True) -> list[BackgroundTask]:
        """按工作区过滤后台任务（工作区数据迁移的空闲判定用）。"""
        with cls._lock:
            tasks = [
                task for task in cls._tasks.values()
                if task.workspace_uuid == workspace_uuid
            ]
        if active_only:
            tasks = [task for task in tasks if cls.is_active(task)]
        return tasks

    @classmethod
    def session_snapshot(cls, workspace_uuid: str, session_id: str) -> dict[str, Any]:
        """会话后台任务快照：计数 + 活跃项。"""
        tasks = cls.session_tasks(workspace_uuid, session_id, active_only=True)
        items = [
            {
                "task_id": task.task_id,
                "exec_id": task.exec_id,
                "kind": task.kind or "shell",
                "label": task.label or task.command,
                "status": task.status,
                "created_at": task.created_at,
            }
            for task in sorted(tasks, key=lambda t: t.created_at)
        ]
        agents = sum(1 for task in tasks if task.kind == "agent")
        # 未标 kind 的旧任务按 shell 计，避免从 active 总数里消失。
        shells = sum(1 for task in tasks if task.kind in ("", "shell"))
        pythons = sum(1 for task in tasks if task.kind == "python")
        return {
            "agents": agents,
            "shells": shells,
            "pythons": pythons,
            "active": len(tasks),
            "items": items,
        }

    @classmethod
    def _evict_completed_locked(cls) -> None:
        """淘汰最旧的已完成任务，只保留最近 _MAX_COMPLETED_RETAINED 条。

        调用方须持有 ``_lock``。
        """
        finished = [t for t in cls._tasks.values() if cls._is_finished(t)]
        excess = len(finished) - cls._MAX_COMPLETED_RETAINED
        if excess <= 0:
            return
        for task in sorted(finished, key=lambda t: t.created_at)[:excess]:
            cls._tasks.pop(task.task_id, None)

    @classmethod
    def get(cls, task_id: str) -> BackgroundTask | None:
        """Get a task by ID."""
        return cls._tasks.get(task_id)

    @classmethod
    def remove(cls, task_id: str) -> None:
        """Remove a task from registry."""
        with cls._lock:
            cls._tasks.pop(task_id, None)

    @classmethod
    def list_tasks(cls, session_id: str = "") -> list[dict[str, Any]]:
        """List background tasks, optionally scoped to one session (owner)."""
        with cls._lock:
            result = []
            for task_id, task in cls._tasks.items():
                if session_id and task.session_id and task.session_id != session_id:
                    continue
                # Check status
                if task.kind in _PROCESS_KINDS and task.process:
                    if task.process.poll() is not None and task.status not in ("killed", "stopped"):
                        task.status = "completed"
                        task.exit_code = task.process.returncode
                elif task.kind == "agent" and task.result is not None:
                    # 终态以 run() 的结果为准：stopped 不能被误写成 completed
                    result_status = task.result.get("status") or "completed"
                    task.status = "timeout" if result_status == "handoff" else result_status

                result.append({
                    "task_id": task_id,
                    "kind": task.kind,
                    "command": task.command or (task.runner.task[:100] if task.runner else ""),
                    "status": task.status,
                    "exit_code": task.exit_code,
                    "created_at": task.created_at,
                })
            return result


def owned_task(task_id: str, session: Any):
    """取任务并校验归属：只允许操作本会话（含其子代理）创建的任务。

    注册表是进程级单例，任务编号还会跨会话递增；不做归属校验时，A 会话
    可以读到 B 会话的输出、甚至 kill 掉别人的进程。BackgroundMixin 与
    AgentBackgroundMixin 共用（后者经 AgentTool 混入，不继承 BackgroundMixin）。
    """
    task = BackgroundTaskManager.get(task_id)
    if not task:
        return None, ToolResult(f"Error: task '{task_id}' not found", error=True)
    owner = owner_session_id(session)
    if owner and getattr(task, "session_id", "") and task.session_id != owner:
        return None, ToolResult(
            f"Error: task '{task_id}' belongs to another session "
            "(background tasks are session-scoped)", error=True)
    return task, None


class BackgroundMixin:
    """后台 shell 命令方法族，经 Tool(ShellMixin, BackgroundMixin) MRO 挂到 Tool 实例。

    依赖宿主 Tool 提供的 self.cwd / self.output_file / self.on_output /
    self._emit_output / self._kill_process_tree（来自 ShellMixin）。
    后台子代理 Runner 方法在 ``core.tools.agent_background.AgentBackgroundMixin``。
    """

    def _background_env(self) -> dict[str, str]:
        """后台子进程环境：与前台一致的 TEMP/TMP/TMPDIR/CILI_TMP + venv PATH。"""
        env = os.environ.copy()
        tmp_dir = self._workspace_tmp(self.workspace_uuid)
        for key in ("TEMP", "TMP", "TMPDIR", "CILI_TMP"):
            env[key] = tmp_dir
        env.update({
            "LANG": "C.UTF-8",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONUNBUFFERED": "1",
        })
        env["PATH"] = os.pathsep.join([_VENV_DIR, _VENV_SCRIPTS, env.get("PATH", "")])
        return env

    def _start_background_task(
        self,
        command: str,
        *,
        shell: str = "bash",
        kind: str = "shell",
    ) -> ToolResult:
        """Start a command in background and return task_id.

        Args:
            command: Shell command to execute.
            shell: "bash"（默认）或 "pwsh"，决定命令前缀与 Popen argv。
        kind: 任务类型标签（"shell" / "python"），仅用于列表展示。
        """
        task_id = BackgroundTaskManager.allocate_task_id()

        if shell == "pwsh":
            # UTF-8 encoding preamble
            encoding_preamble = (
                "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
                "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
            )
            full_command = f"{encoding_preamble}{command}"
            argv = [_PWSH_PATH, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", full_command]
        else:
            argv = [_GIT_BASH_PATH, "-c", command]

        # Determine output file
        output_file = self.output_file

        try:
            # Start process with stdin pipe for write_stdin support
            proc = subprocess.Popen(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,  # Keep stdin open for write_stdin
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=self.cwd,
                env=self._background_env(),
            )

            # Create output queue and reader thread.
            # 队列必须有上限：消费端断开后 reader 不能无限积累内存；
            # 丢帧是安全的，完整输出仍写入 output_file。
            output_queue: queue.Queue[str | None] = queue.Queue(maxsize=1000)

            def _put_line(line: str | None) -> None:
                try:
                    output_queue.put_nowait(line)
                except queue.Full:
                    if line is not None:
                        logger.warning("[bg] 输出队列已满，丢弃一帧（文件仍保留完整输出）")
                    # EOF 哨兵也允许丢弃：读取侧用 process.poll() 兜底判断结束。

            def reader_thread():
                # 复用单一句柄写输出文件，避免每行 open/close 的高开销（T23）
                f_out = None
                written_bytes = 0
                if output_file:
                    try:
                        f_out = open(output_file, "a", encoding="utf-8")
                        written_bytes = os.path.getsize(output_file)
                    except Exception:
                        f_out = None
                try:
                    for line in proc.stdout:
                        _put_line(line)
                        # Write to output file in real-time
                        if f_out:
                            try:
                                f_out.write(line)
                                f_out.flush()
                            except Exception:
                                pass
                        if self.on_output:
                            # 文本模式写 Windows 下 \n -> \r\n，按行内换行数补偿字节数
                            written_bytes += len(line.encode("utf-8", "replace")) + line.count("\n")
                            self._emit_output(line, written_bytes)
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"[bg reader] reader loop ended: {e}")
                finally:
                    if f_out:
                        try:
                            f_out.close()
                        except Exception:
                            pass
                    _put_line(None)  # Sentinel: EOF（队列满时允许丢弃）

            thread = threading.Thread(target=reader_thread, daemon=True)
            thread.start()

            # Register task
            task = BackgroundTask(
                task_id=task_id,
                command=command,
                process=proc,
                output_queue=output_queue,
                workspace_uuid=getattr(self, "workspace_uuid", ""),
                session_id=owner_session_id(getattr(self, "session", None)),
                kind=kind,
                label=command[:100],
            )

            BackgroundTaskManager.register(task)

            return ToolResult(
                f"Background task started.\n"
                f"Task ID: {task_id}\n"
                f"Command: {command}\n\n"
                f"Use action=\"read\", task_id=\"{task_id}\" to check output.\n"
                f"Use action=\"kill\", task_id=\"{task_id}\" to terminate."
            )

        except Exception as e:
            return ToolResult(f"Error starting background task: {e}", error=True)

    @staticmethod
    def _append_output_log(task, parts: list[str]) -> None:
        """保留全量输出的同时限制内存：只保留最近约 2MB。"""
        task.output_log.extend(parts)
        total = sum(len(line) for line in task.output_log)
        while total > _MAX_OUTPUT_LOG_CHARS and task.output_log:
            total -= len(task.output_log.pop(0))

    def _read_background_task(self, task_id: str) -> ToolResult:
        """Read accumulated output from a background task (non-blocking)."""
        task, denied = owned_task(task_id, getattr(self, "session", None))
        if denied:
            return denied

        # Drain queue (non-blocking)
        output_parts = []
        stdout_eof = False
        try:
            while True:
                line = task.output_queue.get_nowait()
                if line is None:
                    # EOF - 读线程已收完进程 stdout；进程可能还没被回收
                    stdout_eof = True
                    break
                output_parts.append(line)
        except queue.Empty:
            pass
        # stdout 已关闭时进程退出只差毫秒级：短暂等待再判状态，避免输出已全部
        # 打印却回执 "still running"、下一次 read 才变 completed。
        if stdout_eof and task.process is not None and task.process.poll() is None:
            try:
                task.process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass

        # Session 型任务没有 process（审查 P1-21：误传 session 任务 ID 会崩溃）
        if task.process is None:
            return ToolResult(f"Error: task '{task_id}' is a session/agent task (no process)", error=True)

        # Check process status
        if task.process.poll() is not None:
            # 进程已退出：被 kill 的任务不能报 completed，否则读回执会误导
            killed = task.status == "killed"
            if not killed:
                task.status = "completed"
            task.exit_code = task.process.returncode

            # Drain any remaining output
            try:
                while True:
                    line = task.output_queue.get_nowait()
                    if line is None:
                        break
                    output_parts.append(line)
            except queue.Empty:
                pass

            # 保留完成态任务（由 BackgroundTaskManager 的完成态上限淘汰），
            # 这样第二次 read 仍能拿到完整输出。
            self._append_output_log(task, output_parts)
            output = "".join(task.output_log).strip()
            head = (f"Task {task_id} terminated"
                    if killed else
                    f"Task {task_id} completed")
            if output:
                return ToolResult(f"[{head} (exit code {task.exit_code})]\n{output}")
            else:
                return ToolResult(f"{head} (exit code {task.exit_code})")

        # Still running
        self._append_output_log(task, output_parts)
        output = "".join(output_parts).strip()
        if output:
            return ToolResult(f"[Task {task_id} still running]\n{output}")
        else:
            return ToolResult(f"Task {task_id} still running (no new output)")

    def _kill_background_task(self, task_id: str) -> ToolResult:
        """Terminate a background task."""
        task, denied = owned_task(task_id, getattr(self, "session", None))
        if denied:
            return denied

        if task.process is None:
            return ToolResult(f"Error: task '{task_id}' is a session/agent task (no process)", error=True)

        try:
            # Kill process tree；保留任务记录供终态/审计，活跃快照按状态过滤。
            self._kill_process_tree(task.process)
            task.process.wait(timeout=5)
            task.status = "killed"
            task.stop_requested = True
            return ToolResult(f"Task {task_id} terminated")

        except subprocess.TimeoutExpired:
            # Force kill
            try:
                self._kill_process_tree(task.process)
            except Exception:
                pass
            task.status = "killed"
            task.stop_requested = True
            return ToolResult(f"Task {task_id} force terminated")

        except Exception as e:
            return ToolResult(f"Error killing task {task_id}: {e}", error=True)

    def _write_stdin_to_task(self, task_id: str | None, text: str) -> ToolResult:
        """Send input to a running background task's stdin."""
        if not task_id:
            return ToolResult("Error: task_id is required", error=True)

        task, denied = owned_task(task_id, getattr(self, "session", None))
        if denied:
            return denied

        # Session 型任务没有 process（审查 P1-22）
        if task.process is None:
            return ToolResult(f"Error: task '{task_id}' is a session/agent task (no process)", error=True)

        # Check if process is still running
        if task.process.poll() is not None:
            task.status = "completed"
            BackgroundTaskManager.remove(task_id)
            return ToolResult(
                f"Error: task '{task_id}' has already completed", error=True
            )

        try:
            # Write to stdin
            task.process.stdin.write(text)
            task.process.stdin.flush()
            return ToolResult(f"Sent input to task {task_id}")
        except Exception as e:
            return ToolResult(f"Error writing to task {task_id}: {e}", error=True)

    def _list_background_tasks(self) -> ToolResult:
        """List all background tasks with their status."""
        session_id = owner_session_id(getattr(self, "session", None))
        tasks = BackgroundTaskManager.list_tasks(session_id=session_id)
        if not tasks:
            return ToolResult("No background tasks")

        lines = ["Background tasks:"]
        for t in tasks:
            kind_label = t.get("kind", "shell")
            status = t["status"]
            if status == "completed" and t.get("exit_code") is not None:
                status += f" (exit {t['exit_code']})"
            lines.append(f"  {t['task_id']}: [{kind_label}][{status}] {t['command']}")
        return ToolResult("\n".join(lines))
