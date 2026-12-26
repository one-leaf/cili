"""shell 命令路径目标提取：bash/pwsh 路径权限门。

按命令静态提取写/删目标（``collect_shell_targets``）与读目标
（``collect_shell_read_targets``），交给 PathPolicy 判定：区内放行、
区外按策略、无 store fail-closed。动态目标（变量/通配符/命令替换）
无法静态解析，保守按越界待审。

读目标只从**明确的读类命令**收集（cat/head/tail/grep/rg/sed/find/ls 等），
不从任意命令的操作数推断——把 `echo hello` 的 hello 当路径会立刻出现
误报。写/删仍按保守原则收集：无法确定是否写/删的目标一律收集。

临时目录语义对齐：bash 的 /tmp 按 Git Bash 的 usertemp 挂载解析到进程
临时目录（Windows Python 会把无盘符 /tmp 误解析到当前盘根）；pwsh 的
$env:TEMP/$env:TMP 前缀字面量静态展开到同一位置。两者落到 PathPolicy
的临时目录安全区，免审批。
"""

from __future__ import annotations

import os
import re
import tempfile

from core.fs_utils import is_path_within
from core.security.command_lexer import _lex, _split_segments, _Tok, sed_script_parts
from core.security.path_target import OP_DELETE, OP_READ, OP_WRITE, PathTarget

# ─── bash 命令操作表 ─────────────────────────────────────────────
# 键：小写命令名；值：(语义, 目标规则)
#   "delete"  + "all"    → 全部操作数 delete
#   "write"   + "all"    → 全部操作数 write
#   "write"   + "last"   → 最后一个操作数 write（cp/ln 的目标）
#   "write"   + "of="    → 以 of= 开头的操作数 write（dd）
#   "mixed"              → mv：除最后一个外 delete，最后一个 write
_BASH_OPS = {
    "rm": ("delete", "all"),
    "rmdir": ("delete", "all"),
    "unlink": ("delete", "all"),
    "mv": ("mixed", None),
    "cp": ("write", "last"),
    "install": ("write", "last"),
    "ln": ("write", "last"),
    "tee": ("write", "all"),
    "truncate": ("write", "all"),
    "touch": ("write", "all"),
    "mkdir": ("write", "all"),
    "dd": ("write", "of="),
}

_BASH_VALUE_FLAGS = {"-t", "--target-directory"}

# ─── pwsh 命令操作表 ─────────────────────────────────────────────
# 值：(语义, 源参数, 目标参数)。源参数值 → delete（如 Remove-Item -Path、
# Move-Item -Path）；目标参数值 → write（Move-Item -Destination、
# Copy-Item -Destination）。位置操作数按语义处理。
_PWSH_OPS = {
    "remove-item": ("delete", ["-Path", "-LiteralPath"], []),
    "move-item": ("mixed", ["-Path", "-LiteralPath"], ["-Destination"]),
    "copy-item": ("write-dest", ["-Path", "-LiteralPath"], ["-Destination"]),
    "new-item": ("write", ["-Path", "-Name"], []),
    "mkdir": ("write", ["-Path", "-Name"], []),
    "md": ("write", ["-Path", "-Name"], []),
    "set-content": ("write", ["-Path", "-LiteralPath"], []),
    "add-content": ("write", ["-Path", "-LiteralPath"], []),
    "out-file": ("write", ["-FilePath", "-Path"], []),
    "export-csv": ("write", ["-Path", "-LiteralPath"], []),
}

_PWSH_ALIASES = {
    "ri": "remove-item", "rm": "remove-item", "del": "remove-item",
    "erase": "remove-item", "rd": "remove-item", "rmdir": "remove-item",
    "mi": "move-item",
    "ci": "copy-item", "cp": "copy-item",
    "ni": "new-item",
    "sc": "set-content",
    "ac": "add-content",
}

_CD_CMDS = {"cd", "pushd", "set-location", "sl", "push-location"}
_CD_RESTORE = {"popd", "pop-location"}

# ─── 读目标命令表 ────────────────────────────────────────────────
# 只收「操作数明确是文件路径」的读类命令。值：
#   "all"         → 全部位置操作数是读目标
#   "skip_first"  → 第一个位置操作数是模式/脚本，其余是读目标（grep/rg/sed/awk/jq）
#   "first"       → 只有第一个位置操作数是读目标（find 的搜索根）
_BASH_READ_OPS = {
    "cat": "all", "head": "all", "tail": "all", "less": "all", "more": "all",
    "ls": "all", "dir": "all", "tree": "all", "file": "all", "stat": "all",
    "wc": "all", "du": "all", "strings": "all", "hexdump": "all", "od": "all",
    "base64": "all", "nl": "all", "column": "all", "sort": "all", "uniq": "all",
    "paste": "all", "comm": "all", "diff": "all", "readlink": "all", "cut": "all",
    "realpath": "all", "sha256sum": "all", "sha1sum": "all", "md5sum": "all",
    "grep": "skip_first", "rg": "skip_first", "sed": "skip_first",
    "awk": "skip_first", "jq": "skip_first", "find": "first",
}

