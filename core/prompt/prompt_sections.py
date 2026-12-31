"""System prompt 动态段落生成与环境上下文。

统一 Agent 架构下，固定模板文案（原 ROOT/SUB_PROMPT_TEMPLATE）迁入各角色
JSON 的 text block（core/agents/{role}.json）；本模块仅保留动态生成函数，
供 core/prompt/prompt_builder.py 的块/层生成器调用：

- _build_tools_section() — 从工具实例生成工具列表段（tools 块）
- _build_skills_section() — 生成技能发现提示（skills 块；技能清单不常驻，按需搜索）
- build_environment_context() — 动态环境上下文（context 层）

项目指令注入已迁至 ``core/project_instructions``。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from core.time_utils import now_str

logger = logging.getLogger(__name__)

# 工具索引摘要上限：完整说明仍在 description / schema 里，这里只做导航
_TOOL_SNIPPET_MAX_CHARS = 120


# ─── 动态段落构建 ────────────────────────────────────────────────────

def _tool_snippet(tool) -> str:
    """工具索引的一句话摘要：优先 prompt_snippet，否则取 description 首句并截断。"""
    snippet = (getattr(tool, "prompt_snippet", "") or "").strip()
    if not snippet:
        snippet = (tool.description or "").strip().split("\n", 1)[0].strip()
        for sep in (". ", "。", "！", "？"):
            idx = snippet.find(sep)
            if 20 <= idx <= _TOOL_SNIPPET_MAX_CHARS:
                snippet = snippet[: idx + len(sep)].strip()
                break
    if len(snippet) > _TOOL_SNIPPET_MAX_CHARS:
        snippet = snippet[:_TOOL_SNIPPET_MAX_CHARS].rstrip() + "…"
    return snippet or tool.name


def _build_tools_section(tools: list) -> str:
    """从工具实例生成工具列表段落（name + 一句话摘要）。"""
    if not tools:
        return ""
    lines = [
        "## Tools", "",
        "You have access to the following tools:",
        "Issue independent tool calls in the same turn; they run in parallel.",
    ]
    for tool in tools:
        lines.append(f"- **{tool.name}** — {_tool_snippet(tool)}")
    return "\n".join(lines)


def _build_deferred_tools_section(deferred_tools: list) -> str:
    """生成延迟工具摘要段：只列名称，引导模型用 tool_search 加载。"""
    if not deferred_tools:
        return ""
    lines = [
        "## Deferred Tools",
        "",
        "The following tools are available but not loaded by default.",
        "Use `tool_search(query='select:<name>')` or a keyword query to load a tool's full schema before using it.",
        "Once loaded, the tool becomes active for the rest of the session.",
        "Batch all tools you expect to need into one query (e.g. `select:A,B,C` or a prefix/group query): each load changes the tool set and invalidates the prompt cache for the next request.",
        "",
    ]
    for tool in sorted(deferred_tools, key=lambda t: t.name):
        lines.append(f"- {tool.name}")
    return "\n".join(lines)


def _build_skills_section(role: str, interface: str | None = None,
                          workspace_uuid: str = "") -> str:
    """生成技能发现提示（技能清单不常驻系统提示）。

    ``interface`` 为当前驱动接口（解析后的档案名）；None 表示未声明——
    声明了 ``interfaces`` 的技能在此情形一律不可见。

    技能数量会随工作区安装增长，把每条 description 都放进系统提示会挤占
    上下文。这里只给数量与检索指引，模型按任务关键词调用
    ``skill(action='search')`` 发现技能，再 ``read`` 加载正文；代价是模型
    必须先发起一次搜索。
    """
    from core.skills_catalog import list_skills

    skills = list_skills(role, interface, workspace_uuid)
    if not skills:
        return ""

    lines = [
        "## Available Skills", "",
        f"{len(skills)} skills are installed. Call `skill(action='search', query='<task keywords>')` "
        "to find matching skills; Chinese or English keywords both work.",
        "If one matches, call `skill(action='read', skill_id='...')` and follow its instructions.",
        "",
    ]
    for skill in skills:
        source = " (workspace)" if skill.get("source") == "workspace" else ""
        lines.append(f"- {skill['name']} (`{skill['id']}`){source}")
    lines += ["", "Descriptions are not listed here; `skill(action='list')` shows them all."]
    return "\n".join(lines)


# ─── 动态环境上下文（context 层）──────────────────────────────────────

def build_environment_context(workspace_uuid: str = "", cwd: str = "", *,
                              tools: list[str] | None = None,
                              session_date: str = "") -> str:
    """构建动态环境变量，作为独立 user 消息段注入。

    ``session_date`` 是会话开始日期（YYYY-MM-DD），冻结后跨天不变；
    缺省取当天。只注入日期，不注入时分秒；精确时间由模型调用 clock。
    包含：Workspace、OS、Shell、Python、Temporary Files、Session Date。
    记忆不在这里：它由独立的 memory block 生成，便于单独失效与更新。
    """
    import platform
    available = set(tools) if tools is not None else {"bash", "pwsh"}
    has_shell = "bash" in available or "pwsh" in available
    from core.ws.workspaces import get_workspace_data_dir
    # 工作区临时目录：写在 {workspace}/.cili/tmp 内，受统一路径权限（写/删限工作区）约束
    tmp_dir = str(get_workspace_data_dir(workspace_uuid) / "tmp")

    try:
        from core.platform.node_identity import get_node_identity
        node = get_node_identity()
        node_line = f"Node: `{node['id']}` ({node['name']})"
    except Exception:
        node_line = "Node: unavailable"
    parts = [
        "## Workspace",
        "",
        f"Workspace ID: `{workspace_uuid}`",
        f"Workspace directory (CWD): `{cwd}`",
        node_line,
        "",
        "**This directory is the CWD for all tool executions**. All relative paths resolve against this directory.",
        "",
        "**Path convention**: pass workspace-relative paths to every tool (e.g. `src/app.py`) rather than absolute paths. Do not use `../` or any relative path that escapes the workspace boundary. If a file outside the workspace is genuinely required, pass its absolute path (subject to the permission policy) or ask the user first.",
        "",
        "## Operating System",
        "",
        f"`{platform.system()} {platform.release()}`",
        "",
        "## Shell Environment",
        "",
        "Use the dedicated tool for each environment. Cross-invoking another shell may be denied by the permission policy.",
        "",
        "| Tool | Environment | Use For |",
        "|------|-------------|---------|",
    ]
    if "bash" in available:
        parts.append("| `bash` | Git Bash (MSYS2) | ls, git, npm, curl, Unix commands, Python |")
    if "pwsh" in available:
        parts.append("| `pwsh` | PowerShell | Get-*, Set-*, Windows APIs, registry |")
    parts.append("")
    if "bash" in available:
        parts.extend([
            "**Path format for bash**: use forward-slash Windows paths (e.g., `E:/path/to/file`, `C:/Users/name`) "
            "— Git Bash and Python both accept them. Quoted backslash paths (`\"E:\\path\\to\\file\"`) also work "
            "in shell commands, but unquoted backslashes are eaten by bash. `/e/path/to/file` works in shell "
            "commands, but Python invoked from bash is a native Windows interpreter and does not understand "
            "`/e/...` — pass Windows paths inside Python code.",
            "",
        ])
    if "pwsh" in available:
        parts.extend([
            "**Path format for pwsh**: Use native Windows format (e.g., `C:\\Users`).",
            "",
        ])
    if has_shell:
        parts.extend([
            "## Python",
            "",
            "Python is executed through the shell tool (`bash` in this setup): the managed Python "
            "and its packages are first on `PATH`, so `python` / `python3` work directly. "
            "For short scripts use a quoted heredoc (`python - <<'PY' ... PY`); for longer ones "
            "`write` the file and run `python script.py`. Install packages with `python -m pip install <pkg>` "
            "(the pip mirror is already configured).",
            "",
            "Pre-installed: requests, httpx, beautifulsoup4, lxml, numpy, pandas, pyyaml, toml, Pillow, pytest. "
            "Matplotlib CJK fonts are preconfigured — use Chinese text directly; use mathtext `$...$` for "
            "sub/superscripts, not Unicode ₁₂³. Save generated images to a workspace-relative path; never call "
            "`plt.show()` / `Image.show()` / `cv2.imshow()`.",
            "",
            "Python code is statically analyzed: avoid eval/exec/compile, os.system/popen, subprocess invoking "
            "shells, and invoking other shell tools from Python code; keep write/delete paths literal so the path check "
            "can resolve them. Built-in skill scripts under core/skills run without approval when invoked with "
            "`python <script>`; workspace skill scripts still go through the checks. Respect stdout/exit codes; "
            "for long jobs use the shell tool's `run_in_background`.",
            "",
        ])
    parts.extend([
        "## Temporary Files",
        "",
        f"Workspace temp directory: `{tmp_dir}` (inside the workspace).",
        "",
        "Use this directory for all intermediate files, temp outputs, downloads, and program state files. Do not scatter temp files in the working directory or write them to the system temp directory.",
        "Writes/deletes inside the workspace are allowed by default, except sensitive paths (.git/, shell startup files, .vscode/, .idea/, and .cili/ data outside tmp/ and cache/) which need confirmation; outside actions follow the workspace permission settings (allow / AI judgment / user confirmation / deny). Reads outside follow the read policy.",
    ])
    if "temp" in available:
        parts.extend([
            "For session-scoped temp storage use the `temp` tool — it creates "
            "`{workspace}/.cili/tmp/{session_id}/`.",
        ])
    if has_shell:
        parts.append(
            "In Python run through the shell tool, `tempfile` and the `TEMP`/`TMP`/`TMPDIR` environment "
            "variables are redirected to the workspace temp directory, so `tempfile.gettempdir()` "
            "resolves inside the workspace."
        )
    # 会话开始日期冻结（设计 5.10.12）；精确当前时间由模型调用 clock
    date = (session_date or now_str())[:10]
    parts.extend([
        "",
        "## Session Date",
        "",
        f"Session start date: {date} (frozen for this session). "
        "For the exact current time, call the `clock` tool (action='now').",
    ])

    return "\n".join(parts)


# ─── 记忆注入（codex 式：检索指令 + 基础摘要 + 本机详细摘要）──────────

_MEMORY_RECENT_IN_BASIC = 10          # 基础摘要里的最近条目数
_MEMORY_TOP_TAGS = 6                  # 每类展示的 Top tags 数

# 记忆段渲染缓存：key=memory_dir|shared_path，value=(signature, text)。
# 签名只看文件数/总大小/最大 mtime，避免每次构建都解析 936 个条目。
_MEMORY_RENDER_CACHE: dict[str, tuple[str, str]] = {}
_MEMORY_RENDER_CACHE_MAX = 32


def _memory_signature(memory_dir: Path, shared_path: Path | None) -> str:
    parts: list[str] = []
    for base in (memory_dir / "entries", memory_dir / "archive"):
        count = 0
        latest = 0
        total = 0
        if base.is_dir():
            for path in base.rglob("*.md"):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                count += 1
                latest = max(latest, stat.st_mtime_ns)
                total += stat.st_size
        parts.append(f"{count}:{latest}:{total}")
    from core.memory.memory_paths import resolve_existing
    summary_path = resolve_existing(memory_dir, "summary.md")
    for path in (summary_path, shared_path):
        if path is None:
            parts.append("none")
            continue
        try:
            stat = path.stat()
            parts.append(f"{stat.st_mtime_ns}:{stat.st_size}")
        except OSError:
            parts.append("0:0")
    return "|".join(parts)


_MEMORY_INSTRUCTION = """## Memory

