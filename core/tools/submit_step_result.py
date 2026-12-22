"""submit_step_result 工具：代理步骤提交并校验 result.json。

只动态注入到当前工作流步骤的 worker/lite 会话；校验通过后原子写出扁平
result.json 并标记已接受，后续调用被拒绝，工具结果带 Conclude 让本回合在
工具批结束后立即收口。
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

from core.fs_utils import atomic_write_json
from core.tools.base import Tool
from core.tools.result import Conclude, ToolResult
from core.workflows.result_contract import (
    RESERVED_KEYS,
    RESULT_FILENAME,
    ResultValidationError,
    normalize_result,
    validate_result,
)

logger = logging.getLogger(__name__)


class SubmitStepResultTool(Tool):
    name = "submit_step_result"
    concurrency_safe = False

    def __init__(
        self,
        *,
        step: Any,
        run_dir: str | Path,
        workspace_root: str | Path,
        secrets: Any = None,
        **kwargs: Any,
    ):
        super().__init__(**kwargs)
        self.step_def = step
        self.run_dir = Path(run_dir)
        self.workspace_root = Path(workspace_root)
        self.secrets = secrets
        self._lock = threading.Lock()
        self.accepted = False
        self.result: dict[str, Any] | None = None
        self.last_error = ""
        self.error_count = 0
        self._output_keys = list(getattr(step, "outputs", None) or [])

    @property
    def description(self) -> str:  # type: ignore[override]
        keys = ", ".join(self._output_keys) if self._output_keys else "（无）"
        return (
            "Submit the final result for this workflow step. This tool is the ONLY "
            "accepted way to finish the step; calling it with a valid payload writes "
            "the step's result.json and ends your turn.\n\n"
            "Payload:\n"
            "- status: \"done\" (work finished) or \"blocked\" (business blocked / "
            "cannot complete without external input).\n"
            "- summary: concise summary of what was produced or why it is blocked.\n"
            "- outputs: object with the declared output keys. When status=\"done\", "
            "every declared key must be present. Declared keys: " + keys + ".\n"
            "- artifacts: optional array of workspace-relative POSIX paths to existing "
            "files produced by this step (write reports under the run artifacts "
            "directory); paths inside .cili/runtime/ are rejected.\n"
            "- blocked_reason: required when status=\"blocked\".\n\n"
            "If validation fails, fix the payload and call this tool again. Do not "
            "include passwords or sensitive input values in the result."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        outputs_props = {
            key: {"description": f"输出值 {key}"}
            for key in self._output_keys
        }
        keys_desc = ", ".join(self._output_keys) if self._output_keys else "（无声明输出键）"
        return {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["done", "blocked"],
                    "description": "done = 完成；blocked = 业务受阻无法继续。",
                },
                "summary": {
                    "type": "string",
                    "description": "简洁中文总结（完成内容或受阻原因）。",
                },
                "outputs": {
                    "type": "object",
                    "properties": outputs_props,
                    "description": (
                        "声明输出键的对象；status=done 时必须包含全部声明键："
                        + keys_desc
                    ),
                },
                "artifacts": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：工作区相对 POSIX 路径数组，文件必须已存在。",
                },
                "blocked_reason": {
                    "type": "string",
                    "description": "status=blocked 时必填的受阻原因。",
                },
            },
            "required": ["status", "summary"],
        }

    def _fail(self, message: str) -> ToolResult:
        self.last_error = message
        self.error_count += 1
        return ToolResult(f"Error: {message}", error=True)

    def execute(
        self,
        status: Any = None,
        summary: Any = None,
        outputs: Any = None,
        artifacts: Any = None,
        blocked_reason: Any = None,
        **kwargs: Any,
    ) -> ToolResult:
        del kwargs
        with self._lock:
            if self.accepted:
                return ToolResult(
                    "Error: 结果已提交并接受，无需继续调用工具", error=True)
            if outputs is None:
                outputs = {}
            if not isinstance(outputs, dict):
                return self._fail("outputs 必须是对象")
            reserved = sorted(k for k in outputs if k in RESERVED_KEYS)
            if reserved:
                return self._fail(
                    f"outputs 不能包含保留键：{', '.join(reserved)}")
            if not isinstance(status, str) or not status.strip():
                return self._fail("status 必填（done 或 blocked）")
            data: dict[str, Any] = {
                "status": status.strip(),
                "summary": summary,
            }
            for key, value in outputs.items():
                if not isinstance(key, str):
                    return self._fail("outputs 的键必须是字符串")
                data[key] = value
            if artifacts is not None:
                data["artifacts"] = artifacts
            if blocked_reason is not None:
                data["blocked_reason"] = blocked_reason
            try:
                validated = validate_result(
                    self.step_def, data,
                    workspace_root=self.workspace_root,
                    run_dir=self.run_dir,
                )
                normalized = normalize_result(validated, self.secrets)
                self.run_dir.mkdir(parents=True, exist_ok=True)
                atomic_write_json(self.run_dir / RESULT_FILENAME, normalized)
            except (ResultValidationError, OSError, ValueError) as exc:
                return self._fail(f"结果校验失败：{exc}")
            self.accepted = True
            self.result = normalized
            self.last_error = ""
            return ToolResult(
                "结果已接受并写入 result.json；无需继续调用工具。",
                conclusion=Conclude(reason="submit_step_result accepted"),
            )