_PWSH_READ_OPS = {
    "get-content": "all", "get-childitem": "all", "get-item": "all",
    "select-string": "all", "test-path": "all", "resolve-path": "all",
    "get-itemproperty": "all",
}

# sed 原地编辑：-i / -i.bak / --in-place[=SUFFIX]
_SED_INPLACE = re.compile(r"^(?:-i\S*|--in-place(?:=|$))")

# 只读命令中“裸 ..”可视为路径操作数的命令（grep 的 .. 可能是正则，不在此列）。
_READ_PATH_HEADS = frozenset({
    "cat", "head", "tail", "less", "more", "ls", "dir", "find", "file",
    "stat", "wc", "du", "df", "tree", "diff", "comm", "readlink", "realpath",
    "cd", "pushd", "set-location", "sl",
    "get-content", "get-childitem", "get-item", "select-string", "test-path",
    "resolve-path",
})
# 这些命令只把参数当字面文本，不当作路径。
_LITERAL_HEADS = frozenset({
    "echo", "printf", "date", "pwd", "whoami", "hostname", "uname",
    "true", "false", "seq", "write-output", "write-host",
})

# 控制头：`if rm -rf x` / `do rm x` 的段首是控制关键字，真正的命令在后面。
# 收集目标前把控制头剥掉，否则这类段永远收不到写/删目标，默认放行时等于
# 绕过路径门。`for f in *` 的循环变量表不是命令，整体跳过（体内另有段）。
_SHELL_LEAD_WORDS = frozenset({
    "do", "then", "else", "{", "!", "if", "elif", "while", "until",
})


def _strip_lead_words(tokens: list[_Tok]) -> list[_Tok]:
    """剥掉段首的 shell 控制关键字，返回真正命令起始的 token 列表。

    - `do` / `then` / `else` / `{` / `!` / `if` / `elif` / `while` / `until` 直接剥；
    - `case 值 in 模式)` 整段跳过（值与模式都不产生动作），命令在 `)` 之后；
    - 分支段以模式 `a)` / `*)` 开头时同样剥到 `)` 为止。
    """
    start = 0
    seeking_pattern = False
    while start < len(tokens) and tokens[start].kind == "word":
        text = tokens[start].text.lower()
        if seeking_pattern:
            start += 1
            if text == "in" or text.endswith(")"):
                seeking_pattern = False
            continue
        if text in _SHELL_LEAD_WORDS:
            start += 1
            continue
        if text == "case":
            seeking_pattern = True
            start += 1
            continue
        if text.endswith(")"):
            # case 分支模式 `a)` / `*)` / `?x)`，本身不产生动作
            start += 1
            break
        break
    if seeking_pattern:
        return []
    return tokens[start:]


def _has_parent_component(text: str) -> bool:
    return ".." in text.replace("\\", "/").split("/")


def find_relative_escapes(command: str, mode: str, cwd: str,
                          initial_dir: str) -> list[str]:
    """只读命令中会跳出工作区的相对路径（用于执行前硬拒绝）。

    只扫描只读命令；写/删由 PathPolicy 的越界目标审批处理。``cd`` 会更新
    解析基准；``popd`` 等无法静态跟踪时停止扫描，避免误报。
    """
    root = os.path.realpath(cwd)
    cur = os.path.abspath(initial_dir)
    known = True
    escapes: list[str] = []
    for seg in _split_segments(command, mode):
        tokens = _lex(seg, mode)
        if not tokens or tokens[0].kind != "word":
            continue
        cmd = tokens[0].text.lower()
        if cmd in _CD_CMDS:
            target = _cd_target(tokens[1:])
            if target is None:
                continue
            if target.dynamic:
                known = False
                continue
            if known and not os.path.isabs(target.text) and _has_parent_component(target.text):
                resolved = normalize_shell_path(target.text, cur, mode)
                if not is_path_within(resolved, root):
                    escapes.append(target.text)
            cur = normalize_shell_path(target.text, cur, mode)
            continue
        if cmd in _CD_RESTORE:
            known = False
            continue
        if not known or cmd in _LITERAL_HEADS:
            continue
        for tok in tokens[1:]:
            if tok.kind != "word" or tok.dynamic:
                continue
            text = tok.text.strip()
            if not text or os.path.isabs(text) or not _has_parent_component(text):
                continue
            has_sep = "/" in text or "\\" in text
            if text == ".." and cmd not in _READ_PATH_HEADS:
                continue
            if not has_sep and text != "..":
                continue
            resolved = normalize_shell_path(text, cur, mode)
            if not is_path_within(resolved, root):
                escapes.append(text)
    return escapes

