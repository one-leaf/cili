"""从磁盘抽取项目事实：语言、命令、入口、目录统计。

纯规则、只用标准库；抽不到就返回空，绝不按语言默认值编造命令。
"""

from __future__ import annotations

import json
import os
import tomllib

from .detect import CODE_MANIFESTS

# ─── 事实抽取（纯规则，标准库）───────────────────────────────────────

_LANGUAGE_BY_EXT = {
    ".py": "python", ".ts": "ts", ".tsx": "ts", ".js": "ts", ".jsx": "ts",
    ".go": "go", ".rs": "rust", ".java": "java", ".kt": "kotlin",
    ".cs": "csharp", ".cpp": "cpp", ".cc": "cpp", ".h": "cpp", ".php": "php",
    ".swift": "swift",
}

_ENTRYPOINT_CANDIDATES = (
    "main.py", "__main__.py", "src/main.py", "app.py", "manage.py",
    "src/index.ts", "src/index.js", "index.js", "cmd/main.go",
    "src/main.rs", "main.go",
)

# 目录统计只看这些名字，避免把 node_modules / .git 之类的噪音算进去
_DIRS_TO_SCAN = ("src", "tests", "test", "docs", "scripts", "lib", "app", "backend", "frontend")
_SKIP_DIRS = frozenset({
    ".git", ".cili", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
})
_MAX_SCAN_FILES = 400


def _read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_toml(path: str) -> dict:
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, ValueError):
        return {}


def _detect_language(cwd: str) -> str:
    """按强清单优先、扩展名统计兜底推断主语言。"""
    names = set(os.listdir(cwd)) if os.path.isdir(cwd) else set()
    if "pyproject.toml" in names or "setup.py" in names or "requirements.txt" in names:
        return "python"
    if "go.mod" in names:
        return "go"
    if "Cargo.toml" in names:
        return "rust"
    if "package.json" in names:
        return "ts"
    if "pom.xml" in names or "build.gradle" in names:
        return "java"
    if "CMakeLists.txt" in names or "Makefile" in names:
        return "cpp"

    counts: dict[str, int] = {}
    scanned = 0
    for root, dirs, files in os.walk(cwd):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in files:
            if name.endswith(".min.js") or name.endswith(".min.css"):
                continue                     # 打包产物不代表项目主语言
            lang = _LANGUAGE_BY_EXT.get(os.path.splitext(name)[1].lower())
            if lang:
                counts[lang] = counts.get(lang, 0) + 1
            scanned += 1
            if scanned >= _MAX_SCAN_FILES:
                break
        if scanned >= _MAX_SCAN_FILES:
            break
    if not counts:
        return ""
    return max(counts, key=counts.get)


def _makefile_commands(cwd: str) -> list[dict]:
    """Makefile 的目标名：跳过 .PHONY、变量定义与缩进的命令行。"""
    commands: list[dict] = []
    try:
        with open(os.path.join(cwd, "Makefile"), encoding="utf-8", errors="replace") as f:
            for line in f:
                if not line or line[0] in ("\t", "#", " ", "."):
                    continue
                if ":" not in line:
                    continue
                target = line.split(":", 1)[0].strip()
                if target and "=" not in target and target != "all":
                    commands.append({"task": target, "cmd": f"make {target}", "source": "Makefile"})
    except OSError:
        pass
    return commands


def _python_commands(cwd: str) -> list[dict]:
    """Python 项目的命令：只认清单/配置里真实存在的，绝不按语言默认值编造。"""
    commands: list[dict] = []
    names = set(os.listdir(cwd))
    pyproject = _read_toml(os.path.join(cwd, "pyproject.toml"))
    tool = pyproject.get("tool") or {}
    if "pytest" in tool:
        commands.append({"task": "测试", "cmd": "pytest", "source": "pyproject"})
    if "ruff" in tool:
        commands.append({"task": "检查", "cmd": "ruff check .", "source": "pyproject"})
    if "mypy" in tool:
        commands.append({"task": "类型检查", "cmd": "mypy .", "source": "pyproject"})
    for name in ((pyproject.get("project") or {}).get("scripts") or {}):
        commands.append({"task": f"运行 {name}", "cmd": name, "source": "pyproject"})
    if ("pytest.ini" in names or "tox.ini" in names) and not any(
        c["cmd"].startswith("pytest") for c in commands
    ):
        commands.append({"task": "测试", "cmd": "pytest", "source": "manifest"})
    return commands


