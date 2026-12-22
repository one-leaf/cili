"""Workflow tool - 维护或运行工作流。

普通 master 会话把它作为 deferred 工具使用（运行类动作）；工作流面板会话
（``metadata.workflow_panel``）直接激活并绑定当前工作流，可编辑与运行共用。
步骤执行会话（``metadata.workflow``）始终不挂载该工具。
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from core.session.session import session_key
from core.tools.base import Tool
from core.tools.result import Await, ToolResult
from core.workflows.model import (
    WorkflowInputRequiredError,
    WorkflowValidationError,
    input_fields,
    validate_run_inputs,
)

logger = logging.getLogger(__name__)


def _svc():
    """延迟导入：避免 core.tools.registry → workflow_tool → service → runner 的循环。"""
    from core.workflows import service, store
    return service, store


def _compact_item(item: dict[str, Any]) -> dict[str, Any]:
    """compact 输出：去掉整段 summary，只留定位与状态字段。"""
    return {k: item[k] for k in
            ("status", "artifact", "duration_ms", "error", "session_id", "truncated")
            if k in item}


class WorkflowTool(Tool):
    name = "workflow"
    prompt_snippet = (
        "工作流：list 找已有工作流，get 看定义与参数；run 在工作流专属对话中后台运行；"
        "status / stop / run_step / send_to_user / fork。"
    )
    prompt_guidelines = (
        "Use `workflow` only when the user explicitly asks to run or check a workflow; call list/get first "
        "to find the right workflow_id and read its inputs, and never invent input values.",
        "On Web, `workflow(action='run')` opens an input form whenever the workflow has input fields "
        "(do not retry `run` yourself after it opens); pass known values via `inputs` for prefill, never "
        "passwords; `format: password` inputs must never be requested in plain chat — on non-Web channels "
        "tell the user to run that workflow from the Web UI.",
        "`workflow(action='run')` is asynchronous: it returns immediately in the workflow's own conversation; "
        "do not poll status in a loop — the user is notified automatically when the run ends.",
    )
    description = (
        "Find, run or manage workflows. In a workflow panel conversation the session is bound "
        "to a workflow, so workflow_id is optional; in a normal chat session workflow_id is required "
        "for every action except list (call list first to find the workflow and its input fields).\n\n"
        "Actions (required): list, get, run, run_step, stop, status, fork, send_to_user; "
        "update/update_inputs/delete are panel-only. A panel session is always bound to an "
        "existing workflow (freshly created panels are empty drafts); edit it with update.\n"
        "- run: params workflow_id, inputs {key: value}. On Web, if the workflow declares any inputs, "
        "run opens a run form for the user instead of starting immediately — pass values you already "
        "know (never passwords) to prefill, then wait for the user to submit; do not retry run yourself. "
        "With no inputs it starts immediately. On other channels: missing required inputs return "
        "{\"error\":\"missing_inputs\",\"missing\":[...]} — ask the user once and retry.\n"
        "- run_step: re-run one step (params step, workflow_id); requires a previous full run; "
        "downstream steps and summary are NOT re-run.\n"
        "- fork: copy the workflow to your own account; use it when you are not the creator.\n"
        "- send_to_user: send the run summary (summary.md) to the current chat.\n"
        "- get/status: pass compact=true to omit step requirements and summaries.\n"
        "Only the creator can update/update_inputs/delete; others can fork a copy.\n\n"
        "input_schema: JSON Schema form (type=\"object\", properties + required). "
        "Field types: string (format \"textarea\" | \"password\" | \"date\" | \"date-time\", or enum for a dropdown), "
        "array (items.enum for multi-select), boolean, integer, number. "
        "format \"password\" marks a sensitive input: collected only through the Web run form, "
        "masked (***) in run state/summary/announcements/UI history, and never returned to you — "
        "always declare it explicitly on password/credential fields (keys like password/passwd/pwd/"
        "token/secret/api_key or titles 密码/口令/密钥/令牌; matching string fields are also "
        "auto-detected), and never ask the user to type a password in plain chat. "
        "Property keys: type/title/description/default/enum/format/items; default must match the type.\n"
        "steps: [{id?, name, requirement, sources: [index|step_id], executor?: \"worker\"|\"lite\", reads?: [path], outputs?: [path]}].\n"
        "- sources are 0-based earlier steps or step ids; each source must be earlier; they only select upstream artifacts (no shared conversation).\n"
        "- executor defaults to worker; lite for small read/summarize steps.\n"
        "- for web automation (repeated filter/sort/paginate/extract, bulk form filling, downloads, "
        "site smoke tests), prefer the `web_task` tool: search existing tasks first, otherwise "
        "create/register one, and state it in the step requirement; do not rely on ad-hoc browser_* actions "
        "(lite has no web_task, so keep such steps on executor=worker).\n"
        "- reads: leave empty to read each source step's result.md; only list concrete extra files.\n"
        "- outputs: concrete workspace-relative extra artifacts that must exist after the step "
        "(e.g. out/report.csv); never declare result.md or paths with {placeholders} — each step's "
        "result.md is required automatically at a runner-generated path.\n"
        "- ids are 8-hex; omit to generate, include to preserve existing steps.\n\n"
        "Rules: never write .cili/workflows/ directly (bypasses validation/panel/UI); changes apply immediately, "
        "change only what the user asked; run/update reject while running; delete only after explicit user confirmation; "
        "run only on explicit request and never invent inputs."
    )

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "get", "run", "run_step", "stop", "status",
                             "update", "update_inputs",
                             "delete", "fork", "send_to_user"],
                    "description": "Action to perform. REQUIRED.",
                },
                "step": {
                    "type": ["integer", "string"],
                    "description": "run_step: 0-based step index or the step name.",
                },
                "compact": {
                    "type": "boolean",
                    "description": "get/status: omit step requirements and summaries "
                                   "(keeps status/artifact/duration/error). Use for a "
                                   "quick check of a long workflow.",
                    "default": False,
                },
                "workflow_id": {
                    "type": "string",
                    "description": "Target workflow id (optional; omitted in a bound panel).",
                },
                "inputs": {
                    "type": "object",
                    "description": "run: {key: value}; value types follow input_schema "
                                   "(string/number/boolean/array).",
                },
                "name": {"type": "string", "description": "Workflow name (update)."},
                "description": {"type": "string", "description": "Workflow description (update)."},
                "input_schema": {
                    "type": "object",
                    "description": (
                        "Input form definition (update/update_inputs): a JSON Schema "
                        "object with type=\"object\", properties and an optional required "
                        "array. Each property may set type/title/description/default/enum/"
                        "format/items. string: format textarea/password/date/date-time, or enum for a "
                        "dropdown. array: items={type:\"string\", enum:[...]} for multi-select. "
                        "Also supports boolean/integer/number."
                    ),
                },
                "steps": {
                    "type": "array",
                    "description": "Full step list (update).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "name": {"type": "string"},
                            "requirement": {"type": "string"},
                            "sources": {
                                "type": "array",
                                "items": {"type": ["integer", "string"]},
                            },
                            "executor": {
                                "type": "string",
                                "enum": ["worker", "lite"],
                            },
                            "reads": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "outputs": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                        },
                        "required": ["name", "requirement"],
                    },
                },
            },
            "required": ["action"],
        }

    # ── 入口 ───────────────────────────────────────────────

    def execute(self, action: str | None = None, name: str | None = None,
                description: str | None = None,
                steps: list[dict[str, Any]] | None = None,
                workflow_id: str | None = None,
                inputs: Any = None,
                input_schema: dict[str, Any] | None = None,
                step: Any = None,
                compact: bool = False,
                **kwargs) -> ToolResult:
        action = str(action or "").strip()
        if not action:
            return ToolResult("Error: action is required", error=True)
        if isinstance(compact, str):
            compact = compact.strip().lower() not in ("false", "0", "no", "off")
        panel = self._panel_meta()
        results = self._results_meta()
        service, _store = _svc()
        panel_id = str((panel or {}).get("workflow_id") or "")
        results_id = str((results or {}).get("workflow_id") or "")
        workflow_id = str(workflow_id or panel_id or results_id or "")
        try:
            if action == "list":
                return self._list()
            if not workflow_id:
                return ToolResult("Error: 需要 workflow_id；可先用 workflow.list 查看", error=True)
            if action == "get":
                return self._get(workflow_id, compact=bool(compact))
            if action == "update":
                if panel is None:
                    return ToolResult("Error: update 仅在工作流面板会话可用", error=True)
                return self._update(workflow_id, name, description, steps, input_schema)
            if action == "update_inputs":
                if panel is None:
                    return ToolResult("Error: update_inputs 仅在工作流面板会话可用", error=True)
                if input_schema is None:
                    return ToolResult("Error: update_inputs 需要 input_schema 对象", error=True)
                return self._update(workflow_id, None, None, None, input_schema)
            if action == "run":
                return self._run(workflow_id, inputs)
            if action == "run_step":
                return self._run_step(workflow_id, step)
            if action == "stop":
                return self._stop(workflow_id)
            if action == "status":
                return self._status(workflow_id, compact=bool(compact))
            if action == "send_to_user":
                return self._send_to_user(workflow_id)
            if action == "fork":
                return self._fork(workflow_id)
            if action == "delete":
                if panel is None:
                    return ToolResult("Error: delete 仅在工作流面板会话可用", error=True)
                return self._delete(workflow_id)
        except WorkflowInputRequiredError as exc:
            return ToolResult(json.dumps({
                "error": "missing_inputs",
                "message": str(exc),
                "missing": exc.missing,
            }, ensure_ascii=False), error=True)
        except (
            WorkflowValidationError,
            service.WorkflowBusyError,
            service.WorkflowNotFoundError,
            service.WorkflowForbiddenError,
        ) as exc:
            return ToolResult(f"Error: {exc}", error=True)
        return ToolResult(f"Error: unknown action {action!r}", error=True)

    # ── 动作 ───────────────────────────────────────────────

    def _list(self) -> ToolResult:
        service, _store = _svc()
        items = service.list_workflows(self.workspace_uuid)
        out = []
        for item in items:
            wf = item.get("workflow") or {}
            st = item.get("state") or {}
            out.append({
                "id": wf.get("id"),
                "name": wf.get("name"),
                "description": wf.get("description") or "",
                "status": st.get("status"),
                "input_fields": input_fields(wf.get("inputs")),
                "steps": len(wf.get("steps") or []),
                "owner_mine": (wf.get("owner") or {}).get("owner_mine"),
            })
        return ToolResult(json.dumps({"workflows": out}, ensure_ascii=False))

    def _get(self, workflow_id: str, compact: bool = False) -> ToolResult:
        service, store = _svc()
        workflow = service.get_workflow(self.workspace_uuid, workflow_id)
        state = store.load_state(self.workspace_uuid, workflow_id)
        if compact:
            definition = service.public_dict(workflow)
            definition["steps"] = [
                {"id": s.id, "index": i, "name": s.name,
                 "executor": s.executor, "outputs": list(s.outputs)}
                for i, s in enumerate(workflow.steps)
            ]
            items = {sid: _compact_item(st.to_dict())
                     for sid, st in state.items.items()}
        else:
            definition = service.public_dict(workflow)
            items = {sid: st.to_dict() for sid, st in state.items.items()}
        return ToolResult(json.dumps({
            "workflow": definition,
            "index": {s.id: i for i, s in enumerate(workflow.steps)},
            "state": {
                "status": state.status,
                "started_at": state.started_at,
                "finished_at": state.finished_at,
                "current_index": state.current_index,
                "panel_session_id": state.panel_session_id,
                "origin_session_id": state.origin_session_id,
                "results_dir": state.results_dir,
                "run_inputs": dict(state.run_inputs),
                "items": items,
            },
        }, ensure_ascii=False))

    def _update(self, workflow_id: str, name, description, steps,
                input_schema=None) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        old = service.get_workflow(self.workspace_uuid, workflow_id)
        payload = {"name": old.name, "description": old.description,
                   "inputs": old.inputs,
                   "steps": [s.to_dict() for s in old.steps]}
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description
        if input_schema is not None:
            payload["inputs"] = input_schema
        if steps is not None:
            payload["steps"] = steps
        workflow = service.update_workflow(self.workspace_uuid, workflow_id, payload)
        # 改名同步维护会话名
        if name and name != old.name:
            session = self.session
            if session is not None and hasattr(session, "rename"):
                try:
                    session.rename(f"[工作流面板] {workflow.name}")
                    if hasattr(session, "save"):
                        session.save()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[workflow] 同步会话名失败: %s", exc)
        return ToolResult(json.dumps({
            "ok": True,
            "workflow": workflow.to_dict(),
            "diff": _diff(old, workflow),
        }, ensure_ascii=False))

    def _run(self, workflow_id: str, inputs: Any = None) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        values = inputs if isinstance(inputs, dict) else None
        origin = str(getattr(self.session, "session_id", "") or "")
        if self._is_web_interface():
            workflow = service.get_workflow(self.workspace_uuid, workflow_id)
            if input_fields(workflow.inputs):
                if service.is_workflow_running(self.workspace_uuid, workflow_id):
                    return ToolResult(json.dumps({
                        "error": "busy",
                        "message": "工作流正在运行中，请等待当前运行结束",
                    }, ensure_ascii=False), error=True)
                # 与面板「运行」按钮一致：声明了输入项就弹运行表单请用户填写/确认，
                # 模型提供的非密码值仅用于预填（不直接启动运行）
                missing: list[str] = []
                try:
                    validate_run_inputs(workflow, values)
                except WorkflowInputRequiredError as exc:
                    missing = [m.get("key") for m in (exc.missing or [])
                               if isinstance(m, dict) and m.get("key")]
                return self._workflow_form_result(workflow, values, missing)
        try:
            state = service.run_workflow(self.workspace_uuid, workflow_id,
                                         inputs=values, origin_session_id=origin)
        except WorkflowInputRequiredError as exc:
            return ToolResult(json.dumps({
                "error": "missing_inputs",
                "message": str(exc),
                "missing": exc.missing,
            }, ensure_ascii=False), error=True)
        return ToolResult(json.dumps({
            "ok": True, "status": "running",
            "workflow_id": workflow_id,
            "conversation_session_id": state.panel_session_id,
            "note": "运行在独立的工作流对话中；不要轮询，完成后会自动通知。",
        }, ensure_ascii=False), meta=self._link_meta(workflow_id, state.panel_session_id))

    def _workflow_form_result(self, workflow, values: dict | None,
                              missing: list[str]) -> ToolResult:
        """Web 运行表单占位（Await kind=workflow_inputs）；密码不预填/不回显。"""
        props = (workflow.inputs.get("properties")
                 if isinstance(workflow.inputs, dict) else None)
        props = props if isinstance(props, dict) else {}
        initial: dict[str, Any] = {}
        if isinstance(values, dict):
            for field in input_fields(workflow.inputs):
                key = field["key"]
                # 密码不预填/不回显（模型若误传也不写进表单元数据）
                if field.get("kind") == "password" or key not in values or key not in props:
                    continue
                initial[key] = values[key]
        payload = {
            "workflow_id": workflow.id,
            "workflow_name": workflow.name,
            "input_schema": workflow.inputs,
            "values": initial,
            "missing": missing,
        }
        return ToolResult(
            output="Waiting for workflow inputs...",
            conclusion=Await(kind="workflow_inputs"),
            meta={"kind": "workflow_inputs", "workflow_inputs": payload},
        )

    def _is_web_interface(self) -> bool:
        profile = getattr(self, "interface_profile", None)
        return getattr(profile, "name", None) == "web"

    def _link_meta(self, workflow_id: str, session_id: str) -> dict[str, Any] | None:
        """普通会话触发时给结果挂「查看工作流对话」跳转信息（面板会话不需要）。"""
        if not session_id:
            return None
        current = str(getattr(self.session, "session_id", "") or "")
        if current and current == session_id:
            return None
        name = ""
        try:
            service, _store = _svc()
            name = service.get_workflow(self.workspace_uuid, workflow_id).name
        except Exception:  # noqa: BLE001 —— 链接信息只是展示增强
            pass
        return {"workflow_link": {
            "workflow_id": workflow_id,
            "workflow_name": name,
            "session_id": session_id,
        }}

    def _run_step(self, workflow_id: str, step: Any) -> ToolResult:
        service, _store = _svc()
        if step is None or step == "":
            return ToolResult("Error: run_step 需要 step（步骤序号或名称）", error=True)
        teen = self._teen_gate()
        if teen:
            return teen
        state = service.run_workflow_step(
            self.workspace_uuid, workflow_id, step,
            origin_session_id=str(getattr(self.session, "session_id", "") or ""))
        return ToolResult(json.dumps({
            "ok": True, "status": state.status,
            "conversation_session_id": state.panel_session_id,
            "note": "只重跑了该步骤，下游步骤与汇总未重跑",
        }, ensure_ascii=False), meta=self._link_meta(workflow_id, state.panel_session_id))

    def _stop(self, workflow_id: str) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        stopped = service.stop_workflow(self.workspace_uuid, workflow_id)
        return ToolResult(json.dumps({"ok": True, "stopped": stopped}, ensure_ascii=False))

    def _status(self, workflow_id: str, compact: bool = False) -> ToolResult:
        service, store = _svc()
        workflow = service.get_workflow(self.workspace_uuid, workflow_id)
        state = store.load_state(self.workspace_uuid, workflow_id)
        items = []
        for index, step_def in enumerate(workflow.steps):
            state_step = state.items.get(step_def.id)
            item = {
                "index": index,
                "name": step_def.name,
                "executor": step_def.executor,
                "status": state_step.status if state_step else "pending",
                "artifact": state_step.artifact if state_step else "",
                "duration_ms": state_step.duration_ms if state_step else 0,
                "summary": (state_step.summary[:500] if state_step else ""),
                "error": (state_step.error[:500] if state_step else ""),
            }
            if compact:
                item.pop("summary")
            items.append(item)
        return ToolResult(json.dumps({
            "status": state.status,
            "started_at": state.started_at,
            "finished_at": state.finished_at,
            "current_index": state.current_index,
            "conversation_session_id": state.panel_session_id,
            "run_inputs": dict(state.run_inputs),
            "items": items,
        }, ensure_ascii=False), meta=self._link_meta(workflow_id, state.panel_session_id))

    def _send_to_user(self, workflow_id: str) -> ToolResult:
        service, _store = _svc()
        files = service.collect_result_files(self.workspace_uuid, workflow_id)
        if not files:
            return ToolResult("Error: 还没有可发送的运行总结", error=True)
        session = self.session
        session_id = getattr(session, "session_id", "") or ""
        if not session_id:
            return ToolResult("Error: 无法确定当前会话，文件未登记", error=True)
        from core.outbox import enqueue_files
        result = enqueue_files(
            session_key(self.workspace_uuid, session_id),
            [(f["path"], f["note"]) for f in files],
        )
        if result.overflow:
            return ToolResult(
                f"Error: 文件数超出本次交付上限（{len(files)} 个），未发送任何文件",
                error=True)
        rels = []
        for path in result.accepted:
            try:
                rels.append(os.path.relpath(path, self.cwd).replace("\\", "/"))
            except ValueError:
                rels.append(os.path.basename(path))
        return ToolResult(json.dumps({
            "ok": True, "count": len(result.accepted), "files": rels,
            "note": "文件会在本回合结束后自动出现在会话中",
        }, ensure_ascii=False))

    def _fork(self, workflow_id: str) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        workflow = service.fork_workflow(self.workspace_uuid, workflow_id)
        return ToolResult(json.dumps({
            "ok": True,
            "workflow_id": workflow.id,
            "name": workflow.name,
            "note": "已复制到你名下；后续修改请针对新工作流 id。",
        }, ensure_ascii=False))

    def _delete(self, workflow_id: str) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        panel = self._panel_meta() or {}
        bound = str(panel.get("workflow_id") or "")
        service.delete_workflow(self.workspace_uuid, workflow_id)
        # 只有删除的是当前面板绑定的工作流时才解绑，删除别的工作流不能弄丢当前会话。
        if bound and bound == workflow_id:
            session = self.session
            if session is not None and hasattr(session, "metadata"):
                try:
                    session.metadata["workflow_panel"] = {"workflow_id": ""}
                    if hasattr(session, "rename"):
                        session.rename("[工作流面板] 新建工作流")
                    if hasattr(session, "save"):
                        session.save(force=True)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[workflow] 清理面板绑定失败: %s", exc)
        return ToolResult(json.dumps({"ok": True, "deleted": workflow_id},
                                     ensure_ascii=False))

    # ── 辅助 ───────────────────────────────────────────────

    def _meta_dict(self, key: str) -> dict | None:
        session = self.session
        metadata = getattr(session, "metadata", None)
        if not isinstance(metadata, dict):
            return None
        value = metadata.get(key)
        return value if isinstance(value, dict) else None

    def _panel_meta(self) -> dict | None:
        return self._meta_dict("workflow_panel")

    def _results_meta(self) -> dict | None:
        """旧结果会话绑定（已不再新建）：只开放运行类动作。"""
        return self._meta_dict("run_results")

    def _teen_gate(self) -> ToolResult | None:
        """青少年模式写操作门（未开启或已解锁返回 None）。"""
        return self._gate().teen_workflow()



def _diff(old, new) -> str:
    """给模型回显的简短变更摘要。"""
    old_names = [s.name for s in old.steps]
    new_names = [s.name for s in new.steps]
    parts: list[str] = []
    if old.name != new.name:
        parts.append(f"工作流名：{old.name} → {new.name}")
    if old.description != new.description:
        parts.append("描述已更新")
    if old.inputs != new.inputs:
        parts.append("运行参数已更新")
    added = [n for n in new_names if n not in old_names]
    removed = [n for n in old_names if n not in new_names]
    if added:
        parts.append("新增：" + "、".join(added))
    if removed:
        parts.append("删除：" + "、".join(removed))
    if old_names == new_names and [s.requirement for s in old.steps] != [
            s.requirement for s in new.steps]:
        parts.append("要求已更新")
    if [s.sources for s in old.steps] != [s.sources for s in new.steps]:
        parts.append("数据来源已更新")
    return "；".join(parts) or "无变化"
