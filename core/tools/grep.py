"""Grep tool - search file contents."""

from __future__ import annotations

import os
import re
from pathlib import Path

from core.security.tool_gate import PathFence
from core.tool_limits import BASH_RESULT_MAX_CHARS
from core.tools.base import Tool
from core.tools.file_types import TYPE_EXTENSIONS
from core.tools.git_visible import (
    add_ignored_dir_files,
    git_visible_paths,
    is_git_ignored,
    literal_dir_prefix,
)
from core.tools.result import ToolResult
from core.tools.shell import ShellMixin, shell_escape

# 嵌套量词检测（ReDoS 风险模式）
_REDOS_PATTERN = re.compile(
    r'\([^)]*[+*][^)]*\)[+*]|\([^)]*\{[^)]*\}[^)]*\)[+*{]'
)


def _sanitize_regex(pattern: str) -> str:
    r"""把 PCRE 风格的 \d/\D 翻译成 ERE（GNU grep -E 不支持 \d，会把 \d 当字面 d）。

    逐字符扫描：跳过字符类 [...] 内部，避免把 [\d] 误译为 [[0-9]]；仅当 \d 的
    反斜杠未被自身转义（连续奇数个反斜杠）时才替换。
    """
    out: list[str] = []
    in_class = False
    escaped = False  # 当前字符被奇数个反斜杠转义（如 \[ 是字面 [）
    i, n = 0, len(pattern)
    while i < n:
        ch = pattern[i]
        if escaped:
            out.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\":
            j = i
            while j < n and pattern[j] == "\\":
                j += 1
            count = j - i
            if not in_class and count % 2 == 1 and j < n and pattern[j] in ("d", "D"):
                out.extend(["\\"] * (count - 1))
                out.append("[0-9]" if pattern[j] == "d" else "[^0-9]")
                i = j + 1
                continue
            out.extend(["\\"] * count)
            i = j
            escaped = (count % 2 == 1)
            continue
        if ch == "[" and not in_class:
            in_class = True
            out.append(ch)
            i += 1
            continue
        if ch == "]" and in_class:
            in_class = False
            out.append(ch)
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