You have a persistent workspace memory. The Basic Summary below is a snapshot, not the full memory.
- Use memory by default when the task may depend on prior decisions, conventions, user preferences, or earlier work. Skip only for clearly self-contained requests (time, translation, one-line commands, formatting).
- Quick memory pass (<= 4-6 steps): memory(action="find", query="several keywords") -> memory(action="read", name="...") for the 1-2 most relevant entries. If nothing relevant, stop; do not scan everything.
- Search by type when useful: preference for user habits, skill for reusable techniques, fact for project facts/decisions, reference for external sources.
- Treat preference and skill entries as guidance to follow unless the user contradicts them; treat fact and reference entries as evidence to verify before asserting.
- Memory is not live state. Entries older than 30 days are marked stale; verify against current code/files before asserting, and say when a claim comes from memory.
- Save only when the user explicitly asks to remember, or a durable preference/decision is clearly established. Search first; update an existing entry instead of creating a duplicate."""


def build_memory_section(workspace_uuid: str, tools: list[str] | None = None) -> str:
    """记忆 block：检索指令 + 基础摘要 + 本机详细摘要。

    门控：当前角色必须有 memory 工具，且工作区开启了记忆。任何异常都降级为
    "只有检索指令"，不阻塞请求。
    """
    if tools is not None and "memory" not in set(tools or []):
        return ""
    if not workspace_uuid:
        return ""
    try:
        from core.memory.memory_service import memory_enabled
        from core.ws.workspaces import get_workspace_data_dir

        if not memory_enabled(workspace_uuid):
            return ""
        data_dir = get_workspace_data_dir(workspace_uuid)
        return _render_memory_section(
            data_dir / "memory",
            data_dir / "config" / "memory" / "basic-summary.json",
        )
    except Exception:
        logger.debug("Memory section unavailable, fallback to instructions", exc_info=True)
        return _MEMORY_INSTRUCTION


def _render_memory_section(memory_dir: Path, shared_path: Path | None = None) -> str:
    """渲染记忆段。shared_path 为共享基础摘要；指纹不一致时本地重算。"""
    cache_key = f"{memory_dir}|{shared_path}"
    signature = _memory_signature(memory_dir, shared_path)
    cached = _MEMORY_RENDER_CACHE.get(cache_key)
    if cached and cached[0] == signature:
        return cached[1]

    parts = [_MEMORY_INSTRUCTION, "", "### Basic Summary"]
    try:
        from core.memory.memory_paths import read_text as read_memory_text
        from core.memory.memory_store import MemoryStore

        store = MemoryStore(str(memory_dir))
        fingerprint = store.catalog_fingerprint()
        basic = _load_shared_basic(shared_path, fingerprint)
        source = "shared"
        if basic is None:
            basic = store.basic_summary(
                recent=_MEMORY_RECENT_IN_BASIC, top_tags=_MEMORY_TOP_TAGS,
            )
            basic = {**basic, "generated_at": now_str()}
            source = "local"

        by_type = basic.get("by_type") or {}
        counts = " / ".join(
            f"{t} {int(by_type.get(t, 0) or 0)}"
            for t in ("fact", "preference", "skill", "reference")
        )
        parts.append(
            f"- entries: {int(basic.get('entries', 0) or 0)} ({counts})"
        )
        # 只保留日期：完整时间戳每次重渲染都变，会让 system prompt 前缀失配、
        # 整段 prompt cache 失效（记忆条目的 mtime 变化就会触发重渲染）。
        generated_date = str(basic.get("generated_at") or "").strip()[:10] or "unknown"
        parts.append(
            f"- stale: {int(basic.get('stale', 0) or 0)} · "
            f"archived: {int(basic.get('archived', 0) or 0)} · "
            f"generated: {generated_date} · {source}"
        )

        top_tags = basic.get("top_tags") or {}
        tag_lines = [
            f"  - {t}: {', '.join(top_tags.get(t) or [])}"
            for t in ("fact", "preference", "skill", "reference")
            if top_tags.get(t)
        ]
        if tag_lines:
            parts.append("- top tags:")
            parts.extend(tag_lines)

        recent = basic.get("recent") or []
        if recent:
            parts.append("- recently updated:")
            for item in recent[:_MEMORY_RECENT_IN_BASIC]:
                title = str(item.get("title") or item.get("name") or "").strip()
                name = str(item.get("name") or "").strip()
                parts.append(f"  - {title} (`{name}`)")

        # 注入上限与生成侧共用同一个常量：两边口径不一致时，注入截断会
        # 悄悄砍掉尾部章节，而生成侧却认为内容完整。
        from core.memory.memory_store import MAX_SUMMARY_CHARS

        detailed = _strip_basic_section(
            read_memory_text(str(memory_dir), "summary.md")
        ).strip()[:MAX_SUMMARY_CHARS]
        if detailed:
            parts.extend(["", "### Memory Summary (local)", detailed])
    except Exception:
        logger.debug("Memory summary unavailable", exc_info=True)
    text = "\n".join(parts)
    _MEMORY_RENDER_CACHE[cache_key] = (signature, text)
    if len(_MEMORY_RENDER_CACHE) > _MEMORY_RENDER_CACHE_MAX:
        _MEMORY_RENDER_CACHE.pop(next(iter(_MEMORY_RENDER_CACHE)))
    return text


def _load_shared_basic(path: Path | None, fingerprint: str) -> dict | None:
    """读取共享基础摘要；缺失、损坏或指纹不一致时返回 None。"""
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("catalog_fingerprint") != fingerprint:
        return None
    return data


def _strip_basic_section(text: str) -> str:
    """从本机 summary.md 中移除代码生成的 Basic Summary，避免重复注入。"""
    if not text.strip():
        return ""
    lines: list[str] = []
    skipping = False
    for line in text.splitlines():
        if line.strip().lower().startswith("## basic summary"):
            skipping = True
            continue
        if skipping and line.startswith("## "):
            skipping = False
        if not skipping:
            lines.append(line)
    return "\n".join(lines).strip()