_DEV_NULLISH = ("/dev/null", "/dev/tty", "/dev/stdout", "/dev/stderr", "nul", "con", "com1", "lpt1")
_GIT_BASH_DRIVE = re.compile(r"^/([a-zA-Z])/(.*)$")
# Windows 盘符起始（C:\ 或 C:/）。词形到该前缀时反斜杠是路径分隔符而非转义。

# pwsh 临时目录环境变量引用开头：$env:TEMP / $env:TMP / ${env:TEMP}（大小写无关）
_PWSH_TEMP_ENV = re.compile(r"^\$\{?env:(?:temp|tmp)\}?(?![\w])", re.I)
# 其余部分仍含动态成分（变量/通配符/子表达式/数组）时不做静态解析
_PWSH_DYNAMIC_REST = re.compile(r"[$*?`{}\[\],]")


def _os_temp_dir() -> str:
    """进程环境下的临时目录（与 Git Bash usertemp 挂载、pwsh $env:TEMP 同源）。"""
    for var in ("TMP", "TEMP"):
        v = os.environ.get(var)
        if v:
            return v
    return tempfile.gettempdir()


def _bash_tmp_path(text: str) -> str | None:
    """bash 的 /tmp、/tmp/... → Git Bash usertemp 挂载点下的真实路径。

    Git Bash 把 /tmp 挂载到用户临时目录（mount 显示 usertemp），而 Windows
    Python 会把无盘符的 /tmp 解析到当前盘根（如 E:\\tmp），与实际写入位置
    不符。/tmpx 等非挂载路径不匹配。
    """
    if text == "/tmp":
        return _os_temp_dir()
    if text.startswith("/tmp/"):
        rest = text[5:].replace("/", os.sep)
        return os.path.join(_os_temp_dir(), rest) if rest else _os_temp_dir()
    return None


def _pwsh_temp_env_path(text: str) -> str | None:
    """pwsh 的 $env:TEMP/... 字面量 → 临时目录下的真实路径。

    仅当前缀是 $env:TEMP/$env:TMP（含 ${env:...} 形式）且其余部分无动态
    成分时静态解析；否则返回 None 保守按动态待审。
    """
    m = _PWSH_TEMP_ENV.match(text)
    if not m:
        return None
    rest = text[m.end():]
    if _PWSH_DYNAMIC_REST.search(rest):
        return None
    # rest 可能以 \ 或 / 开头（$env:TEMP\foo），直接 join 会丢掉临时目录前缀
    parts = [p for p in rest.replace("\\", "/").split("/") if p]
    if not parts:
        return os.path.realpath(_os_temp_dir())
    return os.path.realpath(os.path.join(_os_temp_dir(), *parts))


def _is_fd_dup(text: str) -> bool:
    """``&1`` / ``&-``（fd 复制/关闭）不算写目标；``&file`` 是 ``>& file`` 的拆分。"""
    return text.startswith("&") and (text[1:].isdigit() or text[1:] == "-")


def _is_ignored_target(text: str, mode: str = "bash") -> bool:
    """fd 重定向 / 设备文件不当作写目标；pwsh 的 ``$null`` 是丢弃输出。"""
    if mode == "pwsh" and text.lower() == "$null":
        return True
    return text in _DEV_NULLISH or _is_fd_dup(text) or text.isdigit()


def normalize_shell_path(raw: str, cur: str, mode: str = "bash") -> str:
    """把 shell 字面量路径归一化为 Windows 绝对路径。

    Windows 关键：Git Bash 盘符写法 /e/... → E:\\...，否则 realpath 会拼到
    当前盘根。`~`/`~+` 展开；相对路径 join cur 后 realpath。bash 模式下
    /tmp 按挂载语义映射到临时目录（仅 bash；pwsh/Windows 里 /tmp 真的
    是当前盘根下的 tmp）。
    """
    text = raw.strip()
    if text in ("", "."):
        return os.path.realpath(cur)
    if text == "~":
        return os.path.realpath(os.path.expanduser("~"))
    if text.startswith("~/"):
        text = os.path.join(os.path.expanduser("~"), text[2:])
    elif text == "~+":
        text = cur
    m = _GIT_BASH_DRIVE.match(text)
    if m:
        text = f"{m.group(1).upper()}:\\{m.group(2).replace('/', os.sep)}"
    if mode == "bash":
        tmp = _bash_tmp_path(text)
        if tmp is not None:
            return os.path.realpath(tmp)
    if not os.path.isabs(text):
        text = os.path.join(cur, text)
    return os.path.realpath(text)


