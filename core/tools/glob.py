"""Glob tool - find files by glob pattern or file type.

Uses Python's pathlib.glob for pattern matching, respecting ignore dirs.
Sorted by modification time (newest first), supports pagination with offset/limit.
"""

from __future__ import annotations

import os
from pathlib import Path

from core.security.tool_gate import PathFence
from core.tool_limits import GLOB_RESULT_MAX_CHARS
from core.tools.base import Tool
from core.tools.file_types import TYPE_EXTENSIONS
from core.tools.git_visible import (
    add_ignored_dir_files,
    git_visible_paths,
    literal_dir_prefix,
    pattern_dirs,
)
from core.tools.result import ToolResult


def _expand_braces(pattern: str) -> list[str]:
    """展开花括号组（**/{a,b}/*.{js,md} → ["**/a/*.js", ...]），支持嵌套。

    pathlib 的 glob 不认花括号；不展开时 `**/*.{js,md}` 只会静默返回空结果。
    只展开第一组会漏掉 `**/{a,b}/*.{js,md}`（展开后仍带一组花括号 → 仍为空），
    所以按配对括号递归展开，与 grep 的 `_expand_glob` 同规则（各自保持独立，
    避免工具间横向依赖）。
    """
    start = pattern.find("{")
    if start == -1:
        return [pattern]
    depth, end = 0, -1
    for i in range(start, len(pattern)):
        if pattern[i] == "{":
            depth += 1
        elif pattern[i] == "}":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end == -1:  # 未闭合的花括号：原样保留
        return [pattern]

    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in pattern[start + 1:end]:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    parts = [p for p in parts if p]
    if not parts:
        return [pattern]

    prefix, suffix = pattern[:start], pattern[end + 1:]
    expanded: list[str] = []
    for part in parts:
        expanded.extend(_expand_braces(prefix + part + suffix))
    return expanded


