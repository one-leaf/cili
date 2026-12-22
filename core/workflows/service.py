"""工作流服务：CRUD、运行前静态门、运行/停止、状态读取。"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Any

from core.event_bus import get_event_bus
from core.fs_utils import atomic_write_text, is_path_within
from core.session.session_owner import is_mine, owner_fields, owner_label
from core.workflows import runner as runner_mod
from core.workflows import script_runtime as rt
from core.workflows import store
from core.workflows.model import (
    MAX_WORKFLOW_NAME,
    MIN_SENSITIVE_LEN,
    SECRET_MASK,
    WORKFLOW_VERSION,
    Workflow,
    WorkflowInputRequiredError,
    WorkflowState,
    WorkflowValidationError,
    input_fields,
    is_short_id,
    merge_form_input_values,
    merge_run_inputs,
    resolve_step_index,
    sensitive_keys,
    validate_run_inputs,
)
from core.workflows.result_contract import (
    RESULT_FILE_MAX_BYTES,
    parse_result_payload,
)
from core.ws.workspaces import get_workspace_cwd

logger = logging.getLogger(__name__)

DRAFT_WORKFLOW_NAME = "未命名工作流"


class WorkflowBusyError(RuntimeError):
    """工作流正在运行或调度未就绪。"""


class WorkflowNotFoundError(LookupError):
    """工作流不存在。"""


class WorkflowForbiddenError(PermissionError):
    """不是创建者，不允许修改/删除。"""


def public_dict(workflow: Workflow) -> dict[str, Any]:
    """对外序列化：定义 + 归属字段（owner_mine / owner_label）。"""
    return {**workflow.to_dict(), "owner": owner_fields(workflow.owner)}


def _script_rel_path(workspace_uuid: str, workflow_id: str, step_id: str) -> str:
    cwd = Path(get_workspace_cwd(workspace_uuid)).resolve()
    path = store.script_path(workspace_uuid, workflow_id, step_id).resolve()
    try:
        return path.relative_to(cwd).as_posix()
    except ValueError:
        return path.as_posix()


def public_workflow(workspace_uuid: str, workflow: Workflow) -> dict[str, Any]:
    """Web 用工作流序列化：定义字段 + 脚本步骤路径与有效 stats 摘要。"""
    data = public_dict(workflow)
    steps = []
    for raw, step_def in zip(data.get("steps") or [], workflow.steps):
        entry = dict(raw)
        if step_def.executor == "script":
            entry["script_path"] = _script_rel_path(
                workspace_uuid, workflow.id, step_def.id)
            entry["stats"] = rt.summarize_stats(workspace_uuid, workflow, step_def)
        steps.append(entry)
    data["steps"] = steps
    return data


def saved_secret_keys(workspace_uuid: str, workflow: Workflow) -> list[str]:
    """已保存且可复用的敏感输入 key 名（只返回 key，不含值）。"""
    try:
        secrets = store.load_secrets(workspace_uuid, workflow.id)
    except Exception:  # noqa: BLE001
        secrets = {}
    sensitive = sensitive_keys(workflow)
    return [
        field["key"] for field in input_fields(workflow.inputs)
        if field["key"] in sensitive
        and isinstance(secrets.get(field["key"]), str)
        and len(secrets[field["key"]]) >= MIN_SENSITIVE_LEN
        and secrets[field["key"]] != SECRET_MASK
    ]


def public_step_result(
    workspace_uuid: str, step_def, state_step,
) -> dict[str, Any] | None:
    """步骤结果摘要（供详情/卡片展示）；结果文件无效时返回 None。"""
    if state_step is None or not state_step.result_path:
        return None
    if str(getattr(state_step, "status", "") or "") not in ("done", "blocked"):
        return None
    cwd = Path(get_workspace_cwd(workspace_uuid))
    path = Path(state_step.result_path)
    if not path.is_absolute():
        path = cwd / path
    try:
        raw = path.read_bytes()[: RESULT_FILE_MAX_BYTES + 1]
        if len(raw) > RESULT_FILE_MAX_BYTES:
            return None
        data = parse_result_payload(raw)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict) or data.get("status") not in ("done", "blocked"):
        return None
    outputs = {
        key: data[key] for key in step_def.outputs if key in data
    } if step_def is not None else {}
    artifacts = data.get("artifacts")
    return {
        "status": data.get("status"),
        "summary": str(data.get("summary") or ""),
        "outputs": outputs,
        "artifacts": list(artifacts) if isinstance(artifacts, list) else [],
        "run_dir": state_step.run_dir,
        "result_path": state_step.result_path,
    }


def public_state_dict(
    workspace_uuid: str, workflow: Workflow, state: WorkflowState,
) -> dict[str, Any]:
    """Web 用状态序列化：步骤补 executor / stats / result / 证据路径。"""
    data = state.to_dict()
    items: dict[str, Any] = {}
    for step_def in workflow.steps:
        state_step = state.items.get(step_def.id)
        if state_step is None:
            continue
        item = dict(data.get("items", {}).get(step_def.id) or {})
        item["executor"] = step_def.executor
        stats = rt.summarize_stats(workspace_uuid, workflow, step_def)
        if step_def.executor != "script":
            # 代理步骤恢复卡片时前端按 stats.iterations 还原轮次统计
            stats["iterations"] = int(state_step.iterations or 0)
        item["stats"] = stats
        result = public_step_result(workspace_uuid, step_def, state_step)
        if result is not None:
            item["result"] = result
        if state_step.run_dir:
            run_dir = state_step.run_dir.rstrip("/")
            item["log_path"] = f"{run_dir}/log.txt"
            item["meta_path"] = f"{run_dir}/meta.json"
        items[step_def.id] = item
    data["items"] = items
    return data


def _assert_owner_metadata(owner: dict[str, Any] | None) -> None:
    if is_mine(owner) is False:
        label = owner_label(owner) or "其他节点"
        raise WorkflowForbiddenError(
            f"这是 {label} 创建的工作流，不能修改；可以先复制一份再改")


def _assert_owner(workflow: Workflow) -> None:
    _assert_owner_metadata(workflow.owner)


def _publish_changed(workspace_uuid: str, workflow_id: str, action: str) -> None:
    """广播工作流变更。只在写盘成功后调用，前端据此刷新而不是推断 LLM 是否成功。"""
    get_event_bus().publish({
        "type": "workflow_changed",
        "workspace_uuid": workspace_uuid,
        "workflow_id": workflow_id,
        "action": action,
    })


def _publish_files_changed(workspace_uuid: str, session_id: str = "") -> None:
    get_event_bus().publish({
        "type": "files_changed",
        "workspace_uuid": workspace_uuid,
        "session_id": session_id,
        "tool": "workflow",
    })


def list_workflows(workspace_uuid: str = "") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in store.list_workflows(workspace_uuid):
        workflow_id = str(item["workflow"].get("id") or "")
        workflow = store.load_workflow(workspace_uuid, workflow_id, warn=False)
        if workflow is None:
            continue
        state = store.load_state(workspace_uuid, workflow_id)
        if (state.status == "running"
                and not runner_mod.is_workflow_running(workspace_uuid, workflow_id)):
            _mark_interrupted(workspace_uuid, workflow_id, state)
            state = store.load_state(workspace_uuid, workflow_id)
        out.append({
            "workflow": public_workflow(workspace_uuid, workflow),
            "state": public_state_dict(workspace_uuid, workflow, state),
            "saved_secret_keys": saved_secret_keys(workspace_uuid, workflow),
        })
    return out


def get_workflow(workspace_uuid: str, workflow_id: str) -> Workflow:
    workflow = store.load_workflow(workspace_uuid, workflow_id, warn=False)
    if workflow is None:
        if is_short_id(workflow_id) and store.workflow_path(workspace_uuid, workflow_id).exists():
            raise WorkflowValidationError(
                "工作流定义无效或为旧版本（需要 version: 3），请删除后重建")
        raise WorkflowNotFoundError("工作流不存在")
    return workflow


def get_or_create_draft(workspace_uuid: str) -> Workflow:
    """新建工作流的空草稿：复用现有 0 步草稿，避免重复堆积。"""
    with store.store_lock():
        for item in store.list_workflows(workspace_uuid):
            data = item.get("workflow") or {}
            if data.get("hidden") or data.get("steps"):
                continue
            workflow = store.load_workflow(workspace_uuid, str(data.get("id") or ""))
            if workflow is None or workflow.steps:
                continue
            # 别人的草稿不复用（否则新建后无法修改）
            if is_mine(workflow.owner) is False:
                continue
            # 只复用「原样未动」的草稿；用户改过名称/描述/输入项就另建，避免覆盖。
            if (workflow.name != DRAFT_WORKFLOW_NAME
                    or workflow.description or workflow.inputs):
                continue
            return workflow
        return create_workflow(workspace_uuid, {
            "version": WORKFLOW_VERSION,
            "name": DRAFT_WORKFLOW_NAME,
            "description": "",
            "steps": [],
        })


def get_state(workspace_uuid: str, workflow_id: str) -> WorkflowState:
    get_workflow(workspace_uuid, workflow_id)
    state = store.load_state(workspace_uuid, workflow_id)
    if state.status == "running" and not runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        _mark_interrupted(workspace_uuid, workflow_id, state)
    return state


def collect_result_files(workspace_uuid: str, workflow_id: str) -> list[dict[str, str]]:
    """用户可见结果只有一个：工作流主目录下的 summary.md。"""
    state = store.load_state(workspace_uuid, workflow_id)
    if not state.results_dir:
        return []
    cwd = Path(get_workspace_cwd(workspace_uuid))
    path = cwd / state.results_dir / "summary.md"
    try:
        resolved = path.resolve()
        inside = is_path_within(str(resolved), str(cwd.resolve()))
    except (OSError, ValueError):
        return []
    if not inside or not resolved.is_file():
        return []
    return [{"path": str(resolved), "note": "运行总结"}]


def _mark_interrupted(workspace_uuid: str, workflow_id: str, state: WorkflowState) -> None:
    """运行中但进程内没有 runner → 标记中断并写收件箱。"""
    from core.time_utils import now_str
    state.status = "interrupted"
    state.outcome = "interrupted"
    state.finished_at = now_str()
    for step in state.items.values():
        if step.status == "running":
            step.status = "interrupted"
            step.phase = ""
            step.current_tool = ""
    store.save_state(workspace_uuid, workflow_id, state)
    _publish_changed(workspace_uuid, workflow_id, "interrupted")

    # 进程重启导致的中断也要进收件箱（与 runner 正常终态通知同一模型）。
    try:
        from core.inbox import MAX_SYSTEM_BODY_CHARS, get_inbox_store
        from core.ws.workspaces import get_workspace_meta

        workflow = store.load_workflow(workspace_uuid, workflow_id)
        name = workflow.name if workflow else workflow_id
        workspace_name = str(
            get_workspace_meta(workspace_uuid).get("workspace_name") or ""
        )
        run_key = state.finished_at or "unknown"
        get_inbox_store().add(
            f"工作流「{name}」已中断",
            "进程重启，运行被中断。",
            level="warning",
            source_type="workflow",
            workspace_uuid=workspace_uuid,
            workspace_name=workspace_name,
            session_id=str(state.origin_session_id or state.panel_session_id or ""),
            dedupe_key=f"workflow:{workspace_uuid}:{workflow_id}:{run_key}",
            payload={
                "workflow_id": workflow_id,
                "status": "interrupted",
                "outcome": "interrupted",
                "results_dir": state.results_dir,
            },
            max_body_chars=MAX_SYSTEM_BODY_CHARS,
        )
        if workflow is not None:
            _rewrite_summary(workspace_uuid, workflow, state)
    except Exception:  # noqa: BLE001 —— 通知失败不影响中断标记
        logger.warning("[workflow] 写中断收件箱失败: %s", workflow_id, exc_info=True)


def _rewrite_summary(workspace_uuid: str, workflow: Workflow,
                     state: WorkflowState) -> None:
    """中断恢复时按当前状态重渲染 summary.md（best-effort）。"""
    try:
        from core.workflows.summary import render_summary
        cwd = Path(get_workspace_cwd(workspace_uuid))
        results: dict[str, dict[str, Any] | None] = {}
        for step_def in workflow.steps:
            item = state.items.get(step_def.id)
            result = None
            if item is not None and item.result_path:
                path = cwd / item.result_path
                try:
                    raw = path.read_bytes()[: RESULT_FILE_MAX_BYTES + 1]
                    if len(raw) <= RESULT_FILE_MAX_BYTES:
                        data = parse_result_payload(raw)
                        result = data if isinstance(data, dict) else None
                except Exception:  # noqa: BLE001
                    result = None
            results[step_def.id] = result
        from core.workflows.result_contract import normalize_secret_values
        secrets = normalize_secret_values(
            store.load_secrets(workspace_uuid, workflow.id))
        rel = state.results_dir or rt.results_dir_rel(workflow)
        root = cwd / rel
        root.mkdir(parents=True, exist_ok=True)
        text = render_summary(workflow, state, results, secrets=secrets)
        atomic_write_text(root / "summary.md", text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[workflow] 重写中断 summary 失败: %s", exc)


def _ensure_script_skeletons(workspace_uuid: str, workflow: Workflow) -> None:
    """为 executor=script 且脚本文件不存在的步骤生成 blocked 骨架（不覆盖已有）。"""
    for step in workflow.steps:
        if step.executor != "script":
            continue
        path = store.script_path(workspace_uuid, workflow.id, step.id)
        if path.is_file():
            continue
        atomic_write_text(path, rt.render_script_template(step))


def create_workflow(workspace_uuid: str, payload: dict[str, Any]) -> Workflow:
    with store.store_lock():
        workflow = store.create_workflow(workspace_uuid, payload)
        _ensure_script_skeletons(workspace_uuid, workflow)
    _publish_changed(workspace_uuid, workflow.id, "created")
    return workflow


def update_workflow(workspace_uuid: str, workflow_id: str, payload: dict[str, Any]) -> Workflow:
    """只改定义，不动上次运行状态；脚本定义改动使有效状态变为 unverified。"""
    _assert_owner(get_workflow(workspace_uuid, workflow_id))
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行，无法修改")
    with store.store_lock():
        workflow = store.update_workflow(workspace_uuid, workflow_id, payload)
        _ensure_script_skeletons(workspace_uuid, workflow)
        store.prune_secrets(workspace_uuid, workflow_id, sensitive_keys(workflow))
    _publish_changed(workspace_uuid, workflow_id, "updated")
    return workflow


def set_hidden(workspace_uuid: str, workflow_id: str, hidden: bool) -> Workflow:
    """设置侧栏隐藏状态（允许运行中操作，不影响执行）；hidden 是共享定义字段。"""
    _assert_owner(get_workflow(workspace_uuid, workflow_id))
    with store.store_lock():
        workflow = store.set_hidden(workspace_uuid, workflow_id, hidden)
    _publish_changed(workspace_uuid, workflow_id, "updated")
    return workflow


def delete_workflow(workspace_uuid: str, workflow_id: str,
                    *, keep_session_id: str = "") -> None:
    workflow = store.load_workflow(workspace_uuid, workflow_id, warn=False)
    if workflow is not None:
        _assert_owner(workflow)
    else:
        # 旧版/损坏定义也必须可彻底删除：归属取原始 JSON，未归属旧数据放行
        raw = store.read_raw_workflow(workspace_uuid, workflow_id)
        owner = raw.get("owner")
        _assert_owner_metadata(owner if isinstance(owner, dict) else None)
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行，无法删除")
    with store.store_lock():
        if not store.delete_workflow(workspace_uuid, workflow_id):
            raise WorkflowNotFoundError("工作流不存在")
    from core.workflows.sessions import purge_workflow_sessions
    purge_workflow_sessions(
        workspace_uuid, workflow_id, keep_session_id=keep_session_id)
    _publish_changed(workspace_uuid, workflow_id, "deleted")
    _publish_files_changed(workspace_uuid)


# ── 运行前静态门（工具与服务共用） ──────────────────────────


def precheck_for_run(workspace_uuid: str, workflow_id: str, *,
                     step_index: int | None = None) -> Workflow:
    """静态门：定义可加载、有步骤、未运行中、脚本存在/语法/有效状态 ok。

    失败抛 WorkflowValidationError / WorkflowBusyError；不弹表单、不启动运行器。
    """
    workflow = get_workflow(workspace_uuid, workflow_id)
    if not workflow.steps:
        raise WorkflowValidationError("工作流还没有步骤，请先在对话里描述需求并生成步骤")
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行")
    indexes = [step_index] if step_index is not None else None
    errors = rt.static_precheck(workspace_uuid, workflow, indexes)
    if errors:
        raise WorkflowValidationError("\n".join(errors))
    return workflow


def _source_result_ready(workspace_uuid: str, state: WorkflowState,
                         src_step) -> str:
    """检查上游步骤最新结果存在且 done；返回错误文本（空=就绪）。"""
    item = state.items.get(src_step.id)
    status = item.status if item is not None else "pending"
    if item is None or status != "done" or not item.result_path:
        return f"上游步骤「{src_step.name}」尚未成功完成（当前状态：{status}）"
    cwd = Path(get_workspace_cwd(workspace_uuid))
    path = Path(item.result_path)
    if not path.is_absolute():
        path = cwd / path
    try:
        raw = path.read_bytes()[: RESULT_FILE_MAX_BYTES + 1]
        if len(raw) > RESULT_FILE_MAX_BYTES:
            return f"上游步骤「{src_step.name}」结果文件超过大小上限"
        data = parse_result_payload(raw)
    except Exception as exc:  # noqa: BLE001
        return f"上游步骤「{src_step.name}」结果不可用：{exc}"
    if data.get("status") != "done":
        return f"上游步骤「{src_step.name}」最新结果状态为 {data.get('status')!r}"
    return ""


def _effective_inputs_for_rerun(workspace_uuid: str, workflow: Workflow,
                                state: WorkflowState) -> dict[str, Any]:
    """单步重跑使用上次可见输入 + runtime secrets 合并并校验。"""
    secrets_map = store.load_secrets(workspace_uuid, workflow.id)
    effective = merge_run_inputs(workflow, state.run_inputs or {}, secrets_map)
    secret_keys = sensitive_keys(workflow)
    for key in secret_keys:
        if effective.get(key) == SECRET_MASK:
            effective.pop(key, None)
    missing_secret: list[str] = []
    for spec in input_fields(workflow.inputs):
        key = spec["key"]
        if key not in secret_keys or not spec.get("required"):
            continue
        value = effective.get(key)
        if (not isinstance(value, str) or len(value) < MIN_SENSITIVE_LEN
                or value == SECRET_MASK):
            missing_secret.append(str(spec.get("label") or key))
    if missing_secret:
        raise WorkflowValidationError(
            "缺少必填敏感输入：" + "、".join(missing_secret)
            + "；请先在 Web 运行表单填写并完成一次运行")
    try:
        validate_run_inputs(workflow, effective)
    except WorkflowInputRequiredError as exc:
        raise WorkflowValidationError(str(exc)) from exc
    return effective


def run_workflow(workspace_uuid: str, workflow_id: str,
                 inputs: dict | None = None, origin_session_id: str = "",
                 clear_secrets: list[str] | None = None) -> WorkflowState:
    # 预检、落盘 secrets/state 与启动占位必须串行：否则两个并发 run 都能通过
    # busy 预检，后启动失败者的回滚会覆盖先启动者的状态与密钥。
    with runner_mod.workflow_start_lock(workspace_uuid, workflow_id):
        workflow = precheck_for_run(workspace_uuid, workflow_id)
        existing_secrets = store.load_secrets(workspace_uuid, workflow_id)
        visible_inputs, merged_secrets, _effective = merge_form_input_values(
            workflow, existing_secrets, inputs or {}, clear_secrets)
        state = store.load_state(workspace_uuid, workflow_id)
        old_secrets = dict(existing_secrets)
        old_state = state.to_dict()
        state.origin_session_id = (
            origin_session_id or state.origin_session_id or state.panel_session_id)
        store.save_secrets(workspace_uuid, workflow_id, merged_secrets)
        store.save_state(workspace_uuid, workflow_id, state)
        started = runner_mod.start_workflow_runner(
            workspace_uuid, workflow, state, inputs=visible_inputs,
            origin_session_id=state.origin_session_id)
        if started is None:
            # 启动失败（并发占位）：恢复旧状态与密钥，不破坏旧运行数据
            try:
                store.save_secrets(workspace_uuid, workflow_id, old_secrets)
                store.save_state(workspace_uuid, workflow_id,
                                 WorkflowState.from_dict(old_state))
            except Exception:  # noqa: BLE001
                logger.warning(
                    "[workflow] 启动失败回滚状态失败: %s", workflow_id, exc_info=True)
            raise WorkflowBusyError("工作流正在运行或启动失败")
        _publish_changed(workspace_uuid, workflow_id, "run_started")
        return store.load_state(workspace_uuid, workflow_id)


def is_workflow_running(workspace_uuid: str, workflow_id: str) -> bool:
    """工作流当前是否有运行中的任务（供运行表单等调用方预检）。"""
    return runner_mod.is_workflow_running(workspace_uuid, workflow_id)


def run_workflow_step(workspace_uuid: str, workflow_id: str,
                      step: Any, origin_session_id: str = "") -> WorkflowState:
    """只重跑某一步：目标步新 run_N/artifacts，后续步骤标 outdated。"""
    with runner_mod.workflow_start_lock(workspace_uuid, workflow_id):
        workflow = get_workflow(workspace_uuid, workflow_id)
        if not workflow.steps:
            raise WorkflowValidationError("工作流还没有步骤")
        index = resolve_step_index(workflow, step)
        precheck_for_run(workspace_uuid, workflow_id, step_index=index)
        state = store.load_state(workspace_uuid, workflow_id)
        step_def = workflow.steps[index]
        # 上游 sources 最新结果必须都 done 且结果文件可读
        for src_id in step_def.sources:
            src_def = workflow.get(src_id)
            if src_def is None:
                raise WorkflowValidationError(f"上游步骤不存在：{src_id}")
            err = _source_result_ready(workspace_uuid, state, src_def)
            if err:
                raise WorkflowValidationError(err)
        _effective_inputs_for_rerun(workspace_uuid, workflow, state)
        state.origin_session_id = (
            origin_session_id or state.origin_session_id or state.panel_session_id)
        store.save_state(workspace_uuid, workflow_id, state)
        started = runner_mod.start_workflow_step_runner(
            workspace_uuid, workflow, state, index)
        if started is None:
            raise WorkflowBusyError("工作流正在运行或启动失败")
        _publish_changed(workspace_uuid, workflow_id, "step_started")
        return store.load_state(workspace_uuid, workflow_id)


_COPY_SUFFIX_RE = re.compile(r"（副本(?: \d+)?）$")


def _copy_name(base: str, existing: set[str]) -> str:
    """副本名：去掉已有副本后缀，再追加「（副本）」「（副本 2）」直到不重名。"""
    stem = _COPY_SUFFIX_RE.sub("", base).strip() or base
    index = 1
    while True:
        suffix = "（副本）" if index == 1 else f"（副本 {index}）"
        candidate = stem[: max(1, MAX_WORKFLOW_NAME - len(suffix))] + suffix
        if candidate not in existing:
            return candidate
        index += 1


def fork_workflow(workspace_uuid: str, workflow_id: str) -> Workflow:
    """复制一份到自己名下：定义与步骤脚本原样保留，不复制 runtime 状态/密钥/统计。"""
    source = get_workflow(workspace_uuid, workflow_id)
    existing = {
        str(item.get("workflow", {}).get("name") or "")
        for item in store.list_workflows(workspace_uuid)
    }
    name = _copy_name(source.name, existing)
    forked = create_workflow(workspace_uuid, {
        "version": WORKFLOW_VERSION,
        "name": name,
        "description": source.description,
        "inputs": source.inputs,
        "steps": [step.to_dict() for step in source.steps],
    })
    # 脚本属于定义：覆盖新工作流里自动生成的骨架为源脚本；不复制 runtime
    for step in source.steps:
        if step.executor != "script":
            continue
        src_path = store.script_path(workspace_uuid, source.id, step.id)
        if not src_path.is_file():
            continue
        dst_path = store.script_path(workspace_uuid, forked.id, step.id)
        try:
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_path, dst_path)
        except OSError as exc:
            logger.warning("[workflow] fork 复制脚本失败: %s/%s: %s",
                           source.id, step.id, exc)
    return forked


def update_workflow_script(workspace_uuid: str, workflow_id: str, step: Any,
                           content: str) -> tuple[Workflow, Any, str]:
    """面板/创建者整文件写入脚本：语法校验 + 原子写；统计状态按哈希失效。"""
    workflow = get_workflow(workspace_uuid, workflow_id)
    _assert_owner(workflow)
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行，无法修改脚本")
    index = resolve_step_index(workflow, step)
    step_def = workflow.steps[index]
    rt.write_step_script(workspace_uuid, workflow, step_def, content)
    status, _stats = rt.effective_status(workspace_uuid, workflow, step_def)
    _publish_changed(workspace_uuid, workflow_id, "updated")
    return workflow, step_def, status


def register_workflow_scripts(workspace_uuid: str, workflow_id: str,
                              step: Any = None) -> list[dict[str, Any]]:
    """注册脚本步骤（指定 step 或全部脚本步骤）；全量校验通过后才落盘。"""
    workflow = get_workflow(workspace_uuid, workflow_id)
    _assert_owner(workflow)
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行，无法注册脚本")
    targets = None
    if step is not None and step != "":
        index = resolve_step_index(workflow, step)
        targets = [workflow.steps[index]]
    result = rt.register_steps(workspace_uuid, workflow, targets)
    _publish_changed(workspace_uuid, workflow_id, "updated")
    return result


def mark_workflow_step_stale(workspace_uuid: str, workflow_id: str, step: Any,
                             reason: str = "") -> dict[str, Any]:
    """手动把脚本步骤标记为 stale（面板/创建者限定）。"""
    workflow = get_workflow(workspace_uuid, workflow_id)
    _assert_owner(workflow)
    if runner_mod.is_workflow_running(workspace_uuid, workflow_id):
        raise WorkflowBusyError("工作流正在运行，无法标记失效")
    index = resolve_step_index(workflow, step)
    stats = rt.mark_stale(workspace_uuid, workflow, workflow.steps[index], reason)
    _publish_changed(workspace_uuid, workflow_id, "updated")
    return stats


def stop_workflow(workspace_uuid: str, workflow_id: str) -> bool:
    get_workflow(workspace_uuid, workflow_id)
    stopped = runner_mod.stop_workflow_runner(workspace_uuid, workflow_id)
    if stopped:
        _publish_changed(workspace_uuid, workflow_id, "stopped")
    return stopped
