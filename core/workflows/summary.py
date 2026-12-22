"""工作流确定性 summary.md 渲染（无 LLM）。

输入：Workflow 定义、WorkflowState、步骤结果映射（step_id -> 已校验 result 字典）。
所有输出文本统一过敏感值脱敏；同输入同输出（不写当前时间）。
"""

from __future__ import annotations

import json
from typing import Any

from core.workflows.result_contract import redact_text

STATUS_LABELS = {
    "done": "完成",
    "completed": "完成",
    "blocked": "受阻",
    "failed": "失败",
    "stopped": "已停止",
    "interrupted": "已中断",
    "running": "运行中",
    "pending": "未运行",
    "idle": "未运行",
}
OUTCOME_LABELS = {
    "done": "完成",
    "completed": "完成",
    "blocked": "受阻",
    "failed": "失败",
    "stopped": "已停止",
    "interrupted": "已中断",
    "partial": "部分完成（存在未重跑的下游步骤）",
    "running": "运行中",
    "idle": "未运行",
}
_STEP_STATUS_LABELS = STATUS_LABELS
_VALUE_MAX_CHARS = 200


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _format_input_value(value: Any) -> str:
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, list):
        return "、".join(str(item) for item in value)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _input_rows(workflow: Any, state: Any) -> list[str]:
    schema = _get(workflow, "inputs") or {}
    props = schema.get("properties") if isinstance(schema, dict) else {}
    run_inputs = _get(state, "run_inputs") or {}
    rows: list[str] = []
    if not isinstance(props, dict):
        return rows
    for key, prop in props.items():
        if key not in run_inputs:
            continue
        value = run_inputs.get(key)
        if value is None or value == "" or value == []:
            continue
        label = key
        if isinstance(prop, dict):
            label = str(prop.get("title") or key)
        rows.append(f"- {label}：{_format_input_value(value)}")
    return rows


def _compact_value(value: Any) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) > _VALUE_MAX_CHARS:
        text = text[:_VALUE_MAX_CHARS] + "…"
    return text


def _item_map(state: Any) -> dict[str, Any]:
    items = _get(state, "items") or {}
    return items if isinstance(items, dict) else {}


def _step_status(step_def: Any, result: dict[str, Any] | None, item: Any) -> str:
    # 以 state 中的步骤终态为准：失败/停止步骤即使残留 result.json，也不得按
    # 结果文件里的 status 被误报为完成。
    status = str(_get(item, "status", "") or "")
    if status == "completed":
        return "done"
    if status:
        return status
    if isinstance(result, dict) and result.get("status") in ("done", "blocked"):
        return str(result["status"])
    return "pending"


def _duration_text(state: Any, items: Any) -> str:
    total = _get(state, "duration_ms")
    if isinstance(total, (int, float)) and total > 0:
        return _fmt_duration(int(total))
    durations = [
        _get(item, "duration_ms", 0) for item in (items.values() if isinstance(items, dict) else [])
    ]
    numeric = [int(value) for value in durations if isinstance(value, (int, float)) and value > 0]
    if numeric:
        return _fmt_duration(sum(numeric))
    return ""


def _fmt_duration(ms: int) -> str:
    if ms < 1000:
        return f"{ms} ms"
    seconds = ms / 1000
    if seconds < 60:
        return f"{seconds:.1f} s"
    minutes, sec = divmod(int(seconds), 60)
    return f"{minutes} 分 {sec} 秒"


