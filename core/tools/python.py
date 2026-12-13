"""Python tool - execute Python code in the agent's managed environment.

basic code execution, package install, env info.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
import tempfile
import time
from typing import Any

from core.fs_utils import is_path_within, read_text_fenced
from core.security.tool_gate import PathFence
from core.tools.background import BackgroundMixin
from core.tools.base import Tool, ToolResult
from core.tools.shell import _VENV_DIR, ShellMixin


def _resolve_python_exe() -> str:
    """deps Python（embeddable 部署）存在时优先，否则回落当前解释器（CI/开发机）。"""
    exe = os.path.join(_VENV_DIR, "python.exe")
    return exe if os.path.isfile(exe) else sys.executable


def _resolve_mpl_config_dir(cwd: str) -> str:
    """matplotlib 配置目录：deps 布局存在时用 deps，否则用工作区 .cili/tmp。"""
    if os.path.isdir(_VENV_DIR):
        return os.path.join(_VENV_DIR, "matplotlib")
    return os.path.join(cwd, ".cili", "tmp", "matplotlib")


# pip 包名白名单（PEP 508 名称字符集）：双引号挡不住 bash 的 `$(...)` 命令
# 替换，也挡不住 pip 把 "--index-url" 当选项（审查 P2-工具层），源头校验
_PKG_NAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]*[A-Za-z0-9])?$")


def _first_invalid_package(packages: str) -> str | None:
    """返回第一个非法包名；全部合法返回 None。"""
    for p in packages.split():
        if not _PKG_NAME_RE.match(p):
            return p
    return None

# 后台执行临时脚本的前缀（用于过期清理）
_BG_SCRIPT_PREFIX = "cili_bg_"
_BG_SCRIPT_MAX_AGE_SECONDS = 24 * 3600


class PythonTool(ShellMixin, BackgroundMixin, Tool):
    streams_output = True
    mutates_workspace = True
    name = "python"
    prompt_guidelines = (
        "Prefer the `python` tool for Python code and scripts: it adds AST static analysis and path-target checks.",
        "Save generated images to a workspace-relative path; never call plt.show()/Image.show()/cv2.imshow().",
    )

    def __init__(self, cwd: str = ".", workspace_uuid: str = "", session=None, config=None,
                 permission_store=None, permission_rules=None, permission_policy=None):
        super().__init__(
            cwd, workspace_uuid, session,
            permission_store=permission_store, permission_rules=permission_rules,
            permission_policy=permission_policy,
        )
        self._config = config
        self.description = self._build_description()

    def _build_description(self) -> str:
        """Build tool description with background task support."""
        return (
            "**Execute Python code or manage packages** in the managed venv.\n"
            "Actions: execute / execute_file (code or script_file); install / uninstall / upgrade / check (packages); info.\n"
            "Pre-installed: requests, httpx, beautifulsoup4, lxml, numpy, pandas, pyyaml, toml, Pillow, pytest.\n"
            "Matplotlib: CJK fonts are preconfigured — use Chinese text directly; use mathtext `$...$` for sub/superscripts, not Unicode ₁₂³.\n"
            "Rules: avoid eval/exec and shell escapes (os.system, subprocess) — static analysis flags them; do not invoke bash/pwsh from Python code. "
            "Built-in skill scripts under core/skills run without approval; workspace skill scripts still go through the checks. "
            "Prefer this tool over bash/pwsh (it adds AST and path-target checks). No timeout parameter: "
            "for long jobs use run_in_background=true → task_id and you will be notified automatically when "
            "it finishes — do NOT poll with sleep or repeated read calls. Use read/kill/write_stdin/list to "
            "manage the task; read only when you need output early."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        """Dynamic parameters schema."""
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["execute", "execute_file", "install", "uninstall", "upgrade", "check", "info",
                             "read", "kill", "write_stdin", "list"],
                    "description": (
                        "Action to perform. "
                        "Code execution: 'execute' (default), 'execute_file'. "
                        "Package management: 'install', 'uninstall', 'upgrade', 'check'. "
                        "Environment: 'info'. "
                        "Background tasks: 'read' (read output), 'kill' (terminate), "
                        "'write_stdin' (send input), 'list' (show all tasks). "
                        "'read'/'kill'/'write_stdin' require 'task_id'."
                    ),
                    "default": "execute",
                },
                "code": {
                    "type": "string",
                    "description": "Python code to execute. Required when action='execute'.",
                },
                "script_file": {
                    "type": "string",
                    "description": "Path to a Python script file to run. Required when action='execute_file'.",
                },
                "args": {
                    "type": "string",
                    "description": "Space-separated command-line arguments to pass to the script. Optional, used with action='execute_file'. Example: '--input data.txt --verbose'",
                },
                "packages": {
                    "type": "string",
                    "description": "Space-separated list of packages. Used with 'install', 'uninstall', 'upgrade', and 'check' actions. Example: 'flask sqlalchemy requests-html'",
                },
                "run_in_background": {
                    "type": "boolean",
                    "description": (
                        "action='execute'/'execute_file' only. If true, run in background and return immediately "
                        "with a task_id. When it finishes you are notified automatically with the output tail and "
                        "exit code — do not poll with sleep or repeated read calls."
                    ),
                },
                "task_id": {
                    "type": "string",
                    "description": (
                        "Background task ID (e.g. 'bg-1'). Required for action='read'/'kill'/'write_stdin'."
                    ),
                },
                "text": {
                    "type": "string",
                    "description": "Text to send to stdin. Required for action='write_stdin' (e.g. 'data\\n').",
                },
            },
            "required": [],  # All parameters are optional; execute() validates
        }

    def execute(
        self,
        action: str = "execute",
        code: str | None = None,
        script_file: str | None = None,
        args: str | None = None,
        packages: str | None = None,
        run_in_background: bool | None = None,
        task_id: str | None = None,
        text: str | None = None,
    ) -> ToolResult:
        """Execute Python action or manage background tasks.

        Dispatch logic:
        - action='execute' (default): run Python code
        - action='execute_file': run a Python script file
        - action='install'/'uninstall'/'upgrade'/'check': package management
        - action='info': show environment info
        - action='read': read background task output (requires task_id)
        - action='kill': terminate a background task (requires task_id)
        - action='write_stdin': send input to a background task (requires task_id + text)
        - action='list': list all background tasks
        """
        # Handle background task operations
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

        # Regular actions
        if action == "execute":
            if not code:
                return ToolResult("Error: 'code' is required for 'execute' action", error=True)
            return self._execute_code(code, run_in_background=bool(run_in_background))
        elif action == "execute_file":
            if not script_file:
                return ToolResult("Error: 'script_file' is required for 'execute_file' action", error=True)
            return self._execute_file(script_file, args, run_in_background=bool(run_in_background))
        elif action == "install":
            packages = (packages or "").strip()
            if not packages:
                return ToolResult("Error: 'packages' is required for 'install' action", error=True)
            return self._install_packages(packages)
        elif action == "uninstall":
            packages = (packages or "").strip()
            if not packages:
                return ToolResult("Error: 'packages' is required for 'uninstall' action", error=True)
            return self._uninstall_packages(packages)
        elif action == "upgrade":
            packages = (packages or "").strip()
            if not packages:
                return ToolResult("Error: 'packages' is required for 'upgrade' action", error=True)
            return self._upgrade_packages(packages)
        elif action == "check":
            packages = (packages or "").strip()
            if not packages:
                return ToolResult("Error: 'packages' is required for 'check' action", error=True)
            return self._check_packages(packages)
        elif action == "info":
            return self._show_info()
        else:
            return ToolResult(f"Error: unknown action '{action}'", error=True)

    def _execute_file(self, script_file: str, args: str | None = None, run_in_background: bool = False) -> ToolResult:
        """Execute a Python script file."""
        fence = PathFence(self._gate(), read=True)
        escape = fence.read_intent(script_file)[1]
        if escape is not None:
            return escape
        python_exe = _resolve_python_exe()
        path = self._resolve_path(script_file)
        if not os.path.isfile(path):
            return ToolResult(f"Error: script file not found: {script_file}", error=True)

        # core/skills 下随 cili 分发的脚本是应用代码：始终可读、可执行，跳过读门与
        # python 判定门。工作区技能（.cili/skills）仍走完整门控；青少年模式下额外
        # 对写/删目标走路径门，硬禁受保护路径。
        if self._is_trusted_skill_script(path):
            if self._teen_mode_active():
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        content = f.read()
                except Exception as e:
                    return ToolResult(f"Error: cannot read script for safety check: {e}", error=True)
                gate = self._gate().script_intent(
                    content, tool_name=self.name, targets_only=True,
                )
                if gate:
                    return gate
        else:
            # Check file content for cross-tool invocations（读取失败 fail-closed，不跳过检查）
            # 读已由入口 fence 裁决；这里用同一把 fence 复核后再读，避免解析后漂移。
            try:
                content = read_text_fenced(path, fence=fence)
            except Exception as e:
                return ToolResult(f"Error: cannot read script for safety check: {e}", error=True)
            gate = self._gate().script_intent(content, tool_name=self.name)
            if gate:
                return gate

        # Set MPLCONFIGDIR to use Cili's matplotlib config
        mpl_config_dir = _resolve_mpl_config_dir(self.cwd)
        # 路径可能包含空格、$、反引号等字符；整条命令都在 bash 里执行，必须逐个 quote。
        cmd = (
            f"MPLCONFIGDIR={shlex.quote(str(mpl_config_dir))} "
            f"PYTHONIOENCODING=utf-8 "
            f"{shlex.quote(str(python_exe))} {shlex.quote(str(path))}"
        )
        if args:
            # 逐个 token 引用：整体 quote 会把整串当成单个参数传给脚本
            cmd += " " + " ".join(shlex.quote(a) for a in args.split())

        if run_in_background:
            return self._start_background_task(cmd, kind="python")
        return self._run_bash(cmd, timeout=300)

    @staticmethod
    def _teen_mode_active() -> bool:
        try:
            from core.teen_mode import get_teen_mode
            return get_teen_mode().is_enabled()
        except Exception:
            return False

    def _is_trusted_skill_script(self, path: str) -> bool:
        """判断脚本是否属于内置技能（core/skills）。

        内置技能随 cili 分发、只读且经过审查，执行时不再弹审批；
        工作区技能（``{workspace}/.cili/skills``）可能来自第三方，仍走完整门控。
        """
        from core import skills_catalog

        root = os.path.realpath(skills_catalog.SKILLS_DIR)
        return is_path_within(os.path.realpath(path), root)

    def _execute_code(self, code: str, run_in_background: bool = False) -> ToolResult:
        """Execute Python code (no LLM injection — main agent is the LLM itself)."""
        gate = self._gate().script_intent(code, tool_name=self.name)
        if gate:
            return gate

        python_exe = _resolve_python_exe()
        # Set MPLCONFIGDIR to use Cili's matplotlib config
        mpl_config_dir = _resolve_mpl_config_dir(self.cwd)

        if run_in_background:
            # For background execution, write code to temp file and execute
            tmp_dir = os.environ.get("CILI_TMP") or os.path.join(self.cwd, ".cili", "tmp")
            os.makedirs(tmp_dir, exist_ok=True)
            self._cleanup_stale_bg_scripts(tmp_dir)
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".py", delete=False, encoding="utf-8",
                dir=tmp_dir, prefix=_BG_SCRIPT_PREFIX,
            ) as f:
                f.write(code)
                temp_path = f.name
            cmd = f'MPLCONFIGDIR="{mpl_config_dir}" PYTHONIOENCODING=utf-8 "{python_exe}" "{temp_path}"'
            return self._start_background_task(cmd, kind="python")

        return self._run_bash(f'MPLCONFIGDIR="{mpl_config_dir}" PYTHONIOENCODING=utf-8 "{python_exe}" -', timeout=300, stdin=code)

    @staticmethod
    def _cleanup_stale_bg_scripts(tmp_dir: str | None) -> None:
        """清理过期的后台执行临时脚本。

        后台脚本 delete=False 且随任务结束删除困难，每次执行会残留一个 .py；
        借新任务启动时清理超过 24 小时的旧文件，避免无限累积。
        """
        if not tmp_dir or not os.path.isdir(tmp_dir):
            return
        cutoff = time.time() - _BG_SCRIPT_MAX_AGE_SECONDS
        try:
            for name in os.listdir(tmp_dir):
                if not (name.startswith(_BG_SCRIPT_PREFIX) and name.endswith(".py")):
                    continue
                try:
                    path = os.path.join(tmp_dir, name)
                    if os.path.getmtime(path) < cutoff:
                        os.unlink(path)
                except OSError:
                    pass
        except OSError:
            pass

    def _get_pip_mirror(self) -> str:
        """Load pip mirror from the injected config (registry injects one)."""
        config = self._config
        return config.system.pip_mirror if config is not None else ""

    @staticmethod
    def _filter_notices(result: ToolResult) -> ToolResult:
        """Strip pip [notice] lines from a ToolResult, returning it.

        ``output`` 是只读 property（由 blocks 推导），故重写 blocks 而非赋值 output。
        """
        if '[notice]' not in result.output:
            return result
        from core.llm.types import TextBlock

        lines = result.output.split('\n')
        filtered = [line for line in lines if not line.strip().startswith('[notice]')]
        text = '\n'.join(filtered).replace(
            '\n--- stderr ---\n\n--- end stderr ---', ''
        ).replace(
            '--- stderr ---\n\n--- end stderr ---\n', ''
        ).strip()
        # 保留非文本块，文本统一收敛为单块
        result.blocks = [TextBlock(text=text or '(no output)')] + [
            b for b in result.blocks if not isinstance(b, TextBlock)
        ]
        return result

    def _run_pip(self, subcmd: str, timeout: int = 300) -> ToolResult:
        """Run a pip command with mirror + notice filtering."""
        cmd = f'"{_resolve_python_exe()}" -m pip {subcmd} --disable-pip-version-check'
        return self._filter_notices(self._run_bash(cmd, timeout=timeout))

    def _install_packages(self, packages: str) -> ToolResult:
        """Install Python packages using pip."""
        bad = _first_invalid_package(packages)
        if bad:
            return ToolResult(f"Error: invalid package name '{bad}'", error=True)
        # 每个包单独引号，防止 "pkg1 pkg2" 被 pip 当成单个包名
        quoted = " ".join(f'"{p}"' for p in packages.split())
        mirror = self._get_pip_mirror()
        mirror_arg = f'-i {mirror} ' if mirror else ''
        return self._run_pip(f'install {mirror_arg}{quoted}', timeout=600)

    def _uninstall_packages(self, packages: str) -> ToolResult:
        """Uninstall Python packages."""
        bad = _first_invalid_package(packages)
        if bad:
            return ToolResult(f"Error: invalid package name '{bad}'", error=True)
        quoted = " ".join(f'"{p}"' for p in packages.split())
        return self._run_pip(f'uninstall -y {quoted}')

    def _upgrade_packages(self, packages: str) -> ToolResult:
        """Upgrade Python packages to the latest version."""
        bad = _first_invalid_package(packages)
        if bad:
            return ToolResult(f"Error: invalid package name '{bad}'", error=True)
        quoted = " ".join(f'"{p}"' for p in packages.split())
        mirror = self._get_pip_mirror()
        mirror_arg = f'-i {mirror} ' if mirror else ''
        return self._run_pip(f'install --upgrade {mirror_arg}{quoted}')

    def _check_packages(self, packages: str) -> ToolResult:
        """Check if packages are installed and show their versions."""
        # 包名会被拼进被执行的 Python 源码，必须先过与 pip 动作同一套白名单。
        bad = _first_invalid_package(packages)
        if bad:
            return ToolResult(f"Error: invalid package name '{bad}'", error=True)
        python_exe = _resolve_python_exe()
        pkg_list = packages.split()
        check_names = ', '.join(f'"{p}"' for p in pkg_list)
        code = f"""
