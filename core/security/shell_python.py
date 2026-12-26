"""shell 命令中的 Python 调用提取与静态分析。

bash/pwsh 是唯一的 Python 执行入口；本模块从命令文本中识别 ``python``
调用（脚本文件 / ``-c`` 内联代码 / here-doc 标准输入），把 Python 源码交给
``python_targets`` / ``python_findings`` 做 AST 静态分析，并产出：

- ``targets`` / ``findings`` / ``read_targets``：合并进 shell 的权限证据；
- ``sanitized_command``：把 Python 载荷（``-c`` 代码、here-doc 体）替换为
  空占位后的命令文本，供 shell 级扫描器（findings / targets / 只读判定）
  使用，避免 Python 源码里的 ``eval``、``# rm -rf /`` 等误触发 shell 证据；
- ``pure`` / ``trusted_skill``：是否「单个可解析的 Python 调用」（允许前后
  夹只读命令，如 ``cd <目录> &&``、``stat ...;``、尾部只读管道 ``| head``；
  ``cd`` 到工作区外时 ``cwd_outside=True``，由裁决层按 ``outside.read`` 决定），
  以及是否内置技能脚本（``core/skills`` 下随应用分发的只读脚本，免审批）。

解析不到的形式（``-m`` 模块、管道喂 stdin、变量路径、``bash -c "python ..."``、
``env`` 之外的包装等）标为 ``unresolved``：不额外加证据/目标，沿用 shell 的
常规命令级判定，不猜测、不静默放行。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from core.fs_utils import is_path_within

# 单脚本静态分析的读取上限：超过按 unresolved 走常规判定，避免大文件读入
_MAX_SCRIPT_BYTES = 1_000_000
# 审批/判定展示的 Python 源码上限
_MAX_CODE_DISPLAY = 8000

_PYTHON_CMD_RE = re.compile(r"^(?:pythonw?|pyw?)(?:\d+(?:\.\d+)*)?$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PY_FLAGS_WITH_VALUE = ("-W", "-X")


@dataclass
class PythonInvocation:
    """一次 Python 调用。kind: script_file / inline_code / stdin_heredoc / unresolved。"""

    kind: str
    code: str = ""
    script_path: str = ""     # 解析后的绝对路径（script_file）
    script_raw: str = ""      # 命令里的原始路径写法
    trusted_skill: bool = False
    dynamic: bool = False
    cwd: str = ""
    payload_spans: list[tuple[int, int]] = field(default_factory=list)
    has_heredoc: bool = False
    other_redirect: bool = False


@dataclass
class ShellPythonAnalysis:
    invocations: list[PythonInvocation] = field(default_factory=list)
    targets: list = field(default_factory=list)
    findings: list[dict] = field(default_factory=list)
    read_targets: list = field(default_factory=list)
    pure: bool = False
    # pure 但 Python 进程的 cwd 在工作区外（前导 cd 出去）：裁决层按 outside.read 决定
    cwd_outside: bool = False
    trusted_skill: bool = False
    gated: bool = False
    code_display: str = ""
    sanitized_command: str = ""

    @property
    def has_python(self) -> bool:
        return bool(self.invocations)


def _empty(command: str) -> ShellPythonAnalysis:
    return ShellPythonAnalysis(sanitized_command=command)


def _teen_mode_active() -> bool:
    try:
        from core.teen.teen_mode import get_teen_mode
        return get_teen_mode().is_enabled()
    except Exception:
        return False


def _is_trusted_skill_script(resolved: str) -> bool:
    """内置技能脚本（core/skills）是随 cili 分发的应用代码。"""
    try:
        from core import skills_catalog
        from core.fs_utils import is_path_within

        root = os.path.realpath(skills_catalog.SKILLS_DIR)
        return is_path_within(os.path.realpath(resolved), root)
    except Exception:
        return False


def _command_name(tok) -> str:
    text = (tok.text or "").strip().strip("'\"")
    base = text.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base


def _lead_command(tokens):
    """剥掉前导环境变量赋值与常见包装词，返回 (命令 token, 参数起始下标)。"""
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.kind != "word":
            return None, i
        low = t.text.lower()
        if _ENV_ASSIGN_RE.match(t.text):
            i += 1
            continue
        if low == "env":
            i += 1
            while i < len(tokens):
                x = tokens[i]
                if x.kind != "word":
                    break
                if x.text in ("-u", "-C", "-S"):
                    i += 2
                    continue
                if x.text.startswith("-") or _ENV_ASSIGN_RE.match(x.text):
                    i += 1
                    continue
                break
            continue
        if low in ("time", "command", "nohup"):
            i += 1
            continue
        if low == "nice":
            i += 1
            while i < len(tokens) and tokens[i].kind == "word" and tokens[i].text.startswith("-"):
                if tokens[i].text == "-n":
                    i += 2
                    continue
                i += 1
            continue
        return t, i + 1
    return None, i


_HARMLESS_REDIRECT_TARGETS = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "nul"})


def _is_harmless_redirect(target: str) -> bool:
    """fd 复制（``>&1`` / ``>&-``）与丢弃输出的设备目标不算写文件。"""
    text = (target or "").strip().lower()
    if text in _HARMLESS_REDIRECT_TARGETS:
        return True
    return text.startswith("&") and (text[1:].isdigit() or text[1:] == "-")


def _strip_redirects(tokens):
    """剥掉重定向记号，返回 (非重定向 token, heredoc 个数, 是否存在写文件的重定向)。

    fd 复制（``2>&1``）与丢弃到设备（``2>/dev/null``、``2>NUL``）不写文件，不算 other。
    """
    clean = []
    heredoc_ops = 0
    other = False
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.kind != "redir":
            if (
                t.text.isdigit()
                and i + 1 < len(tokens)
                and tokens[i + 1].kind == "redir"
            ):
                i += 1  # fd 前缀（2>err）
                continue
            clean.append(t)
            i += 1
            continue
        if (
            t.text == "<"
            and i + 1 < len(tokens)
            and tokens[i + 1].kind == "redir"
            and tokens[i + 1].text == "<"
        ):
            heredoc_ops += 1
            i += 2
            if i < len(tokens) and tokens[i].kind == "word":
                i += 1  # 定界符
            continue
        i += 1
        target = ""
        if i < len(tokens) and tokens[i].kind == "word":
            target = tokens[i].text
            i += 1
            if target == "&" and i < len(tokens) and tokens[i].kind == "word":
                # `>&file` / `>& file`：词法器拆成 '&' 与目标词；目标为数字/'-'
                # 是 fd 复制，否则 bash 把 stdout+stderr 一起写入该文件
                nxt = tokens[i].text
                i += 1
                target = "&" + nxt if (nxt.isdigit() or nxt == "-") else nxt
        if not _is_harmless_redirect(target):
            other = True
    return clean, heredoc_ops, other


def _parse_python_args(args, heredocs):
    """解析 python 命令参数 → PythonInvocation（不含文件读取/路径解析）。"""
    code_tok = None
    script_tok = None
    module = False
    stdin_flag = False
    dynamic = False
    payload_tokens = []

    i = 0
    while i < len(args):
        t = args[i]
        tx = t.text
        if tx == "-c":
            if i + 1 < len(args):
                code_tok = args[i + 1]
                payload_tokens.append(code_tok)
                dynamic = code_tok.dynamic
            else:
                dynamic = True
            break
        if tx == "-m":
            module = True
            break
        if tx == "-":
            stdin_flag = True
            break
        if tx == "--":
            if i + 1 < len(args):
                script_tok = args[i + 1]
            break
        if tx.startswith("-") and len(tx) > 1:
            if "c" in tx[1:] or "m" in tx[1:]:
                # 组合短选项里的 -c/-m（如 -uc）：不猜测
                dynamic = True
                break
            if tx in _PY_FLAGS_WITH_VALUE or tx.startswith(("-W", "-X")):
                i += 2 if tx in _PY_FLAGS_WITH_VALUE else 1
                continue
            if tx.startswith("--"):
                # 未知长选项：无法确认是否带值，保守按动态
                dynamic = True
                break
            i += 1
            continue
        script_tok = t
        break

    inv = PythonInvocation(
        kind="unresolved",
        dynamic=dynamic,
        payload_spans=[(tok.start, tok.end) for tok in payload_tokens if tok.end > tok.start],
    )
    if of_heredoc := bool(heredocs):
        inv.has_heredoc = of_heredoc
    if code_tok is not None:
        inv.kind = "unresolved" if dynamic else "inline_code"
        inv.code = code_tok.text
        return inv
    if module:
        return inv
    if stdin_flag:
        if heredocs:
            hd = heredocs[-1]
            body = hd.body
            if not hd.quoted and ("$" in body or "`" in body):
                inv.dynamic = True
                return inv
            inv.kind = "stdin_heredoc"
            inv.code = body
        return inv
    if script_tok is not None:
        if dynamic or script_tok.dynamic:
            inv.dynamic = True
            inv.kind = "unresolved"
            return inv
        inv.kind = "script_file"
        inv.script_raw = script_tok.text
        return inv
    # 无脚本参数：`python <<'PY'` 从 stdin 读脚本
    if heredocs:
        hd = heredocs[-1]
        body = hd.body
        if not hd.quoted and ("$" in body or "`" in body):
            inv.dynamic = True
            return inv
        inv.kind = "stdin_heredoc"
        inv.code = body
    return inv


def _read_script(path: str) -> str | None:
    try:
        if not os.path.isfile(path):
            return None
        if os.path.getsize(path) > _MAX_SCRIPT_BYTES:
            return None
        with open(path, "r", encoding="utf-8-sig") as f:
            return f.read(_MAX_SCRIPT_BYTES)
    except (OSError, UnicodeDecodeError):
        return None


def _replace_spans(text: str, spans) -> str:
    out = text
    for start, end in sorted(spans, key=lambda s: s[0], reverse=True):
        if 0 <= start < end <= len(out):
            out = out[:start] + "''" + out[end:]
    return out


def analyze_shell_python(command: str, mode: str, cwd: str, initial_dir: str) -> ShellPythonAnalysis:
    """提取命令中的 Python 调用并完成 AST 静态分析。"""
    if not command:
        return _empty(command)
    from core.security.command_lexer import _lex, split_segments_detail
    from core.security.shell_targets import (
        _CD_CMDS,
        _CD_RESTORE,
        _SHELL_LEAD_WORDS,
        _cd_target,
        _strip_lead_words,
        normalize_shell_path,
    )

    segments, seps, ok = split_segments_detail(command, mode)
    if not ok or not segments:
        return _empty(command)

    analysis = ShellPythonAnalysis()
    cur = os.path.abspath(initial_dir or cwd)
    cwd_unknown = False
    python_segments: set[int] = set()
    python_indices: list[int] = []
    sanitized_parts: list[str] = []
    invocations: list[PythonInvocation] = []
    segment_python_kind: dict[int, list[int]] = {}

    for seg_idx, info in enumerate(segments):
        tokens = _lex(info.header, mode)
        if not tokens:
            sanitized_parts.append(info.text)
            continue
        # cwd 跟踪（与 shell_targets 同口径）。管道/后台里的 cd 在子 shell 执行、
        # 控制结构里的 cd 是条件执行，都不会改变后续段的 cwd：一律标 unknown
        # （fail-closed），避免把 Python 脚本解析到错误的目录。
        segment_dynamic = any(t.dynamic for t in tokens)
        first = tokens[0]
        if first.kind == "word":
            c0 = first.text.lower()
            if c0 in _CD_CMDS:
                sep_before = seps[seg_idx - 1] if seg_idx > 0 else ""
                sep_after = seps[seg_idx] if seg_idx < len(seps) else ""
                target = _cd_target(tokens[1:])
                if (
                    target is None
                    or target.dynamic
                    or sep_before in ("|", "||", "&")
                    or sep_after in ("|", "&")
                ):
                    cwd_unknown = True
                else:
                    cur = normalize_shell_path(target.text, cur, mode)
                sanitized_parts.append(info.text)
                continue
            if c0 in _CD_RESTORE:
                cwd_unknown = True
                sanitized_parts.append(info.text)
                continue
            if c0 in _SHELL_LEAD_WORDS:
                lead = _strip_lead_words(tokens)
                if lead and lead[0].kind == "word" and (
                    lead[0].text.lower() in _CD_CMDS
                    or lead[0].text.lower() in _CD_RESTORE
                ):
                    cwd_unknown = True

        cmd_tok, arg_start = _lead_command(tokens)
        if cmd_tok is None or cmd_tok.kind != "word" or not _PYTHON_CMD_RE.match(_command_name(cmd_tok)):
            sanitized_parts.append(info.text)
            continue

        args_tokens = tokens[arg_start:]
        clean_tokens, heredoc_ops, other_redirect = _strip_redirects(args_tokens)
        inv = _parse_python_args(clean_tokens, info.heredocs)
        inv.cwd = cur
        inv.has_heredoc = bool(info.heredocs) or inv.has_heredoc
        inv.other_redirect = other_redirect

        # 脚本文件：解析路径、判断内置技能、读取源码
        if inv.kind == "script_file" and not inv.dynamic:
            if cwd_unknown:
                inv.kind = "unresolved"
                inv.dynamic = True
            else:
                resolved = normalize_shell_path(inv.script_raw, cur, mode)
                inv.script_path = resolved
                inv.trusted_skill = _is_trusted_skill_script(resolved)
                if inv.trusted_skill and not _teen_mode_active():
                    inv.code = ""
                else:
                    code = _read_script(resolved)
                    if code is None:
                        inv.kind = "unresolved"
                    else:
                        inv.code = code

        # 载荷隔离：Python 段的重定向后的 -c 代码与 here-doc 体从 shell 扫描文本中移除
        changed = False
        san_header = info.header
        if inv.payload_spans:
            san_header = _replace_spans(san_header, inv.payload_spans)
            changed = True
        if inv.has_heredoc and info.heredocs:
            changed = True
            san_header = san_header + "".join(
                "\n" + h.delimiter + "\n" for h in info.heredocs
            )
        python_segments.add(seg_idx)
        sanitized_parts.append(san_header if changed else info.text)

        segment_python_kind[seg_idx] = [len(invocations)]
        if segment_dynamic:
            inv.dynamic = True
        python_indices.append(seg_idx)
        invocations.append(inv)

    # 重建 sanitized_command（仅当存在 python 段；用原分隔符拼接）
    analysis.invocations = invocations
    analysis.sanitized_command = _join_sanitized(
        sanitized_parts, seps, command, python_segments,
    )

    if not invocations:
        return analysis

    # 逐个调用做 AST 分析并汇总证据
    targets = []
    findings = []
    read_targets = []
    display_parts: list[str] = []
    gated_any = False
    from core.security.path_target import OP_READ, PathTarget
    from core.security.python_findings import analyze_python_code
    from core.security.python_targets import collect_python_targets

    for inv in invocations:
        if inv.kind == "unresolved":
            continue
        if inv.trusted_skill and not _teen_mode_active():
            # 应用代码：免 python 证据/路径门；非 teen 也无需读取源码
            continue
        if inv.kind == "script_file" and inv.trusted_skill:
            # teen 模式：只复核写/删目标
            targets.extend(collect_python_targets(inv.code, cwd=inv.cwd))
            gated_any = True
            if inv.code:
                display_parts.append(f"# {inv.script_raw}\n{inv.code}")
            continue
        if inv.kind == "script_file":
            targets.extend(collect_python_targets(inv.code, cwd=inv.cwd))
            findings.extend(analyze_python_code(inv.code))
            read_targets.append(PathTarget(
                OP_READ, inv.script_raw, "python_script", resolved=inv.script_path,
            ))
            gated_any = True
            display_parts.append(f"# {inv.script_raw}\n{inv.code}")
        else:
            targets.extend(collect_python_targets(inv.code, cwd=inv.cwd))
            findings.extend(analyze_python_code(inv.code))
            gated_any = True
            display_parts.append(inv.code)

    analysis.targets = targets
    analysis.findings = findings
    analysis.read_targets = read_targets
    analysis.gated = gated_any
    display = "\n\n".join(p for p in display_parts if p)
    if len(display) > _MAX_CODE_DISPLAY:
        display = display[:_MAX_CODE_DISPLAY] + f"\n...（共 {len(display)} 字符）"
    analysis.code_display = display

    # pure / trusted_skill：单个可解析的 Python 调用，前后可夹只读命令。
    # 允许的包装：Python 之前的只读段（`cd <目录> &&`、`stat ...;` 等，分隔符
    # 只允许 `&&`/`;`/换行，不能是 `|`/`||`/`&` 这类子 shell 或条件分隔符）与
    # 之后的只读段（`| head`、`&& ls`、`; echo ...` 等，不允许 `&` 后台）。
    # 其余多段命令（链其他命令、写文件重定向）仍按常规判定。
    # `cd` 到工作区外不再直接判非 pure：记 cwd_outside，由裁决层按 outside.read 决定。
    if len(invocations) == 1 and len(python_indices) == 1:
        from core.security.permission_rules import is_readonly_command

        inv = invocations[0]
        py_idx = python_indices[0]
        before = segments[:py_idx]
        after = segments[py_idx + 1:]
        before_seps = seps[:py_idx]
        after_seps = seps[py_idx:]
        shape_ok = (
            not cwd_unknown
            and all(is_readonly_command(mode, seg.header) for seg in before)
            and all(sep in ("&&", ";", "\n") for sep in before_seps)
            and all(is_readonly_command(mode, seg.header) for seg in after)
            and all(sep in ("|", "&&", ";", "\n") for sep in after_seps)
        )
        if (
            shape_ok
            and inv.kind in ("script_file", "inline_code", "stdin_heredoc")
            and not inv.dynamic
            and not inv.other_redirect
        ):
            analysis.pure = True
            analysis.cwd_outside = not is_path_within(
                os.path.realpath(inv.cwd), os.path.realpath(cwd)
            )
            analysis.trusted_skill = bool(inv.trusted_skill) and inv.kind == "script_file"

    return analysis


def _join_sanitized(sanitized_parts, seps, original, python_segments) -> str:
    if not python_segments:
        return original
    out = ""
    for i, part in enumerate(sanitized_parts):
        if i > 0:
            sep = seps[i - 1] if i - 1 < len(seps) else "\n"
            out += sep
        out += part
    return out