class GrepTool(ShellMixin, Tool):
    name = "grep"
    concurrency_safe = True
    description = (
        "Search file contents using regular expressions. "
        "Supports case-insensitive matching, context lines, glob filters, and file type shortcuts. "
        "Use output_mode to get just file names or match counts. "
        "Use fixed_strings for literal text search (no regex). "
        "Respects common ignore patterns (.git, node_modules, __pycache__, etc.)."
    )
    parameters = {
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Regular expression pattern to search for (or literal text when fixed_strings=true). \\d/\\D are supported (auto-converted to [0-9]/[^0-9]).",
            },
            "path": {
                "type": "string",
                "description": "File or directory to search in. Defaults to current working directory.",
            },
            "glob": {
                "type": "string",
                "description": "File-name pattern to filter files, matched against the basename (e.g. '*.py'); use 'path' to choose directories. Superseded by 'file_type' if both set.",
            },
            "file_type": {
                "type": "string",
                "description": "File type shortcut: 'py', 'js', 'ts', 'md', 'json', 'yaml', 'html', 'css', 'go', 'rust', 'java', 'kotlin', 'scala', 'sh', 'txt', 'xml', 'svg', 'sql', 'c', 'cpp'. Overrides glob.",
            },
            "case_insensitive": {
                "type": "boolean",
                "description": "Case-insensitive search (default: false).",
            },
            "fixed_strings": {
                "type": "boolean",
                "description": "Treat pattern as literal text, not regex (default: false).",
            },
            "output_mode": {
                "type": "string",
                "enum": ["content", "files_with_matches", "count"],
                "description": "'content' (default): matching lines with context. 'files_with_matches': just file paths. 'count': match count per file.",
            },
            "context": {
                "type": "integer",
                "description": "Number of context lines before and after each match (default: 0). Only used in 'content' mode.",
            },
            "max_results": {
                "type": "integer",
                "description": "Maximum number of matches to return (default: 250).",
            },
            "timeout": {
                "type": "integer",
                "description": (
                    "Search timeout in seconds (default: 60). Searching a whole repo "
                    "with runtime data can exceed the default — narrow the path or raise this."
                ),
            },
        },
        "required": ["pattern"],
    }

    MAX_FILES = 100                  # 最多检索 100 个文件
    MAX_COLUMNS = 500                # 每行最大字符数（防止长行撑爆上下文）
    MAX_LIST_OUTPUT_CHARS = BASH_RESULT_MAX_CHARS   # 与 shell 硬上限一致，避免「常量看似更大但被截断」
    MAX_COUNT_OUTPUT_CHARS = BASH_RESULT_MAX_CHARS  # 与 shell 硬上限一致

    def execute(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        file_type: str | None = None,
        case_insensitive: bool = False,
        fixed_strings: bool = False,
        output_mode: str = "content",
        context: int = 0,
        max_results: int = 250,
        timeout: int = 60,
    ) -> ToolResult:
        # ReDoS 防护：检测嵌套量词模式（固定字符串跳过）
        if not fixed_strings and _REDOS_PATTERN.search(pattern):
            return ToolResult(
                "Error: pattern contains nested quantifiers which may cause ReDoS. "
                "Use fixed_strings=true for literal search, or simplify the regex."
            )

        # PCRE 的 \d/\D 不是 ERE（GNU grep 会把 \d 当字面 d），先翻译成 [0-9]/[^0-9]
        if not fixed_strings:
            pattern = _sanitize_regex(pattern)

        # Resolve to absolute path
        fence = PathFence(self._gate(), read=True)
        if path:
            path, gate = fence.read_intent(path)
        else:
            path = self.cwd
            gate = fence.read_intent(path)[1]
        if gate is not None:
            return gate
        # 统一为 / 分隔符：git bash 下目录遍历输出 /、单文件会原样回显 \，归一化避免混用
        path = path.replace("\\", "/")

        if not os.path.exists(path):
            return ToolResult(f"错误: 路径不存在: {path}", error=True)

        # Step 1: Get all matching files first
        try:
            matching_files = self._find_matching_files(
                pattern=pattern,
                path=path,
                glob=glob,
                file_type=file_type,
                case_insensitive=case_insensitive,
                fixed_strings=fixed_strings,
                timeout=timeout,
            )
        except ValueError as e:
            return ToolResult(f"错误: {e}", error=True)

        if not matching_files:
            return ToolResult("No matches found.", meta={"num_files": 0, "num_matches": 0})

        # Step 2: Sort files by modification time (newest first)
        files_with_mtime = []
        for f in matching_files:
            try:
                mtime = os.path.getmtime(f)
                files_with_mtime.append((f, mtime))
            except OSError:
                continue
        files_with_mtime.sort(key=lambda x: x[1], reverse=True)
        sorted_files = [f for f, _ in files_with_mtime]

        # Limit to MAX_FILES
        if len(sorted_files) > self.MAX_FILES:
            sorted_files = sorted_files[:self.MAX_FILES]

        # Step 3: Generate output based on mode
        if output_mode == "files_with_matches":
            output = '\n'.join(sorted_files[:max_results])
            if len(sorted_files) > max_results:
                output += f"\n\n... ({len(sorted_files)} files total, limited to {max_results})"
            return ToolResult(output, meta={"num_files": len(sorted_files)})

        elif output_mode == "count":
            return self._count_mode(
                sorted_files, pattern, case_insensitive, fixed_strings, max_results, timeout
            )

        else:  # content mode
            return self._content_mode(
                sorted_files, pattern, case_insensitive, fixed_strings, context,
                max_results, timeout,
            )

    def _find_matching_files_git(
        self,
        pattern: str,
        path: str,
        glob: str | None,
        file_type: str | None,
        case_insensitive: bool,
        fixed_strings: bool,
        timeout: int,
    ) -> list[str] | None:
        """git 工作区：按 .gitignore 取候选文件后 grep -l。

        None = 不是 git 目录/路径本身被忽略，调用方回退旧版 grep -r。
        """
        path_obj = Path(path)
        if not path_obj.is_dir() or is_git_ignored(str(path_obj)):
            return None
        visible = git_visible_paths(str(path_obj))
        if visible is None:
            return None
        explicit_prefix = literal_dir_prefix(glob) if glob else None
        if explicit_prefix:
            add_ignored_dir_files(visible, path_obj, [explicit_prefix])

        if file_type:
            patterns = TYPE_EXTENSIONS.get(file_type.lower())
            if not patterns:
                return []
        elif glob:
            patterns = self._expand_glob(glob)
        else:
            patterns = ["*"]

        candidates = self._glob_candidates(path_obj, patterns, glob, visible)
        if not candidates:
            return []
        return self._grep_files(
            pattern, candidates, case_insensitive, fixed_strings, timeout
        )

    def _glob_candidates(
        self,
        path_obj: Path,
        patterns: list[str],
        glob: str | None,
        visible: set[str] | None,
    ) -> list[str]:
        """按 glob pattern 枚举候选文件（visible=None 表示不做 git 可见性过滤）。"""
        explicit_prefix = literal_dir_prefix(glob) if glob else None
        explicit_dirs = set(Path(explicit_prefix).parts) if explicit_prefix else set()

        root = path_obj.resolve()
        candidates: list[str] = []
        seen: set[str] = set()
        for gp in patterns:
            try:
                for p in path_obj.rglob(gp):
                    if not p.is_file():
                        continue
                    resolved_path = p.resolve()
                    # rglob 会跟随符号链接目录，grep -r 不会：解析后越出搜索根的跳过
                    if not resolved_path.is_relative_to(root):
                        continue
                    resolved = os.path.normcase(str(resolved_path))
                    if (visible is not None and resolved not in visible) or resolved in seen:
                        continue
                    rel_parts = p.relative_to(path_obj).parts[:-1]
                    if any(
                        (part in self.IGNORE_DIRS or part.endswith(self.IGNORE_DIR_SUFFIXES))
                        and part not in explicit_dirs
                        for part in rel_parts
                    ):
                        continue
                    seen.add(resolved)
                    candidates.append(str(p))
            except Exception:
                continue
        return candidates

    def _grep_files(
        self,
        pattern: str,
        files: list[str],
        case_insensitive: bool,
        fixed_strings: bool,
        timeout: int,
    ) -> list[str]:
        """把已知文件列表批量交给 grep -l，返回内容命中的文件。"""
        matched: list[str] = []
        for chunk in self._chunked(files, self._GREP_BATCH_SIZE):
            cmd_parts = ["grep", "-l"]
            cmd_parts.append("-F" if fixed_strings else "-E")
            if case_insensitive:
                cmd_parts.append("-i")
            cmd_parts.extend(["-e", pattern])
            cmd_parts.extend(chunk)
            cmd = " ".join(shell_escape(p) for p in cmd_parts) + " || true"
            result = self._run_bash(
                cmd, timeout=timeout, max_chars=self.MAX_LIST_OUTPUT_CHARS
            )
            if result.error:
                raise ValueError(f"grep failed: {result.output.strip()[:300]}")
            for line in (result.output or "").strip().split("\n"):
                if line and line != "(no output)" and not line.startswith("grep:"):
                    matched.append(line)
        return matched

    def _find_matching_files(
        self,
        pattern: str,
        path: str,
        glob: str | None,
        file_type: str | None,
        case_insensitive: bool,
        fixed_strings: bool,
        timeout: int,
    ) -> list[str]:
        """Find all files matching the pattern using grep -l."""
        git_files = self._find_matching_files_git(
            pattern=pattern,
            path=path,
            glob=glob,
            file_type=file_type,
            case_insensitive=case_insensitive,
            fixed_strings=fixed_strings,
            timeout=timeout,
        )
        if git_files is not None:
            return git_files

        # grep 的 --include 只匹配 basename：带目录成分的 glob（**/sub/*.js）
        # 不论怎么写都永不命中。这类 pattern 改走 rglob 枚举 + 批量 grep -l
        # （非 git 目录无 .gitignore 可过滤，visible=None）。
        patterns: list[str] | None = None
        if file_type:
            patterns = TYPE_EXTENSIONS.get(file_type.lower())
            if not patterns:
                return []
        elif glob:
            patterns = self._expand_glob(glob)
        if patterns is not None and Path(path).is_dir() and any(
            "/" in g or "\\" in g for g in patterns
        ):
            candidates = self._glob_candidates(Path(path), patterns, glob, None)
            if not candidates:
                return []
            return self._grep_files(
                pattern, candidates, case_insensitive, fixed_strings, timeout
            )

        cmd_parts = ["grep", "-r", "-l"]

        if fixed_strings:
            cmd_parts.append("-F")
        else:
            cmd_parts.append("-E")

        if case_insensitive:
            cmd_parts.append("-i")

        # File filtering
        if patterns is not None:
            # 花括号展开：*.{js,py} → --include "*.js" --include "*.py"
            # （grep 的 --include 不做 shell 式花括号展开，多个 --include 是 OR 关系）
            for g in patterns:
                cmd_parts.extend(["--include", g])

        # Exclude ignored directories
        for d in self.IGNORE_DIRS:
            cmd_parts.extend(["--exclude-dir", d])
        # 后缀型忽略项（egg-info 目录名带包名前缀，如 foo.egg-info）
        for suffix in self.IGNORE_DIR_SUFFIXES:
            cmd_parts.extend(["--exclude-dir", f"*{suffix}"])

        cmd_parts.extend(["-e", pattern, path])
        cmd = " ".join(shell_escape(p) for p in cmd_parts)
        cmd += " || true"

        result = self._run_bash(
            cmd, timeout=timeout, max_chars=self.MAX_LIST_OUTPUT_CHARS
        )
        # _run_bash 无输出时返回占位符 "(no output)"（而非空串）；命令带 `|| true`
        # 使退出码恒为 0，grep 无匹配（退出码 1）也走这里，按"无匹配文件"处理。
        # 但 result.error 表示超时/启动失败，不能伪装成"无匹配"。
        if result.error:
            raise ValueError(f"grep failed: {result.output.strip()[:300]}")
        if not result.output:
            return []
        if result.output.strip() == "(no output)":
            return []

        # stderr 与 stdout 合并输出：grep 的诊断（路径不存在/权限/非法正则）以
        # "grep: ..." 开头，须与真实匹配文件行区分开——全为诊断时报错（由调用方
        # 捕获转成错误结果），否则静默丢弃。新版 GNU grep 的 warning（如
        # "grep: warning: stray \ before d"）不是失败，不能当错误抛出。
        lines = [line for line in result.output.strip().split('\n') if line]
        diagnostics = [
            line for line in lines
            if line.startswith("grep:") and not line.startswith("grep: warning:")
        ]
        files = [line for line in lines if not line.startswith("grep:")]
        if not files and diagnostics:
            raise ValueError("; ".join(diagnostics))
        return files

    # 每批传入 grep 的文件数：一次子进程处理一批，避免逐文件起子进程
    # （Windows 上 Git Bash 进程启动 ~50-100ms，100 文件逐个执行需 10s+），
    # 同时控制单条命令长度低于 Windows 命令行上限
    _GREP_BATCH_SIZE = 50

    @staticmethod
    def _chunked(items: list[str], size: int) -> list[list[str]]:
        return [items[i:i + size] for i in range(0, len(items), size)]

    @staticmethod
    def _expand_glob(glob_pattern: str) -> list[str]:
        """展开 glob 中的花括号组（*.{js,py} → ["*.js", "*.py"]），支持嵌套。

        与 glob 工具同规则（各自保持独立）：只展开第一组会漏掉
        ``**/{a,b}/*.{js,md}`` 这种多组 pattern。
        """
        start = glob_pattern.find("{")
        if start == -1:
            return [glob_pattern]
        depth, end = 0, -1
        for i in range(start, len(glob_pattern)):
            if glob_pattern[i] == "{":
                depth += 1
            elif glob_pattern[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end == -1:
            return [glob_pattern]

        parts: list[str] = []
        buf: list[str] = []
        depth = 0
        for ch in glob_pattern[start + 1:end]:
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
            return [glob_pattern]

        prefix, suffix = glob_pattern[:start], glob_pattern[end + 1:]
        expanded: list[str] = []
        for part in parts:
            expanded.extend(
                GrepTool._expand_glob(prefix + part + suffix)
            )
        return expanded

    def _count_mode(
        self,
        sorted_files: list[str],
        pattern: str,
        case_insensitive: bool,
        fixed_strings: bool,
        max_results: int,
        timeout: int,
    ) -> ToolResult:
        """Generate count output for sorted files (batched grep -c)."""
        selected = sorted_files[:max_results]
        output_lines = []
        for chunk in self._chunked(selected, self._GREP_BATCH_SIZE):
            cmd_parts = ["grep", "-c"]
            if fixed_strings:
                cmd_parts.append("-F")
            else:
                cmd_parts.append("-E")
            if case_insensitive:
                cmd_parts.append("-i")
            cmd_parts.extend(["-e", pattern])
            cmd_parts.extend(chunk)
            cmd = " ".join(shell_escape(p) for p in cmd_parts)
            cmd += " || true"
            result = self._run_bash(
                cmd, timeout=timeout, max_chars=self.MAX_COUNT_OUTPUT_CHARS
            )
            # 多文件时 grep -c 输出 "path:count"；单文件块只输出 count，需补文件名。
            # 同时丢弃 "grep: ..." 诊断（与 _find_matching_files 一致）
            lines = [
                line for line in (result.output or "").strip().split('\n')
                if line and not line.startswith("grep:")
            ]
            if len(chunk) == 1 and lines and ":" not in lines[0]:
                output_lines.append(f"{chunk[0]}:{lines[0]}")
            else:
                output_lines.extend(lines)

        output = '\n'.join(output_lines)
        if len(sorted_files) > max_results:
            output += f"\n\n... ({len(sorted_files)} files total, limited to {max_results})"
        # 输出行形如 "path:count"；Windows 路径本身含冒号，从右侧切分
        num_matches = 0
        for line in output_lines:
            tail = line.rsplit(":", 1)
            if len(tail) == 2 and tail[1].strip().isdigit():
                num_matches += int(tail[1])
        # 只统计真正产出计数行的文件（读不了/二进制文件会输出被丢弃的诊断），
        # 与 num_matches 同一口径
        return ToolResult(
            output, meta={"num_files": len(output_lines), "num_matches": num_matches}
        )

    def _content_mode(
        self,
        sorted_files: list[str],
        pattern: str,
        case_insensitive: bool,
        fixed_strings: bool,
        context: int,
        max_results: int,
        timeout: int,
    ) -> ToolResult:
        """Generate content output for sorted files (batched grep -n -H)."""
        output_lines = []
        total_lines = 0
        remaining = max_results

        for chunk in self._chunked(sorted_files, self._GREP_BATCH_SIZE):
            cmd_parts = ["grep", "-n", "-H"]
            if fixed_strings:
                cmd_parts.append("-F")
            else:
                cmd_parts.append("-E")
            if case_insensitive:
                cmd_parts.append("-i")
            if context > 0:
                cmd_parts.extend(["-C", str(context)])
            cmd_parts.extend(["-e", pattern])
            cmd_parts.extend(chunk)
            cmd = " ".join(shell_escape(p) for p in cmd_parts)
            # -H 强制输出文件名前缀（grep -n 多文件输出格式为 path:linenum:content），
            # 无需再手动拼接
            cmd += f" | cut -c1-{self.MAX_COLUMNS} | head -n {remaining} || true"

            result = self._run_bash(
                cmd, timeout=timeout, max_chars=self.MAX_LIST_OUTPUT_CHARS
            )
            if result.output:
                for line in result.output.strip().split('\n'):
                    if total_lines >= max_results:
                        break
                    # 与 _find_matching_files 一致：丢弃 "grep: ..." 诊断
                    # （路径不存在/权限/非法正则），否则会混进匹配行
                    if line and not line.startswith("grep:"):
                        output_lines.append(line)
                        total_lines += 1

            if total_lines >= max_results:
                break
            remaining = max_results - total_lines

        output = '\n'.join(output_lines)
        if total_lines >= max_results:
            output += f"\n\n... (results limited to {max_results} lines)"
        # 匹配行以 "候选文件:行号:" 开头（上下文行用 '-' 分隔）。按文件路径前缀
        # 匹配而不是切分冒号：Windows 盘符和正文里的 "12:34:56" 都含冒号。
        def _match_file(line: str) -> str | None:
            return next((f for f in sorted_files if line.startswith(f + ":")), None)

        matches = [f for line in output_lines if (f := _match_file(line))]
        return ToolResult(
            output,
            meta={"num_matches": len(matches), "num_files": len(set(matches))},
        )