_GLOB_CHARS = frozenset("*?[{,")


def _glob_static_prefix(text: str) -> str | None:
    """通配符字面量 → 静态前缀（第一个通配符之前的目录部分）。

    只处理「动态仅来自通配符」的操作数：含 ``$`` / 反引号（变量或命令替换）
    时路径完全无法静态确认，返回 None。返回空串表示当前目录。
    """
    if not text or "$" in text or "`" in text:
        return None
    idx = next((i for i, ch in enumerate(text) if ch in _GLOB_CHARS), -1)
    if idx < 0:
        return None
    head = text[:idx]
    cut = max(head.rfind("/"), head.rfind("\\"))
    return head[:cut] if cut >= 0 else ""


def _make_target(op: str, tok: _Tok, op_name: str, cur: str, cwd_unknown: bool,
                 mode: str = "bash", *, glob_prefix: bool = False) -> PathTarget:
    if mode == "pwsh":
        env_resolved = _pwsh_temp_env_path(tok.text)
        if env_resolved is not None:
            return PathTarget(op, tok.text, op_name=op_name, resolved=env_resolved)
    if tok.dynamic or (cwd_unknown and not os.path.isabs(tok.text)):
        if glob_prefix and not cwd_unknown:
            prefix = _glob_static_prefix(tok.text)
            if prefix is not None and ".." not in prefix.replace("\\", "/").split("/"):
                return PathTarget(
                    op, tok.text, op_name=op_name,
                    static_prefix=normalize_shell_path(prefix or ".", cur, mode),
                )
        return PathTarget(op, tok.text, op_name=op_name)
    return PathTarget(op, tok.text, op_name=op_name,
                      resolved=normalize_shell_path(tok.text, cur, mode))


def _bash_operands(tokens: list[_Tok]) -> tuple[list[_Tok], list[_Tok]]:
    """去标志取操作数；-t/--target-directory 的值单独收进 extras（写目标）。"""
    positionals: list[_Tok] = []
    extras: list[_Tok] = []
    i, n = 0, len(tokens)
    stop_flags = False
    while i < n:
        tok = tokens[i]
        if tok.kind == "redir":
            # 紧随其后的 word 是重定向目标/`&1` 之类 fd 记号；重定向目标由
            # ``_redirect_targets`` 单独收集，这里不能当成操作数
            i += 1
            if i < n and tokens[i].kind == "word":
                if (tokens[i].text == "&" and i + 1 < n
                        and tokens[i + 1].kind == "word"):
                    i += 2  # `>& file`：`&` 与目标词一起跳过
                else:
                    i += 1
            continue
        # ``2>&1`` 是 word(数字) + redir('>') + word('&1')，整段跳过
        if (tok.text.isdigit() or tok.text == "&") and i + 2 < n \
                and tokens[i + 1].kind == "redir" and tokens[i + 2].kind == "word":
            if (tokens[i + 2].text == "&" and i + 3 < n
                    and tokens[i + 3].kind == "word"):
                i += 4  # `2>& file`：`&` 与目标词一起跳过
            else:
                i += 3
            continue
        text = tok.text
        if not stop_flags and text == "--":
            stop_flags = True; i += 1; continue
        if not stop_flags and text.startswith("-") and text != "-":
            if text in _BASH_VALUE_FLAGS and i + 1 < n:
                extras.append(tokens[i + 1]); i += 2; continue
            i += 1; continue
        if text in ("-", "&"):
            i += 1; continue
        positionals.append(tok); i += 1
    return positionals, extras


# 写行为藏在选项/脚本正文里的命令 → 怎么从 token 里取出写目标。
# 只读白名单放行时这些命令不带写目标，越界写就会被默认策略直接放过。
_OPTION_WRITE_HEADS = frozenset({"sed", "find"})
def _sed_w_files(script: str) -> list[str]:
    """sed 脚本里 ``w``/``W`` 命令写入的文件名（按 sed 语法解析）。"""
    from core.security.command_lexer import sed_script_effects

    return sed_script_effects(script)[0]