import importlib.metadata

targets = [{check_names}]
for name in targets:
    try:
        dist = importlib.metadata.distribution(name)
        print(f"{{dist.metadata['Name']}} {{dist.version}}  [installed]")
    except importlib.metadata.PackageNotFoundError:
        print(f"{{name}}  [not installed]")
"""
        return self._run_bash(f'PYTHONIOENCODING=utf-8 "{python_exe}" -', timeout=30, stdin=code)

    def _show_info(self) -> ToolResult:
        """Show Python environment information."""
        python_exe = _resolve_python_exe()

        # Get Python version and installed packages
        code = """
import sys, io, platform

# Force UTF-8 output on Windows
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

print(f"Python: {sys.version}")
print(f"Platform: {platform.platform()}")
print(f"Executable: {sys.executable}")
print(f"Virtual Environment: {sys.prefix}")

try:
    import importlib.metadata
    packages = sorted(importlib.metadata.distributions(), key=lambda d: d.metadata['Name'].lower())
    print(f"\\nInstalled packages ({len(packages)}):")
    for pkg in packages:
        name = pkg.metadata['Name']
        version = pkg.version
        print(f"  - {name} {version}")
except Exception as e:
    print(f"Error listing packages: {e}")
"""
        result = self._run_bash(f'"{python_exe}" -', timeout=30, stdin=code)

        # Also show pip version
        pip_version = self._run_bash(f'"{_resolve_python_exe()}" -m pip --version', timeout=10)

        if not result.error:
            output = result.output
            if not pip_version.error:
                output = f"pip: {pip_version.output.strip()}\n\n{output}"
            return ToolResult(output)
        return result

