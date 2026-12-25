"""Workflow tool - 维护或运行 v3 工作流（脚本/代理步骤、严格注册门、表单输入）。

普通 master 会话把它作为 deferred 工具使用（运行类动作）；工作流面板会话
（``metadata.workflow_panel``）直接激活并绑定当前工作流，可编辑、写脚本、
注册与运行。步骤执行会话（``metadata.workflow``）始终不挂载该工具。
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
    WORKFLOW_VERSION,
    WorkflowInputRequiredError,
    WorkflowValidationError,
    input_fields,
    merge_form_input_values,
    sensitive_keys,
)

logger = logging.getLogger(__name__)


def _svc():
    """延迟导入：避免 core.tools.registry → workflow_tool → service → runner 的循环。"""
    from core.workflows import service, store
    return service, store


def _compact_item(item: dict[str, Any]) -> dict[str, Any]:
    """compact 输出：去掉长文本，只留定位与状态字段。"""
    keys = ("status", "run_id", "run_dir", "result_path", "duration_ms",
            "error", "blocked_reason", "session_id", "exec_id", "outdated",
            "result")
    out = {k: item[k] for k in keys if k in item}
    result = out.get("result")
    if isinstance(result, dict):
        out["result"] = {k: v for k, v in result.items() if k != "summary"}
    return out


class WorkflowTool(Tool):
    name = "workflow"
    prompt_snippet = (
        "工作流：list 找已有工作流，get 看定义/脚本状态/输入；run / run_step 运行；"
        "status / stop / send_to_user / fork；面板会话可 update / update_script / "
        "register / mark_stale / delete。"
    )
    prompt_guidelines = (
        "Use `workflow` only when the user explicitly asks to run, check, edit or debug a workflow; "
        "call list/get first to find the right workflow_id and read its input schema, never invent inputs.",
        "On Web, `workflow(action='run')` opens an input form whenever the workflow declares input fields "
        "(do not retry `run` yourself after it opens); pass known non-sensitive values via `inputs` for "
        "prefill. Never pass sensitive inputs (format password/secret or auto-detected) in `inputs` and "
        "never ask for passwords in plain chat — on non-Web channels missing sensitive inputs return "
        "need_secure_input; tell the user to run it from the Web UI.",
        "`workflow(action='run')` and run_step are asynchronous: they return immediately in the workflow's "
        "own conversation; do not poll status in a loop — the user is notified automatically when the run ends.",
    )
    description = (
        "Find, run, edit or debug workflows. In a workflow panel conversation the session is bound "
        "to a workflow, so workflow_id is optional. Edit/script actions (update, update_inputs, "
        "update_script, register, mark_stale, delete) are ONLY available in a workflow panel session "
        "and only for the workflow creator; other sessions can only run/check/fork.\n\n"
        "Actions (required): list, get, run, run_step, stop, status, fork, send_to_user; "
        "panel-only: update, update_inputs, update_script, register, mark_stale, delete.\n"
        "- update: change definition (name/description/input_schema/steps). Steps: "
        "executor \"script\" (default) | \"worker\" | \"lite\"; outputs = result JSON key names "
        "(not file paths); timeout_seconds 5-14400 (default 900). New script steps automatically "
        "get a blocked/TODO skeleton at .cili/workflows/{workflow_id}/steps/{step_id}/script.py; "
        "the response lists script paths and effective stats status.\n"
        "- update_script: params step, content. Writes the whole script.py after ast.parse syntax "
        "check (atomic). Scripts are local Python (unsandboxed); editing invalidates the script's "
        "registration (unverified) and requires register before running.\n"
        "- register: params step optional (omit = all script steps). Validates definitions + script "
        "syntax and writes hash baseline; clears stale/fail_count. register is the trust boundary: "
        "scripts only run when effective status is ok (unregistered/unverified/stale are refused).\n"
        "- mark_stale: params step, reason optional. Marks a script step stale (sticky until register).\n"
        "- get/status: return executor, effective stats (ok/unregistered/unverified/stale + "
        "stale_reason/fail_count/last_run), script_path, latest result/artifacts/run_dir, outdated. "
        "Pass compact=true to omit long text where supported.\n"
        "- run: params workflow_id, inputs {key: value} (non-sensitive only). Static gate runs first: "
        "if it fails (unregistered/unverified/stale script, syntax error, old definition, busy) returns "
        "a structured error without opening a form. On Web, if the workflow declares any inputs, run "
        "opens the run form (Await kind=workflow_inputs) for the user to fill/reuse saved secrets; "
        "do not retry run yourself. Non-Web: missing required non-sensitive inputs return "
        "missing_inputs; missing required sensitive inputs without saved values return "
        "need_secure_input (never ask for passwords in chat).\n"
        "- run_step: params step (index/name/id), workflow_id. Requires upstream sources done with "
        "readable results and required sensitive inputs available; allocates a new workflow_run_id/"
        "run_N/artifacts, re-runs only that step, marks downstream results outdated (outcome=partial). "
        "On Web missing required inputs are not collected by run_step (use run form first).\n"
        "- stop: request stop; running script process trees and step agents are stopped; stop does "
        "not count as failure.\n"
        "- fork: copy the workflow + scripts to your own account (runtime stats/secrets/runs are NOT "
        "copied; scripts are unregistered in the fork until you register).\n"
        "- send_to_user: send the deterministic summary.md to the current chat.\n\n"
        "Script contract (for update_script): script runs with cwd=workspace and context JSON on "
        "stdin {workflow:{id,name,run_id}, step:{id,name,run_id,timeout_seconds,run_dir}, workspace, "
        "inputs (typed + real sensitive values only here), upstream {step_id:{status,summary,result,"
        "run_dir,result_path,artifacts}}}; env CILI_WORKFLOW_ID/CILI_STEP_ID/CILI_RUN_ID/"
        "CILI_WORKFLOW_RUN_ID/CILI_RUN_DIR/CILI_ARTIFACTS_DIR/CILI_WORKSPACE. Write a flat "
        "result.json to CILI_RUN_DIR: required status (done|blocked) and summary; artifacts "
        "(workspace-relative POSIX paths to existing files, never .cili/runtime/); blocked_reason "
        "required when blocked; status=done must include every declared output key at top level. "
        "Never write passwords/sensitive values to logs/results/artifacts. Large outputs go to "
        "artifacts/ in CILI_ARTIFACTS_DIR. Script logs are redacted before persistence.\n\n"
        "input_schema: JSON Schema form (type=\"object\", properties + required). Field types: "
        "string (format \"textarea\" | \"password\" | \"secret\" | \"date\" | \"date-time\", or enum), "
        "array (items.enum multi-select), boolean, integer, number. Sensitive inputs (format password/"
        "secret; password-like keys/titles and paired account fields are auto-detected) are collected "
        "ONLY through the Web run form, stored only in runtime secrets.json, masked (***) everywhere "
        "else, and never returned to you or to agent steps; they cannot declare default and require "
        ">= 4 characters. Agent steps never receive their values (use script steps for credential work).\n\n"
        "Rules: never write .cili/workflows/ directly with file tools (use update/update_script); "
        "script steps run as local unsandboxed Python — only register scripts you intend to run; "
        "run/update/update_script/register/mark_stale/delete reject while running; delete only after "
        "explicit user confirmation; run only on explicit request and never invent inputs."
    )

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "get", "run", "run_step", "stop", "status",
                             "update", "update_inputs", "update_script",
                             "register", "mark_stale",
                             "delete", "fork", "send_to_user"],
                    "description": "Action to perform. REQUIRED.",
                },
                "step": {
                    "type": ["integer", "string"],
                    "description": "Step locator (0-based index, name, or step id) for "
                                   "run_step/update_script/register/mark_stale.",
                },
                "content": {
                    "type": "string",
                    "description": "update_script: full Python source of the step script.",
                },
                "reason": {
                    "type": "string",
                    "description": "mark_stale: optional reason.",
                },
                "compact": {
                    "type": "boolean",
                    "description": "get/status: omit step requirements/summaries for a quick check.",
                    "default": False,
                },
                "workflow_id": {
                    "type": "string",
                    "description": "Target workflow id (optional; omitted in a bound panel).",
                },
                "inputs": {
                    "type": "object",
                    "description": "run: {key: value} for non-sensitive inputs only; "
                                   "sensitive input keys are rejected.",
                },
                "name": {"type": "string", "description": "Workflow name (update)."},
                "description": {"type": "string", "description": "Workflow description (update)."},
                "input_schema": {
                    "type": "object",
                    "description": (
                        "Input form definition (update/update_inputs): JSON Schema object "
                        "with type=\"object\", properties and optional required. Property fields: "
                        "type/title/description/default/enum/format/items. string format: "
                        "textarea/password/secret/date/date-time; password-like fields and paired "
                        "account fields are auto-detected as sensitive (no default, min 4 chars). "
                        "array: items={type:\"string\", enum:[...]}. Also boolean/integer/number."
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
                                "enum": ["script", "worker", "lite"],
                            },
                            "reads": {
                                "type": "array",
                                "items": {"type": "string"},
                            },
                            "outputs": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Result JSON output key names (identifiers).",
                            },
                            "timeout_seconds": {
                                "type": "integer",
                                "minimum": 5,
                                "maximum": 14400,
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
                content: str | None = None,
                reason: str | None = None,
                compact: bool = False,
                **kwargs) -> ToolResult:
        action = str(action or "").strip()
        if not action:
            return ToolResult("Error: action is required", error=True)
        if isinstance(compact, str):
            compact = compact.strip().lower() not in ("false", "0", "no", "off")
        panel = self._panel_meta()
        service, _store = _svc()
        panel_id = str((panel or {}).get("workflow_id") or "")
        workflow_id = str(workflow_id or panel_id or "")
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
            if action == "update_script":
                if panel is None:
                    return ToolResult("Error: update_script 仅在工作流面板会话可用", error=True)
                return self._update_script(workflow_id, step, content)
            if action == "register":
                if panel is None:
                    return ToolResult("Error: register 仅在工作流面板会话可用", error=True)
                return self._register(workflow_id, step)
            if action == "mark_stale":
                if panel is None:
                    return ToolResult("Error: mark_stale 仅在工作流面板会话可用", error=True)
                return self._mark_stale(workflow_id, step, reason)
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
            return self._missing_inputs_error(exc)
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
                "outcome": st.get("outcome", ""),
                "workflow_run_id": st.get("workflow_run_id", ""),
                "input_fields": input_fields(wf.get("inputs")),
                "steps": len(wf.get("steps") or []),
                "owner_mine": (wf.get("owner") or {}).get("owner_mine"),
            })
        return ToolResult(json.dumps({"workflows": out}, ensure_ascii=False))

    def _script_rel_path(self, workflow_id: str, step_id: str) -> str:
        return f".cili/workflows/{workflow_id}/steps/{step_id}/script.py"

    def _step_meta(self, workflow_id: str, workflow, step_def) -> dict[str, Any]:
        from core.workflows import script_runtime as rt
        meta: dict[str, Any] = {
            "id": step_def.id,
            "executor": step_def.executor,
            "outputs": list(step_def.outputs),
            "timeout_seconds": step_def.timeout_seconds,
            "stats": rt.summarize_stats(self.workspace_uuid, workflow, step_def),
        }
        if step_def.executor == "script":
            meta["script_path"] = self._script_rel_path(workflow_id, step_def.id)
        return meta

    def _result_info(self, state_step) -> dict[str, Any] | None:
        if state_step is None or not state_step.result_path:
            return None
        if str(getattr(state_step, "status", "") or "") not in ("done", "blocked"):
            return None
        from pathlib import Path

        from core.workflows.result_contract import (
            RESULT_FILE_MAX_BYTES,
            parse_result_payload,
        )
        from core.ws.workspaces import get_workspace_cwd
        cwd = get_workspace_cwd(self.workspace_uuid)
        p = Path(state_step.result_path)
        if not p.is_absolute():
            p = Path(cwd) / p
        try:
            raw = p.read_bytes()[: RESULT_FILE_MAX_BYTES + 1]
            if len(raw) > RESULT_FILE_MAX_BYTES:
                return None
            data = parse_result_payload(raw)
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(data, dict) or data.get("status") not in ("done", "blocked"):
            return None
        return {
            "status": data.get("status"),
            "summary": str(data.get("summary") or ""),
            "artifacts": list(data.get("artifacts") or []),
            "run_dir": state_step.run_dir,
            "result_path": state_step.result_path,
        }

    def _enriched_item(self, workflow, step_def, state_step, *,
                       compact: bool) -> dict[str, Any]:
        from core.workflows import script_runtime as rt
        item = state_step.to_dict() if state_step is not None else {
            "status": "pending", "run_id": "", "run_dir": "", "result_path": "",
            "session_id": "", "executor": step_def.executor, "started_at": "",
            "finished_at": "", "duration_ms": 0, "summary": "", "error": "",
            "blocked_reason": "", "exec_id": "", "outdated": False,
            "phase": "", "current_tool": "", "iterations": 0,
        }
        item["executor"] = step_def.executor
        if state_step is not None:
            stats = rt.summarize_stats(
                self.workspace_uuid, workflow, step_def)
            if step_def.executor != "script":
                stats["iterations"] = int(state_step.iterations or 0)
            item["stats"] = stats
            result_info = self._result_info(state_step)
            if result_info is not None:
                item["result"] = result_info
        if compact:
            return _compact_item(item)
        return item

    def _get(self, workflow_id: str, compact: bool = False) -> ToolResult:
        service, store = _svc()
        workflow = service.get_workflow(self.workspace_uuid, workflow_id)
        state = service.get_state(self.workspace_uuid, workflow_id)
        definition = service.public_dict(workflow)
        if compact:
            definition["steps"] = [
                {
                    "id": s.id, "index": i, "name": s.name,
                    "executor": s.executor, "outputs": list(s.outputs),
                    "timeout_seconds": s.timeout_seconds,
                    **self._step_meta(workflow_id, workflow, s),
                }
                for i, s in enumerate(workflow.steps)
            ]
        else:
            definition["steps"] = [
                {**step_dict, **self._step_meta(workflow_id, workflow, step_def)}
                for step_dict, step_def in zip(definition.get("steps") or [], workflow.steps)
            ]
        items = {
            step_def.id: self._enriched_item(
                workflow, step_def, state.items.get(step_def.id), compact=compact)
            for step_def in workflow.steps
        }
        return ToolResult(json.dumps({
            "workflow": definition,
            "index": {s.id: i for i, s in enumerate(workflow.steps)},
            "state": {
                "status": state.status,
                "outcome": state.outcome,
                "workflow_run_id": state.workflow_run_id,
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
        payload: dict[str, Any] = {
            "version": WORKFLOW_VERSION,
            "name": old.name,
            "description": old.description,
            "inputs": old.inputs,
            "steps": [s.to_dict() for s in old.steps],
        }
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description
        if input_schema is not None:
            payload["inputs"] = input_schema
        if steps is not None:
            payload["steps"] = steps
        workflow = service.update_workflow(self.workspace_uuid, workflow_id, payload)
        if name and name != old.name:
            session = self.session
            if session is not None and hasattr(session, "rename"):
                try:
                    session.rename(f"[工作流面板] {workflow.name}")
                    if hasattr(session, "save"):
                        session.save()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[workflow] 同步会话名失败: %s", exc)
        scripts = []
        from core.workflows import script_runtime as rt
        for step_def in workflow.steps:
            if step_def.executor != "script":
                continue
            status, _stats = rt.effective_status(
                self.workspace_uuid, workflow, step_def)
            scripts.append({
                "step_id": step_def.id,
                "step_name": step_def.name,
                "script_path": self._script_rel_path(workflow.id, step_def.id),
                "stats_status": status,
            })
        return ToolResult(json.dumps({
            "ok": True,
            "workflow": workflow.to_dict(),
            "diff": _diff(old, workflow),
            "scripts": scripts,
        }, ensure_ascii=False))

    def _update_script(self, workflow_id: str, step: Any, content: Any) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        if step is None or step == "":
            return ToolResult("Error: update_script 需要 step（步骤序号/名称/id）", error=True)
        if not isinstance(content, str):
            return ToolResult("Error: update_script 需要 content 字符串（脚本全文）", error=True)
        _workflow, step_def, status = service.update_workflow_script(
            self.workspace_uuid, workflow_id, step, content)
        return ToolResult(json.dumps({
            "ok": True,
            "step_id": step_def.id,
            "step_name": step_def.name,
            "script_path": self._script_rel_path(workflow_id, step_def.id),
            "stats_status": status,
            "note": "脚本已保存；运行前需调用 workflow register（若为 stale 需先修复）",
        }, ensure_ascii=False))

    def _register(self, workflow_id: str, step: Any) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        registered = service.register_workflow_scripts(
            self.workspace_uuid, workflow_id,
            None if step in (None, "") else step)
        return ToolResult(json.dumps({
            "ok": True,
            "registered": registered,
        }, ensure_ascii=False))

    def _mark_stale(self, workflow_id: str, step: Any, reason: Any = None) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        if step is None or step == "":
            return ToolResult("Error: mark_stale 需要 step（步骤序号/名称/id）", error=True)
        workflow = service.get_workflow(self.workspace_uuid, workflow_id)
        index = service.resolve_step_index(workflow, step)
        step_def = workflow.steps[index]
        stats = service.mark_workflow_step_stale(
            self.workspace_uuid, workflow_id, step,
            str(reason or "") if reason is not None else "",
        )
        return ToolResult(json.dumps({
            "ok": True,
            "step_id": step_def.id,
            "step_name": step_def.name,
            "stale_reason": stats.get("stale_reason", ""),
            "note": "已标记 stale；修复并重新 register 前拒绝运行",
        }, ensure_ascii=False))

    def _run(self, workflow_id: str, inputs: Any = None) -> ToolResult:
        service, store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        workflow = service.get_workflow(self.workspace_uuid, workflow_id)
        values = inputs if isinstance(inputs, dict) else None
        # 敏感输入绝不接受经由模型工具参数传递（不回显值）
        if isinstance(values, dict):
            secret_keys = sensitive_keys(workflow)
            bad = sorted(str(k) for k in values if str(k) in secret_keys)
            if bad:
                return ToolResult(json.dumps({
                    "error": "sensitive_input_rejected",
                    "message": "inputs 不能包含敏感输入项：" + "、".join(bad)
                               + "；请在 Web 运行表单中填写",
                    "fields": bad,
                }, ensure_ascii=False), error=True)
        try:
            workflow = service.precheck_for_run(self.workspace_uuid, workflow_id)
        except service.WorkflowBusyError as exc:
            return ToolResult(json.dumps({
                "error": "busy", "message": str(exc),
            }, ensure_ascii=False), error=True)
        except WorkflowValidationError as exc:
            return ToolResult(json.dumps({
                "error": "static_gate", "message": str(exc),
            }, ensure_ascii=False), error=True)
        origin = str(getattr(self.session, "session_id", "") or "")
        if self._is_web_interface() and input_fields(workflow.inputs):
            existing = store.load_secrets(self.workspace_uuid, workflow_id)
            missing: list[str] = []
            try:
                merge_form_input_values(workflow, existing, values or {})
            except WorkflowInputRequiredError as exc:
                missing = [m.get("key") for m in (exc.missing or [])
                           if isinstance(m, dict) and m.get("key")]
            except WorkflowValidationError as exc:
                return ToolResult(f"Error: {exc}", error=True)
            return self._workflow_form_result(workflow, values, missing)
        try:
            state = service.run_workflow(self.workspace_uuid, workflow_id,
                                         inputs=values, origin_session_id=origin)
        except WorkflowInputRequiredError as exc:
            return self._missing_inputs_error(exc)
        except service.WorkflowBusyError as exc:
            return ToolResult(json.dumps({
                "error": "busy", "message": str(exc),
            }, ensure_ascii=False), error=True)
        return ToolResult(json.dumps({
            "ok": True, "status": "running",
            "workflow_id": workflow_id,
            "workflow_run_id": state.workflow_run_id,
            "conversation_session_id": state.panel_session_id,
            "note": "运行在独立的工作流对话中；不要轮询，完成后会自动通知。",
        }, ensure_ascii=False), meta=self._link_meta(workflow_id, state.panel_session_id))

    def _missing_inputs_error(self, exc: WorkflowInputRequiredError) -> ToolResult:
        missing = list(exc.missing or [])
        secret_missing = [
            item for item in missing
            if isinstance(item, dict)
            and (item.get("secret") or item.get("kind") == "password")
        ]
        if secret_missing:
            return ToolResult(json.dumps({
                "error": "need_secure_input",
                "message": "缺少必填敏感输入，请在 Web 界面打开该工作流运行表单填写"
                           "（不会在聊天中收集密码）",
                "secret_fields": [
                    {"key": item.get("key"), "label": item.get("label")}
                    for item in secret_missing
                ],
                "missing": missing,
            }, ensure_ascii=False), error=True)
        return ToolResult(json.dumps({
            "error": "missing_inputs",
            "message": str(exc),
            "missing": missing,
        }, ensure_ascii=False), error=True)

    def _workflow_form_result(self, workflow, values: dict | None,
                              missing: list[str]) -> ToolResult:
        """Web 运行表单占位（Await kind=workflow_inputs）；敏感值不预填/不回显。"""
        service, _store = _svc()
        props = (workflow.inputs.get("properties")
                 if isinstance(workflow.inputs, dict) else None)
        props = props if isinstance(props, dict) else {}
        initial: dict[str, Any] = {}
        if isinstance(values, dict):
            for field in input_fields(workflow.inputs):
                key = field["key"]
                if field.get("secret") or field.get("kind") == "password":
                    continue
                if key not in values or key not in props:
                    continue
                initial[key] = values[key]
        saved_keys = service.saved_secret_keys(self.workspace_uuid, workflow)
        payload = {
            "workflow_id": workflow.id,
            "workflow_name": workflow.name,
            "input_schema": workflow.inputs,
            "values": initial,
            "saved_secret_keys": saved_keys,
            "missing": missing,
            "steps": [
                {
                    "index": i,
                    "name": step.name,
                    "executor": step.executor,
                    "requirement": step.requirement,
                    "outputs": list(step.outputs),
                    "timeout_seconds": step.timeout_seconds,
                }
                for i, step in enumerate(workflow.steps)
            ],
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
            return ToolResult("Error: run_step 需要 step（步骤序号/名称/id）", error=True)
        teen = self._teen_gate()
        if teen:
            return teen
        state = service.run_workflow_step(
            self.workspace_uuid, workflow_id, step,
            origin_session_id=str(getattr(self.session, "session_id", "") or ""))
        return ToolResult(json.dumps({
            "ok": True, "status": state.status,
            "outcome": state.outcome,
            "workflow_run_id": state.workflow_run_id,
            "conversation_session_id": state.panel_session_id,
            "note": "只重跑了该步骤，下游已有结果标为过期（outcome=partial 时需按需重跑）",
        }, ensure_ascii=False), meta=self._link_meta(workflow_id, state.panel_session_id))

    def _stop(self, workflow_id: str) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        stopped = service.stop_workflow(self.workspace_uuid, workflow_id)
        return ToolResult(json.dumps({"ok": True, "stopped": stopped}, ensure_ascii=False))

    def _status(self, workflow_id: str, compact: bool = False) -> ToolResult:
        service, _store = _svc()
        workflow = service.get_workflow(self.workspace_uuid, workflow_id)
        state = service.get_state(self.workspace_uuid, workflow_id)
        items = []
        for index, step_def in enumerate(workflow.steps):
            state_step = state.items.get(step_def.id)
            item = {
                "index": index,
                "id": step_def.id,
                "name": step_def.name,
                "executor": step_def.executor,
                **self._step_meta(workflow_id, workflow, step_def),
                "outdated": bool(state_step.outdated) if state_step else False,
                "run_id": state_step.run_id if state_step else "",
                "run_dir": state_step.run_dir if state_step else "",
                "result_path": state_step.result_path if state_step else "",
                "status": state_step.status if state_step else "pending",
                "duration_ms": state_step.duration_ms if state_step else 0,
                "summary": (state_step.summary[:500] if state_step else ""),
                "error": (state_step.error[:500] if state_step else ""),
                "blocked_reason": (state_step.blocked_reason[:500] if state_step else ""),
            }
            if state_step is not None:
                result_info = self._result_info(state_step)
                if result_info is not None:
                    item["result"] = result_info
            if compact:
                item.pop("summary", None)
                if isinstance(item.get("result"), dict):
                    item["result"] = {
                        k: v for k, v in item["result"].items() if k != "summary"
                    }
            items.append(item)
        return ToolResult(json.dumps({
            "status": state.status,
            "outcome": state.outcome,
            "workflow_run_id": state.workflow_run_id,
            "started_at": state.started_at,
            "finished_at": state.finished_at,
            "current_index": state.current_index,
            "conversation_session_id": state.panel_session_id,
            "results_dir": state.results_dir,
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
            "note": "已复制到你名下（脚本已复制但未注册，需重新 register；敏感输入需重新填写）。",
        }, ensure_ascii=False))

    def _delete(self, workflow_id: str) -> ToolResult:
        service, _store = _svc()
        teen = self._teen_gate()
        if teen:
            return teen
        panel = self._panel_meta() or {}
        bound = str(panel.get("workflow_id") or "")
        session = self.session
        current_session_id = getattr(session, "session_id", "") or ""
        service.delete_workflow(
            self.workspace_uuid, workflow_id,
            keep_session_id=current_session_id if bound == workflow_id else "")
        if bound and bound == workflow_id:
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
    if [s.executor for s in old.steps] != [s.executor for s in new.steps]:
        parts.append("执行器已更新")
    if [s.outputs for s in old.steps] != [s.outputs for s in new.steps]:
        parts.append("输出键已更新")
    if [s.timeout_seconds for s in old.steps] != [s.timeout_seconds for s in new.steps]:
        parts.append("超时已更新")
    return "；".join(parts) or "无变化"
