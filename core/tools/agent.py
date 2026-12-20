"""Agent tool - delegate tasks to autonomous sub-agents."""

from __future__ import annotations

import json
import logging
import secrets
import threading

from core.agent_run import root_session_dir
from core.agent_stats import AgentStats
from core.kernel.turn_context import as_turn_context
from core.output_sink import OutputSink
from core.tools.agent_background import AgentBackgroundMixin
from core.tools.background import BackgroundMixin, owner_session_id
from core.tools.base import Tool
from core.tools.result import ToolResult

logger = logging.getLogger(__name__)


class AgentTool(AgentBackgroundMixin, BackgroundMixin, Tool):
    placeholder_output = True
    name = "agent"
    prompt_guidelines = (
        "Delegate context-heavy or long-running work; do not delegate simple reads/edits or work that depends on this conversation.",
        "The sub-agent sees only the task — include every file path, constraint, and expected output format.",
        "A sub-agent that stops at its iteration budget (`timeout`/`wrapup`) returns a handoff `summary` — continue from it (remaining work, narrower scope, split) instead of re-spawning the identical task; identical retries after `timeout` are refused.",
    )
    description = (
        "**Delegate a self-contained task to an autonomous sub-agent (Worker/Lite).**\n"
        "The sub-agent runs its own tool loop and returns a structured result.\n\n"
        "## Actions\n"
        "- \"spawn\" (default): delegate. Params: task (required), plan, subagent_type, run_in_background, label\n"
        "- \"status\": check a background task. Params: agent_id\n"
        "- \"stop\": terminate a background task. Params: agent_id. Cooperative: the sub-agent "
        "finishes its current tool call before exiting, so status may still show running "
        "briefly after stop returns.\n"
        "- \"list\": list background tasks.\n\n"
        "## Rules\n"
        "- Use for multi-step work with many tool calls, or long-running work that should not block the conversation.\n"
        "- Do NOT use for simple reads/edits/commands/search.\n"
        "- The sub-agent does NOT see this conversation or project instructions: put all context, file paths, constraints, and expected output format in `task`.\n"
        "- Delegation: master may delegate to worker/lite; depth-1 may delegate only to `lite`; depth-2+ cannot delegate. Spawn timeout: 1 hour.\n"
        "- Returns: {\"status\": \"completed|wrapup|timeout|error|failed\", \"summary\": \"...\", \"iterations\": N}\n"
        "- A sub-agent stops at its iteration budget with status `wrapup` (wrapup notice answered) or `timeout` (hard stop, a fallback handoff summary is still generated). Its `summary` is the handoff report: continue from it or split the task. Re-spawning the identical task after a `timeout` is refused — change the task (include the summary, narrower scope) or split it."
    )

    def __init__(self, *args, config=None,
                 permission_store=None, permission_rules=None, permission_policy=None,
                 delegation_depth: int = 0, **kwargs):
        super().__init__(
            *args,
            permission_store=permission_store, permission_rules=permission_rules,
            permission_policy=permission_policy,
            **kwargs,
        )
        self.config = config  # 全局配置，构造子 SessionRunner 用（角色模型继承）
        self.delegation_depth = delegation_depth  # 当前 runner 的委派深度（master=0；depth1 仅可委派 lite；depth≥2 禁止）
        self.parent_model_ref = None  # Callable[[], str|None]：父 runner 注入，spawn 时取实时模型引用
        self.stop_check = None  # Set by master SessionRunner after tool creation
        self.on_session_start = None  # Callback(exec_id, task_summary) fired before sub-agent starts
        self.on_session_complete = None  # Callback(exec_id) fired when sub-agent finishes
        self.hook_bus = None  # 委派方的钩子总线（SessionRunner 注入），用于 subagent/* 事件
        self.on_background_complete = None  # Callback(exec_id, status) fired when background session completes (for auto-resume)
        self.current_tool_use_id = ""
        # 同一任务的连续耗尽次数（key: 规范化任务文本）：超限后拒绝原样重派，
        # 防止主代理拿到无信息量的 timeout 结果后无限重试同一任务
        self._task_timeouts: dict[str, int] = {}

    # ── 原样重派护栏 ────────────────────────────────────────────────

    @staticmethod
    def _task_guard_key(task: str) -> str:
        if not isinstance(task, str):
            return ""
        return " ".join(task.split())

    def _record_task_outcome(self, task: str, status: str) -> None:
        key = self._task_guard_key(task)
        if not key:
            return
        # 只有未触发收尾提示的 hard-stop（timeout）计入；wrapup 是正常交接，
        # 固定 task_id 的原样续派（如 chunked-processing 恢复）必须放行
        if status == "timeout":
            self._task_timeouts[key] = self._task_timeouts.get(key, 0) + 1
        else:
            self._task_timeouts.pop(key, None)

    def _task_timeout_block(self, task: str) -> ToolResult | None:
        count = self._task_timeouts.get(self._task_guard_key(task), 0)
        if count <= 0:
            return None
        return ToolResult(
            "Error: the identical task already stopped without finishing "
            f"({count}x timeout). Do NOT re-spawn the exact same task: "
            "use the summary from that result as the handoff, submit only the "
            "remaining work as a changed task (include the summary and narrower "
            "scope), or split the task into smaller pieces.",
            error=True,
        )


    def _publish(self, ev_type: str, **extra) -> None:
        """发布事件到全局事件流（worker 事件）。事件壳带 workspace_uuid/session_id。"""
        try:
            sm = self.session
            if sm is None:
                return
            session_id = getattr(sm, "session_id", "")
            if not session_id:
                return
            from core.event_bus import get_event_bus
            get_event_bus().publish({
                "type": ev_type,
                "workspace_uuid": self.workspace_uuid,
                "session_id": session_id,
                **extra,
            })
        except Exception:
            logger.debug(f"event publish failed: {ev_type}", exc_info=True)

    def _notify_session_start(self, exec_id: str, task_summary: str, background: bool = False) -> None:
        """广播 session_start：保留 on_session_start 回调（master POST SSE）+ 全局事件流。"""
        if self.on_session_start and exec_id:
            try:
                self.on_session_start(exec_id, task_summary)
            except Exception as e:
                logger.warning(f"on_session_start callback error: {e}")
        if exec_id:
            self._publish("session_start", exec_id=exec_id, task_summary=task_summary, background=background)
            # 子代理生命周期钩子（emit）：观察点，不影响委派。
            self._emit_subagent_hook("subagent/start", exec_id=exec_id,
                                     task_summary=task_summary, background=background)

    def _notify_session_complete(self, exec_id: str, status: str = "completed",
                                 stats: AgentStats | None = None) -> None:
        """广播 session_complete：保留 on_session_complete 回调 + 全局事件流。"""
        if exec_id:
            extra = {"stats": stats.to_dict()} if stats is not None else {}
            self._publish("session_complete", exec_id=exec_id, status=status, **extra)
            self._emit_subagent_hook("subagent/end", exec_id=exec_id, status=status)
        if self.on_session_complete:
            try:
                self.on_session_complete(exec_id, status)
            except Exception as e:
                logger.warning(f"on_session_complete callback error: {e}")

    def _emit_subagent_hook(self, hook: str, **payload) -> None:
        """在**委派方**的钩子总线上分发子代理生命周期事件。

        子代理 runner 自己的总线在其创建后才存在、且不持有委派方总线；
        与 ``on_session_start`` / ``on_session_complete`` 一致，挂在委派方
        总线上（由 ``SessionRunner._rebuild_tools`` 注入 ``hook_bus``）。
        """
        bus = getattr(self, "hook_bus", None)
        if bus is None:
            return
        try:
            bus.emit(hook, state=self, **payload)
        except Exception:  # noqa: BLE001 —— 观察点不得影响委派
            logger.exception("[agent] %s 分发失败", hook)

    @staticmethod
    def _result_stats(result: dict | None) -> AgentStats:
        """从 runner 结果读取累计统计；缺失按 0 处理。"""
        return AgentStats.from_dict((result or {}).get("stats"))

    @property
    def parameters(self) -> dict:
        """Dynamic parameters schema."""
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["spawn", "status", "stop", "list"],
                    "description": (
                        "Operation to perform. Defaults to 'spawn' if omitted. "
                        "'spawn': delegate a task (requires 'task'). "
                        "'status': check background sub-agent status (requires 'agent_id', e.g. 'agent-1'). "
                        "'stop': terminate a background sub-agent (requires 'agent_id'). "
                        "'list': list all background tasks."
                    ),
                },
                "task": {
                    "type": "string",
                    "description": (
                        "For action='spawn': clear, self-contained task description. "
                        "Include objective, necessary context, constraints, expected output format. "
                        "The sub-agent has NO access to your conversation history or project rules."
                    ),
                },
                "agent_id": {
                    "type": "string",
                    "description": (
                        "Background sub-agent id (e.g. 'agent-1'), required for "
                        "action='status'/'stop'."
                    ),
                },
                "plan": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Execution plan: ordered list of concrete steps (action='spawn' only). "
                        "Each step should be actionable and self-explanatory. "
                        "Include file paths, expected outputs, or verification criteria where relevant."
                    ),
                },
                "subagent_type": {
                    "type": "string",
                    "enum": ["worker", "lite"],
                    "description": (
                        "Sub-agent role (action='spawn' only): 'worker' (default, full tool set + check phase) "
                        "or 'lite' (minimal read/write/edit/bash/message_bus/clock; "
                        "NO MCP tools, tool_search, skill or memory; no check phase). "
                        "Use 'worker' when the task needs MCP or deferred tools. "
                        "If you are already a sub-agent (delegation depth 1), only 'lite' is allowed."
                    ),
                },
                "run_in_background": {
                    "type": "boolean",
                    "description": (
                        "action='spawn' only. If true, run the sub-agent in background and return immediately "
                        "with a task_id. You will receive an automatic notification when it "
                        "completes — no polling needed."
                    ),
                },
                "label": {
                    "type": "string",
                    "description": "Short display label for this sub-agent (max 64 chars). Shown in UI instead of task summary.",
                },
            },
            "required": [],  # All parameters are optional; execute() validates
        }

    def _inherit_parent_model_ref(self, subagent_type: str) -> str | None:
        """子代理应继承的父模型引用；None = 用角色默认模型。

        跟随语义与 ``Config.role_refs`` 一致：角色未在 setting.json 显式配置
        模型时才继承父 runner 的当前引用（含输入框切换的会话级覆盖）；
        显式配置的角色模型优先，不被会话级切换覆盖。
        """
        provider = getattr(self, "parent_model_ref", None)
        parent_ref = provider() if callable(provider) else None
        if not parent_ref or self.config.explicit_role_model(subagent_type):
            return None
        return str(parent_ref)

    def _make_sink(self, exec_id: str) -> OutputSink:
        return OutputSink(
            on_text=lambda content, _id=exec_id: self._publish("text", exec_id=_id, content=content),
            on_thinking=lambda content, _id=exec_id: self._publish("thinking", exec_id=_id, content=content),
            on_tool_call=lambda tool, input_data, tool_use_id, _id=exec_id: self._publish(
                "tool_use", exec_id=_id, tool=tool, input=input_data, tool_use_id=tool_use_id),
            on_tool_result=lambda tool, content, is_error, tool_use_id, _id=exec_id: self._publish(
                "tool_result", exec_id=_id, tool=tool, content=content, is_error=is_error,
                tool_use_id=tool_use_id),
            on_tool_output=lambda tool, content, offset, tool_use_id, _id=exec_id: self._publish(
                "tool_output", exec_id=_id, tool=tool, content=content, offset=offset,
                tool_use_id=tool_use_id),
        )

    def execute(
        self,
        action: str | None = None,
        task: str | None = None,
        plan: list[str] | None = None,
        subagent_type: str = "worker",
        run_in_background: bool | None = None,
        label: str | None = None,
        exec_id: str | None = None,
        agent_id: str | None = None,
    ) -> ToolResult:
        """Execute the agent tool - delegate a task or manage background sub-agents.

        Dispatch logic:
        - action='status': read background sub-agent status (agent_id)
        - action='stop': stop background sub-agent (agent_id)
        - action='list': list all background tasks
        - action='spawn' (or omitted): start a new sub-agent (default)
        """
        effective_action = action or "spawn"
        if effective_action not in ("spawn", "status", "stop", "list"):
            return ToolResult(
                f"Error: invalid action '{effective_action}' "
                "(expected 'spawn', 'status', 'stop', or 'list')",
                error=True,
            )

        # Handle status / stop / list operations
        if effective_action == "list":
            return self._list_background_tasks()
        if effective_action == "status":
            if not agent_id:
                return ToolResult(
                    "Error: action='status' requires 'agent_id' (e.g. 'agent-1')",
                    error=True,
                )
            from core.tools.background import BackgroundTaskManager
            bg_task = BackgroundTaskManager.get(agent_id)
            if bg_task and bg_task.kind == "agent":
                return self._read_background_runner(agent_id)
            else:
                return self._read_background_task(agent_id)
        if effective_action == "stop":
            if not agent_id:
                return ToolResult(
                    "Error: action='stop' requires 'agent_id' (e.g. 'agent-1')",
                    error=True,
                )
            from core.tools.background import BackgroundTaskManager
            bg_task = BackgroundTaskManager.get(agent_id)
            if bg_task and bg_task.kind == "agent":
                return self._kill_background_runner(agent_id)
            else:
                return self._kill_background_task(agent_id)

        # Regular sub-agent execution
        if not task or not task.strip():
            return ToolResult("Error: 'task' is required and cannot be empty", error=True)

        if subagent_type not in ("worker", "lite"):
            return ToolResult(
                f"Error: invalid subagent_type '{subagent_type}' (expected 'worker' or 'lite')",
                error=True,
            )

        # Delegation depth limit:
        #   depth 0 (master): may delegate to worker or lite.
        #   depth 1 (sub-agent): may delegate only to lite (lighter, budget-bounded).
        #   depth >= 2: cannot delegate further — complete the task directly.
        if self.delegation_depth >= 2:
            return ToolResult(
                "Error: delegation depth limit reached (max 2 levels). "
                "An agent two levels below master must complete the task directly "
                "without delegating to another runner.",
                error=True,
            )
        if self.delegation_depth == 1 and subagent_type != "lite":
            return ToolResult(
                "Error: a sub-agent (delegation depth 1) may only delegate to a "
                "'lite' agent, not to another worker. Complete the task directly, "
                "or delegate with subagent_type='lite'.",
                error=True,
            )

        # 原样重派护栏：同一任务上次迭代耗尽（timeout）后拒绝再次 spawning，
        # 避免主代理拿到无信息量的结果后无限重试；任务文本有变化即放行。
        timeout_block = self._task_timeout_block(task)
        if timeout_block is not None:
            return timeout_block

        # Deferred import to avoid circular dependency
        from core.session.session_runner import SessionRunner

        # Generate exec_id upfront so we can notify the UI immediately
        # SessionIdentity（worker/lite 的 session 引用）无 agent_logs，
        # 深度限制放开委派时避免 AttributeError，回退生成随机 exec_id（T28）
        if not exec_id:
            exec_id = ""
            if self.session:
                gen = getattr(getattr(self.session, "agent_logs", None), "_generate_exec_id", None)
                if callable(gen):
                    exec_id = gen()
                else:
                    exec_id = f"sub-{secrets.token_hex(4)}"

        root_dir = root_session_dir(self.workspace_uuid, self.session)
        if root_dir is None:
            return ToolResult("Error: no root session directory for agent run", error=True)
        root_sid = owner_session_id(self.session)
        owner_task_id = getattr(self, "current_tool_use_id", "") or None

        # Fire callback + 全局事件流广播（before blocking on runner.run()）
        task_summary = task[:100]
        self._notify_session_start(exec_id, task_summary, background=bool(run_in_background))

        # Create exec directory for sub-agent logs and tool output files
        exec_dir = root_dir / exec_id
        exec_dir.mkdir(parents=True, exist_ok=True)

        # Create the sub-agent (统一 SessionRunner，autonomous 模式，角色由 subagent_type 决定)
        runner = SessionRunner(
            config=self.config,
            role=subagent_type,
            task=task,
            plan=plan,
            workspace_uuid=self.workspace_uuid,
            cwd=self.cwd,
            stop_check=self.stop_check,
            session_dir=exec_dir,
            exec_id=exec_id,
            permission_store=self.permission_store,
            permission_rules=self.permission_rules,
            delegation_depth=self.delegation_depth + 1,
            # master session id 逐级透传：LLM 后端会话头按它聚合（含子代理）
            master_session_id=root_sid,
            parent_model_ref=self._inherit_parent_model_ref(subagent_type),
        )

        # 新格式：exec 目录就是一套会话（messages.jsonl + commits + meta.json）。
        # run.json / epochs 不再生成；owner / relation 直接写 exec metadata。
        exec_session = getattr(runner, "session", None)
        exec_meta = getattr(exec_session, "metadata", None)
        if isinstance(exec_meta, dict):
            exec_meta.update({
                "relation": "delegate",
                "source_exec_id": "",
                "owner_task_id": owner_task_id or "",
                "max_epochs": 1,
            })
            exec_session.mark_dirty()
            exec_session.save()

        # 全局事件流：worker 逐 token 消息与工具增量 → 事件总线（实时推送，去前端轮询）。
        # 通过 OutputSink 绑定，run() 前赋值即可，无需改 runner 循环。
        sink = self._make_sink(exec_id)
        runner.sink = sink
        runner.default_sink = sink
        # 进度事件发布回调（_save_progress 调用时广播 iterations/message_count/tool_call_count）
        as_turn_context(runner).event_publisher = lambda ev_type, **kw: self._publish(ev_type, **kw)

        # 注册子 runner 到 AgentMailbox（支持 runner 级消息传递）
        # exec_id 作为主地址，label 作为可选别名
        sub_runner_session_id = exec_id  # autonomous 模式 session_id = exec_id
        try:
            from core.agent_mailbox import register_agent_alias
            register_agent_alias(exec_id, sub_runner_session_id)
            if label and label != exec_id:
                register_agent_alias(label, sub_runner_session_id)
        except Exception as e:
            logger.warning(f"Failed to register sub-runner with AgentMailbox: {e}")

        # Background mode
        if run_in_background:
            return self._start_background_runner(
                runner=runner,
                session=self.session,
                exec_id=exec_id,
                task_summary=task_summary,
            )

        # Synchronous mode: start Agent in background thread, wait for result.
        # The runner loop continues without exiting — no external resume needed.
        entry = {"exec_id": exec_id, "thread": None, "event": threading.Event(), "result": None}

        def run_session():
            try:
                entry["result"] = runner.run()
                # 用量不在这里转发：每个 runner 把自己的累计用量写进 exec 日志
                # metadata.usage，会话总量由读取端聚合（core.session.session.
                # usage_total_for_session_dir），工具层不接触会话状态。

            except Exception as e:
                logger.error(f"Agent tool error: {e}")
                entry["result"] = {"status": "error", "summary": str(e), "stats": {}}
            finally:
                runner.close()
                try:
                    from core.browser.browser_service import release_browser_session
                    release_browser_session(
                        getattr(runner, "_session_id", "")
                        or getattr(runner, "current_session_id", ""))
                except Exception:
                    pass
                # 注销子代理的 AgentMailbox 注册（exec_id + 所有别名如 label）
                try:
                    # 终态后关闭消息队列：否则按 exec_id 的 send 会假成功，
                    # 消息投进无人消费的队列（send_to_agent 已会报未注册，
                    # 但 send 只检查队列存在）。
                    from core.agent_mailbox import unregister_session_agents
                    unregister_session_agents(exec_id)
                except Exception as e:
                    logger.warning(f"Failed to unregister sub-runner from AgentMailbox: {e}")
                # Persist main session after sub-runner writes.
                # worker/lite 的 SessionIdentity 无 save()：此处若抛异常，
                # 下方 event.set() 永不执行，委派方会永久阻塞在 event.wait(3600)。
                try:
                    if self.session and hasattr(self.session, "save"):
                        self.session.save()
                except Exception as e:
                    logger.warning(f"Failed to save session after sub-runner: {e}")
                # Signal completion（必须无条件执行）
                entry["event"].set()
                status = self._terminal_status(entry.get("result") or {})
                self._notify_session_complete(
                    exec_id, status=status,
                    stats=self._result_stats(entry.get("result")),
                )

        thread = threading.Thread(target=run_session, daemon=True)
        thread.start()

        # Wait for Agent to complete (synchronous mode)
        if not entry["event"].wait(timeout=3600):
            # 超时：终止孤儿线程，避免后台继续消耗 token。
            # runner.stop() 置停止标记，主循环下一轮即退出；给清理留宽限期。
            logger.warning(f"[AgentTool] 委派执行超时，停止子 runner {exec_id}")
            runner.stop()
            entry["event"].wait(timeout=10)
        result = entry.get("result") or {
            "status": "timeout",
            "summary": "Agent 执行超时",
            "stats": runner.stats(getattr(runner, "_turn_iterations", 0)).to_dict(),
        }
        self._record_task_outcome(task, self._terminal_status(result))

        result_json = json.dumps(result, ensure_ascii=False, indent=2)
        meta = {"exec_id": exec_id,
                "stats": self._result_stats(result).to_dict(), "background": False}
        meta["status"] = self._terminal_status(result)
        meta["phase"] = "done"
        if label:
            meta["label"] = label[:64]
        return ToolResult(result_json, meta=meta)

    @staticmethod
    def _terminal_status(result: dict) -> str:
        """执行结果 → 终态。

        续任机制已移除，结果里的 status 就是落盘的 ExecStatus 取值
        （``wrapup`` 表示 90% 收尾交付，``timeout`` 表示 hard-stop）。
        """
        return (result or {}).get("status", "completed")