def _node_commands(cwd: str) -> list[dict]:
    pkg = _read_json(os.path.join(cwd, "package.json"))
    return [
        {"task": name, "cmd": f"npm run {name}", "source": "package.json"}
        for name in (pkg.get("scripts") or {})
    ]


def _ci_commands(cwd: str) -> list[dict]:
    """CI 工作流里出现的 run: 行——优先级最高，因为它是实际被执行的。"""
    commands: list[dict] = []
    workflows = os.path.join(cwd, ".github", "workflows")
    if not os.path.isdir(workflows):
        return commands
    for name in sorted(os.listdir(workflows)):
        if not name.endswith((".yml", ".yaml")):
            continue
        try:
            with open(os.path.join(workflows, name), encoding="utf-8", errors="replace") as f:
                for line in f:
                    stripped = line.strip()
                    # YAML 列表项写作 "- run: pytest"；两种形态都要认
                    if stripped.startswith("- "):
                        stripped = stripped[2:].lstrip()
                    if not stripped.startswith("run:"):
                        continue
                    cmd = stripped[len("run:"):].strip().strip("\"'")
                    if cmd and cmd not in ("|", "|-", ">", ">-"):
                        commands.append({"task": f"CI({name})", "cmd": cmd, "source": "ci"})
        except OSError:
            continue
    return commands


_CMD_SOURCE_ORDER = {"ci": 0, "Makefile": 1, "package.json": 2, "pyproject": 3, "manifest": 4}


def _dedupe_commands(commands: list[dict]) -> list[dict]:
    """同一 cmd 只留一条，保留优先级更高的来源。"""
    best: dict[str, dict] = {}
    for cmd in commands:
        current = best.get(cmd["cmd"])
        if current is None or (
            _CMD_SOURCE_ORDER.get(cmd["source"], 9) < _CMD_SOURCE_ORDER.get(current["source"], 9)
        ):
            best[cmd["cmd"]] = cmd
    return sorted(best.values(), key=lambda c: (_CMD_SOURCE_ORDER.get(c["source"], 9), c["task"]))


def _entrypoints(cwd: str) -> list[str]:
    return [name for name in _ENTRYPOINT_CANDIDATES if os.path.isfile(os.path.join(cwd, name))]


def _dir_stats(cwd: str) -> list[dict]:
    """目录职责的素材：只报文件数与扩展名分布，不猜用途。"""
    stats: list[dict] = []
    for name in _DIRS_TO_SCAN:
        path = os.path.join(cwd, name)
        if not os.path.isdir(path):
            continue
        exts: dict[str, int] = {}
        files = 0
        for root, dirs, filenames in os.walk(path):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
            for filename in filenames:
                files += 1
                ext = os.path.splitext(filename)[1].lower()
                if ext:
                    exts[ext] = exts.get(ext, 0) + 1
        stats.append({"dir": name, "files": files, "exts": exts})
    return stats


def extract_facts(cwd: str, category: str, profile: dict | None = None) -> dict:
    """从磁盘抽取可确定的事实；抽不到就是空，不编造。

    ``profile`` 里声明的 ``language`` 优先于磁盘推断——它在向导创建时已落盘，
    比按扩展名数文件可靠（工作区里常有 vendored 的 js 压过主语言）。

    命令来源优先级 CI > 任务脚本 > 清单 scripts，去重后按此顺序排列。
    """
    facts: dict = {
        "language": "", "commands": [], "entrypoints": [], "dir_stats": [], "manifests": [],
    }
    cwd = str(cwd or "")
    if not cwd or not os.path.isdir(cwd):
        return facts

    names = set(os.listdir(cwd))
    facts["manifests"] = [m for m in CODE_MANIFESTS if m in names]
    declared_language = str((profile or {}).get("language") or "")
    facts["language"] = (
        declared_language if declared_language in _LANGUAGE_BY_EXT.values() else _detect_language(cwd)
    )
    facts["entrypoints"] = _entrypoints(cwd)
    facts["dir_stats"] = _dir_stats(cwd)

    if category != "code":
        return facts

    # 多语言并存（pyproject + package.json）时各自出命令，不能只按主语言挑一种
    commands = _ci_commands(cwd)
    if "pyproject.toml" in names or "setup.py" in names or "pytest.ini" in names:
        commands.extend(_python_commands(cwd))
    if facts["language"] == "ts" or "package.json" in names:
        commands.extend(_node_commands(cwd))
    if "Makefile" in names:
        commands.extend(_makefile_commands(cwd))
    facts["commands"] = _dedupe_commands(commands)
    return facts
