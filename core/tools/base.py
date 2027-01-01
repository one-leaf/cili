"""Tool base class and interface."""

from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from core.compression import (
    BYTES_PER_TOKEN as _BYTES_PER_TOKEN,
)
from core.compression import (
    truncate_middle as _truncate_middle,
)
from core.compression import (
    truncate_result as _truncate_result,
)
from core.fs_utils import normalize_bash_path
from core.security.tool_gate import ToolGate

# 提示注入防护（SEC-18）：UNTRUSTED_DATA_BEGIN/END 定义在 core/untrusted.py，
# 这里 import 后继续作为兼容出口（工具与测试从 core.tools.base 引用）。
# 显式 `as` 别名标记为有意 re-export，避免被 ruff F401 当作未使用导入清掉。
from core.security.untrusted import (
    UNTRUSTED_DATA_BEGIN as UNTRUSTED_DATA_BEGIN,
)
from core.security.untrusted import (
    UNTRUSTED_DATA_END as UNTRUSTED_DATA_END,
)
from core.tool_limits import (
    BASH_MAX_OUTPUT_LINES,
    BASH_RESULT_MAX_CHARS,
    TOOL_RESULT_MAX_CHARS,
)
from core.tool_output import save_tool_output
from core.tools.result import (
    ToolResult,  # 兼容出口：新代码请直接从 core.tools.result 导入
)


@runtime_checkable
class SessionHandle(Protocol):
    """工具持有的 session 引用契约。

    interactive 模式传入 SessionStore（额外具备 save()/agent_logs），autonomous 模式
    传入 SessionIdentity（仅 session_id/session_dir）。工具应只依赖下面两个属性，不要靠
    ``hasattr`` 探测能力，以免换一种载体时静默走错分支。
    """
    session_id: str
    session_dir: Path | None


