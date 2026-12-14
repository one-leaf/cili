"""shell 命令词法：分段、切词与动态标记（bash/pwsh 共用）。"""

from __future__ import annotations

import re
from dataclasses import dataclass

# Windows 盘符起始（C:\ 或 C:/）。词形到该前缀时反斜杠是路径分隔符而非转义。
_WIN_DRIVE_START = re.compile(r"^[A-Za-z]:[\\/]")

@dataclass
class _Tok:
    kind: str  # "word" | "redir"
    text: str
    dynamic: bool = False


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
        body.append(line + ("\n" if newline != -1 else ""))
        if newline == -1:
            break
        i = newline + 1
    return n, False, "".join(body)


def _split_segments_checked(command: str, mode: str) -> tuple[list[str], bool]:
    """切段并返回语法是否完整。

    - bash：支持引号、括号、``\\`` 续行、注释、here-doc；
    - pwsh：支持引号、括号、反引号续行、注释；
    - 返回 ``ok=False`` 表示引号/here-doc 未闭合，调用方应 fail-closed。
    """
    segments: list[str] = []
    cur: list[str] = []
    pending: list[_HereDoc] = []
    i, n = 0, len(command)
    quote: str | None = None
    depth = 0
    at_word_start = True
    ok = True

    def flush() -> None:
        nonlocal cur
        seg = "".join(cur).strip()
        if seg:
            segments.append(seg)
        cur = []

    def append_body(text: str) -> None:
        if not text:
            return
        if segments:
            segments[-1] += "\n" + text if not segments[-1].endswith("\n") else text
        else:
            cur.append(text)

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
            i += 1
            at_word_start = True
            continue

        if depth == 0 and c in "\r\n":
            flush()
            if c == "\r" and i + 1 < n and command[i + 1] == "\n":
                i += 2
            else:
                i += 1
            at_word_start = True
            if pending:
                for doc in pending:
                    i, found, body = _consume_heredoc(command, i, doc)
                    if not doc.quoted:
                        append_body(body)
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
    return segments, ok


def shell_parse_ok(command: str, mode: str) -> bool:
    """命令语法是否完整到可以做只读/deny 判定（未闭合引号/here-doc → False）。"""
    return _split_segments_checked(command, mode)[1]


def _lex(segment: str, mode: str) -> list[_Tok]:
    """把一段命令切成 word / redir 记号，跟踪引号与动态标记。

    动态标记（dynamic=True）：$、反引号、命令替换、通配符、{、,（数组）——
    无法静态解析为单个字面路径，保守按越界待审。
    """
    tokens: list[_Tok] = []
    buf: list[str] = []
    dynamic = False
    in_word = False
    quote: str | None = None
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
            quote = c; in_word = True; i += 1; continue
        if c == "\\" and mode == "bash" and i + 1 < n:
            if _WIN_DRIVE_START.match("".join(buf) + "\\"):
                buf.append(c); i += 1; continue  # Windows 盘符路径，反斜杠保持字面
            buf.append(segment[i + 1]); i += 2; in_word = True; continue
        if c == "`" and mode == "pwsh" and i + 1 < n:
            buf.append(segment[i + 1]); i += 2; in_word = True; continue
        if c == "`" and mode == "bash":
            j = segment.find("`", i + 1)
            if j == -1:
                dynamic = True; i += 1; in_word = True; continue
            buf.append(segment[i:j + 1]); i = j + 1; dynamic = True; in_word = True; continue
        if c.isspace():
            if in_word:
                tokens.append(_Tok("word", "".join(buf), dynamic))
                buf = []; dynamic = False; in_word = False
            i += 1; continue
        if c in "$":
            dynamic = True; buf.append(c); i += 1; in_word = True; continue
        if c in "*?[{,":
            dynamic = True; buf.append(c); i += 1; in_word = True; continue
        if mode == "pwsh" and c == "]":
            dynamic = True; buf.append(c); i += 1; in_word = True; continue
        if c in "><":
            if in_word:
                tokens.append(_Tok("word", "".join(buf), dynamic))
                buf = []; dynamic = False; in_word = False
            if c == ">" and i + 1 < n and segment[i + 1] == ">":
                tokens.append(_Tok("redir", ">>")); i += 2; continue
            tokens.append(_Tok("redir", c)); i += 1; continue
        buf.append(c); i += 1; in_word = True
    if in_word:
        tokens.append(_Tok("word", "".join(buf), dynamic))
    return tokens