def _option_write_targets(cmd: str, tokens: list[_Tok], cur: str, cwd_unknown: bool,
                          mode: str) -> list[PathTarget]:
    """`sed -i` / `sed w file` / `find -fprint*` 的写目标。

    这些命令的写行为不在操作数里，``_BASH_OPS`` 的通用规则看不见；白名单
    把它们当只读时，路径门就必须自己把它们挑出来。
    """
    if cmd not in _OPTION_WRITE_HEADS:
        return []
    out: list[PathTarget] = []
    if cmd == "find":
        for i, tok in enumerate(tokens):
            if tok.kind != "word":
                continue
            low = tok.text.lower()
            if low in ("-fprint", "-fprint0", "-fprintf", "-fls") and i + 1 < len(tokens):
                out.append(_make_target(OP_WRITE, tokens[i + 1], cmd, cur, cwd_unknown, mode))
        return out
    # sed：原地编辑的文件是操作数；脚本里的 `w file` 是另一个写目标
    in_place = any(
        tok.kind == "word" and tok.text.startswith("-")
        and (tok.text.lower().startswith("--in-place")
             or ("i" in tok.text[1:] and not tok.text.startswith("--")))
        for tok in tokens
    )
    scripts, script_idx, file_idx = sed_script_parts(tokens)
    for script in scripts:
        for name in _sed_w_files(script):
            out.append(_make_target(
                OP_WRITE, _Tok("word", name.strip("'\""), False),
                cmd, cur, cwd_unknown, mode))
    if in_place:
        # 脚本正文与 -f 脚本文件之外的非选项操作数是待改写的文件
        positionals = [
            tok for k, tok in enumerate(tokens)
            if k not in script_idx and k not in file_idx and tok.kind == "word"
            and not tok.text.startswith("-")
        ]
        for tok in positionals:
            out.append(_make_target(OP_WRITE, tok, cmd, cur, cwd_unknown, mode))
    return out


def _bash_targets(cmd: str, tokens: list[_Tok], cur: str, cwd_unknown: bool,
                  mode: str = "bash") -> list[PathTarget]:
    targets: list[PathTarget] = []
    hidden = _option_write_targets(cmd, tokens, cur, cwd_unknown, mode)
    if hidden:
        targets.extend(hidden)
    spec = _BASH_OPS.get(cmd)
    if spec:
        kind, how = spec
        positionals, extras = _bash_operands(tokens)
        if kind == "delete":
            for tok in positionals + extras:
                targets.append(_make_target(OP_DELETE, tok, cmd, cur, cwd_unknown, mode))
        elif kind == "write" and how == "all":
            for tok in positionals + extras:
                targets.append(_make_target(OP_WRITE, tok, cmd, cur, cwd_unknown, mode))
        elif kind == "write" and how == "last":
            if extras:
                targets.append(_make_target(OP_WRITE, extras[-1], cmd, cur, cwd_unknown, mode))
            elif positionals:
                targets.append(_make_target(OP_WRITE, positionals[-1], cmd, cur, cwd_unknown, mode))
        elif kind == "write" and how == "of=":
            for tok in positionals:
                if tok.text.startswith("of="):
                    val = tok.text[3:]
                    targets.append(_make_target(OP_WRITE, _Tok("word", val, tok.dynamic), cmd, cur, cwd_unknown, mode))
        elif kind == "mixed":
            if extras:
                for tok in positionals:
                    targets.append(_make_target(OP_DELETE, tok, cmd, cur, cwd_unknown, mode))
                targets.append(_make_target(OP_WRITE, extras[-1], cmd, cur, cwd_unknown, mode))
            elif len(positionals) >= 2:
                for tok in positionals[:-1]:
                    targets.append(_make_target(OP_DELETE, tok, cmd, cur, cwd_unknown, mode))
                targets.append(_make_target(OP_WRITE, positionals[-1], cmd, cur, cwd_unknown, mode))
            elif positionals:
                targets.append(_make_target(OP_WRITE, positionals[0], cmd, cur, cwd_unknown, mode))
    return targets


def _pwsh_named(tokens: list[_Tok], source_params: list[str], dest_params: list[str]):
    positionals: list[_Tok] = []
    source_vals: list[_Tok] = []
    dest_vals: list[_Tok] = []
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind == "redir":
            # 紧随其后的 word 是重定向目标（`err.txt` / `&1` 之类），不是参数
            i += 2 if i + 1 < n and tokens[i + 1].kind == "word" else 1
            continue
        # ``2>&1`` 是 word(数字) + redir('>') + word('&1')，整段跳过
        if (tok.text.isdigit() or tok.text == "&") and i + 2 < n \
                and tokens[i + 1].kind == "redir" and tokens[i + 2].kind == "word":
            i += 3
            continue
        text = tok.text
        if text.startswith("-") and len(text) > 1:
            if text in source_params and i + 1 < n:
                source_vals.append(tokens[i + 1]); i += 2; continue
            if text in dest_params and i + 1 < n:
                dest_vals.append(tokens[i + 1]); i += 2; continue
            i += 1; continue
        if text in ("-", "&"):
            i += 1; continue
        positionals.append(tok); i += 1
    return positionals, source_vals, dest_vals


