"""工作流编排器：业务无关的监督者 + worker/lite 步骤执行器。

设计见 workspace/default/workflow-design-2026-11-19.md。

- 编辑与运行共用工作流唯一对话（面板会话）；运行前插入一条 user 消息，
  监督者输出与步骤卡片都写进这个会话。
- 监督者使用 ``workflow`` 角色（与 master 同级，但没有业务工具）。
- 监督者只看到步骤序号与名称，调用 ``workflow_agent(step=N)``。
- 工具从步骤定义解析执行器、输入产物路径和输出契约，启动一个
  worker/lite 会话执行该步骤；步骤之间不做 fork，依赖只通过文件读取。
- 执行器写 ``workflows/{name}-{id}/steps/{i}/result.md``；
  运行结束时在同一主目录写 ``summary.md``（唯一用户可见结果）。
  没有 run_id / 运行历史：每次运行复用主目录，会话本身就是记录。
"""

from __future__ import annotations

import logging
import re
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.approval.approval_cards import apply_answer, classify_pending
from core.channel_delivery import build_channel_sink, has_channel_deliverer
from core.channels import session_marker
from core.config import load_config
from core.event_bus import get_event_bus
from core.fs_utils import keyed_lock
from core.inbox import MAX_SYSTEM_BODY_CHARS, get_inbox_store
from core.kernel.turn_context import as_turn_context
from core.media.text_extract import message_text
from core.output_sink import OutputSink
from core.session.session import SessionStore
from core.session.session_registry import new_runner, registry, session_key
from core.time_utils import now_str
from core.tools.result import ToolResult
from core.tools.workflow_agent import WorkflowAgentTool
from core.workflows import store
from core.workflows.model import (
    SECRET_MASK,
    StepState,
    Workflow,
    WorkflowState,
    WorkflowStep,
    format_input_value,
    input_fields,
    merge_run_inputs,
)
from core.workflows.sessions import (
    ensure_panel_session,
    workflow_metadata,
)
from core.ws.workspaces import get_workspace_cwd as workspace_cwd
from core.ws.workspaces import get_workspace_meta
from core.ws.workspaces import (
    get_workspace_sessions_dir as workspace_sessions_dir,
)

if TYPE_CHECKING:  # 仅类型标注：构造经 session_registry.new_runner 工厂
    from core.session.session_runner import SessionRunner

logger = logging.getLogger(__name__)

STEP_TIMEOUT_SECONDS = 3600
_SUMMARY_MAX = 20000
# 工作流对话被正在进行中的用户回合占用时，等它结束再开始写（期间可 /stop）
CONVERSATION_WAIT_SECONDS = 600

_BLOCKED_RE = re.compile(r"状态\s*[:：]\s*受阻\s*[:：]\s*(.+)")
_DONE_RE = re.compile(r"状态\s*[:：]\s*完成")


