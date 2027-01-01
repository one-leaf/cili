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
from core.tools.shell import (
    _GIT_BASH_PATH,
    _PWSH_PATH,
    _VENV_DIR,
    _VENV_SCRIPTS,
    _resolve_mpl_config_dir,
)
from core.turn.exec_state import is_terminal

logger = logging.getLogger(__name__)

# 后台任务的终结状态：进程任务另有 killed；执行状态词表里 running 不是终态。
_TASK_TERMINAL = {"killed"}


def _is_terminal_task_status(status: str) -> bool:
    """后台任务 status 是否终结（执行词表 + 进程专属的 killed）。"""
    return status in _TASK_TERMINAL or is_terminal(status)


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


# 用 subprocess 跑的任务类型：bash/pwsh 命令（Python 经 bash 执行，同为 shell）。
_PROCESS_KINDS = ("shell",)


@dataclass
class BackgroundTask:
    """A background task (shell subprocess or remote agent runner).

    Supports task kinds:
    - "shell": subprocess.Popen (command execution)
    - "agent": background subagent runner (see agent_background.py)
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
    kind: str = ""  # "agent" | "shell"
    label: str = ""

    # 停止意图：UI 停后台后置位；run_runner 收尾时据此抑制自动恢复
    stop_requested: bool = False
    suppress_auto_resume: bool = False

    # Runner-specific fields
    runner: Any = None  # SessionRunner instance
    result: dict | None = None  # Runner execution result
    exec_id: str | None = None  # Runner execution ID for UI card rendering

    # 完成通知投递目标：shell 任务归创建它的会话（worker/lite 的后台任务通知
    # 必须回到 worker 自己的队列，否则它永远看不到 "completed" 而反复轮询）。
    # 空 = 用 session_id（owner_session_id，master 的根会话）。
    notify_session_id: str = ""
    # 完成时要读取的完整输出文件（工具实例属性在 execute 后会被清空，须启动时留存）
    output_path: str = ""
    # 任务来源工具名（bash / pwsh / python），通知文案用
    tool_name: str = ""
    # 完成通知只发一次（reader 收尾与 register 补偿两条路径可能都触发）
    finished_notified: bool = False
    # 最近输出留痕（reader 线程直接追加，与 output_log 分开避免 read 重复拼接）：
    # 完成通知要带输出末尾，而此时还没有人 read 过，队列里的行无人消费。
    recent_output: list[str] = field(default_factory=list)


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
        if _is_terminal_task_status(task.status):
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
        if _is_terminal_task_status(task.status):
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
    def active_workspace_ids(cls) -> set[str]:
        """存在活跃后台任务的工作区集合。"""
        with cls._lock:
            tasks = list(cls._tasks.values())
        return {task.workspace_uuid for task in tasks
                if task.workspace_uuid and cls.is_active(task)}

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
        return {
            "agents": agents,
            "shells": shells,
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
                    task.status = task.result.get("status") or "completed"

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
    """后台 shell 命令方法族，由 ShellToolBase 等工具类混入。

    依赖宿主 Tool 提供的 self.cwd / self.output_file / self.on_output /
    self._emit_output / self._kill_process_tree（来自 ShellMixin）。
    后台子代理 Runner 方法在 ``core.tools.agent_background.AgentBackgroundMixin``。
    """

    def _dispatch_background_action(
        self, action: str | None, task_id: str | None, text: str | None,
    ) -> ToolResult | None:
        """处理 list/read/kill/write_stdin 四个后台动作；非后台动作返回 None。"""
        if action == "list":
            return self._list_background_tasks()
        if action == "read":
            if not task_id:
                return ToolResult("Error: action='read' requires 'task_id' parameter (e.g. 'bg-1')", error=True)
            return self._read_background_task(task_id)
        if action == "kill":
            if not task_id:
                return ToolResult("Error: action='kill' requires 'task_id' parameter (e.g. 'bg-1')", error=True)
            return self._kill_background_task(task_id)
        if action == "write_stdin":
            if not task_id:
                return ToolResult("Error: action='write_stdin' requires 'task_id' and 'text' parameters", error=True)
            return self._write_stdin_to_task(task_id, text or "")
        return None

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
            "MPLCONFIGDIR": _resolve_mpl_config_dir(self.cwd),
        })
        env["PATH"] = os.pathsep.join([_VENV_DIR, _VENV_SCRIPTS, env.get("PATH", "")])
        return env

    def _finish_background_task(self, task: BackgroundTask | None) -> None:
        """记录 shell 任务的终态并发送完成通知（幂等）。

        reader 线程收尾、kill 主动收尾两处调用；finished_notified 保证只发一次。
        停止意图（stop_requested）先于 kill 成功置位，据此保留 terminated 语义。
        """
        if task is None:
            return
        with BackgroundTaskManager._lock:
            if task.finished_notified:
                return
            task.finished_notified = True
            # 停止意图先于 kill 成功置位（见 _kill_background_task），据此保留
            # terminated 语义；只看 status 会在 reader 抢先 EOF 时误记成 completed。
            killed = task.stop_requested or task.status in ("killed", "stopped")
        if not killed:
            # 等待退出码可能阻塞最多 2s，放在锁外，避免拖住 task list / status
            exit_code = self._background_exit_code(task)
            with BackgroundTaskManager._lock:
                task.status = "completed"
                task.exit_code = exit_code
        self._on_background_task_finished(task)

    @staticmethod
    def _background_exit_code(task: BackgroundTask) -> int | None:
        """stdout EOF 时进程可能尚未回收：短暂等待拿到真实退出码。

        不设等待时 returncode 常为 None，完成通知会显示「exit code None」。
        """
        proc = task.process
        if proc is None:
            return None
        try:
            if proc.poll() is None:
                proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return None
        except Exception:  # noqa: BLE001
            return None
        return proc.returncode

    def _on_background_task_finished(self, task: BackgroundTask) -> None:
        """shell 后台任务结束时通知会话（否则只能 read/sleep 轮询）。

        默认实现：把完成回执投进本会话的 message_bus，master 空闲时由
        SessionRunner 的 on_background_complete 回调恢复循环消费；运行中则
        在下一轮迭代顶部（_drain_session_notifications）看到。接口层（Web）
        覆盖此方法额外广播恢复事件。

        agent 任务不走这里：AgentBackgroundMixin 有自己的完成回调。
        """
        session_id = task.notify_session_id or task.session_id
        if not session_id:
            return
        try:
            from core.agent_mailbox import get_agent_mailbox
            mbus = get_agent_mailbox()
            # worker/lite 自己的队列也要登记为目标（master 创建时已注册自身，
            # 子代理队列只在 spawn 别名里；缺了这里 send 会静默丢弃）。
            mbus.register_session(session_id)
            mbus.send(
                session_id, session_id,
                self._background_completion_text(task),
                message_type="notification",
            )
        except Exception as e:  # noqa: BLE001 —— 通知失败不影响任务状态
            logger.warning(f"[bg] 后台任务完成通知投递失败 {task.task_id}: {e}")
            return
        # 通知已在邮箱里：master 空闲时恢复循环消费（运行中则下一轮迭代自会看到）。
        # 用户主动停止的任务不唤醒会话（通知留在邮箱，下一次用户回合仍能看到）。
        if task.suppress_auto_resume:
            return
        callback = getattr(self, "on_background_complete", None)
        if callback:
            try:
                callback(task.task_id, task.status)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[bg] on_background_complete 回调失败 {task.task_id}: {e}")

    def _background_completion_text(self, task: BackgroundTask) -> str:
        """完成通知正文：状态 + 退出码 + 输出末尾预览 + 完整输出路径。"""
        lines = [f"[后台任务完成] {task.task_id}（{task.tool_name or 'shell'}）"]
        if task.status == "killed" or task.stop_requested:
            lines.append("状态：已终止")
        else:
            lines.append(f"状态：已结束（exit code {task.exit_code}）")
        tail = self._background_output_tail(task)
        if tail:
            lines.append("输出末尾：")
            lines.append(tail)
        if task.output_path:
            lines.append(f"完整输出：{task.output_path}")
        lines.append(
            f"如需查看更多请调用 {task.tool_name or 'bash'} action=\"read\" "
            f"task_id=\"{task.task_id}\"，不要用 sleep 等待。"
        )
        return "\n".join(lines)

    @staticmethod
    def _background_output_tail(task: BackgroundTask, limit: int = 2000) -> str:
        """取输出末尾，优先完整输出文件（只读尾部），退回 recent_output。"""
        text = ""
        if task.output_path:
            try:
                with open(task.output_path, "rb") as f:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    # UTF-8 最多 4 字节/字符；多读一些保证覆盖 limit 个字符
                    read_bytes = min(size, (limit + 64) * 4)
                    f.seek(size - read_bytes)
                    text = f.read().decode("utf-8", errors="replace")
            except OSError:
                text = ""
        if not text and task.recent_output:
            text = "".join(task.recent_output)
        text = text.strip()
        if len(text) > limit:
            text = "…（前文省略）\n" + text[-limit:]
        return text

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
        kind: 任务类型标签（"shell"），仅用于列表展示。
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

        # Determine output file；on_output 必须在工具调用线程捕获（contextvar），
        # reader 线程没有当前调用上下文，不能回头读 self.on_output。
        output_file = self.output_file
        on_output = self.on_output
        # task 在下方构造，reader 线程可能在构造前就收尾（极快命令）。用单元素
        # 持有者 + 就绪事件：reader 一直等到持有者填充后再判断怎么收尾，避免
        # 「reader 早于 register 结束、`if holder` 为空、通知永久丢失」的竞态。
        holder: list[BackgroundTask] = []
        holder_ready = threading.Event()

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
                        if holder:
                            task = holder[0]
                            task.recent_output.append(line)
                            if len(task.recent_output) > 400:
                                del task.recent_output[:200]
                        # Write to output file in real-time
                        if f_out:
                            try:
                                f_out.write(line)
                                f_out.flush()
                            except Exception:
                                pass
                        if on_output:
                            # 文本模式写 Windows 下 \n -> \r\n，按行内换行数补偿字节数
                            written_bytes += len(line.encode("utf-8", "replace")) + line.count("\n")
                            try:
                                on_output(line, written_bytes)
                            except Exception:  # noqa: BLE001 —— 输出回调失败不影响后台任务
                                pass
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"[bg reader] reader loop ended: {e}")
                finally:
                    if f_out:
                        try:
                            f_out.close()
                        except Exception:
                            pass
                    _put_line(None)  # Sentinel: EOF（队列满时允许丢弃）
                    # 等任务注册完成再收尾：否则 task 还没构造，通知会丢失。
                    holder_ready.wait()
                    if holder:
                        self._finish_background_task(holder[0])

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
                # 通知回到创建者自己的队列（worker/lite 不投给 master）
                notify_session_id=getattr(self.session, "session_id", "") or "",
                kind=kind,
                label=command[:100],
                output_path=output_file or "",
                tool_name=self.name,
            )

            holder.append(task)
            BackgroundTaskManager.register(task)
            holder_ready.set()
            # 进程可能在 reader 启动前就已退出（极快命令）；reader 迟早会因 EOF
            # 收尾，这里不重复触发，交给 reader 统一处理。

            return ToolResult(
                f"Background task started.\n"
                f"Task ID: {task_id}\n"
                f"Command: {command}\n\n"
                f"You will be notified automatically when it finishes — do NOT poll "
                f"with sleep or repeated read calls; continue with other work meanwhile.\n"
                f"Use action=\"kill\", task_id=\"{task_id}\" to terminate early. "
                f"Only use action=\"read\" if you need the output before it finishes."
            )

        except Exception as e:
            # 建线程/注册失败时释放 reader 的就绪等待，避免它永久阻塞
            holder_ready.set()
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

        # Still running。附一句「会通知、别再轮询」：模型拿到 still running 时
        # 最容易接着 sleep / read 循环；点明完成会自动投递才能打断这个循环。
        self._append_output_log(task, output_parts)
        output = "".join(output_parts).strip()
        notice = ("It is still running; you will be notified automatically when it finishes "
                  "— do not poll with sleep or repeated read calls.")
        if output:
            return ToolResult(f"[Task {task_id} still running]\n{output}\n\n{notice}")
        else:
            return ToolResult(f"Task {task_id} still running (no new output). {notice}")

    def _kill_background_task(self, task_id: str) -> ToolResult:
        """Terminate a background task."""
        task, denied = owned_task(task_id, getattr(self, "session", None))
        if denied:
            return denied

        if task.process is None:
            return ToolResult(f"Error: task '{task_id}' is a session/agent task (no process)", error=True)

        # 先置「停止意图」（stop_requested）：reader 收到 EOF 后 _finish 据此仍记
        # terminated，而不是误记 completed。status 仍等 kill 成功后才置 killed，
        # 这样 kill 抛异常时任务不会被错误标成已终止。模型主动 kill 也不再唤醒自己。
        task.stop_requested = True
        task.suppress_auto_resume = True
        try:
            # Kill process tree；保留任务记录供终态/审计，活跃快照按状态过滤。
            self._kill_process_tree(task.process)
            task.process.wait(timeout=5)
            task.status = "killed"
            # reader 线程可能仍阻塞在 proc.stdout：主动收尾一次，确保 kill 也发通知。
            self._finish_background_task(task)
            return ToolResult(f"Task {task_id} terminated")

        except subprocess.TimeoutExpired:
            # Force kill
            try:
                self._kill_process_tree(task.process)
            except Exception:
                pass
            task.status = "killed"
            self._finish_background_task(task)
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