def _pwsh_targets(cmd: str, tokens: list[_Tok], cur: str, cwd_unknown: bool,
                  mode: str = "pwsh") -> list[PathTarget]:
    spec = _PWSH_OPS.get(cmd)
    if not spec:
        return []
    kind, source_params, dest_params = spec
    positionals, source_vals, dest_vals = _pwsh_named(tokens, source_params, dest_params)
    targets: list[PathTarget] = []
    if kind == "delete":
        for tok in positionals + source_vals:
            targets.append(_make_target(OP_DELETE, tok, cmd, cur, cwd_unknown, mode))
    elif kind == "write":
        # 写操作多路径罕见，取第一个位置操作数即可避免把值当路径误报
        for tok in source_vals + dest_vals:
            targets.append(_make_target(OP_WRITE, tok, cmd, cur, cwd_unknown, mode))
        if not source_vals and not dest_vals and positionals:
            targets.append(_make_target(OP_WRITE, positionals[0], cmd, cur, cwd_unknown, mode))
    elif kind == "write-dest":
        if dest_vals:
            for tok in dest_vals:
                targets.append(_make_target(OP_WRITE, tok, cmd, cur, cwd_unknown, mode))
        elif positionals:
            targets.append(_make_target(OP_WRITE, positionals[-1], cmd, cur, cwd_unknown, mode))
    elif kind == "mixed":
        if dest_vals:
            for tok in source_vals + positionals:
                targets.append(_make_target(OP_DELETE, tok, cmd, cur, cwd_unknown, mode))
            for tok in dest_vals:
                targets.append(_make_target(OP_WRITE, tok, cmd, cur, cwd_unknown, mode))
        elif positionals:
            for tok in positionals[:-1]:
                targets.append(_make_target(OP_DELETE, tok, cmd, cur, cwd_unknown, mode))
            targets.append(_make_target(OP_WRITE, positionals[-1], cmd, cur, cwd_unknown, mode))
        else:
            for tok in source_vals:
                targets.append(_make_target(OP_DELETE, tok, cmd, cur, cwd_unknown, mode))
    return targets


def _redirect_targets(tokens: list[_Tok], cmd: str, cur: str, cwd_unknown: bool,
                      mode: str = "bash") -> list[PathTarget]:
    """`>`/`>>` 重定向 → 下个 word 为写目标；fd/设备目标忽略。"""
    targets: list[PathTarget] = []
    for j, tok in enumerate(tokens):
        if tok.kind == "redir" and tok.text.startswith(">"):
            for k in range(j + 1, len(tokens)):
                nxt = tokens[k]
                if nxt.kind == "word":
                    if nxt.text == "&":
                        # `>& file`：词法器把 `&` 拆成独立 word；下一词是 fd 数字/- 才是复制
                        nxt = tokens[k + 1] if k + 1 < len(tokens) and tokens[k + 1].kind == "word" else None
                        if nxt is None or _is_fd_dup("&" + nxt.text):
                            break
                    elif nxt.text.startswith("&"):
                        # `>&file`：词法器给出一个词 `&file`；去掉 `&` 后才是目标路径
                        if _is_fd_dup(nxt.text):
                            break
                        nxt = _Tok("word", nxt.text[1:], nxt.dynamic, nxt.start, nxt.end)
                    elif _is_ignored_target(nxt.text, mode):
                        break
                    targets.append(_make_target(OP_WRITE, nxt, cmd, cur, cwd_unknown, mode))
                    break
    return targets


def _cd_target(tokens: list[_Tok]) -> _Tok | None:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.kind == "redir":
            i += 1  # 跳过重定向目标（紧随其后的 word）
            if i < len(tokens) and tokens[i].kind == "word":
                if tokens[i].text == "&" and i + 1 < len(tokens) and tokens[i + 1].kind == "word":
                    i += 2  # `>& file`：`&` 与目标词
                else:
                    i += 1
            continue
        if tok.kind != "word":
            i += 1
            continue
        text = tok.text
        if text in ("--", "-", "&"):
            i += 1
            continue
        if text.startswith("-"):
            i += 1
            continue  # 跳过 -Path 等标志，其值即下一 word
        return tok
    return None