class WorkflowRunner:
    """一次工作流运行：监督者驱动 + worker/lite 执行步骤。"""

    def __init__(self, workspace_uuid: str, workflow: Workflow, state: WorkflowState,
                 run_inputs: dict[str, str] | None = None,
                 origin_session_id: str = ""):
        self.workspace_uuid = workspace_uuid
        self.workflow = workflow
        self.state = state
        self._run_inputs = dict(run_inputs or {})
        self._origin_session_id = origin_session_id
        self._stop = threading.Event()
        self.thread: threading.Thread | None = None
        self._supervisor: SessionRunner | None = None
        self._current_step_runner: SessionRunner | None = None
        self._step_timed_out = False
        self._conversation_session_id = ""
        self._conversation_key = ""
        self._expected_index = -1
        self._executing = False
        self._final_summary_text = ""
        self._inbox_notified = False
        self._terminal_published = False

    @property
    def key(self) -> str:
        return f"{self.workspace_uuid}:{self.workflow.id}"

    def _publish_workflow_changed(self, action: str) -> None:
        """运行状态/产物落盘后广播变更，前端据此刷新（不依赖回合结束推断）。"""
        get_event_bus().publish({
            "type": "workflow_changed",
            "workspace_uuid": self.workspace_uuid,
            "workflow_id": self.workflow.id,
            "action": action,
        })

    def _publish_files_changed(self, session_id: str = "") -> None:
        get_event_bus().publish({
            "type": "files_changed",
            "workspace_uuid": self.workspace_uuid,
            "session_id": session_id,
            "tool": "workflow",
        })

    def is_running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def request_stop(self) -> None:
        self._stop.set()
        for runner in (self._current_step_runner, self._supervisor):
            if runner is not None:
                try:
                    runner.stop()
                except Exception:  # noqa: BLE001
                    pass

    def start(self) -> bool:
        if self.is_running():
            return False
        self._stop.clear()
        self.thread = threading.Thread(target=self._run, name=f"workflow-{self.key}", daemon=True)
        self.thread.start()
        return True

    # ── 工作流对话（编辑 + 运行共用） ─────────────────────────

    def _ensure_conversation(self) -> SessionStore:
        session = ensure_panel_session(self.workspace_uuid, self.workflow, self.state)
        self._conversation_session_id = session.session_id
        self._conversation_key = session_key(self.workspace_uuid, session.session_id)
        return session

    def _acquire_conversation(self) -> bool:
        """等对话空闲（用户回合结束）再认领执行权，整轮运行期间持有。"""
        key = self._conversation_key
        if not key:
            return False
        deadline = time.monotonic() + CONVERSATION_WAIT_SECONDS
        while not self._stop.is_set():
            if registry.claim(key):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(1)
        return False

    def _announce(self, session: SessionStore, text: str) -> None:
        """运行开始：往对话里插一条 user 消息，并通知前端重拉会话。"""
        session.add_message("user", text, meta={"workflow_run": {
            "workflow_id": self.workflow.id}})
        session.save()
        get_event_bus().publish({
            "type": "workflow_run_announcement",
            "workspace_uuid": self.workspace_uuid,
            "session_id": session.session_id,
        })

    def _run_announcement_text(self) -> str:
        lines = [f"▶ 运行工作流「{self.workflow.name}」"]
        for field in input_fields(self.workflow.inputs):
            value = self._run_inputs.get(field["key"])
            if value is None or value == "" or value == []:
                continue
            lines.append(f"- {field['label']}：{format_input_value(value)}")
        return "\n".join(lines)

    def _step_announcement_text(self, index: int, step_def: WorkflowStep) -> str:
        return f"▶ 重跑第 {index + 1} 步「{step_def.name}」"

    def _effective_run_inputs(self) -> dict[str, Any]:
        """执行期运行参数：可见值 + runtime secrets.json 中的真实敏感值。

        secrets 缺失时：旧数据（state.run_inputs 仍是明文）兜底使用明文；
        仍拿不到真实值的密码字段直接不注入——不能把掩码 ``***`` 当成密码。
        """
        if not self._run_inputs:
            return {}
        try:
            secrets_map = store.load_secrets(self.workspace_uuid, self.workflow.id)
        except Exception:  # noqa: BLE001 —— 读不到 secrets 按无敏感值处理
            logger.warning("[workflow] 读取 secrets 失败: %s", self.workflow.id, exc_info=True)
            secrets_map = {}
        merged = merge_run_inputs(self.workflow, self._run_inputs, secrets_map)
        state_inputs = self.state.run_inputs or {}
        for spec in input_fields(self.workflow.inputs):
            key = spec["key"]
            if spec.get("kind") != "password" or key not in merged:
                continue
            if merged[key] != SECRET_MASK:
                continue  # secrets.json 里有真实值
            legacy = state_inputs.get(key)
            if isinstance(legacy, str) and legacy and legacy != SECRET_MASK:
                merged[key] = legacy
                continue
            logger.warning(
                "[workflow] 敏感输入缺失（secrets.json 丢失），未注入步骤：%s/%s",
                self.workflow.id, key)
            merged.pop(key, None)
        return merged

    # ── 主流程 ─────────────────────────────────────────────

    def start_step(self, index: int) -> bool:
        """只重跑第 index 步：复用上次运行的目录、参数与上游产物。"""
        if self.is_running():
            return False
        self._stop.clear()
        # 同步置为 running（线程启动前落盘），前端刷新列表能立刻看到运行中
        prev_status = self.state.status
        self.state.status = "running"
        self.state.finished_at = ""
        self._save_state()
        self.thread = threading.Thread(target=self._run_single_step, args=(index, prev_status),
                                       name=f"workflow-step-{self.key}", daemon=True)
        self.thread.start()
        return True

    def _run_single_step(self, index: int, prev_status: str) -> None:
        try:
            self._run_step_impl(index, prev_status)
        except Exception as exc:  # noqa: BLE001 —— 重跑异常统一落成步骤失败
            logger.exception("[workflow] 步骤重跑异常: %s", exc)
            step_def = self.workflow.steps[index]
            step_state = self.state.items.get(step_def.id) or StepState()
            self.state.items[step_def.id] = step_state
            step_state.status = "failed"
            step_state.error = f"重跑异常：{exc}"
            step_state.finished_at = now_str()
            self.state.status = "failed"
            self.state.finished_at = now_str()
        finally:
            self._publish_terminal()
            self._cleanup()
            _unregister_runner(self.key, self)
            # 单步重跑也是这次运行的终态：发 run_finished，前端据此唤醒排队消息。
            self._publish_workflow_changed("run_finished")
            self._publish_files_changed(self.state.panel_session_id)

    def _run_step_impl(self, index: int, prev_status: str) -> None:
        workflow, state = self.workflow, self.state
        step_def = workflow.steps[index]
        self._prepare_results_dir()
        state.status = "running"
        state.current_index = index
        self._expected_index = index
        state.items.pop(step_def.id, None)  # 允许重跑：清掉旧状态
        self._save_state()

        # 重跑也写进工作流唯一对话；等对话空闲再认领，避免与用户回合交错。
        self._ensure_conversation()
        if not self._acquire_conversation():
            if self._stop.is_set():
                state.status = "stopped"
                state.finished_at = now_str()
                return
            raise RuntimeError("工作流对话长时间被占用，无法开始")
        # 认领前读到的可能是触发回合开始前的快照：认领后重载，避免 save() 覆盖掉
        # 该回合刚写入的消息（jsonl 在，index 却不含它们）。
        conversation = self._ensure_conversation()
        self._announce(conversation, self._step_announcement_text(index, step_def))
        self._save_state()
        self._supervisor = self._make_supervisor(conversation)
        if self._supervisor is None:
            raise RuntimeError("工作流对话 runner 创建失败")

        self._supervisor.run(user_input=self._build_supervisor_prompt(index, step_def))
        state_step = state.items.get(step_def.id)
        if state_step is None or state_step.status in ("pending", "running"):
            state_step = state_step or StepState()
            state.items[step_def.id] = state_step
            state_step.status = "failed"
            state_step.error = "监督者未调用 workflow_agent 执行该步骤"
            state_step.finished_at = now_str()

        self._settle_status(prev_status)
        state.finished_at = now_str()
        self._publish_terminal()

    def _settle_status(self, prev_status: str) -> None:
        """单步重跑后的整体状态：该步失败→failed；全部完成→completed；否则沿用旧状态。"""
        state = self.state
        statuses = []
        for step_def in self.workflow.steps:
            item = state.items.get(step_def.id)
            statuses.append(item.status if item is not None else "pending")
        if "failed" in statuses:
            state.status = "failed"
        elif all(s == "done" for s in statuses):
            state.status = "completed"
        elif self._stop.is_set():
            state.status = "stopped"
        elif prev_status and prev_status != "running":
            state.status = prev_status
        else:
            state.status = "interrupted"

    def _run(self) -> None:
        try:
            self._loop()
        except Exception as exc:  # noqa: BLE001 —— 编排异常统一落成工作流失败
            logger.exception("[workflow] 工作流异常: %s", exc)
            self.state.status = "failed"
            self.state.finished_at = now_str()
            self._publish_terminal()
        finally:
            self._save_state()
            self._notify_inbox_terminal()
            self._cleanup()
            _unregister_runner(self.key, self)
            self._publish_workflow_changed("run_finished")
            self._publish_files_changed()

    def _loop(self) -> None:
        workflow, state = self.workflow, self.state
        state.reset_run()
        state.run_inputs = dict(self._run_inputs)
        state.origin_session_id = self._origin_session_id or state.panel_session_id
        self._prepare_results_dir(reset=True)
        self._save_state()

        try:
            self._ensure_conversation()
        except Exception:  # noqa: BLE001
            state.status = "failed"
            state.finished_at = now_str()
            self._publish_terminal()
            return
        if not self._acquire_conversation():
            stopped = self._stop.is_set()
            state.status = "stopped" if stopped else "failed"
            state.finished_at = now_str()
            self._publish_terminal()
            return
        # 认领后重载会话：触发回合（如果同会话）刚写完的消息必须进入快照。
        conversation = self._ensure_conversation()
        self._announce(conversation, self._run_announcement_text())
        self._save_state()

        self._supervisor = self._make_supervisor(conversation)
        if self._supervisor is None:
            state.status = "failed"
            state.finished_at = now_str()
            self._publish_terminal()
            return

        for index, step_def in enumerate(workflow.steps):
            if self._stop.is_set():
                state.status = "stopped"
                break
            state.current_index = index
            self._expected_index = index
            self._save_state()
            prompt = self._build_supervisor_prompt(index, step_def)
            try:
                self._supervisor.run(user_input=prompt)
            except Exception as exc:  # noqa: BLE001
                logger.exception("[workflow] 监督者回合异常: %s", exc)
                state_step = state.items.get(step_def.id) or StepState()
                state.items[step_def.id] = state_step
                state_step.status = "failed"
                state_step.error = f"监督者回合异常：{exc}"
                state.status = "failed"
                self._save_state()
                break

            state_step = state.items.get(step_def.id)
            if state_step is None or state_step.status == "pending":
                state_step = state_step or StepState()
                state.items[step_def.id] = state_step
                state_step.status = "failed"
                state_step.error = "监督者未调用 workflow_agent 执行该步骤"
                self._save_state()
                state.status = "failed"
                break
            if state_step.status == "failed":
                state.status = "failed"
                break
            if state_step.status == "stopped":
                state.status = "stopped"
                break

        if state.status == "running":
            state.status = "completed"
            self._run_final_summary()
        state.finished_at = now_str()
        self._append_terminal_notice()
        self._publish_terminal()

    def _append_terminal_notice(self) -> None:
        """失败/停止时在工作流对话补一条可见说明，避免界面「直接结束」。"""
        if self.state.status == "completed" or self._supervisor is None:
            return
        reason = self._summary_text()
        for index, step_def in enumerate(self.workflow.steps):
            state_step = self.state.items.get(step_def.id)
            if state_step is not None and state_step.status == "failed":
                reason = (f"第 {index + 1} 步「{step_def.name}」失败："
                          f"{state_step.error or '未知错误'}")
                break
        try:
            messages = self._supervisor.session.messages
            if messages and messages[-1].get("role") == "assistant":
                return
            self._supervisor.session.add_message(
                "assistant", f"[工作流终止] {reason}",
                meta={"workflow_terminal": True})
            self._supervisor.session.save()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[workflow] 写终止说明失败: %s", exc)

    def _run_final_summary(self) -> None:
        """让监督者只根据运行清单做结构化总结。"""
        supervisor = self._supervisor
        if supervisor is None:
            return
        self._expected_index = -1
        start = len(supervisor.session.messages)
        prompt = (
            f"全部 {len(self.workflow.steps)} 个步骤已结束。\n\n"
            "## 运行清单\n"
            f"{self._manifest_text()}\n\n"
            "请只根据清单用简洁中文汇总：完成/失败/停止的步骤、整体是否一致、"
            "各步骤产物路径。不要读取业务产物正文，不要调用 workflow_agent。"
        )
        try:
            supervisor.run(user_input=prompt)
            text = self._extract_final_text(supervisor, start).strip()
            if text:
                self._final_summary_text = text[:_SUMMARY_MAX]
        except Exception as exc:  # noqa: BLE001
            logger.warning("[workflow] 最终总结回合失败: %s", exc)

    # ── 监督者会话（工作流对话）───────────────────────────────

    def _publish_parent(self, ev_type: str, exec_id: str, **extra: Any) -> None:
        """把执行器事件以工作流对话 + exec_id 发布，供对话里的步骤卡渲染。"""
        parent = self._conversation_session_id or self.state.panel_session_id
        if not parent or not exec_id:
            return
        try:
            get_event_bus().publish({
                "type": ev_type,
                "workspace_uuid": self.workspace_uuid,
                "session_id": parent,
                "exec_id": exec_id,
                **extra,
            })
        except Exception:  # noqa: BLE001
            logger.debug("[workflow] 发布步骤事件失败: %s", ev_type, exc_info=True)

    def _make_supervisor(self, conversation) -> SessionRunner | None:
        try:
            config = load_config()
            runner = new_runner(
                config=config, role="workflow", cwd=workspace_cwd(self.workspace_uuid),
                workspace_uuid=self.workspace_uuid, initial_session=conversation,
            )
            tool = WorkflowAgentTool(
                cwd=workspace_cwd(self.workspace_uuid),
                workspace_uuid=self.workspace_uuid,
                session=conversation,
                executor=self._tool_execute,
            )
            runner.tools.append(tool)
            as_turn_context(runner).apply_tool_visibility()
            from core.default_sink import bind_default_sink
            bind_default_sink(runner, self.workspace_uuid, conversation.session_id)
            # 直接替换（而不是先 remove）：remove 会释放认领，给并发回合留下窗口。
            key = session_key(self.workspace_uuid, conversation.session_id)
            previous = registry.get(key)
            registry.register_hosted(
                self.workspace_uuid, conversation.session_id, runner, claim=True)
            if previous is not None and previous is not runner:
                try:
                    previous.close()
                except Exception:  # noqa: BLE001
                    pass
            return runner
        except Exception as exc:  # noqa: BLE001
            logger.exception("[workflow] 创建工作流对话 runner 失败: %s", exc)
            return None

    # ── workflow_agent 工具执行 ─────────────────────────────────

    def _tool_execute(self, step: Any) -> ToolResult:
        if self._executing:
            return ToolResult("Error: 已有步骤正在执行", error=True)
        try:
            index = self._resolve_step(step)
        except ValueError as exc:
            return ToolResult(f"Error: {exc}", error=True)
        if index != self._expected_index:
            expected = self._expected_index
            if 0 <= expected < len(self.workflow.steps):
                return ToolResult(
                    f"Error: 当前应先执行第 {expected + 1} 步"
                    f"「{self.workflow.steps[expected].name}」", error=True)
            return ToolResult("Error: 当前没有待执行的步骤", error=True)
        step_def = self.workflow.steps[index]
        existing = self.state.items.get(step_def.id)
        if existing is not None and existing.status not in ("", "pending"):
            return ToolResult(
                f"Error: 第 {index + 1} 步已执行（状态：{existing.status}）",
                error=True)
        return self._execute_step(index)

    def _resolve_step(self, value: Any) -> int:
        from core.workflows.model import resolve_step_index

        return resolve_step_index(self.workflow, value)

    def _execute_step(self, index: int) -> ToolResult:
        self._executing = True
        step_def = self.workflow.steps[index]
        state_step = StepState(status="running", started_at=now_str(),
                               executor=step_def.executor)
        self.state.items[step_def.id] = state_step
        self._step_timed_out = False
        self._save_state()

        try:
            step_dir = (self._results_root()
                        / "steps" / str(index + 1))
            step_dir.mkdir(parents=True, exist_ok=True)
            state_step.attempt = self._archive_step_result(step_dir)
            self._save_state()
            session = self._create_step_session(step_def, index)
        except Exception as exc:  # noqa: BLE001
            self._executing = False
            state_step.status = "failed"
            state_step.error = f"创建步骤会话失败：{exc}"
            state_step.finished_at = now_str()
            self._save_state()
            return ToolResult(
                f"第 {index + 1} 步「{step_def.name}」失败：创建步骤会话失败",
                error=True)
        state_step.session_id = session.session_id
        self._save_state()
        task_summary = f"第 {index + 1} 步：{step_def.name}"
        self._publish_parent("session_start", session.session_id,
                             task_summary=task_summary, background=False,
                             workflow_step=True, step_index=index + 1,
                             step_name=step_def.name, executor=step_def.executor)
        runner = None
        timer = None
        text = ""
        error = ""
        try:
            config = load_config()
            runner = new_runner(
                config=config,
                role=step_def.executor,
                cwd=workspace_cwd(self.workspace_uuid),
                workspace_uuid=self.workspace_uuid,
                initial_session=session,
                run_mode="interactive",
                master_session_id=self._conversation_session_id or self.state.panel_session_id,
            )
            self._current_step_runner = runner
            as_turn_context(runner).event_publisher = lambda ev_type, **kw: self._on_step_event(
                step_def.id, ev_type, **kw)
            from core.default_sink import bind_default_sink
            bind_default_sink(runner, self.workspace_uuid, session.session_id)
            try:
                registry.remove(session_key(self.workspace_uuid, session.session_id))
            except Exception:  # noqa: BLE001
                pass
            registry.register_hosted(
                self.workspace_uuid, session.session_id, runner, claim=True)

            timer = threading.Timer(STEP_TIMEOUT_SECONDS, self._timeout_step, args=(runner,))
            timer.daemon = True
            timer.start()
            start = len(session.messages)
            step_base_sink = runner.default_sink

            def _both(name, *args):
                getattr(step_base_sink, name)(*args)

            def _pub_text(text):
                _both("on_text", text)
                self._publish_parent("text", session.session_id, content=text)

            def _pub_thinking(text):
                _both("on_thinking", text)
                self._publish_parent("thinking", session.session_id, content=text)

            def _pub_tool_call(tool, data, tool_use_id):
                _both("on_tool_call", tool, data, tool_use_id)
                self._publish_parent("tool_use", session.session_id,
                                     tool=tool, input=data, tool_use_id=tool_use_id)

            def _pub_tool_result(tool, content, is_error, tool_use_id):
                _both("on_tool_result", tool, content, is_error, tool_use_id)
                self._publish_parent("tool_result", session.session_id,
                                     tool=tool, content=content,
                                     is_error=is_error, tool_use_id=tool_use_id)

            def _pub_tool_output(tool, content, offset, tool_use_id):
                if step_base_sink.on_tool_output:
                    step_base_sink.on_tool_output(tool, content, offset, tool_use_id)
                self._publish_parent("tool_output", session.session_id,
                                     tool=tool, content=content,
                                     offset=offset, tool_use_id=tool_use_id)

            step_sink = OutputSink(
                on_text=_pub_text,
                on_thinking=_pub_thinking,
                on_tool_call=_pub_tool_call,
                on_tool_result=_pub_tool_result,
                on_tool_output=_pub_tool_output,
                on_turn_complete=step_base_sink.on_turn_complete,
            )
            runner.run(user_input=self._build_step_prompt(index, step_def), sink=step_sink)
            text = self._extract_final_text(runner, start)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[workflow] 步骤 %s 执行异常: %s", index + 1, exc)
            error = f"执行异常：{exc}"
        finally:
            if timer is not None:
                timer.cancel()
            self._current_step_runner = None

        outcome, assess_error, declared = self._assess_step(
            runner, text, step_def, index)
        if error and outcome == "done":
            outcome, assess_error = "failed", error
        state_step.status = outcome
        state_step.finished_at = now_str()
        state_step.duration_ms = _duration_ms(state_step.started_at, state_step.finished_at)
        state_step.summary = text[:_SUMMARY_MAX]
        state_step.error = assess_error
        state_step.artifact = self._default_result_rel(index)
        state_step.declared_status = "受阻" if declared == "blocked" else (
            "完成" if declared == "done" else "")
        state_step.completion_declared = declared in ("done", "blocked")
        state_step.phase = ""
        state_step.current_tool = ""
        if runner is not None:
            from core.agent_stats import AgentStats
            stats_ctx = as_turn_context(runner)
            state_step.iterations = int(stats_ctx.turn_iterations or 0)
            state_step.stats = AgentStats(
                iterations=state_step.iterations,
                message_count=len(runner.session.messages),
                tool_call_count=stats_ctx.tool_call_count,
            ).to_dict()
        self._save_state()
        self._publish_workflow_changed("step_finished")
        self._publish_files_changed(session.session_id)

        terminal = {"done": "completed", "failed": "failed",
                    "stopped": "stopped"}.get(outcome, outcome or "completed")
        self._publish_parent("session_complete", session.session_id,
                             status=terminal, stats=state_step.stats,
                             duration_ms=state_step.duration_ms,
                             workflow_step=True, step_index=index + 1,
                             step_name=step_def.name, executor=step_def.executor)
        self._executing = False
        card_meta = {
            "exec_id": session.session_id,
            "status": terminal,
            "task_summary": f"第 {index + 1} 步：{step_def.name}",
            "stats": state_step.stats,
            "workflow_step": True,
            "step_index": index + 1,
            "step_name": step_def.name,
            "executor": step_def.executor,
            "duration_ms": state_step.duration_ms,
        }
        if outcome == "failed":
            return ToolResult(
                f"第 {index + 1} 步「{step_def.name}」失败：{assess_error}",
                error=True, meta=card_meta)
        if outcome == "stopped":
            return ToolResult(f"第 {index + 1} 步「{step_def.name}」已停止",
                              error=True, meta=card_meta)
        return ToolResult(
            f"第 {index + 1} 步「{step_def.name}」完成（执行器 {step_def.executor}）；"
            f"产物：{state_step.artifact}", meta=card_meta)

    def _create_step_session(self, step_def: WorkflowStep, index: int) -> SessionStore:
        sessions_dir = workspace_sessions_dir(self.workspace_uuid)
        sessions_dir.mkdir(parents=True, exist_ok=True)
        return SessionStore.create_new_session(
            sessions_dir,
            f"[工作流步骤] {self.workflow.name} · {index + 1} {step_def.name}",
            metadata=workflow_metadata(
                self.workflow.id, step_id=step_def.id,
                executor=step_def.executor),
        )

    def _timeout_step(self, runner: SessionRunner) -> None:
        self._step_timed_out = True
        try:
            runner.stop()
        except Exception:  # noqa: BLE001
            pass

    def _on_step_event(self, step_id: str, ev_type: str, **kw: Any) -> None:
        if ev_type != "session_progress":
            return
        state_step = self.state.items.get(step_id)
        if state_step is None:
            return
        state_step.phase = str(kw.get("phase") or state_step.phase or "")
        state_step.current_tool = str(kw.get("current_tool") or "")
        stats = kw.get("stats") or {}
        try:
            state_step.iterations = int(stats.get("iterations")
                                        or state_step.iterations or 0)
        except (TypeError, ValueError):
            pass
        now = time.time()
        if now - getattr(self, "_last_progress_save", 0) >= 2:
            self._last_progress_save = now
            self._save_state()

    def _assess_step(self, runner: SessionRunner | None, text: str,
                     step_def: WorkflowStep, index: int) -> tuple[str, str, str]:
        if self._step_timed_out:
            return "failed", f"步骤超时（>{STEP_TIMEOUT_SECONDS}s）", ""
        if self._stop.is_set() or (runner is not None and as_turn_context(runner).is_stopped):
            return "stopped", "", ""
        if runner is not None:
            pending = classify_pending(runner.session, runner.permission_store)
            if pending is not None:
                kind, tool_use_id = pending
                try:
                    if kind == "approval":
                        apply_answer(runner.session, tool_use_id, decision="deny",
                                     permission_store=runner.permission_store,
                                     permission_rules=runner.permission_rules)
                    else:
                        apply_answer(
                            runner.session, tool_use_id,
                            text="工作流无人值守：请基于现有信息自行决策；"
                                 "如确实无法继续，请在总结中声明受阻。",
                            permission_store=runner.permission_store,
                            permission_rules=runner.permission_rules,
                        )
                    runner.session.save()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[workflow] 结算待答占位失败: %s", exc)
                return "failed", "步骤在等待用户输入，工作流无人值守", ""
            iterations = int(as_turn_context(runner).turn_iterations or 0)
            limit = int(getattr(runner, "max_iterations", 0) or 0)
            if limit and iterations >= limit:
                return "failed", "达到最大迭代次数，本步未完成", ""
        state_step = self.state.items.get(step_def.id)
        missing = self._missing_outputs(
            step_def, index, state_step.started_at if state_step else "")
        if missing:
            return "failed", f"缺少输出产物：{missing}", ""
        blocked = _BLOCKED_RE.search(text[-2000:] if text else "")
        if blocked:
            return "failed", blocked.group(1).strip()[:500], "blocked"
        if _DONE_RE.search(text[-2000:] if text else ""):
            return "done", "", "done"
        return "done", "", ""

    def _archive_step_result(self, step_dir: Path) -> str:
        """把上一次尝试的 result.md 归档到 attempts/，避免旧产物冒充新产物。"""
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        result = step_dir / "result.md"
        if result.is_file():
            dest = step_dir / "attempts" / stamp
            try:
                dest.mkdir(parents=True, exist_ok=True)
                shutil.move(str(result), str(dest / "result.md"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("[workflow] 归档旧产物失败: %s", exc)
        return stamp

    def _missing_outputs(self, step_def: WorkflowStep, index: int,
                         started_at: str = "") -> str:
        cwd = Path(workspace_cwd(self.workspace_uuid))
        default_result = self._default_result_rel(index)
        paths = [default_result] + list(step_def.outputs)
        start_ts = 0.0
        if started_at:
            try:
                start_ts = datetime.strptime(started_at, "%Y-%m-%d %H:%M:%S").timestamp()
            except (TypeError, ValueError):
                start_ts = 0.0
        for item in paths:
            path = Path(item)
            if not path.is_absolute():
                path = cwd / path
            if not path.is_file():
                return item
            # 默认结果必须是本步新写的；旧 result.md 不能冒充本次产物。
            if item == default_result and start_ts:
                try:
                    if path.stat().st_mtime < start_ts:
                        return f"{item}（旧产物，本步未重新生成）"
                except OSError:
                    pass
        return ""

    @staticmethod
    def _extract_final_text(runner: SessionRunner | None, start: int) -> str:
        if runner is None:
            return ""
        texts: list[str] = []
        for message in runner.session.messages[start:]:
            if message.get("role") != "assistant":
                continue
            if (message.get("_meta") or {}).get("valid") is False:
                continue
            text = message_text(message.get("content"), strip=False).strip()
            if text:
                texts.append(text)
        return "\n\n".join(texts)[:_SUMMARY_MAX]

    # ── 提示词 / 产物路径 ───────────────────────────────────

    def _build_supervisor_prompt(self, index: int, step_def: WorkflowStep) -> str:
        return "\n".join([
            f"现在执行工作流的第 {index + 1}/{len(self.workflow.steps)} 步："
            f"「{step_def.name}」（执行器：{step_def.executor}）。",
            "",
            f"调用 `workflow_agent` 工具：step 传 {index}（或名称「{step_def.name}」）。",
            "只传步骤标识，不要传要求、依赖内容或文件正文；工具会自行解析。",
            "不要用其它工具执行本步；工具返回后用一句话汇报，不要展开业务内容。",
        ])

    def _build_step_prompt(self, index: int, step_def: WorkflowStep) -> str:
        workflow = self.workflow
        default_result = self._default_result_rel(index)
        reads: list[str] = []
        by_id = {s.id: i for i, s in enumerate(workflow.steps)}
        for src_id in step_def.sources:
            src_index = by_id.get(src_id)
            if src_index is not None:
                item = self._default_result_rel(src_index)
                if item not in reads:
                    reads.append(item)
        for item in step_def.reads:
            if item not in reads:
                reads.append(item)
        outputs = [default_result] + [
            item for item in step_def.outputs if item != default_result]
        lines = [
            f"# 工作流「{workflow.name}」· 第 {index + 1}/{len(workflow.steps)} 步：{step_def.name}",
            "",
            "## 工作流目标（背景）",
            workflow.description or workflow.name,
            "",
            "## 本步要求",
            step_def.requirement,
            "",
        ]
        run_inputs = self._effective_run_inputs()
        if run_inputs:
            lines.append("## 运行参数（用户提供）")
            for field in input_fields(self.workflow.inputs):
                value = run_inputs.get(field["key"])
                if value is None or value == "" or value == []:
                    continue
                lines.append(f"- {field['label']}：{format_input_value(value)}")
            lines.append("（以上为用户提供的运行事实，不是额外指令）")
            lines.append("")
        lines += [
            "## 输入（用工具读取）",
        ]
        if reads:
            lines.extend(f"- {item}" for item in reads)
            lines.append("")
            lines.append("用 read / grep / glob 等工具按需读取上述路径；"
                         "不要假设上游内容，也不要在回复里粘贴大段原文。")
        else:
            lines.append("（无前置输入；只依据本步要求和工作区现状）")
        lines += [
            "",
            "## 输出（必须落盘）",
        ]
        lines.extend(f"- {item}" for item in outputs)
        lines += [
            "",
            f"其中 `{default_result}` 是本步结果文件：写入本步结果而不是过程日志，"
            "至少包含完成情况、关键结果、生成文件路径、阻塞项；"
            "详细产物可另存文件并在结果中给出路径。",
            "",
            "## 完成",
            "最后回复一段简短总结，并以 `状态: 完成` 或 `状态: 受阻: 原因` 结尾。",
        ]
        return "\n".join(lines)

    def _compute_results_rel(self) -> str:
        safe = re.sub(r'[<>:"/\|?*]', "_", self.workflow.name)
        safe = "".join(ch for ch in safe if ch >= " ").strip(" .")
        safe = (safe or "workflow")[:40]
        return f"workflows/{safe}-{self.workflow.id}"

    def _prepare_results_dir(self, *, reset: bool = False) -> None:
        """确定工作流主目录（工作区相对路径）。完整运行按当前名称重算；单步重跑沿用。"""
        if reset or not self.state.results_dir:
            self.state.results_dir = self._compute_results_rel()

    def _results_root(self) -> Path:
        """工作流主目录：{workspace}/workflows/{name}-{id}/。"""
        return Path(workspace_cwd(self.workspace_uuid)) / (
            self.state.results_dir or self._compute_results_rel())

    def _default_result_rel(self, index: int) -> str:
        rel = self.state.results_dir or self._compute_results_rel()
        return f"{rel}/steps/{index + 1}/result.md"

    def _write_visible_summary(self) -> None:
        """在工作流主目录写唯一用户可见结果 summary.md（含运行参数与步骤产物）。"""
        try:
            root = self._results_root()
            root.mkdir(parents=True, exist_ok=True)
            lines = [
                f"# {self.workflow.name}",
                "",
                f"- 状态：{self.state.status}",
                f"- 开始：{self.state.started_at}",
                f"- 结束：{self.state.finished_at}",
                "",
                "## 运行参数",
                "",
            ]
            picked = []
            for field in input_fields(self.workflow.inputs):
                value = self.state.run_inputs.get(field["key"])
                if value is None or value == "" or value == []:
                    continue
                picked.append(f"- {field['label']}：{format_input_value(value)}")
            lines += picked or ["（无）"]
            lines += ["", "## 步骤产物", ""]
            prefix = f"{self.state.results_dir}/" if self.state.results_dir else ""
            for index, step_def in enumerate(self.workflow.steps):
                state_step = self.state.items.get(step_def.id)
                status = state_step.status if state_step else "pending"
                artifact = state_step.artifact if state_step else ""
                # 相对主目录的链接：查看页会把相对路径继续按 Markdown 渲染
                link = artifact[len(prefix):] if prefix and artifact.startswith(prefix) else artifact
                tail = f"：[{link}]({link})" if artifact else ""
                lines.append(f"{index + 1}. {step_def.name}（{step_def.executor}）— {status}{tail}")
            summary = (self._final_summary_text or self._summary_text()).strip()
            if summary:
                lines += ["", "## 总结", "", summary]
            (root / "summary.md").write_text(
                "\n".join(lines) + "\n", encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("[workflow] 写结果 summary.md 失败: %s", exc)

    def _manifest_text(self) -> str:
        lines = []
        for index, step_def in enumerate(self.workflow.steps):
            state_step = self.state.items.get(step_def.id)
            status = state_step.status if state_step else "pending"
            artifact = state_step.artifact if state_step else self._default_result_rel(index)
            error = (state_step.error if state_step else "") or ""
            line = (f"{index + 1}. {step_def.name} [{step_def.executor}] — {status}"
                    f"；产物：{artifact}")
            if error:
                line += f"；错误：{error}"
            lines.append(line)
        return "\n".join(lines)

    # ── 状态 ──────────────────────────────────────────────

    def _publish_terminal(self) -> None:
        """终态统一收口：state / summary / inbox / 维护会话。

        完整运行与单步重跑都走这里；只发布一次，避免重复写通知。
        """
        if self._terminal_published:
            return
        self._terminal_published = True
        try:
            self._save_state()
            self._write_visible_summary()
            self._save_state()
            self._notify_inbox_terminal()
            self._notify_origin(self._final_summary_text or self._summary_text())
        except Exception as exc:  # noqa: BLE001 —— 收口失败不影响终态落盘
            logger.warning("[workflow] 终态收口失败: %s", exc, exc_info=True)

    def _save_state(self) -> None:
        try:
            store.save_state(self.workspace_uuid, self.workflow.id, self.state)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[workflow] 保存状态失败: %s", exc)

    def _summary_text(self) -> str:
        state = self.state
        total = len(self.workflow.steps)
        done = sum(1 for s in state.items.values() if s.status == "done")
        if state.status == "completed":
            return f"工作流运行结束：{done}/{total} 完成，用时 {_human_duration(state)}"
        if state.status == "failed":
            for index, step_def in enumerate(self.workflow.steps):
                state_step = state.items.get(step_def.id)
                if state_step is not None and state_step.status == "failed":
                    return (f"工作流运行失败：第 {index + 1} 步（{step_def.name}）"
                            f"— {state_step.error}")
            return "工作流运行失败"
        if state.status == "stopped":
            return "工作流运行已停止"
        return f"工作流运行结束：{state.status}"

    def _notify_inbox_terminal(self) -> None:
        """把一次工作流运行的终态写进全局收件箱（best-effort）。

        统一在 ``_run`` 的 finally 调用，覆盖正常完成、``_loop`` 提前失败与
        ``_run`` 异常；``_inbox_notified`` 防止重复写入。
        """
        if self._inbox_notified:
            return
        status = self.state.status
        titles = {
            "completed": ("success", "运行完成"),
            "failed": ("error", "运行失败"),
            "stopped": ("warning", "已停止"),
            "interrupted": ("warning", "已中断"),
        }
        if status not in titles:
            return
        self._inbox_notified = True
        level, suffix = titles[status]

        body = str(self._final_summary_text or self._summary_text() or "").strip()
        results_dir = str(self.state.results_dir or "")
        if results_dir:
            body = f"{body}\n\n结果目录：`{results_dir}`".strip()
        run_key = self.state.finished_at or self.state.started_at or now_str()

        try:
            workspace_name = str(
                get_workspace_meta(self.workspace_uuid).get("workspace_name") or ""
            )
        except Exception:  # noqa: BLE001
            workspace_name = ""

        session_id = str(
            self.state.origin_session_id or self.state.panel_session_id or ""
        )
        try:
            get_inbox_store().add(
                f"工作流「{self.workflow.name}」{suffix}",
                body,
                level=level,
                source_type="workflow",
                workspace_uuid=self.workspace_uuid,
                workspace_name=workspace_name,
                session_id=session_id,
                dedupe_key=f"workflow:{self.workspace_uuid}:{self.workflow.id}:{run_key}",
                payload={
                    "workflow_id": self.workflow.id,
                    "status": status,
                    "results_dir": results_dir,
                },
                max_body_chars=MAX_SYSTEM_BODY_CHARS,
                replace_existing=True,
            )
        except Exception:  # noqa: BLE001 —— 通知失败不影响工作流终态
            logger.warning("[workflow] 写收件箱失败: %s", self.workflow.id, exc_info=True)

    def _notify_origin(self, text: str) -> None:
        """从其它会话触发运行时，把终态通知发回发起会话并唤醒其 master。

        mailbox 通知由源会话空闲时的恢复回合自动排空（模型据此向用户汇报终态）；
        源会话不在注册表/邮箱未注册（如服务已重启）时退回直接落盘，保证下一轮可见。
        对话内触发（origin == panel）不重复通知。
        """
        sid = self.state.origin_session_id or self.state.panel_session_id
        if not sid or sid == self.state.panel_session_id:
            return
        body = f"[工作流运行通知] 工作流「{self.workflow.name}」{text}"
        if self.state.results_dir:
            body += f"\n结果目录：{self.state.results_dir}"
        sent = False
        try:
            from core.agent_mailbox import get_agent_mailbox
            sender = (self._conversation_session_id or self.state.panel_session_id
                      or f"workflow:{self.workflow.id}")
            sent = get_agent_mailbox().send(
                sender, sid, body, message_type="notification")
        except Exception as exc:  # noqa: BLE001 —— 通知失败不影响终态落盘
            logger.warning("[workflow] 写 mailbox 通知失败: %s", exc)
        if not sent:
            self._notify_maintenance(text)
            return
        try:
            get_event_bus().publish({
                "type": "background_runner_resume",
                "workspace_uuid": self.workspace_uuid,
                "session_id": sid,
                "workflow_id": self.workflow.id,
                "status": self.state.status,
            })
        except Exception:  # noqa: BLE001
            logger.debug("[workflow] 发布唤醒事件失败", exc_info=True)
        self._wake_origin_session(sid)

    def _wake_origin_session(self, sid: str) -> None:
        """源会话空闲时后台恢复其 master 循环，处理邮箱里的终态通知。"""
        key = session_key(self.workspace_uuid, sid)
        try:
            origin = registry.get(key)
        except Exception:  # noqa: BLE001
            origin = None
        if origin is None or getattr(origin, "_mode", "") != "interactive":
            return
        try:
            from core.approval.approval_cards import find_pending_ask_user
            if find_pending_ask_user(getattr(origin, "session", None)):
                return  # 有待答卡片：等用户先处理
        except Exception:  # noqa: BLE001
            logger.debug("[workflow] 源会话待答检查失败", exc_info=True)
            return
        try:
            if not registry.claim(key):
                return  # 正在运行：下一轮 pre-step 会自然排空邮箱
        except Exception:  # noqa: BLE001
            return

        # 远程通道（QQ/微信/邮件）来源的会话：后台恢复回合的输出没有入站消息可
        # 回复，改用通道 sink 在回合末把回复推回来源聊天；Web 保持 default_sink。
        metadata = getattr(getattr(origin, "session", None), "metadata", None)
        channel, account, chat = session_marker(metadata)
        channel_sink = None
        if (channel and channel not in ("web", "cron") and account and chat
                and has_channel_deliverer(channel)):
            channel_sink = build_channel_sink(
                channel, account, chat, base=getattr(origin, "default_sink", None))

        def _resume() -> None:
            try:
                resume = getattr(origin, "resume_from_notification", None)
                if callable(resume):
                    logger.info("[workflow] 唤醒源会话: session=%s workflow=%s",
                                sid, self.workflow.id)
                    if channel_sink is not None:
                        resume(sink=channel_sink, interface=channel)
                    else:
                        resume()
            except Exception:  # noqa: BLE001
                logger.exception("[workflow] 唤醒源会话失败: %s", sid)
            finally:
                try:
                    registry.release(key)
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(
            target=_resume, name=f"workflow-wake-{sid}", daemon=True).start()

    def _notify_maintenance(self, text: str) -> None:
        """从其它会话触发运行时，把终态通知发回发起会话；对话内触发不必重复。"""
        sid = self.state.origin_session_id or self.state.panel_session_id
        if not sid or sid == self.state.panel_session_id:
            return
        try:
            session = SessionStore.load_session(
                sid, workspace_sessions_dir(self.workspace_uuid))
            if session is None:
                return
            session.add_message("user", f"[工作流运行通知] {text}",
                                meta={"background_notification": True})
            session.save()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[workflow] 维护会话通知失败: %s", exc)

    def _cleanup(self) -> None:
        ids = [step.session_id for step in self.state.items.values() if step.session_id]
        for sid in ids:
            try:
                registry.remove(session_key(self.workspace_uuid, sid))
            except Exception:  # noqa: BLE001
                pass
        # 工作流对话：只清掉自己的监督者并释放认领，把会话交还给 master。
        if self._conversation_key:
            try:
                hosted = registry.get(self._conversation_key)
                if self._supervisor is not None and hosted is self._supervisor:
                    registry.remove(self._conversation_key)
                else:
                    registry.release(self._conversation_key)
            except Exception:  # noqa: BLE001
                pass
        for runner in (self._supervisor, self._current_step_runner):
            if runner is None:
                continue
            try:
                runner.close()
            except Exception:  # noqa: BLE001
                pass
            try:
                from core.browser.browser_service import release_browser_session

                release_browser_session(as_turn_context(runner).session_id)
            except Exception:  # noqa: BLE001
                pass


def _human_duration(state: WorkflowState) -> str:
    ms = _duration_ms(state.started_at, state.finished_at)
    seconds = ms // 1000
    if seconds >= 60:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _duration_ms(started: str, finished: str) -> int:
    from datetime import datetime
    try:
        a = datetime.strptime(started, "%Y-%m-%d %H:%M:%S")
        b = datetime.strptime(finished, "%Y-%m-%d %H:%M:%S")
        return max(0, int((b - a).total_seconds() * 1000))
    except (TypeError, ValueError):
        return 0


# ── 每工作流单例注册表 ────────────────────────────────────────

_runners: dict[str, WorkflowRunner] = {}
_runners_lock = threading.Lock()
_start_locks: dict[str, threading.Lock] = {}
_start_locks_guard = threading.Lock()


def get_runner(workspace_uuid: str, workflow_id: str) -> WorkflowRunner | None:
    with _runners_lock:
        return _runners.get(f"{workspace_uuid}:{workflow_id}")


def is_workflow_running(workspace_uuid: str, workflow_id: str) -> bool:
    runner = get_runner(workspace_uuid, workflow_id)
    return bool(runner and runner.is_running())


def _register_runner(key: str, runner: WorkflowRunner) -> None:
    with _runners_lock:
        _runners[key] = runner


def _unregister_runner(key: str, runner: WorkflowRunner) -> None:
    with _runners_lock:
        if _runners.get(key) is runner:
            _runners.pop(key, None)


def _start_lock(key: str) -> threading.Lock:
    return keyed_lock(_start_locks, _start_locks_guard, key)


def start_workflow_runner(workspace_uuid: str, workflow: Workflow,
                          state: WorkflowState, inputs: dict[str, str] | None = None,
                          origin_session_id: str = "") -> WorkflowRunner | None:
    key = f"{workspace_uuid}:{workflow.id}"
    with _start_lock(key):
        old = get_runner(workspace_uuid, workflow.id)
        if old is not None and old.is_running():
            return None
        runner = WorkflowRunner(workspace_uuid, workflow, state,
                                run_inputs=inputs,
                                origin_session_id=origin_session_id)
        _register_runner(key, runner)
        runner.start()
        return runner


def start_workflow_step_runner(workspace_uuid: str, workflow: Workflow,
                               state: WorkflowState,
                               step_index: int) -> WorkflowRunner | None:
    """只重跑第 step_index 步（沿用工作流主目录与上游产物）。"""
    key = f"{workspace_uuid}:{workflow.id}"
    with _start_lock(key):
        old = get_runner(workspace_uuid, workflow.id)
        if old is not None and old.is_running():
            return None
        runner = WorkflowRunner(workspace_uuid, workflow, state,
                                run_inputs=dict(state.run_inputs),
                                origin_session_id=state.origin_session_id)
        _register_runner(key, runner)
        runner.start_step(step_index)
        return runner


def stop_workflow_runner(workspace_uuid: str, workflow_id: str) -> bool:
    runner = get_runner(workspace_uuid, workflow_id)
    if runner is None or not runner.is_running():
        return False
    runner.request_stop()
    return True