def render_summary(
    workflow: Any,
    state: Any,
    results: dict[str, dict[str, Any] | None] | None = None,
    *,
    secrets: Any = None,
) -> str:
    """按已校验结果渲染确定性 summary.md 文本。"""
    results = results or {}
    items = _item_map(state)
    outcome_raw = str(_get(state, "outcome", "") or _get(state, "status", "") or "")
    outcome = OUTCOME_LABELS.get(outcome_raw, outcome_raw or "未知")
    lines: list[str] = [f"# {_get(workflow, 'name', '工作流')}", ""]
    description = str(_get(workflow, "description", "") or "").strip()
    if description:
        lines += [description, ""]
    lines.append(f"- 状态：{outcome}")
    run_id = str(_get(state, "workflow_run_id", "") or "")
    if run_id:
        lines.append(f"- 运行编号：{run_id}")
    started = str(_get(state, "started_at", "") or "")
    finished = str(_get(state, "finished_at", "") or "")
    if started:
        lines.append(f"- 开始：{started}")
    if finished:
        lines.append(f"- 结束：{finished}")
    duration = _duration_text(state, items)
    if duration:
        lines.append(f"- 耗时：{duration}")
    lines += ["", "## 运行参数", ""]
    rows = _input_rows(workflow, state)
    lines += rows or ["（无）"]
    lines += ["", "## 步骤", ""]

    steps = list(_get(workflow, "steps", []) or [])
    last_final = ""
    for index, step_def in enumerate(steps, 1):
        sid = str(_get(step_def, "id", "") or "")
        name = str(_get(step_def, "name", "") or sid)
        executor = str(_get(step_def, "executor", "") or "")
        item = items.get(sid)
        result = results.get(sid)
        if not isinstance(result, dict):
            result = None
        status_key = _step_status(step_def, result, item)
        # 仅已交付（done/blocked）的步骤展示结果字段；失败/停止步骤的结果文件
        # 可能是脚本原样写出的未接受内容，只保留证据链接。
        if status_key not in ("done", "blocked"):
            result = None
        label = _STEP_STATUS_LABELS.get(status_key, status_key)
        outdated = bool(_get(item, "outdated", False))
        outdated_note = "\n\n> 注意：该步骤已过期，结果可能过期。" if outdated else ""
        title_status = label + ("（已过期，下游未重跑）" if outdated else "")
        lines.append(f"### {index}. {name}（{executor}）— {title_status}")
        step_run = str(_get(item, "run_id", "") or "")
        if step_run:
            lines.append(f"- 运行：{step_run}")
        summary_text = ""
        if result is not None and isinstance(result.get("summary"), str):
            summary_text = result["summary"].strip()
        if not summary_text:
            summary_text = str(_get(item, "summary", "") or "").strip()
        if summary_text:
            lines.append(f"- 摘要：{summary_text}")
        outputs = list(_get(step_def, "outputs", []) or [])
        if result is not None:
            shown = [key for key in outputs if key in result]
            if shown:
                lines.append("- 输出：")
                for key in shown:
                    lines.append(f"  - {key}: {_compact_value(result.get(key))}")
        artifacts = []
        if result is not None and isinstance(result.get("artifacts"), list):
            artifacts = [str(p) for p in result["artifacts"] if str(p or "").strip()]
        for path in artifacts:
            lines.append(f"- 产物：[{path}]({path})")
        result_path = str(_get(item, "result_path", "") or "")
        if result_path:
            lines.append(f"- 结果文件：`{result_path}`")
        evidence_dir = str(_get(item, "run_dir", "") or "")
        if not evidence_dir and result_path:
            evidence_dir = result_path.replace("\\", "/").rsplit("/", 1)[0]
        if evidence_dir:
            lines.append(f"- 证据目录：`{evidence_dir}`")
        error = str(_get(item, "error", "") or "")
        blocked_reason = ""
        if result is not None and result.get("status") == "blocked":
            blocked_reason = str(result.get("blocked_reason") or "")
        elif status_key == "blocked":
            blocked_reason = str(_get(item, "blocked_reason", "") or "")
        if blocked_reason:
            lines.append(f"- 受阻原因：{blocked_reason}")
        if error:
            lines.append(f"- 错误：{error}")
        if status_key == "done" and summary_text:
            last_final = summary_text + outdated_note
        elif status_key == "blocked":
            last_final = f"受阻：{blocked_reason or summary_text or '未知原因'}" + outdated_note
        elif status_key == "failed":
            last_final = f"失败：{error or summary_text or '未知错误'}" + outdated_note
        elif status_key == "stopped":
            last_final = "已停止" + outdated_note
        elif status_key == "interrupted":
            last_final = "已中断" + outdated_note
        lines.append("")

    lines += ["## 结果", ""]
    lines.append(last_final or "（暂无结果）")
    text = "\n".join(lines).rstrip() + "\n"
    return redact_text(text, secrets)