class Tool:
    """Base class for all tools."""

    name: str = ""
    description: str = ""
    parameters: dict[str, Any] = {}  # JSON Schema

    # 系统提示词里的工具索引：一句话摘要 + 工具自带规则（默认从 description 首句回退）。
    # 完整说明仍在 description / input_schema 里随工具定义发送，这里只做索引，避免重复。
    prompt_snippet: str = ""
    prompt_guidelines: tuple[str, ...] = ()
    # 工具搜索别名（中英文），用于 tool_search 的关键词匹配
    search_keywords: tuple[str, ...] = ()
    # 工具组：tool_search 命中组名时一次性激活整组（如 browser）
    group: str = ""

    # 并发安全标志：纯读、无副作用、非流式的工具标记为 True，允许同一批内并行执行。
    # 未标记（默认 False）的工具在批内始终单线程执行（各自成单批）。
    concurrency_safe: bool = False
    # 输出流式写入外部文件，前端轮询读取（runner 不重复落盘）
    streams_output: bool = False
    # 输出内联在 content，不落外部文件（ask_user / agent 结果）
    placeholder_output: bool = False
    # 新两阶段执行模型的工具声明：
    # - permission_gated: 是否会调用 ToolGate（None = 由 registry 按 TOOL_SPECS.needs_permission 推导/覆盖）
    # - suspends_before_execution: 在准入前登记并等待用户（仅 ask_user），无副作用
    permission_gated: bool | None = None
    suspends_before_execution: bool = False
    # 可能修改工作区文件：回合结束后广播 files_changed
    mutates_workspace: bool = False
    # 接口专属工具：只在声明该接口的回合可见（见 session_runner._interface_allows）
    interface_scoped: frozenset[str] = frozenset()
    # 当前角色名（registry.create_tools 实例化后写入，供通知等工具记录来源）
    agent_role: str = ""

    # Directories to skip during file search operations
    IGNORE_DIRS: set[str] = {
        ".git", ".cili", "node_modules", "__pycache__", ".venv", "venv",
        ".tox", ".mypy_cache", ".pytest_cache", "dist", "build",
        ".next", ".nuxt", "target",
    }

    # 目录名后缀匹配（egg-info 实际叫 foo.egg-info，精确名匹配永不命中）
    IGNORE_DIR_SUFFIXES: tuple[str, ...] = (".egg-info",)

    # ── 工具输出限制 ──────────────────────────────────────────────────────
    # 默认单工具结果上限（字符数），各工具可按需覆盖
    MAX_TOOL_RESULT_SIZE_CHARS: int = TOOL_RESULT_MAX_CHARS

    # Bash 工具专用限制（更严格，防止命令输出撑爆上下文）
    _BASH_MAX_RESULT_SIZE_CHARS: int = BASH_RESULT_MAX_CHARS
    _BASH_MAX_OUTPUT_LINES: int = BASH_MAX_OUTPUT_LINES

    # Token 预算常量（4 字节 ≈ 1 token）
    BYTES_PER_TOKEN: int = _BYTES_PER_TOKEN

    @staticmethod
    def truncate_middle(text: str, max_tokens: int) -> str:
        """Token 预算截断（委托 core.compression）。"""
        return _truncate_middle(text, max_tokens)

    @staticmethod
    def truncate_result(text: str, max_chars: int) -> str:
        """按字符数截断工具结果（委托 core.compression）。"""
        return _truncate_result(text, max_chars)

    # ── 接口能力档案钩子 ────────────────────────────────────────────────

    def set_interface_profile(self, profile) -> None:
        """接收当前回合的接口能力档案（InterfaceProfile | None）。

        ``SessionRunner.set_turn_interface`` 在接口切换时对**全部**工具调用；
        接口感知的工具（如 send_user_file）读取 ``interface_profile`` 按档案
        调整描述/行为；其余工具无需覆写。``profile`` 为 None 表示驱动接口未声明。
        """
        self.interface_profile = profile

    def __init__(self, cwd: str = ".", workspace_uuid: str = "", session: SessionHandle | None = None,
                 permission_store=None, permission_rules=None, permission_policy=None,
                 **kwargs):
        """统一构造协议。

        子类若重写 ``__init__``，应显式声明所需参数并透传 ``**kwargs``，否则
        ``registry._factory`` 注入的参数（config/permission_*）会导致实例化失败。
        """
        self.cwd = os.path.abspath(cwd)
        self.workspace_uuid = workspace_uuid
        self.session = session  # For accessing session info
        # 权限存储 / 规则 / 裁决（根/子代理共享同一实例，由 runner 注入）
        self.permission_store = permission_store
        self.permission_rules = permission_rules
        self.permission_policy = permission_policy
        # 旧路径的工具输出属性（新路径经 contextvar ToolCallContext 隔离，见下 properties）
        self._output_file: str | None = None
        self._on_output: Callable[[str, int], None] | None = None
        # 同实例执行锁：并行批中同一工具实例的多次调用也串行化，
        # 防止 output_file/on_output 两个实例属性互相覆盖产生竞态。
        self._exec_lock = threading.Lock()
        # 新流程绑定的回合运行时（构造后绑定，见 bind_turn_runtime）
        self.approval_runtime = None
        self.interaction_runtime = None
        # 当前回合的能力档案（由 SessionRunner.set_turn_interface 推送）
        self.interface_profile = None
        # 后台 shell 任务完成回调（由 SessionRunner 注入）：
        # callback(task_id, status)，master 空闲时恢复循环消费完成通知。
        self.on_background_complete = None

    def _resolve_path(self, path: str) -> str:
        """Resolve a file path to absolute, relative to cwd (纯解析器).

        Uses realpath（解析 `..`、符号链接与 junction）。写/删是否越界由
        ``_gate()`` 的三态入口统一判定，这里不再抛边界错误。

        自动处理 bash 风格路径（/c/... -> C:/...），LLM 从 shell 输出复制路径时
        常遇到这种格式。
        """
        path = normalize_bash_path(path)
        if not os.path.isabs(path):
            path = os.path.join(self.cwd, path)
        return os.path.realpath(path)

    # ── 输出句柄：新路径按调用线程隔离，旧路径回退实例属性 ──────────

    @property
    def output_file(self) -> str | None:
        from core.tools.call_context import current_tool_call

        ctx = current_tool_call()
        if ctx is not None and ctx.isolate_output:
            return ctx.output_file
        return self._output_file

    @output_file.setter
    def output_file(self, value: str | None) -> None:
        from core.tools.call_context import current_tool_call

        ctx = current_tool_call()
        if ctx is not None and ctx.isolate_output:
            with ctx._lock:
                ctx.output_file = value
            return
        self._output_file = value

    @property
    def on_output(self) -> Callable[[str, int], None] | None:
        from core.tools.call_context import current_tool_call

        ctx = current_tool_call()
        if ctx is not None and ctx.isolate_output:
            return ctx.on_output
        return self._on_output

    @on_output.setter
    def on_output(self, value: Callable[[str, int], None] | None) -> None:
        from core.tools.call_context import current_tool_call

        ctx = current_tool_call()
        if ctx is not None and ctx.isolate_output:
            with ctx._lock:
                ctx.on_output = value
            return
        self._on_output = value

    def _gate(self) -> ToolGate:
        """本工具的权限门（cwd 即工作区根；store/rules/policy/runtime 由 runner 注入）。"""
        return ToolGate(
            tool=self.name, cwd=self.cwd, store=self.permission_store,
            rules=self.permission_rules, resolver=self.permission_policy,
            approval_runtime=getattr(self, "approval_runtime", None),
        )

    def _emit_output(self, chunk: str, written_bytes: int) -> None:
        """调用 on_output 钩子，异常不影响工具执行（钩子失败静默忽略）。"""
        cb = self.on_output
        if cb is None:
            return
        try:
            cb(chunk, written_bytes)
        except Exception:
            pass

    def save_output_to_file(self, result: ToolResult, output_file: str | None = None) -> str | None:
        """统一保存工具输出到外部文件（实现在 core/tool_output.py）。"""
        explicit = output_file
        saved = save_tool_output(result, explicit or self.output_file)
        if saved and not explicit:
            self.output_file = saved
        return saved

    def bind_turn_runtime(self, *, approval_runtime=None, interaction_runtime=None) -> "Tool":
        """构造后绑定回合运行时（新路径）；旧路径保持 None。"""
        self.approval_runtime = approval_runtime
        self.interaction_runtime = interaction_runtime
        return self

    def execute(self, **kwargs: Any) -> ToolResult:
        """Execute the tool with given parameters. Override in subclass."""
        raise NotImplementedError

    def to_schema(self) -> dict[str, Any]:
        """Convert to Anthropic tool schema format."""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.parameters,
        }

    def validate_input(self, kwargs: dict[str, Any]) -> ToolResult | None:
        """校验 LLM 传入的参数是否符合 parameters schema。

        检查项：
        - required 字段是否存在
        - enum 值是否合法
        - 基本类型约束（string/integer/number/boolean/array/object）

        注意：此方法应在 coerce_input 完成类型转换后调用。

        Returns:
            None: 校验通过
            ToolResult(error=True): 校验失败，错误信息已格式化
        """
        if not self.parameters:
            return None

        props = self.parameters.get("properties", {})
        required = set(self.parameters.get("required", []))

        # 1. 检查必填字段
        missing = required - set(kwargs.keys())
        if missing:
            return ToolResult(
                f"Error: 缺少必填参数: {', '.join(sorted(missing))}",
                error=True,
            )

        # 2. 逐字段校验（只校验 LLM 实际传了的字段）
        for key, value in kwargs.items():
            if key not in props:
                continue
            prop_schema = props[key]
            prop_type = prop_schema.get("type", "")

            # enum 校验
            if "enum" in prop_schema and value not in prop_schema["enum"]:
                allowed = prop_schema["enum"]
                return ToolResult(
                    f"Error: 参数 '{key}' 值无效。允许值: {allowed}",
                    error=True,
                )

            # 类型校验（跳过 None 值，让默认值生效）
            if value is None:
                continue

            if prop_type == "string" and not isinstance(value, str):
                return ToolResult(
                    f"Error: 参数 '{key}' 应为 string 类型，实际为 {type(value).__name__}",
                    error=True,
                )
            # bool 是 int 的子类，须显式排除，否则 true/false 会被当作合法 integer
            elif prop_type in ("integer", "number") and (
                isinstance(value, bool) or not isinstance(value, (int, float))
            ):
                return ToolResult(
                    f"Error: 参数 '{key}' 应为 {prop_type} 类型，实际为 {type(value).__name__}",
                    error=True,
                )
            elif prop_type == "boolean" and not isinstance(value, bool):
                return ToolResult(
                    f"Error: 参数 '{key}' 应为 boolean 类型，实际为 {type(value).__name__}",
                    error=True,
                )
            elif prop_type == "array" and not isinstance(value, list):
                return ToolResult(
                    f"Error: 参数 '{key}' 应为 array 类型，实际为 {type(value).__name__}",
                    error=True,
                )
            elif prop_type == "object" and not isinstance(value, dict):
                return ToolResult(
                    f"Error: 参数 '{key}' 应为 object 类型，实际为 {type(value).__name__}",
                    error=True,
                )

        return None

    def coerce_input(self, kwargs: dict[str, Any]) -> dict[str, Any] | ToolResult:
        """根据 parameters schema 校验并修正 LLM 传入的参数。

        流程：
        1. 类型转换 — integer/boolean 等类型修正（LLM 常将数字传为字符串）
        2. validate_input() — 参数合法性校验

        Returns:
            dict: 校验并转换后的参数
            ToolResult(error=True): 校验失败
        """
        if not self.parameters:
            return kwargs

        # 第一步：类型转换（在 validate_input 之前，因为 LLM 常把数字传为字符串）
        props = self.parameters.get("properties", {})
        required = set(self.parameters.get("required", []))
        coerced = {}

        for key, value in (kwargs or {}).items():
            prop_schema = props.get(key, {})
            prop_type = prop_schema.get("type", "")

            # 数值类型转换
            if prop_type in ("integer", "number") and isinstance(value, str):
                try:
                    value = int(value) if prop_type == "integer" else float(value)
                except (ValueError, TypeError):
                    pass  # 无法转换则保留原值，让 validate_input 报错

            # 布尔类型转换（"true"/"false" 字符串 → bool）
            elif prop_type == "boolean" and isinstance(value, str):
                if value.lower() == "true":
                    value = True
                elif value.lower() == "false":
                    value = False

            # 跳过缺失的可选参数（让默认值生效）
            if value is None and key not in required:
                continue

            coerced[key] = value

        # 第二步：过滤未知参数——LLM 常把其他工具的参数（如 bash 的 timeout）
        # 张冠李戴，直接透传会让 execute(**kwargs) 抛 TypeError。
        # 为提高容错性，静默忽略未知参数，仅保留合法参数。
        valid = set(props.keys())
        coerced = {k: v for k, v in coerced.items() if k in valid}

        # 第三步：参数校验（在类型转换之后）
        validation_error = self.validate_input(coerced)
        if validation_error is not None:
            return validation_error

        return coerced



def bind_turn_runtime(tool, *, approval_runtime=None, interaction_runtime=None):
    """统一绑定入口：工具加入 runner 的所有路径都经此绑定当前 runtime。"""
    binder = getattr(tool, "bind_turn_runtime", None)
    if callable(binder):
        binder(approval_runtime=approval_runtime, interaction_runtime=interaction_runtime)
    else:
        tool.approval_runtime = approval_runtime
        tool.interaction_runtime = interaction_runtime
    return tool