class GlobTool(Tool):
    name = "glob"
    concurrency_safe = True
    prompt_guidelines = (
        "To search an ignored dir (e.g. .cili/tmp), name it explicitly in the pattern or path.",
    )
    description = (
        "- Fast file pattern matching tool that works with any codebase size\n"
        "- Supports glob patterns like \"**/*.js\" or \"src/**/*.ts\"\n"
        "- Returns matching file paths sorted by modification time\n"
        "- Use this tool when you need to find files by name patterns\n"
        "- When you are doing an open ended search that may require multiple rounds of globbing and grepping, use the Agent tool instead"
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "The glob pattern to match files against (e.g. '**/*.js', 'src/**/*.ts').",
            },
            "path": {
                "type": "string",
                "description": "The directory to search in. If not specified, the current working directory will be used. IMPORTANT: Omit this field to use the default directory. DO NOT enter \"undefined\" or \"null\" - simply omit it for the default behavior. Must be a valid directory path if provided.",
            },
            "file_type": {
                "type": "string",
                "description": "File type shortcut: 'py', 'js', 'ts', 'md', 'json', 'yaml', 'html', 'css', 'go', 'rust', 'java', 'kotlin', 'scala', 'sh', 'txt', 'xml', 'svg', 'sql', 'c', 'cpp'. When combined with pattern, both filters apply (intersection).",
            },
            "head_limit": {
                "type": "integer",
                "description": "Limit output to first N results, equivalent to \"| head -N\". Defaults to 1000 when unspecified. Pass 0 for unlimited.",
            },
            "offset": {
                "type": "integer",
                "description": "Skip first N results before applying head_limit, equivalent to \"| tail -n +N | head -N\". Defaults to 0.",
            },
        },
        "required": [],  # pattern or file_type must be provided; execute() validates
    }

    MAX_RESULT_SIZE_CHARS = GLOB_RESULT_MAX_CHARS
    DEFAULT_LIMIT = 1000

    def execute(
        self,
        pattern: str | None = None,
        path: str | None = None,
        file_type: str | None = None,
        head_limit: int | None = None,
        offset: int = 0,
    ) -> ToolResult:
        # Validate: at least one of pattern or file_type must be provided
        if not pattern and not file_type:
            return ToolResult("Error: either 'pattern' or 'file_type' must be provided.", error=True)

        # 越界 → 解析 → 是目录 → 读门（顺序与历史一致：无此目录优先于权限裁决）
        fence = PathFence(self._gate(), read=True)
        if path:
            resolved, gate = fence.read_intent(path)
            if gate is not None:
                return gate
            search_dir = Path(resolved)
        else:
            search_dir = Path(self.cwd)
        if not search_dir.is_dir():
            return ToolResult(f"Error: path is not a directory: {search_dir}", error=True)
        if not path:
            gate = fence.read_intent(str(search_dir))[1]
            if gate is not None:
                return gate

        # Build glob patterns
        required_exts: set[str] | None = None
        if file_type:
            exts = TYPE_EXTENSIONS.get(file_type.lower())
            if not exts:
                return ToolResult(
                    f"Error: unknown file_type '{file_type}'. Available: {', '.join(sorted(TYPE_EXTENSIONS))}",
                    error=True,
                )
            if pattern:
                # pattern 与 file_type 同时给出时取交集；不再让 file_type 静默覆盖 pattern。
                glob_patterns = [pattern]
                required_exts = {e.lstrip("*").lower() for e in exts}
            else:
                glob_patterns = exts
        else:
            glob_patterns = [pattern]

        # 花括号展开（pathlib 不认 {}）；展开后去重，避免重复遍历
        expanded: list[str] = []
        for gp in glob_patterns:
            expanded.extend(_expand_braces(gp))
        glob_patterns = list(dict.fromkeys(expanded))

        # Collect matching files, avoiding duplicates
        seen: set[str] = set()
        matched_files: list[Path] = []
        search_root = search_dir.resolve()

        # 显式写进 pattern 的目录（如 .cili/tmp/*.txt）不受默认忽略列表限制
        explicit_dirs = pattern_dirs(pattern) if pattern else set()
        explicit_prefix = literal_dir_prefix(pattern) if pattern else None

        # git 工作区：按 .gitignore 过滤；用户显式点名的忽略目录仍保留
        git_visible = git_visible_paths(str(search_dir))
        if git_visible is not None and explicit_prefix:
            add_ignored_dir_files(git_visible, search_dir, [explicit_prefix])

        for gp in glob_patterns:
            try:
                for p in search_dir.rglob(gp):
                    if not p.is_file():
                        continue
                    if required_exts is not None and p.suffix.lower() not in required_exts:
                        continue
                    resolved_path = p.resolve()
                    # 符号链接可能把搜索引出 workspace：解析后必须仍在根目录内
                    if not resolved_path.is_relative_to(search_root):
                        continue
                    resolved = str(resolved_path)
                    if git_visible is not None and os.path.normcase(resolved) not in git_visible:
                        continue
                    if resolved in seen:
                        continue
                    # Check ignore dirs
                    if self._should_ignore(p, search_dir, explicit_dirs):
                        continue
                    seen.add(resolved)
                    matched_files.append(p)
            except Exception:
                continue

        def _mtime(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                # 断链/无权限文件：排到末尾，而不是让整个 glob 抛错终止
                return 0.0

        # Sort by modification time (newest first)
        matched_files.sort(key=_mtime, reverse=True)

        total_count = len(matched_files)

        # Apply offset
        if offset < 0:
            offset = 0
        if offset > 0:
            matched_files = matched_files[offset:]

        # Apply head_limit（schema 约定：0 = 不限条数；仍受 MAX_RESULT_SIZE_CHARS 兜底）
        if head_limit is None:
            limit = self.DEFAULT_LIMIT
        elif head_limit > 0:
            limit = head_limit
        else:
            limit = None
        truncated = limit is not None and len(matched_files) > limit
        if truncated:
            matched_files = matched_files[:limit]

        # Build output
        if not matched_files:
            return ToolResult("No files found", meta={"num_files": 0})

        # Convert to relative paths for token savings
        lines = []
        for f in matched_files:
            try:
                rel = f.relative_to(search_dir)
            except ValueError:
                rel = f
            lines.append(rel.as_posix())

        output = "\n".join(lines)

        # 条数不限时仍限总量，避免一次 glob 撑爆上下文
        if len(output) > self.MAX_RESULT_SIZE_CHARS:
            output = output[:self.MAX_RESULT_SIZE_CHARS] + "\n\n... (output truncated)"
        elif offset > 0:
            suffix = "; this window is truncated by head_limit" if truncated else ""
            output += (f"\n\n(Showing results {offset + 1}–{offset + len(lines)} "
                       f"of {total_count}{suffix}.)")
        elif truncated:
            output += f"\n\n(Results are truncated: showing first {len(matched_files)} of {total_count} results. Consider using a more specific path or pattern.)"

        return ToolResult(
            output,
            meta={"num_files": len(matched_files), "total_files": total_count},
        )

    def _should_ignore(self, file_path: Path, search_dir: Path,
                       explicit_dirs: set[str] | None = None) -> bool:
        """Check if file is inside an ignored directory.

        ``explicit_dirs`` 是用户显式写进 pattern 的目录名（如 ``.cili/tmp``）；
        显式点名时不按默认忽略列表过滤。
        """
        explicit_dirs = explicit_dirs or set()
        try:
            rel = file_path.relative_to(search_dir)
            parts = rel.parts
            for part in parts[:-1]:  # Check directory parts only (not the file itself)
                if part in explicit_dirs:
                    continue
                if part in self.IGNORE_DIRS or part.endswith(self.IGNORE_DIR_SUFFIXES):
                    return True
        except ValueError:
            pass
        return False