def collect_shell_targets(command: str, mode: str, cwd: str, initial_dir: str) -> list[PathTarget]:
    """提取命令中的写/删目标。

    mode ∈ {"bash", "pwsh"}。cwd 为工作区根（相对路径解析基准）；
    initial_dir 为命令起始目录（= cwd 或 working_dir 覆盖）。返回
    PathTarget 列表（可为空），交 PathPolicy 判定。
    """
    segments = _split_segments(command, mode)
    targets: list[PathTarget] = []
    cur = os.path.abspath(initial_dir)
    cwd_unknown = False
    for seg in segments:
        tokens = _lex(seg, mode)
        if not tokens or tokens[0].kind != "word":
            continue
        cmd = tokens[0].text.lower()
        if cmd in _CD_CMDS:
            # cd 段的写重定向先于 cd 生效（相对当前目录），不能因为 cd 直接跳过
            targets.extend(_redirect_targets(tokens[1:], cmd, cur, cwd_unknown, mode))
            target = _cd_target(tokens[1:])
            if target is None:
                continue
            if target.dynamic:
                cwd_unknown = True
            else:
                cur = normalize_shell_path(target.text, cur, mode)
            continue
        if cmd in _CD_RESTORE:
            cwd_unknown = True
            continue
        if cmd == "for":
            # `for f in *` 只是循环变量表，不产生动作；循环体在 `do` 段里
            continue
        lead = _strip_lead_words(tokens)
        if not lead or lead[0].kind != "word":
            continue
        with_redirect = tokens[1:]
        if len(lead) != len(tokens):
            # 控制头之后的命令：目标与重定向都按剥离后的 token 解析
            tokens = lead
            cmd = tokens[0].text.lower()
            with_redirect = tokens[1:]
        if mode == "bash":
            targets.extend(_bash_targets(cmd, with_redirect, cur, cwd_unknown, mode))
        else:
            # pwsh 内置别名（rm/del/cp/mv/...）先归一到 cmdlet，否则删/写目标漏检
            cmd = _PWSH_ALIASES.get(cmd, cmd)
            targets.extend(_pwsh_targets(cmd, with_redirect, cur, cwd_unknown, mode))
        targets.extend(_redirect_targets(with_redirect, cmd, cur, cwd_unknown, mode))
    return targets


# 读类命令里带值选项：其后的 token 是参数值而不是路径。
# 短选项语义按命令区分（-n 在 head 里带值、在 grep/cat 里是布尔开关）。
_READ_VALUE_FLAGS_COMMON = frozenset({
    "--lines", "--bytes", "--max-count", "--after-context", "--before-context",
    "--context", "--regexp", "--file", "--include", "--exclude", "--exclude-dir",
    "--max-depth", "--mindepth", "--type", "--depth", "--key", "--fields",
    "--delimiter", "--output-delimiter", "--buffer-size",
})

_READ_VALUE_FLAGS_BY_CMD = {
    "head": frozenset({"-n", "-c"}),
    "tail": frozenset({"-n", "-c", "-s"}),
    "grep": frozenset({"-A", "-B", "-C", "-m", "-e", "-f", "-d", "-D"}),
    "rg": frozenset({"-A", "-B", "-C", "-m", "-e", "-f", "-g", "-t", "-T", "-j"}),
    "sed": frozenset({"-e", "-f", "-l"}),
    "awk": frozenset({"-F", "-v"}),
    "sort": frozenset({"-k", "-t", "-S", "--parallel", "--batch-size"}),
    "uniq": frozenset({"-f", "-s", "-w"}),
    # cut 的字段选择选项既可连写（-f1）也可分离（-f 1），同样吃掉下一个 token
    "cut": frozenset({"-d", "-f", "-b", "-c", "--delimiter", "--fields", "--output-delimiter"}),
    "column": frozenset({"-s", "-t", "-c"}),
    "nl": frozenset({"-w", "-s", "-v", "-b"}),
    "tree": frozenset({"-L", "-P", "-I"}),
    "du": frozenset({"-d"}),
    "find": frozenset({"-name", "-iname", "-type", "-maxdepth", "-mindepth", "-path"}),
    "get-content": frozenset({"-Path", "-TotalCount", "-Tail", "-Encoding"}),
    "get-childitem": frozenset({"-Path", "-Filter", "-Include", "-Exclude"}),
    "select-string": frozenset({"-Pattern", "-Path", "-Context"}),
}

# 模式/脚本已由选项提供时，第一个位置操作数就是文件（grep -e p f / sed -e s f）。
_PATTERN_GIVEN_FLAGS = frozenset({"-e", "--regexp", "-f", "--file"})


