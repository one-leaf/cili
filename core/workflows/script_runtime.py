"""脚本执行器运行时：路径、模板、语法校验、stats/注册门与子进程执行。

契约见 workspaces/default/docs/design/workflow-scripted-handoff-design-2026-12-22.md
§4.2 / §5 / §7 / §8。
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from core.fs_utils import atomic_write_json, atomic_write_text, load_json_or_backup
from core.paths import to_storage_path
from core.time_utils import now_str
from core.workflows import store
from core.workflows.model import (
    Workflow,
    WorkflowStep,
    WorkflowValidationError,
)
from core.workflows.result_contract import (
    LOG_FILENAME,
    META_FILENAME,
    RESULT_FILE_MAX_BYTES,
    RESULT_FILENAME,
    normalize_result,
    normalize_secret_values,
    parse_result_payload,
    redact_text,
    redact_value,
    validate_output_names,
    validate_result,
)

logger = logging.getLogger(__name__)

LOG_MAX_BYTES = 5 * 1024 * 1024
_STATS_DEFAULTS: dict[str, Any] = {
    "usage_count": 0,
    "last_used": "",
    "fail_count": 0,
    "last_error": "",
    "last_run": "",
}


# ─── 路径与运行编号 ──────────────────────────────────────────


def _workflow_dir_name(workflow: Workflow) -> str:
    """用户可见主目录名：`{name}-{id}`（name 去掉非法文件名字符）。"""
    raw = str(workflow.name or "").strip() or "workflow"
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", raw).strip(" .") or "workflow"
    return f"{safe[:40]}-{workflow.id}"


def results_dir_rel(workflow: Workflow) -> str:
    return f"workflows/{_workflow_dir_name(workflow)}"


def new_workflow_run_id() -> str:
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return f"{stamp}_{secrets.token_hex(2)}"


def ensure_artifacts_dir(
    workspace_root: str | Path, workflow: Workflow, workflow_run_id: str,
) -> tuple[str, Path]:
    """预创建运行级 artifacts 目录，返回（工作区相对 POSIX 路径，绝对路径）。"""
    rel = f"{results_dir_rel(workflow)}/artifacts/{workflow_run_id}"
    abs_dir = Path(workspace_root) / rel
    abs_dir.mkdir(parents=True, exist_ok=True)
    return rel, abs_dir


def allocate_run_dir(workspace_uuid: str, workflow_id: str, step_id: str) -> tuple[str, Path]:
    """为步骤执行分配独占的 runs/run_N 目录（只增不减，不覆盖旧证据）。"""
    runs_dir = store.step_runs_dir(workspace_uuid, workflow_id, step_id)
    runs_dir.mkdir(parents=True, exist_ok=True)
    next_no = 1
    try:
        for entry in runs_dir.iterdir():
            match = re.match(r"^run_(\d+)$", entry.name)
            if match:
                next_no = max(next_no, int(match.group(1)) + 1)
    except OSError:
        pass
    while True:
        run_id = f"run_{next_no:04d}"
        run_dir = runs_dir / run_id
        try:
            run_dir.mkdir()
            return run_id, run_dir
        except FileExistsError:
            next_no += 1


# ─── 脚本模板与语法检查 ─────────────────────────────────────


def _safe_docstring_text(text: str) -> str:
    cleaned = str(text or "").replace("\r", " ").replace("\n", " ")
    return cleaned.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')


def render_script_template(step: WorkflowStep) -> str:
    """生成脚本步骤骨架：默认 blocked + TODO，避免未改动骨架被当成功。"""
    name = _safe_docstring_text(step.name)
    output_lines = []
    for key in step.outputs:
        output_lines.append(f'        "{key}": None,  # TODO: 填写输出值')
    outputs_block = "\n".join(output_lines)
    if outputs_block:
        outputs_block += "\n"
    return (
        '#!/usr/bin/env python3\n'
        f'"""工作流步骤脚本：{name}"""\n'
        "import json\n"
        "import os\n"
        "import sys\n"
        "import time\n"
        "from pathlib import Path\n"
        "\n"
        "\n"
        "def main() -> None:\n"
        "    ctx = json.load(sys.stdin)\n"
        '    run_dir = Path(os.environ["CILI_RUN_DIR"])\n'
        '    artifacts = Path(os.environ["CILI_ARTIFACTS_DIR"])\n'
        '    inputs = ctx["inputs"]\n'
        '    upstream = ctx["upstream"]\n'
        "\n"
        '    print("[step] 开始", flush=True)\n'
        '    # TODO: 实现步骤；上游结果见 upstream[step_id]["result"]\n'
        "    # 产物写到 artifacts（CILI_ARTIFACTS_DIR，工作区内运行级目录），\n"
        "    # 并在 result.artifacts 里填工作区相对 POSIX 路径：\n"
        '    #   (artifacts / "report.md").write_text(...)\n'
        '    #   Path(artifacts / "report.md").relative_to(Path(ctx["workspace"])).as_posix()\n'
        "    # 注意：不要把密码/敏感输入写入日志、结果或产物。\n"
        "    result = {\n"
        '        "status": "blocked",\n'
        '        "blocked_reason": "TODO: 尚未实现步骤脚本",\n'
        '        "summary": "TODO: 尚未实现步骤脚本",\n'
        '        "artifacts": [],\n'
        '        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),\n'
        f"{outputs_block}"
        "    }\n"
        '    target = run_dir / "result.json"\n'
        '    tmp = run_dir / "result.json.tmp"\n'
        '    tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")\n'
        "    tmp.replace(target)\n"
        '    print("[step] 完成", flush=True)\n'
        "\n"
        "\n"
        'if __name__ == "__main__":\n'
        "    main()\n"
    )


def validate_script_syntax(content: str, *, filename: str = "script.py") -> None:
    """ast.parse 语法校验；失败抛 WorkflowValidationError（不回显脚本内容）。"""
    if not isinstance(content, str):
        raise WorkflowValidationError("脚本内容必须是字符串")
    try:
        ast.parse(content, filename=filename)
    except SyntaxError as exc:
        line = f"（第 {exc.lineno} 行）" if exc.lineno else ""
        raise WorkflowValidationError(f"脚本语法错误：{exc.msg}{line}") from exc


def validate_script_file(path: Path) -> None:
    if not path.is_file():
        raise WorkflowValidationError(f"脚本文件不存在：{path.name}")
    try:
        content = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkflowValidationError(f"脚本文件无法读取（需 UTF-8）：{exc}") from exc
    validate_script_syntax(content, filename=path.name)


def write_step_script(
    workspace_uuid: str, workflow: Workflow, step: WorkflowStep, content: str,
) -> Path:
    """语法校验后原子写入 steps/{sid}/script.py。"""
    if step.executor != "script":
        raise WorkflowValidationError(f"步骤「{step.name}」不是脚本步骤（{step.executor}）")
    validate_script_syntax(content)
    path = store.script_path(workspace_uuid, workflow.id, step.id)
    atomic_write_text(path, content)
    return path


# ─── stats、注册与 stale 门 ─────────────────────────────────


def step_hash(step: WorkflowStep) -> str:
    """步骤定义规范化 JSON（sort_keys + 紧凑分隔符）的 SHA1。"""
    payload = json.dumps(
        step.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def file_sha1(path: Path) -> str:
    if not path.is_file():
        return ""
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()


def load_stats(workspace_uuid: str, workflow_id: str, step_id: str) -> dict[str, Any]:
    path = store.step_stats_path(workspace_uuid, workflow_id, step_id)
    if not path.exists():
        return {}
    data = load_json_or_backup(path, {})
    return dict(data) if isinstance(data, dict) else {}


def save_stats(
    workspace_uuid: str, workflow_id: str, step_id: str, stats: dict[str, Any],
) -> None:
    atomic_write_json(store.step_stats_path(workspace_uuid, workflow_id, step_id), stats)


def _base_stats(stats: dict[str, Any]) -> dict[str, Any]:
    out = dict(_STATS_DEFAULTS)
    out.update({k: v for k, v in stats.items() if k not in _STATS_DEFAULTS})
    for key, default in _STATS_DEFAULTS.items():
        if key in ("usage_count", "fail_count"):
            try:
                out[key] = int(stats.get(key, default) or 0)
            except (TypeError, ValueError):
                out[key] = default
        elif key in stats:
            out[key] = str(stats.get(key) or "")
        else:
            out[key] = default
    return out


def effective_status(
    workspace_uuid: str, workflow: Workflow, step: WorkflowStep,
) -> tuple[str, dict[str, Any]]:
    """计算脚本步骤有效状态，优先级 unregistered > stale > unverified > ok。"""
    script = store.script_path(workspace_uuid, workflow.id, step.id)
    stats = load_stats(workspace_uuid, workflow.id, step.id)
    if not script.is_file() or not stats:
        return "unregistered", stats
    if stats.get("status") == "stale":
        return "stale", stats
    if (
        stats.get("script_sha1") != file_sha1(script)
        or stats.get("definition_sha1") != step_hash(step)
    ):
        return "unverified", stats
    return "ok", stats


def summarize_stats(
    workspace_uuid: str, workflow: Workflow, step: WorkflowStep,
) -> dict[str, Any]:
    """给 get/status 与工具展示用的 stats 摘要。"""
    stats = load_stats(workspace_uuid, workflow.id, step.id)
    base = _base_stats(stats)
    summary: dict[str, Any] = {
        "usage_count": base["usage_count"],
        "last_used": base["last_used"],
        "fail_count": base["fail_count"],
        "last_error": base["last_error"],
        "last_run": base["last_run"],
    }
    if step.executor == "script":
        status, raw = effective_status(workspace_uuid, workflow, step)
        summary["status"] = status
        summary["stale_reason"] = (
            str(raw.get("stale_reason") or "") if status == "stale" else ""
        )
        summary["last_verified"] = str(raw.get("last_verified") or "")
    return summary


def _script_steps_for_register(
    workflow: Workflow, steps: list[WorkflowStep] | None,
) -> list[WorkflowStep]:
    if steps is None:
        script_steps = [s for s in workflow.steps if s.executor == "script"]
        if not script_steps:
            raise WorkflowValidationError("工作流没有脚本步骤可注册")
        return script_steps
    script_steps: list[WorkflowStep] = []
    for step in steps:
        if step.executor != "script":
            raise WorkflowValidationError(
                f"步骤「{step.name}」是代理步骤（{step.executor}），"
                "只有脚本步骤支持 register"
            )
        script_steps.append(step)
    if not script_steps:
        raise WorkflowValidationError("工作流没有脚本步骤可注册")
    return script_steps


def register_steps(
    workspace_uuid: str, workflow: Workflow, steps: list[WorkflowStep] | None = None,
) -> list[dict[str, Any]]:
    """注册目标脚本步骤：先全部校验，再统一落盘；任一步失败则整次不写。"""
    targets = _script_steps_for_register(workflow, steps)
    validated: list[tuple[WorkflowStep, str, str]] = []
    for step in targets:
        script = store.script_path(workspace_uuid, workflow.id, step.id)
        if not script.is_file():
            raise WorkflowValidationError(
                f"步骤「{step.name}」的脚本文件不存在，请先用 update_script 写入脚本"
            )
        try:
            validate_output_names(step.outputs, field_name=f"步骤「{step.name}」的 outputs")
        except ValueError as exc:
            raise WorkflowValidationError(str(exc)) from exc
        validate_script_file(script)
        validated.append((step, file_sha1(script), step_hash(step)))
    now = now_str()
    out: list[dict[str, Any]] = []
    for step, script_sha, def_sha in validated:
        stats = _base_stats(load_stats(workspace_uuid, workflow.id, step.id))
        stats.update({
            "script_sha1": script_sha,
            "definition_sha1": def_sha,
            "status": "ok",
            "last_verified": now,
            "stale_reason": "",
            "fail_count": 0,
        })
        save_stats(workspace_uuid, workflow.id, step.id, stats)
        out.append({
            "step_id": step.id,
            "step_name": step.name,
            "status": "ok",
            "last_verified": now,
        })
    return out


def mark_stale(
    workspace_uuid: str, workflow: Workflow, step: WorkflowStep, reason: str = "",
) -> dict[str, Any]:
    """手动把脚本步骤标记为 stale（粘滞到重新 register）。"""
    if step.executor != "script":
        raise WorkflowValidationError(
            f"步骤「{step.name}」是代理步骤（{step.executor}），不能标记 stale"
        )
    script = store.script_path(workspace_uuid, workflow.id, step.id)
    if not script.is_file():
        raise WorkflowValidationError(f"步骤「{step.name}」的脚本文件不存在")
    stats = _base_stats(load_stats(workspace_uuid, workflow.id, step.id))
    stats["script_sha1"] = file_sha1(script)
    stats["definition_sha1"] = step_hash(step)
    stats["status"] = "stale"
    stats["stale_reason"] = str(reason or "").strip() or "手动标记失效"
    save_stats(workspace_uuid, workflow.id, step.id, stats)
    return stats


def record_step_success(
    workspace_uuid: str, workflow: Workflow, step: WorkflowStep, run_id: str,
) -> dict[str, Any]:
    """记录一次成功运行（含 status=blocked 的正常执行）。"""
    stats = _base_stats(load_stats(workspace_uuid, workflow.id, step.id))
    now = now_str()
    stats["usage_count"] = int(stats.get("usage_count") or 0) + 1
    stats["last_used"] = now
    stats["last_run"] = run_id
    stats["fail_count"] = 0
    if step.executor == "script":
        script = store.script_path(workspace_uuid, workflow.id, step.id)
        stats["script_sha1"] = file_sha1(script)
        stats["definition_sha1"] = step_hash(step)
        stats["status"] = "ok"
        stats["stale_reason"] = ""
    save_stats(workspace_uuid, workflow.id, step.id, stats)
    return stats


def record_step_failure(
    workspace_uuid: str,
    workflow: Workflow,
    step: WorkflowStep,
    run_id: str,
    error: str,
    *,
    secrets: Any = None,
) -> dict[str, Any]:
    """记录一次失败运行；脚本步骤连续两次失败自动进入 stale。"""
    stats = _base_stats(load_stats(workspace_uuid, workflow.id, step.id))
    now = now_str()
    safe_error = redact_text(str(error or ""), secrets)[:500]
    stats["fail_count"] = int(stats.get("fail_count") or 0) + 1
    stats["last_used"] = now
    stats["last_run"] = run_id
    stats["last_error"] = safe_error
    if step.executor == "script" and stats["fail_count"] >= 2:
        stats["status"] = "stale"
        stats["stale_reason"] = (
            f"连续失败 {stats['fail_count']} 次：{safe_error}"[:500]
        )
    save_stats(workspace_uuid, workflow.id, step.id, stats)
    return stats


def static_precheck(
    workspace_uuid: str,
    workflow: Workflow,
    step_indexes: list[int] | None = None,
) -> list[str]:
    """运行前静态门：返回错误列表（空列表=通过）；只检查脚本步骤。"""
    if not workflow.steps:
        return ["工作流还没有步骤，不能运行"]
    if step_indexes is None:
        indexes = list(range(len(workflow.steps)))
    else:
        indexes = step_indexes
    errors: list[str] = []
    for index in indexes:
        if not (0 <= index < len(workflow.steps)):
            errors.append(f"步骤序号越界：{index}")
            continue
        step = workflow.steps[index]
        if step.executor != "script":
            continue
        label = f"步骤「{step.name}」"
        script = store.script_path(workspace_uuid, workflow.id, step.id)
        if not script.is_file():
            errors.append(
                f"{label}的脚本文件不存在（未注册），请先写入脚本并调用 workflow register"
            )
            continue
        try:
            validate_script_file(script)
        except WorkflowValidationError as exc:
            errors.append(f"{label}{exc}")
            continue
        status, stats = effective_status(workspace_uuid, workflow, step)
        if status == "ok":
            continue
        if status == "stale":
            reason = str(stats.get("stale_reason") or "原因未知")
            errors.append(
                f"{label}脚本已标记 stale（{reason}），请修复问题后调用 workflow register 重新注册"
            )
        elif status == "unverified":
            errors.append(
                f"{label}脚本或步骤定义已改动（未验证），请调用 workflow register 重新注册"
            )
        else:
            errors.append(f"{label}脚本尚未注册，请调用 workflow register")
    return errors


# ─── 脚本上下文与子进程执行 ─────────────────────────────────


def build_script_context(
    workflow: Workflow,
    step: WorkflowStep,
    *,
    workspace_root: str | Path,
    run_dir: str | Path,
    run_id: str,
    workflow_run_id: str,
    inputs: dict[str, Any],
    upstream: dict[str, Any],
) -> dict[str, Any]:
    return {
        "workflow": {
            "id": workflow.id,
            "name": workflow.name,
            "run_id": workflow_run_id,
        },
        "step": {
            "id": step.id,
            "name": step.name,
            "run_id": run_id,
            "timeout_seconds": step.timeout_seconds,
            "run_dir": str(run_dir),
        },
        "workspace": str(workspace_root),
        "inputs": dict(inputs or {}),
        "upstream": upstream or {},
    }


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """终止脚本及其子进程（Windows 用 taskkill /T /F，POSIX 杀进程组）。"""
    pid = proc.pid
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True, timeout=15,
            )
        else:
            import signal
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass


def _stop_requested(stop_event: Any) -> bool:
    if stop_event is None:
        return False
    if hasattr(stop_event, "is_set"):
        try:
            return bool(stop_event.is_set())
        except Exception:  # noqa: BLE001
            return False
    if callable(stop_event):
        try:
            return bool(stop_event())
        except Exception:  # noqa: BLE001
            return False
    return False


class _LogCollector:
    """先脱敏再累积日志尾部；同时记录待推送的日志行。"""

    def __init__(self, secrets: list[str], max_bytes: int):
        self._secrets = secrets
        self._max_bytes = max(1, int(max_bytes))
        self._lines: deque[str] = deque()
        self._total = 0
        self._pending: list[str] = []
        self._lock = threading.Lock()
        self.truncated = False

    def add_line(self, raw: str) -> None:
        line = redact_text(raw, self._secrets)
        data = line.encode("utf-8", errors="replace")
        if len(data) > self._max_bytes:
            line = data[-self._max_bytes:].decode("utf-8", errors="ignore")
            data = line.encode("utf-8", errors="replace")
            self.truncated = True
        with self._lock:
            self._lines.append(line)
            self._total += len(data)
            while self._total > self._max_bytes and len(self._lines) > 1:
                removed = self._lines.popleft()
                self._total -= len(removed.encode("utf-8", errors="replace"))
                self.truncated = True
            if self._total > self._max_bytes:
                # 单行本身已处理；兜底再裁一次
                only = self._lines.pop()
                clipped = only.encode("utf-8", errors="replace")[-self._max_bytes:]
                self._lines.append(clipped.decode("utf-8", errors="ignore"))
                self._total = len(clipped)
                self.truncated = True
            text = line.rstrip("\r\n")
            if text:
                self._pending.append(text)

    def drain_pending(self) -> list[str]:
        with self._lock:
            out = self._pending
            self._pending = []
        return out

    def render(self) -> str:
        with self._lock:
            body = "".join(self._lines)
            truncated = self.truncated
        if truncated:
            return "...[日志超过上限，已截断，仅保留尾部]...\n" + body
        return body


def _read_result_bounded(path: Path) -> bytes:
    """最多读取 RESULT_FILE_MAX_BYTES+1 字节，避免超限文件整份载入。"""
    with open(path, "rb") as f:
        return f.read(RESULT_FILE_MAX_BYTES + 1)


def _sanitize_result_file(result_path: Path, secrets: list[str], error: str) -> None:
    """失败/非法路径下也覆盖 result.json 为脱敏版本（原子替换，不跟随软链）。"""
    try:
        if not result_path.exists() and not result_path.is_symlink():
            return
        if result_path.is_dir():
            return
        raw_bytes = _read_result_bounded(result_path)
    except OSError:
        return
    if len(raw_bytes) > RESULT_FILE_MAX_BYTES:
        stub = {
            "_error": f"result.json invalid: 超过 {RESULT_FILE_MAX_BYTES // 1024} KiB 上限",
            "_raw_tail": "",
        }
        try:
            atomic_write_json(result_path, stub)
        except OSError:
            pass
        return
    text = raw_bytes.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        safe_data = redact_value(parsed, secrets)
        try:
            atomic_write_json(result_path, safe_data)
        except OSError:
            pass
        return
    tail = redact_text(text, secrets)[-2000:]
    stub = {
        "_error": str(error or "result.json invalid")[:300],
        "_raw_tail": tail,
    }
    try:
        atomic_write_json(result_path, stub)
    except OSError:
        pass


def _format_timeout(timeout_seconds: float) -> str:
    if float(timeout_seconds).is_integer():
        return str(int(timeout_seconds))
    return f"{timeout_seconds:g}"


def run_script_step(
    workflow: Workflow,
    step: WorkflowStep,
    *,
    workspace_uuid: str,
    workspace_root: str | Path,
    run_dir: str | Path,
    run_id: str,
    workflow_run_id: str,
    inputs: dict[str, Any],
    upstream: dict[str, Any],
    secrets_map: dict[str, Any] | None = None,
    timeout_seconds: float | None = None,
    artifacts_rel: str = "",
    artifacts_dir: str | Path | None = None,
    parent_workflow_run_id: str = "",
    stop_event: Any = None,
    on_log: Any = None,
) -> dict[str, Any]:
    """执行一个脚本步骤并落盘 log.txt / result.json / meta.json。

    返回字段：result / validation_error / error / returncode / timed_out /
    stopped / log_truncated / started_at / finished_at / duration_ms /
    result_path / run_dir / meta。
    """
    ws_root = Path(workspace_root)
    run_path = Path(run_dir)
    run_path.mkdir(parents=True, exist_ok=True)
    result_path = run_path / RESULT_FILENAME
    script_path = store.script_path(workspace_uuid, workflow.id, step.id)
    timeout = float(timeout_seconds if timeout_seconds is not None else step.timeout_seconds)
    secrets_list = normalize_secret_values(secrets_map)
    started_at = now_str()
    t0 = time.monotonic()
    collector = _LogCollector(secrets_list, LOG_MAX_BYTES)

    def _emit_pending() -> None:
        lines = collector.drain_pending()
        if on_log is None or not lines:
            return
        for line in lines:
            try:
                on_log(line)
            except Exception:  # noqa: BLE001
                logger.warning("[workflows] 步骤日志回调失败", exc_info=True)

    returncode: int | None = None
    timed_out = False
    stopped = False
    validation_error = ""
    error = ""
    result: dict[str, Any] | None = None

    if artifacts_dir is None:
        if artifacts_rel:
            abs_artifacts = ws_root / artifacts_rel
        else:
            abs_artifacts = run_path
        try:
            abs_artifacts.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    else:
        abs_artifacts = Path(artifacts_dir)
        try:
            abs_artifacts.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    context = build_script_context(
        workflow, step, workspace_root=ws_root, run_dir=run_path,
        run_id=run_id, workflow_run_id=workflow_run_id,
        inputs=inputs, upstream=upstream,
    )

    if _stop_requested(stop_event):
        stopped = True
        error = "用户停止"
    else:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["CILI_WORKFLOW_ID"] = workflow.id
        env["CILI_STEP_ID"] = step.id
        env["CILI_RUN_ID"] = run_id
        env["CILI_WORKFLOW_RUN_ID"] = workflow_run_id
        env["CILI_RUN_DIR"] = str(run_path)
        env["CILI_ARTIFACTS_DIR"] = str(abs_artifacts)
        env["CILI_WORKSPACE"] = str(ws_root)
        popen_kwargs: dict[str, Any] = {}
        if sys.platform != "win32":
            popen_kwargs["start_new_session"] = True
        proc: subprocess.Popen | None = None
        try:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(script_path)],
                cwd=str(ws_root),
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **popen_kwargs,
            )
        except OSError as exc:
            validation_error = ""
            error = f"脚本启动失败：{exc}"
            _emit_pending()

        if proc is not None:
            payload = json.dumps(context, ensure_ascii=False)

            def _feed_stdin() -> None:
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(payload)
                    proc.stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    pass
                finally:
                    try:
                        if proc.stdin is not None:
                            proc.stdin.close()
                    except Exception:  # noqa: BLE001
                        pass

            def _read_output() -> None:
                try:
                    assert proc.stdout is not None
                    for raw_line in proc.stdout:
                        collector.add_line(raw_line)
                except (OSError, ValueError):
                    pass

            writer = threading.Thread(target=_feed_stdin, daemon=True)
            reader = threading.Thread(target=_read_output, daemon=True)
            writer.start()
            reader.start()
            deadline = time.monotonic() + max(0.001, timeout)
            try:
                while True:
                    _emit_pending()
                    if proc.poll() is not None:
                        break
                    if _stop_requested(stop_event):
                        stopped = True
                        _kill_process_tree(proc)
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        _kill_process_tree(proc)
                        break
                    time.sleep(0.03)
                try:
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except Exception:  # noqa: BLE001
                        pass
                writer.join(timeout=3)
                reader.join(timeout=5)
                _emit_pending()
            finally:
                # 保险：任何异常退出路径都杀树，不留孤儿进程
                if proc.poll() is None:
                    _kill_process_tree(proc)
                    try:
                        proc.wait(timeout=3)
                    except Exception:  # noqa: BLE001
                        pass
                writer.join(timeout=1)
                reader.join(timeout=2)
                _emit_pending()
            returncode = proc.returncode

            if stopped:
                error = "用户停止"
            elif timed_out:
                error = f"超时（>{_format_timeout(timeout)}s）"
            elif returncode != 0:
                last_line = ""
                for raw in reversed(list(collector._lines)):  # noqa: SLF001
                    text = raw.strip()
                    if text:
                        last_line = text[:300]
                        break
                error = f"脚本退出码 {returncode}"
                if last_line:
                    error = f"{error}：{last_line}"
            else:
                try:
                    if not result_path.is_file():
                        raise ValueError("脚本未生成 result.json")
                    raw_bytes = _read_result_bounded(result_path)
                    if len(raw_bytes) > RESULT_FILE_MAX_BYTES:
                        raise ValueError(
                            f"result.json 超过 {RESULT_FILE_MAX_BYTES // 1024} KiB 上限"
                        )
                    data = parse_result_payload(raw_bytes)
                    validated = validate_result(
                        step, data, workspace_root=ws_root, run_dir=run_path,
                    )
                    result = normalize_result(validated, secrets_list)
                    atomic_write_json(result_path, result)
                except Exception as exc:  # noqa: BLE001
                    validation_error = str(exc)
                    error = validation_error
                    result = None

            if stopped or timed_out or returncode != 0 or validation_error:
                _sanitize_result_file(result_path, secrets_list, error)

    # 失败/校验错误可能回显脚本写入的原始值（如非法 status/artifact 路径），
    # 返回与落盘前统一脱敏，避免敏感值经 meta.json 泄漏。
    if validation_error:
        validation_error = redact_text(validation_error, secrets_list)
    if error:
        error = redact_text(error, secrets_list)

    finished_at = now_str()
    duration_ms = int((time.monotonic() - t0) * 1000)
    log_text = collector.render()
    try:
        atomic_write_text(run_path / LOG_FILENAME, log_text)
    except OSError:
        logger.warning("[workflows] 写入步骤日志失败：%s", run_path)
    meta = {
        "run_id": run_id,
        "workflow_id": workflow.id,
        "workflow_run_id": workflow_run_id,
        "parent_workflow_run_id": parent_workflow_run_id or "",
        "step_id": step.id,
        "step_name": step.name,
        "executor": "script",
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "returncode": returncode,
        "timed_out": timed_out,
        "stopped": stopped,
        "log_truncated": collector.truncated,
        "validation_error": validation_error,
        "error": error,
        "result_path": to_storage_path(result_path, root=ws_root),
        "run_dir": to_storage_path(run_path, root=ws_root),
        "artifacts_dir": to_storage_path(abs_artifacts, root=ws_root),
    }
    try:
        atomic_write_json(run_path / META_FILENAME, meta)
    except OSError:
        logger.warning("[workflows] 写入步骤 meta 失败：%s", run_path)
    return {
        "result": result,
        "validation_error": validation_error,
        "error": error,
        "returncode": returncode,
        "timed_out": timed_out,
        "stopped": stopped,
        "log_truncated": collector.truncated,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "result_path": str(result_path),
        "run_dir": str(run_path),
        "meta": meta,
    }