"""shell 命令词法：分段、切词与动态标记（bash/pwsh 共用）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Windows 盘符起始（C:\ 或 C:/）。词形到该前缀时反斜杠是路径分隔符而非转义。
_WIN_DRIVE_START = re.compile(r"^[A-Za-z]:[\\/]")

@dataclass
class _Tok:
    kind: str  # "word" | "redir"
    text: str
    dynamic: bool = False
    start: int = 0  # 在所属 segment 字符串中的起止位置
    end: int = 0


def _split_segments(command: str, mode: str) -> list[str]:
    """按顶层分隔符切段（; && || | 换行），忽略引号内与括号内的内容。

    这是兼容入口：返回尽力而为的分段结果。调用方需要区分「语法是否完整」
    时用 :func:`_split_segments_checked` / :func:`shell_parse_ok`。
    """
    return _split_segments_checked(command, mode)[0]


@dataclass
class _HereDoc:
    delimiter: str
    strip_tabs: bool = False
    quoted: bool = False


@dataclass
class HeredocInfo:
    """一段命令附带的 here-doc（定界符 / 体文本 / 定界符是否被引用）。"""

    delimiter: str
    body: str
    quoted: bool = False


@dataclass
class SegmentInfo:
    """一个顶层命令段：``header`` 是不含 here-doc 体的命令文本，``text``
    是兼容 ``_split_segments`` 旧语义的文本（未引用定界符时含体文本）。"""

    header: str
    text: str
    heredocs: list[HeredocInfo] = field(default_factory=list)


def _parse_heredoc(command: str, i: int) -> tuple[_HereDoc, int] | None:
    """解析 ``<<`` / ``<<-`` 定界符；返回 (doc, 指向定界符之后的 index)。"""
    n = len(command)
    if command[i:i + 2] != "<<":
        return None
    j = i + 2
    strip_tabs = False
    if j < n and command[j] == "-":
        strip_tabs = True
        j += 1
    while j < n and command[j] in " \t":
        j += 1
    if j >= n:
        return None
    chars: list[str] = []
    quote: str | None = None
    quoted = False
    while j < n:
        c = command[j]
        if quote is not None:
            if c == quote:
                quote = None
                quoted = True
                j += 1
                continue
            chars.append(c)
            j += 1
            continue
        if c in "'\"":
            quote = c
            quoted = True
            j += 1
            continue
        if c == "\\":
            quoted = True
            if j + 1 < n:
                chars.append(command[j + 1])
                j += 2
            else:
                j += 1
            continue
        if c.isspace() or c in ";&|<>":
            break
        chars.append(c)
        j += 1
    delimiter = "".join(chars)
    if not delimiter:
        return None
    return _HereDoc(delimiter, strip_tabs, quoted), j


def _consume_heredoc(command: str, i: int, doc: _HereDoc) -> tuple[int, bool, str]:
    """从 i 开始消费 here-doc 体，返回 (下一行起点, 是否找到定界符, 体文本)。"""
    n = len(command)
    body: list[str] = []
    while i < n:
        newline = command.find("\n", i)
        line = command[i:newline] if newline != -1 else command[i:]
        check = line.lstrip("\t") if doc.strip_tabs else line
        if check.endswith("\r"):
            check = check[:-1]
        if check == doc.delimiter:
            return (newline + 1 if newline != -1 else n), True, "".join(body)
        body.append((line.lstrip("\t") if doc.strip_tabs else line) + ("\n" if newline != -1 else ""))
        if newline == -1:
            break
        i = newline + 1
    return n, False, "".join(body)


def split_segments_detail(
    command: str, mode: str,
) -> tuple[list[SegmentInfo], list[str], bool]:
    """切段并返回完整信息：段列表、分隔符列表（长度 = 段数 - 1）、语法是否完整。

    ``header`` 不含 here-doc 体，供词法分析/载荷提取使用；``text`` 保持旧
    ``_split_segments`` 语义（未引用定界符时把体拼回段尾）。
    """
    segments: list[SegmentInfo] = []
    seps: list[str] = []
    cur: list[str] = []
    pending: list[_HereDoc] = []
    sep_before = ""
    i, n = 0, len(command)
    quote: str | None = None
    depth = 0
    at_word_start = True
    ok = True

    def flush() -> None:
        nonlocal cur, sep_before
        seg = "".join(cur).strip()
        cur = []
        if seg:
            if segments:
                seps.append(sep_before or "\n")
            segments.append(SegmentInfo(header=seg, text=seg))
            sep_before = ""

    while i < n:
        c = command[i]
        if quote is not None:
            if c == quote:
                if mode == "pwsh" and i + 1 < n and command[i + 1] == quote:
                    cur.append(command[i:i + 2]); i += 2; continue
                quote = None
                cur.append(c); i += 1; continue
            # bash 双引号内的反斜杠续行；其余转义保留给 _lex 处理
            if c == "\\" and quote == '"' and mode == "bash" and i + 1 < n:
                nxt = command[i + 1]
                if nxt == "\n":
                    i += 2; continue
                if nxt == "\r" and i + 2 < n and command[i + 2] == "\n":
                    i += 3; continue
                cur.append(command[i:i + 2]); i += 2; continue
            if mode == "pwsh" and c == "`" and i + 1 < n:
                nxt = command[i + 1]
                if nxt == "\n":
                    i += 2; continue
                if nxt == "\r" and i + 2 < n and command[i + 2] == "\n":
                    i += 3; continue
            cur.append(c); i += 1; continue

        if c in "'\"":
            quote = c; cur.append(c); i += 1; at_word_start = False; continue

        # 续行：bash 用 \，pwsh 用 `
        if mode == "bash" and c == "\\" and i + 1 < n:
            nxt = command[i + 1]
            if nxt == "\n":
                i += 2; continue
            if nxt == "\r" and i + 2 < n and command[i + 2] == "\n":
                i += 3; continue
            cur.append(command[i:i + 2]); i += 2; at_word_start = False; continue
        if mode == "pwsh" and c == "`" and i + 1 < n:
            nxt = command[i + 1]
            if nxt == "\n":
                i += 2; continue
            if nxt == "\r" and i + 2 < n and command[i + 2] == "\n":
                i += 3; continue
            cur.append(command[i:i + 2]); i += 2; at_word_start = False; continue

        if c == "(":
            depth += 1; cur.append(c); i += 1; at_word_start = True; continue
        if c == ")":
            depth = max(0, depth - 1); cur.append(c); i += 1; at_word_start = False; continue

        if depth == 0 and c == "#" and at_word_start:
            newline = command.find("\n", i)
            if newline == -1:
                i = n
                break
            i = newline
            continue

        if depth == 0 and c in ";&|":
            two = command[i:i + 2]
            if two in ("&&", "||"):
                flush()
                sep_before = two
                i += 2
                at_word_start = True
                continue
            if c == "&":
                # `&>`/`&>>` 合并重定向、`>&`/`2>&1` fd 复制都是当前命令的
                # 重定向记号，不是后台分隔符——否则会被切成两段，丢写目标。
                prev = cur[-1] if cur else ""
                nxt = command[i + 1] if i + 1 < n else ""
                if nxt == ">" or prev == ">":
                    cur.append(c)
                    i += 1
                    at_word_start = False
                    continue
            flush()
            sep_before = c
            i += 1
            at_word_start = True
            continue

        if depth == 0 and c in "\r\n":
            flush()
            sep_before = "\n"
            if c == "\r" and i + 1 < n and command[i + 1] == "\n":
                i += 2
            else:
                i += 1
            at_word_start = True
            if pending:
                for doc in pending:
                    i, found, body = _consume_heredoc(command, i, doc)
                    if segments:
                        info = segments[-1]
                        info.heredocs.append(HeredocInfo(
                            delimiter=doc.delimiter, body=body, quoted=doc.quoted,
                        ))
                        if not doc.quoted:
                            info.text += ("\n" + body) if not info.text.endswith("\n") else body
                    if not found:
                        ok = False
                        break
                pending = []
            continue

        if (
            mode == "bash"
            and depth == 0
            and c == "<"
            and i + 1 < n
            and command[i + 1] == "<"
        ):
            parsed = _parse_heredoc(command, i)
            if parsed is not None:
                doc, j = parsed
                pending.append(doc)
                cur.append(command[i:j])
                i = j
                at_word_start = False
                continue
            cur.append("<<"); i += 2; at_word_start = False; continue

        if c.isspace():
            cur.append(c); i += 1; at_word_start = True; continue

        cur.append(c); i += 1; at_word_start = False

    if quote is not None or pending:
        ok = False
    flush()
    return segments, seps, ok


def _split_segments_checked(command: str, mode: str) -> tuple[list[str], bool]:
    """切段并返回语法是否完整。

    - bash：支持引号、括号、``\\`` 续行、注释、here-doc；
    - pwsh：支持引号、括号、反引号续行、注释；
    - 返回 ``ok=False`` 表示引号/here-doc 未闭合，调用方应 fail-closed。
    """
    segments, _seps, ok = split_segments_detail(command, mode)
    return [s.text for s in segments], ok


def shell_parse_ok(command: str, mode: str) -> bool:
    """命令语法是否完整到可以做只读/deny 判定（未闭合引号/here-doc → False）。"""
    return _split_segments_checked(command, mode)[1]


def _heredoc_span(command: str, i: int, doc: _HereDoc) -> tuple[int, int, bool]:
    """从 i 起定位 here-doc 正文终点：返回 (正文结束下标, 定界符行之后下标, 是否找到)。

    与 ``_consume_heredoc`` 不同，正文长度按原文字符计（``<<-`` 去掉前导 tab
    的体文本长度不等于原文跨度）。
    """
    n = len(command)
    while i < n:
        newline = command.find("\n", i)
        end_line = newline if newline != -1 else n
        line = command[i:end_line]
        check = line.lstrip("\t") if doc.strip_tabs else line
        if check.endswith("\r"):
            check = check[:-1]
        if check == doc.delimiter:
            return i, (newline + 1 if newline != -1 else n), True
        if newline == -1:
            break
        i = newline + 1
    return n, n, False


def _heredoc_regions(command: str, mode: str) -> list[tuple[int, int, bool]]:
    """返回 here-doc 正文区间 ``(start, end, quoted)``（仅 bash）。

    与 ``split_segments_detail`` 共用同一套扫描状态（引号/括号/续行/注释）；
    ``end`` 指向结束定界符行首。未闭合时区间延伸到命令末尾。
    """
    if mode != "bash" or "<<" not in command:
        return []
    regions: list[tuple[int, int, bool]] = []
    pending: list[_HereDoc] = []
    quote: str | None = None
    depth = 0
    at_word_start = True
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if quote is not None:
            if c == quote:
                quote = None
                i += 1
                continue
            if c == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            i += 1
            continue
        if c in "'\"":
            quote = c
            i += 1
            at_word_start = False
            continue
        if c == "\\" and i + 1 < n:
            nxt = command[i + 1]
            if nxt == "\n":
                i += 2
                continue
            if nxt == "\r" and i + 2 < n and command[i + 2] == "\n":
                i += 3
                continue
            i += 2
            at_word_start = False
            continue
        if c == "(":
            depth += 1
            i += 1
            at_word_start = True
            continue
        if c == ")":
            depth = max(0, depth - 1)
            i += 1
            at_word_start = False
            continue
        if depth == 0 and c == "#" and at_word_start:
            newline = command.find("\n", i)
            if newline == -1:
                break
            i = newline
            continue
        if depth == 0 and c in ";&|":
            i += 1
            at_word_start = True
            continue
        if depth == 0 and c in "\r\n":
            if c == "\r" and i + 1 < n and command[i + 1] == "\n":
                i += 2
            else:
                i += 1
            at_word_start = True
            for doc in pending:
                start = i
                body_end, next_i, found = _heredoc_span(command, i, doc)
                regions.append((start, body_end, doc.quoted))
                i = next_i
                if not found:
                    i = n
                    break
            pending = []
            continue
        if depth == 0 and c == "<" and i + 1 < n and command[i + 1] == "<":
            parsed = _parse_heredoc(command, i)
            if parsed is not None:
                doc, j = parsed
                pending.append(doc)
                i = j
                at_word_start = False
                continue
            i += 2
            at_word_start = False
            continue
        if c.isspace():
            i += 1
            at_word_start = True
            continue
        i += 1
        at_word_start = False
    return regions


def strip_heredoc_bodies(command: str, mode: str = "bash") -> str:
    """去掉 here-doc 正文，保留命令头与定界符行。

    正文不是 shell 代码：引号定界符时是纯数据，未引号定界符时只有其中的
    命令替换会执行（由 :func:`extract_substitutions` 单独提取）。shell 级
    证据/目标扫描必须先去正文，避免代码/文档内容误触发证据。
    """
    command = command or ""
    regions = _heredoc_regions(command, mode)
    if not regions:
        return command
    out: list[str] = []
    last = 0
    for start, end, _quoted in regions:
        out.append(command[last:start])
        last = end
    out.append(command[last:])
    return "".join(out)


def _skip_arithmetic(text: str, start: int) -> int:
    """``$((`` 之后：跳过算术展开到匹配的 ``))``，返回后续下标。"""
    n = len(text)
    depth = 2
    i = start
    while i < n:
        c = text[i]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _read_paren_body(text: str, start: int, mode: str) -> tuple[str, int] | None:
    """``$(``/``@(`` 之后：读取到匹配 ``)``，返回 (正文, 后续下标)。"""
    n = len(text)
    depth = 1
    i = start
    quote: str | None = None
    while i < n:
        c = text[i]
        if quote is not None:
            if mode == "bash" and c == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if c == quote:
                if mode == "pwsh" and quote == "'" and i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if c in "'\"":
            quote = c
            i += 1
            continue
        if mode == "bash" and c == "\\" and i + 1 < n:
            i += 2
            continue
        if mode == "pwsh" and c == "`" and i + 1 < n:
            i += 2
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return None


def _read_backtick_body(text: str, start: int) -> tuple[str, int] | None:
    """bash 反引号命令替换：读取到未转义的反引号，返回 (正文, 后续下标)。"""
    n = len(text)
    i = start
    buf: list[str] = []
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt in "`\\$":
                buf.append(nxt)
                i += 2
                continue
            buf.append(c)
            i += 1
            continue
        if c == "`":
            return "".join(buf), i + 1
        buf.append(c)
        i += 1
    return None


def _scan_heredoc_substitutions(body: str) -> list[str]:
    """未引号定界的 here-doc 正文：只做命令替换展开，引号只是普通字符。"""
    out: list[str] = []
    n = len(body)
    i = 0
    while i < n:
        c = body[i]
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == "$" and i + 1 < n and body[i + 1] == "(":
            if i + 2 < n and body[i + 2] == "(":
                i = _skip_arithmetic(body, i + 3)
                continue
            res = _read_paren_body(body, i + 2, "bash")
            if res is None:
                i += 2
                continue
            content, i = res
            out.append(content)
            continue
        if c == "`":
            res = _read_backtick_body(body, i + 1)
            if res is None:
                i += 1
                continue
            content, i = res
            out.append(content)
            continue
        i += 1
    return out


def extract_substitutions(command: str, mode: str = "bash") -> list[str]:
    """提取命令替换正文（bash: ``$(...)`` / 反引号；pwsh: ``$(...)`` / ``@(...)``）。

    - 单引号内是字面量（bash），不提取；双引号内仍会执行，提取；
    - ``$((...))`` 算术展开不是命令，跳过；
    - 引号定界的 here-doc 正文是数据，跳过；未引号定界体会展开，照常提取；
    - 返回最外层正文，嵌套内容由调用方递归处理。
    """
    command = command or ""
    if not command:
        return []
    regions = {start: (end, quoted) for start, end, quoted in _heredoc_regions(command, mode)}
    out: list[str] = []
    n = len(command)
    i = 0
    quote: str | None = None
    at_word_start = True
    while i < n:
        if i in regions:
            end, quoted = regions.pop(i)
            if not quoted and mode == "bash" and end > i:
                out.extend(_scan_heredoc_substitutions(command[i:end]))
            i = end
            at_word_start = True
            continue
        c = command[i]
        if quote == "'":
            if c == "'":
                if mode == "pwsh" and i + 1 < n and command[i + 1] == "'":
                    i += 2
                    continue
                quote = None
                at_word_start = False
            i += 1
            continue
        if quote == '"':
            if mode == "bash" and c == "\\" and i + 1 < n:
                i += 2
                continue
            if mode == "pwsh" and c == "`" and i + 1 < n:
                i += 2
                continue
            if c == '"':
                quote = None
                i += 1
                at_word_start = False
                continue
        else:
            if c == "#" and at_word_start:
                newline = command.find("\n", i)
                if newline == -1:
                    break
                i = newline
                at_word_start = True
                continue
            if c == "'":
                quote = "'"
                i += 1
                at_word_start = False
                continue
            if c == '"':
                quote = '"'
                i += 1
                at_word_start = False
                continue
            if mode == "bash" and c == "\\" and i + 1 < n:
                i += 2
                at_word_start = False
                continue
            if mode == "pwsh" and c == "`" and i + 1 < n:
                i += 2
                at_word_start = False
                continue
        if mode == "bash":
            if c == "$" and i + 1 < n and command[i + 1] == "(":
                if i + 2 < n and command[i + 2] == "(":
                    i = _skip_arithmetic(command, i + 3)
                    at_word_start = False
                    continue
                res = _read_paren_body(command, i + 2, mode)
                if res is not None:
                    content, i = res
                    out.append(content)
                    at_word_start = False
                    continue
                i += 2
                at_word_start = False
                continue
            if c == "`":
                res = _read_backtick_body(command, i + 1)
                if res is not None:
                    content, i = res
                    out.append(content)
                    at_word_start = False
                    continue
                i += 1
                at_word_start = False
                continue
        else:
            if c in "$@" and i + 1 < n and command[i + 1] == "(":
                res = _read_paren_body(command, i + 2, mode)
                if res is not None:
                    content, i = res
                    out.append(content)
                    at_word_start = False
                    continue
                i += 2
                at_word_start = False
                continue
        at_word_start = bool(c.isspace() or c in ";&|(")
        i += 1
    return out


def _lex(segment: str, mode: str) -> list[_Tok]:
    """把一段命令切成 word / redir 记号，跟踪引号与动态标记。

    动态标记（dynamic=True）：$、反引号、命令替换、通配符、{、,（数组）——
    无法静态解析为单个字面路径，保守按越界待审。每个记号带 ``start``/``end``
    指向 segment 原文区间（含引号），供按位置遮蔽载荷。
    """
    tokens: list[_Tok] = []
    buf: list[str] = []
    dynamic = False
    in_word = False
    word_start = 0
    quote: str | None = None

    def begin(pos: int) -> None:
        nonlocal in_word, word_start
        if not in_word:
            in_word = True
            word_start = pos

    i, n = 0, len(segment)
    while i < n:
        c = segment[i]
        if quote is not None:
            if c == quote:
                if mode == "pwsh" and i + 1 < n and segment[i + 1] == quote:
                    buf.append(quote); i += 2; continue
                quote = None; i += 1; continue
            if quote == '"' and c == "\\" and mode == "bash" and i + 1 < n:
                nxt = segment[i + 1]
                if nxt in '"\\$`':
                    buf.append(nxt); i += 2; continue
                buf.append(c); i += 1; continue  # bash 双引号内其余反斜杠保持字面
            if quote == '"' and c == "`" and mode == "pwsh" and i + 1 < n:
                buf.append(segment[i + 1]); i += 2; continue
            if c in "$`":
                dynamic = True
            buf.append(c); i += 1; continue
        if c in "'\"":
            begin(i)
            quote = c; in_word = True; i += 1; continue
        if c == "\\" and mode == "bash" and i + 1 < n:
            if _WIN_DRIVE_START.match("".join(buf) + "\\"):
                begin(i)
                buf.append(c); i += 1; continue  # Windows 盘符路径，反斜杠保持字面
            begin(i)
            buf.append(segment[i + 1]); i += 2; in_word = True; continue
        if c == "`" and mode == "pwsh" and i + 1 < n:
            begin(i)
            buf.append(segment[i + 1]); i += 2; in_word = True; continue
        if c == "`" and mode == "bash":
            begin(i)
            j = segment.find("`", i + 1)
            if j == -1:
                dynamic = True; i += 1; in_word = True; continue
            buf.append(segment[i:j + 1]); i = j + 1; dynamic = True; in_word = True; continue
        if c.isspace():
            if in_word:
                tokens.append(_Tok("word", "".join(buf), dynamic, word_start, i))
                buf = []; dynamic = False; in_word = False
            i += 1; continue
        if c in "$":
            begin(i)
            dynamic = True; buf.append(c); i += 1; in_word = True; continue
        if c in "*?[{,":
            begin(i)
            dynamic = True; buf.append(c); i += 1; in_word = True; continue
        if mode == "pwsh" and c == "]":
            begin(i)
            dynamic = True; buf.append(c); i += 1; in_word = True; continue
        if c in "><":
            if in_word:
                tokens.append(_Tok("word", "".join(buf), dynamic, word_start, i))
                buf = []; dynamic = False; in_word = False
            if c == ">" and i + 1 < n and segment[i + 1] == ">":
                tokens.append(_Tok("redir", ">>", False, i, i + 2)); i += 2; continue
            tokens.append(_Tok("redir", c, False, i, i + 1)); i += 1; continue
        begin(i)
        buf.append(c); i += 1; in_word = True
    if in_word:
        tokens.append(_Tok("word", "".join(buf), dynamic, word_start, n))
    return tokens



# ── sed 脚本正文解析 ────────────────────────────────────────────────
# sed 的写/执行行为藏在脚本正文里（`w file` / `e cmd`），但按普通正则扫描会
# 命中 `s/w/e/`、`s/hello/world/` 这类替换文本。这里按 sed 自己的语法走一遍：
# 地址、`s` 命令的分隔符与标志位、`{…}` 组都要跳过，只把真正处于「命令位置」
# 的 `w` / `W` / `e` 挑出来。

# sed 地址：行号（`1`、`1,40`、`1~2`）、`$`、正则（`/re/`）。地址可成对出现
# （`/a/,/b/`、`0,/re/`），所以这里只匹配单个地址，由调用方循环叠加。
_SED_ADDRESS_RE = re.compile(r"\d+(?:[~,]\d+)?|\$|/(?:\\.|[^/\\])*/")


def sed_script_effects(script: str) -> tuple[list[str], bool]:
    """解析 sed 脚本正文 → (``w``/``W`` 写入的文件名列表, 是否有 ``e`` 执行)。

    按 sed 语法走：地址（`1,40`、`/re/`、`$`）与 `{…}` 组跳过，`s`/`y` 命
    令按分隔符吃掉替换文本与标志位，只有真正处于命令位置的记号才算。
    因此 `s/w/e/`、`s/hello/world/` 不会误报。
    """
    files: list[str] = []
    executes = False
    i, n = 0, len(script)
    while i < n:
        c = script[i]
        if c in " \t\n;{}":
            i += 1
            continue
        # 地址：可叠加（`0,/re/`、`/a/,/b/`、`1,40`、`$`）；逗号连接两个地址。
        # `!` 取反同样不影响后续命令。
        while i < n:
            m = _SED_ADDRESS_RE.match(script, i)
            if not m:
                break
            i = m.end()
            if i < n and script[i] == "!":
                i += 1
            while i < n and script[i] in " \t":
                i += 1
            if i < n and script[i] == ",":
                i += 1
                while i < n and script[i] in " \t":
                    i += 1
                continue
            break
        if i >= n:
            break
        cmd = script[i]
        if cmd in "{}":
            # 分组括号：本身不是命令，脚步继续往后走（组内命令逐条解析）
            i += 1
            continue
        if cmd in "sSyY":
            # 替换命令：任意分隔符，成对出现两次，之后是标志位（e/w/W 有副作用）
            if i + 1 >= n:
                break
            delim = script[i + 1]
            i += 2
            for _ in range(2):
                while i < n:
                    if script[i] == "\\":
                        i += 2
                        continue
                    if script[i] == delim:
                        i += 1
                        break
                    i += 1
            while i < n and script[i] not in ";\n{}":
                flag = script[i]
                if flag in "wW":
                    # s///w file：标志位后直接跟文件名
                    i += 1
                    while i < n and script[i] in " \t":
                        i += 1
                    start = i
                    while i < n and script[i] not in " \t\n;}":
                        i += 1
                    if start < i:
                        files.append(script[start:i])
                    continue
                if flag == "e":
                    executes = True
                i += 1
            continue
        if cmd in "ewW":
            i += 1
            while i < n and script[i] in " \t":
                i += 1
            if i < n and script[i] == ">":
                # `w>>file`：重定向写法，吃掉 > 与可选的第二个 >
                i += 1
                if i < n and script[i] == ">":
                    i += 1
                while i < n and script[i] in " \t":
                    i += 1
            start = i
            while i < n and script[i] not in " \t\n;}":
                i += 1
            if cmd in "wW":
                if start < i:
                    files.append(script[start:i])
            else:
                executes = True
            continue
        # 其它命令（p/d/q/n/…）：跳到下一个分隔符
        i += 1
        while i < n and script[i] not in ";\n{}":
            i += 1
    return files, executes


def sed_script_parts(tokens: list[_Tok]) -> tuple[list[str], set[int], set[int]]:
    """从 sed 的 token 列表里取出脚本正文与它们的位置。

    返回 ``(script_texts, script_indices, file_indices)``：前两者是 ``-e``/
    ``--expression`` 的值或首个操作数（脚本正文）；``file_indices`` 是
    ``-f``/``--file`` 指向的脚本文件（内容静态不可见）。三者都用于后续
    「哪些 token 不是待处理文件」的判定。
    """
    scripts: list[str] = []
    script_idx: set[int] = set()
    file_idx: set[int] = set()
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind != "word":
            i += 1
            continue
        text = tok.text
        low = text.lower()
        if low in ("-e", "--expression") and i + 1 < n:
            scripts.append(tokens[i + 1].text)
            script_idx.add(i + 1)
            i += 2
            continue
        if low.startswith("--expression="):
            scripts.append(text.split("=", 1)[1])
            script_idx.add(i)
            i += 1
            continue
        if low == "-f" and i + 1 < n:
            file_idx.add(i + 1)
            i += 2
            continue
        if low.startswith("--file="):
            file_idx.add(i)
            i += 1
            continue
        if low == "--file" and i + 1 < n:
            file_idx.add(i + 1)
            i += 2
            continue
        if text.startswith("-") and text != "-":
            i += 1
            continue
        # 没有 -e/--expression、也没用 -f 指向脚本文件时，首个操作数才是脚本正文
        if not script_idx and not file_idx:
            scripts.append(text)
            script_idx.add(i)
        break
    return scripts, script_idx, file_idx


def sed_script_args(tokens: list[_Tok]) -> list[str]:
    """sed 脚本正文列表（``sed_script_parts`` 的简化版）。"""
    return sed_script_parts(tokens)[0]