def _bash_read_operands(cmd: str, tokens: list[_Tok]) -> list[_Tok]:
    """读类命令的位置操作数：去掉选项及其值，以及重定向两侧的 fd/目标。

    ``ls 2>/dev/null`` 的 ``2`` 与 ``/dev/null`` 是重定向记号，不是读目标；
    输入重定向 ``< file`` 同样不收集（见模块文档）。
    """
    value_flags = _READ_VALUE_FLAGS_BY_CMD.get(cmd, frozenset()) | _READ_VALUE_FLAGS_COMMON
    positionals: list[_Tok] = []
    stop_flags = False
    i, n = 0, len(tokens)
    while i < n:
        tok = tokens[i]
        if tok.kind == "redir":
            i += 1
            continue
        text = tok.text
        if not stop_flags and text == "--":
            stop_flags = True
            i += 1
            continue
        if not stop_flags and text.startswith("-") and text != "-":
            if text in value_flags and i + 1 < n:
                i += 2
                continue
            i += 1
            continue
        # 重定向：紧随 redir 的 word 是重定向目标；紧邻 ``>`` 前面的纯数字是 fd，
        # ``&>`` 的 ``&`` 同理（词法器把合并重定向拆成 word('&') + redir('>')）。
        if i > 0 and tokens[i - 1].kind == "redir":
            i += 1
            continue
        # ``>& file``：词法器拆成 redir('>') + word('&') + word(目标)
        if i >= 2 and tokens[i - 1].text == "&" and tokens[i - 2].kind == "redir":
            i += 1
            continue
        if (text.isdigit() or text == "&") and i + 1 < n and tokens[i + 1].kind == "redir":
            i += 1
            continue
        positionals.append(tok)
        i += 1
    return positionals


def _bash_read_targets(cmd: str, tokens: list[_Tok], cur: str, cwd_unknown: bool,
                       mode: str = "bash") -> list[PathTarget]:
    """读类命令的位置操作数 → 读目标。

    ``sed -i`` 是原地写，交给写侧操作表（不在读表里）；这里保守跳过整段。
    通配符操作数保留静态前缀（``*.md`` → 当前目录），供路径裁决判断是否在
    安全区内；变量/命令替换仍为 opaque。
    """
    how = _BASH_READ_OPS.get(cmd)
    if not how:
        return []
    if cmd == "sed" and any(_SED_INPLACE.match(t.text) for t in tokens):
        return []
    positionals = _bash_read_operands(cmd, tokens)
    if how == "skip_first":
        # 模式已由 -e/-f 提供时，位置操作数全部是文件
        if not any(t.text in _PATTERN_GIVEN_FLAGS for t in tokens):
            positionals = positionals[1:]
    elif how == "first":
        positionals = positionals[:1]
    return [
        _make_target(OP_READ, tok, cmd, cur, cwd_unknown, mode, glob_prefix=True)
        for tok in positionals
    ]


def _pwsh_read_targets(cmd: str, tokens: list[_Tok], cur: str, cwd_unknown: bool,
                       mode: str = "pwsh") -> list[PathTarget]:
    """pwsh 读类 cmdlet 的位置操作数 → 读目标。"""
    if cmd not in _PWSH_READ_OPS:
        return []
    positionals, _, _ = _pwsh_named(tokens, [], [])
    return [
        _make_target(OP_READ, tok, cmd, cur, cwd_unknown, mode, glob_prefix=True)
        for tok in positionals
    ]


def collect_shell_read_targets(command: str, mode: str, cwd: str,
                               initial_dir: str) -> list[PathTarget]:
    """提取命令中的读目标（只从明确读类命令，不与写/删目标重复）。

    与 ``collect_shell_targets`` 同口径解析路径：cwd 跟随 ``cd``；动态
    操作数（变量/通配符）同样产出 unresolved 目标，交给 PathPolicy 判定。
    输入重定向 ``< file`` 不是路径提名的可靠信号，不收集。
    """
    segments = _split_segments(command, mode)
    targets: list[PathTarget] = []
    cur = os.path.abspath(initial_dir)
    cwd_unknown = False
    for seg in segments:
        tokens = _lex(seg, mode)
        if not tokens or tokens[0].kind != "word":
            continue
        cmd = tokens[0].text.lower()
        if cmd in _CD_CMDS:
            target = _cd_target(tokens[1:])
            if target is None:
                continue
            if target.dynamic:
                cwd_unknown = True
            else:
                cur = normalize_shell_path(target.text, cur, mode)
            continue
        if cmd in _CD_RESTORE:
            cwd_unknown = True
            continue
        if cmd == "for":
            continue
        lead = _strip_lead_words(tokens)
        if not lead or lead[0].kind != "word":
            continue
        args = lead[1:]
        cmd = lead[0].text.lower()
        if cmd in _LITERAL_HEADS:
            continue
        if mode == "bash":
            targets.extend(_bash_read_targets(cmd, args, cur, cwd_unknown, mode))
        else:
            cmd = _PWSH_ALIASES.get(cmd, cmd)
            targets.extend(_pwsh_read_targets(cmd, args, cur, cwd_unknown, mode))
    return targets
