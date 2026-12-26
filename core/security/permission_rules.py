"""统一权限规则引擎（allow / deny / ask）。

与旧 ``approval_rules.py`` 的 allow-only 模型不同，本模块的每条规则带
``decision``：``allow``（白名单）/ ``deny``（黑名单）/ ``ask``（灰名单）。
同一动作命中多条规则时按 **deny > ask > allow** 取最严。

规则只存工作区层：``<workspace>/.cili/approval_rules.json``（目录存在时解析为
``config/approval_rules/``）。全局层已移除，旧全局规则在启动迁移时合并进各工作区。

设计文档：workspace/default/permission-settings-plan-2026-10-26.md。
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from core.fs_utils import atomic_write_json, keyed_lock, load_json_or_backup, path_key
from core.time_utils import now_str

logger = logging.getLogger(__name__)

RULES_VERSION = 1
_MATCH_TYPES = ("exact", "prefix", "argv_glob", "glob")
_COMMAND_MATCH_TYPES = ("exact", "prefix", "argv_glob")
_DECISIONS = ("allow", "deny", "ask")
_KINDS = ("command", "path:read", "path:write", "path:delete", "browser:navigate")

# ─── 内置保护（不可编辑） ────────────────────────────────────────────────

# 入口前缀黑名单：这些词开头的 allow/ask 规则等于「换任意命令都能跑」，禁止落盘。
# deny 规则不受限制（deny 只会缩小权限）。
BANNED_PREFIX_HEADS = frozenset({
    "bash", "sh", "zsh", "sudo", "doas", "env", "xargs", "nohup", "stdbuf", "setsid",
    "python", "python3", "pythonw", "py",
    "pwsh", "pwsh.exe", "powershell", "powershell.exe",
    "cmd", "cmd.exe", "wsl", "wsl.exe",
    "eval", "exec", "iex", "invoke-expression", "invoke-command",
    "osascript", "at", "batch", "screen", "tmux",
    "perl", "ruby", "node", "deno", "bun", "php", "lua",
})

# 破坏性动词头：allow/ask 的 prefix/argv_glob 规则降级为 exact。
DESTRUCTIVE_HEADS = frozenset({
    "rm", "del", "erase", "rd", "rmdir", "unlink", "remove-item", "ri",
    "dd", "format", "format-volume", "clear-disk", "initialize-disk", "diskpart",
    "shutdown", "reboot", "stop-computer", "restart-computer", "stop-process",
})

# 前两个 token 约束不了危险参数的命令：`cp src dest` / `mv src dest` 的第二个
# token 是源，前缀 `cp src` 会放行任意目标，allow/ask 前缀降级为 exact。
_PREFIX_UNSAFE_HEADS = frozenset({
    "cp", "mv", "ln", "install", "copy", "copy-item", "move", "move-item",
    "xcopy", "robocopy", "scp", "rsync",
})

# 判定器自动落盘的规则质量门槛（strict=True 时生效）。
_CONTROL_HEADS = frozenset({
    "for", "while", "until", "if", "case", "function", "time", "watch",
})
_SHELL_META = frozenset("|;&<>`$")
_MIN_PREFIX_TOKENS = 2
_MIN_PREFIX_LAST_TOKEN = 3
_MIN_PREFIX_TOTAL = 6

# 内置 deny 规则（代码维护，设置页只读展示）。
# 关机/重启、`rm -rf *` 等用户可明确要求的高危操作不在此列：由
# system-destructive 证据 + 判定器处理，批准后可以执行。
_BUILTIN_DENY_SPECS: tuple[tuple[str, str, str], ...] = (
    ("exact", "rm -rf /", "禁止递归删除系统盘根目录（rm -rf /）"),
    ("exact", "rm -rf /*", "禁止递归删除系统盘根目录（rm -rf /*）"),
    ("exact", "rm -rf ~", "禁止递归删除用户主目录（rm -rf ~）"),
    ("prefix", "mkfs", "禁止格式化文件系统（mkfs）"),
    ("prefix", "format", "禁止格式化磁盘（format）"),
    ("prefix", "diskpart", "禁止磁盘分区操作（diskpart）"),
    ("prefix", "Clear-Disk", "禁止清盘（Clear-Disk）"),
    ("prefix", "Initialize-Disk", "禁止初始化磁盘（Initialize-Disk）"),
    ("argv_glob", ["dd", "*", "of=/dev/*"], "禁止向块设备写入（dd of=/dev/…）"),
)

# ─── 只读白名单（内置，代码维护） ────────────────────────────────────────

_READONLY_SIMPLE_HEADS = frozenset({
    "ls", "pwd", "cat", "head", "tail", "wc", "file", "stat", "du", "df", "free",
    "ps", "uname", "whoami", "hostname", "date", "which", "whereis", "where",
    "type", "printenv", "id", "tree", "rg", "grep", "diff", "comm", "sort",
    "uniq", "cut", "seq", "echo", "printf", "true", "false", "realpath",
    "dirname", "basename", "cygpath", "readlink", "groups", "tty",
    "find", "jq", "sed",
})

# shell 控制关键字段本身不产生动作（`for` 的循环变量表、收尾标记）。
# `for f in *` 只是循环头，不是命令，可以判中性。
_SHELL_CONTROL_WORDS = frozenset({
    "for", "fi", "done", "esac", "}", "[", "]", "test", ":",
})

# 控制头后面直接跟命令的（`do cmd` / `then cmd` / `{ cmd` / `! cmd`，以及
# `if 条件` / `while 条件` / `until 条件` / `case 值`）：去掉控制头按普通段判定。
# 条件/循环体本身也是命令，`if rm -rf /` 里的 rm 必须照样挡住——目标提取器
# 只看段首词，不会替这些带头的段收集目标，所以这里不能直接放行。
_SHELL_CONTROL_PREFIXES = frozenset({
    "do", "then", "else", "{", "!", "if", "elif", "while", "until", "case",
})

_READONLY_GIT_SUBCOMMANDS = frozenset({
    "status", "log", "diff", "show", "branch", "remote", "rev-parse", "tag",
    "describe", "shortlog", "ls-files", "ls-remote", "blame", "config",
})

_READONLY_PKG_SUBCOMMANDS = {
    "npm": frozenset({"ls", "outdated", "view", "search", "config"}),
    "pip": frozenset({"list", "show", "freeze", "check"}),
}

_READONLY_PWSH_HEADS = frozenset({
    "get-childitem", "get-content", "get-item", "get-itemproperty", "get-process",
    "get-date", "get-location", "get-command", "get-help", "get-member",
    "get-psdrive", "get-service", "get-volume", "test-path", "measure-object",
    "select-string", "compare-object", "write-output", "write-host",
})

_READONLY_NAV_HEADS = frozenset({
    "cd", "pushd", "popd", "set-location", "push-location", "pop-location", "sl",
})

# 安全区创建：不是纯只读，但目标在工作区/临时目录内时可免判定。
_SAFE_CREATE_HEADS = frozenset({
    "touch", "mkdir", "new-item", "md",
})

_SUBSTITUTION_RE = re.compile(r"\$\((?!\()|`|<\(|>\(")

# 只读白名单分组（设置页展示）
READONLY_GROUPS: dict[str, tuple[str, ...]] = {
    "bash": tuple(sorted(_READONLY_SIMPLE_HEADS | _READONLY_NAV_HEADS)),
    "git": tuple(sorted(_READONLY_GIT_SUBCOMMANDS)),
    "npm": tuple(sorted(_READONLY_PKG_SUBCOMMANDS["npm"])),
    "pip": tuple(sorted(_READONLY_PKG_SUBCOMMANDS["pip"])),
    "pwsh": tuple(sorted(_READONLY_PWSH_HEADS)),
    "safe_create": tuple(sorted(_SAFE_CREATE_HEADS)),
}

# ─── 通用工具 ──────────────────────────────────────────────────────────


def canonical_text(text: str) -> str:
    """规范化匹配文本：折叠连续空白。"""
    return " ".join((text or "").split())


def _heredoc_text(text: str) -> str:
    """here-doc 整条 exact 的规范化：只统一换行与首尾空白，保留正文换行/缩进。

    正文是代码，折叠空白会改变语义（缩进层级的 ``a()\\nb()`` 与
    ``    a()\\n    b()`` 会被 canonical_text 变成同一条）。
    """
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _has_heredoc_value(value: str | None) -> bool:
    """规则值本身是否是带正文的 here-doc 命令（只有 bash 有 here-doc）。"""
    return _has_heredoc(str(value or ""), "bash")


def _exact_match(rule_value: str | None, command: str) -> bool:
    """exact 规则对整条命令的匹配：here-doc 保留换行/缩进，其余折叠空白。"""
    value = str(rule_value or "")
    if _has_heredoc_value(value) or _has_heredoc_value(command):
        return _heredoc_text(value) == _heredoc_text(command)
    return canonical_text(value) == canonical_text(command)


def new_rule_id() -> str:
    return f"r-{secrets.token_hex(4)}"


def _head_token(text: str) -> str:
    """取命令串首个 token，去路径与 .exe 后缀、转小写。"""
    token = (text or "").strip().split()[:1]
    if not token:
        return ""
    head = token[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return head[:-4] if head.endswith(".exe") else head


def _has_substitution(command: str) -> bool:
    return bool(_SUBSTITUTION_RE.search(command or ""))


def _glob_match(pattern: list[str], tokens: list[str]) -> bool:
    """argv_glob 逐 token glob；末位 `*` 表示其后任意 token。"""
    if not pattern:
        return False
    tail_any = pattern[-1] == "*" and len(pattern) > 1
    core = pattern[:-1] if tail_any else pattern
    if tail_any and len(tokens) < len(core):
        return False
    if not tail_any and len(tokens) != len(core):
        return False
    for ptok, tok in zip(core, tokens):
        if not fnmatch.fnmatch(tok.lower(), ptok.lower()):
            return False
    return True


def _path_prefix_covers(value: str, resolved: str) -> bool:
    """路径前缀匹配：normcase 后整等或目录边界前缀（防 /a/b 误配 /a/bc）。"""
    nval = path_key(value)
    nres = path_key(resolved)
    if nres == nval:
        return True
    if not nval.endswith(os.sep):
        nval += os.sep
    return nres.startswith(nval)


def _path_glob_covers(pattern: str, resolved: str) -> bool:
    """路径 glob 匹配（``*`` 不跨目录，``**`` 跨任意层，``?`` 单字符）。

    规则值必须是绝对路径；模式在 normcase 后按段比较。大小写策略跟随
    ``path_key``（Windows 不敏感、POSIX 敏感）。段数不同但模式以 ``**`` 结尾
    时视为覆盖其下全部内容。
    """
    npat = path_key(pattern)
    nres = path_key(resolved)
    if not os.path.isabs(str(pattern)):
        return False
    # 统一分隔符后再切段，避免 / 与 \ 混写导致段数不一致
    pat_parts = [p for p in npat.replace(os.sep, "/").split("/") if p]
    res_parts = [p for p in nres.replace(os.sep, "/").split("/") if p]
    # Windows 下 path_key 是 normcase 后的绝对路径：首段为 "c:"，POSIX 首段是空
    return _match_glob_parts(pat_parts, res_parts)


def _match_glob_parts(pat: list[str], res: list[str]) -> bool:
    """按段做 glob 匹配；``**`` 匹配零到多个段。"""
    if not pat:
        return not res
    head = pat[0]
    if head == "**":
        # ** 吞零到多个段后，剩余模式在任一位置（含末尾）尝试匹配
        for i in range(len(res) + 1):
            if _match_glob_parts(pat[1:], res[i:]):
                return True
        return False
    if not res:
        return False
    if not fnmatch.fnmatchcase(res[0], head):
        return False
    return _match_glob_parts(pat[1:], res[1:])


def _norm_head(value: str | list[str]) -> str:
    if isinstance(value, list):
        return _head_token(" ".join(str(v) for v in value[:1]))
    return _head_token(str(value))


def _valid_command_match(match: dict, *, strict: bool) -> bool:
    """命令规则的最小信息量校验；strict=True 用于判定器自动落盘。"""
    mtype = match.get("type")
    value = match.get("value")
    if mtype == "exact":
        return isinstance(value, str) and bool(canonical_text(value))
    if mtype == "prefix":
        if not isinstance(value, str):
            return False
        text = canonical_text(value)
        if not text:
            return False
        head = _norm_head(text)
        if head in BANNED_PREFIX_HEADS:
            return False
        if not strict:
            return True
        tokens = text.split()
        if len(tokens) < _MIN_PREFIX_TOKENS or len(text) < _MIN_PREFIX_TOTAL:
            return False
        if len(tokens[-1]) < _MIN_PREFIX_LAST_TOKEN:
            return False
        if head in _CONTROL_HEADS:
            return False
        if any(ch in _SHELL_META for ch in text):
            return False
        if text.count('"') % 2 or text.count("'") % 2:
            return False
        return True
    if mtype == "argv_glob":
        if (not isinstance(value, list) or len(value) < 2
                or any(not isinstance(v, str) or not v for v in value)):
            return False
        head = _norm_head(value)
        if head in BANNED_PREFIX_HEADS:
            return False
        if not strict:
            return True
        if head in _CONTROL_HEADS:
            return False
        if any(v == "*" for v in value[:-1]):
            return False
        if any(ch in _SHELL_META for token in value for ch in token):
            return False
        concrete = [v for v in value if v != "*"]
        return len(concrete) >= 2
    return False


_URL_BARE = frozenset({"http", "https", "ftp", "file", "ws", "wss"})


def _valid_url_prefix(value: str) -> bool:
    """URL 自动落盘前缀的最小信息量校验。"""
    text = (value or "").strip()
    if len(text) < 6:
        return False
    lowered = text.lower()
    if lowered in _URL_BARE or lowered.endswith("://"):
        return False
    parsed = urlsplit(text if "://" in text else f"//{text}")
    host = parsed.netloc or parsed.path
    return bool(host) and host not in ("*", "/")


def _is_root_or_home(value: str) -> bool:
    """路径规则是否覆盖盘根/文件系统根或用户主目录（大小写不敏感）。"""
    norm = os.path.normcase(os.path.normpath(value))
    _, tail = os.path.splitdrive(norm)
    if tail.strip("\\/") == "":
        return True
    home = os.path.normcase(os.path.normpath(os.path.expanduser("~")))
    return norm == home


def _command_match_covers_action(match: dict, action: str) -> bool:
    """建议规则必须能匹配当前动作，避免给无关命令预授权。"""
    canon = canonical_text(action)
    if not canon:
        return False
    mtype = match.get("type")
    value = match.get("value")
    if mtype == "exact":
        return _exact_match(str(value or ""), action)
    if mtype == "prefix":
        prefix = canonical_text(str(value or ""))
        if canon == prefix or canon.startswith(prefix + " "):
            return True
        return prefix.endswith(("/", "\\")) and canon.startswith(prefix)
    if mtype == "argv_glob":
        return _glob_match(value, canon.split())
    return False


def _split_command(command: str, mode: str) -> list[str]:
    """延迟导入 shell_targets，避免 permission_rules ↔ path_policy 循环依赖。"""
    from core.security.command_lexer import _split_segments
    return _split_segments(command, mode)


def _split_segments_detail(command: str, mode: str):
    """切段详情（含 here-doc 归属）；循环依赖同 ``_split_command``。"""
    from core.security.command_lexer import split_segments_detail
    return split_segments_detail(command, mode)


def _has_heredoc(command: str, mode: str) -> bool:
    """命令是否含 here-doc 正文。正文不是 shell 码，段级规则表达不了它。"""
    if "<<" not in (command or ""):
        return False
    segments, _seps, _ok = _split_segments_detail(command, mode)
    return any(seg.heredocs for seg in segments)


# ─── 青少年模式：回退类命令（§2.2 连带效应） ────────────────────────────
# agent 用 git/文件操作把已发生的改动「撤销」掉，等于绕过「记录不可抹除」。
# 模式开启且未解锁时硬拒；解锁窗口内走正常审批管道。
_REVERT_GIT_SUBS = frozenset({"reset", "clean", "restore"})
_REVERT_GIT_REFLOG_SUBS = frozenset({"expire", "delete"})
_REVERT_STASH_SUBS = frozenset({"drop", "clear"})
_REVERT_RM_HEADS = frozenset({"rm", "unlink", "del", "erase"})


def _is_revert_segment(tool: str, segment: str) -> bool:
    """单个命令段是否为回退类。"""
    tokens = segment.split()
    if not tokens:
        return False
    head = _head_token(tokens[0])
    sub = _head_token(tokens[1]) if len(tokens) > 1 else ""
    if head == "git":
        if sub in _REVERT_GIT_SUBS:
            return True
        if sub == "checkout":
            # checkout -- <path> / checkout . / checkout HEAD——文件级回退；
            # 分支切换（git checkout main）不拦
            rest = tokens[2:]
            if "--" in rest:
                return True
            bare = [t for t in rest if not t.startswith("-")]
            return any(t in (".", "..", "HEAD") for t in bare)
        if sub == "stash":
            return (_head_token(tokens[2]) if len(tokens) > 2 else "") in _REVERT_STASH_SUBS
        if sub == "reflog":
            return (_head_token(tokens[2]) if len(tokens) > 2 else "") in _REVERT_GIT_REFLOG_SUBS
        return False
    if head in _REVERT_RM_HEADS:
        if tool == "pwsh":
            # PowerShell：Remove-Item -Recurse -Force（别名 ri 也在 RM 头清单）
            lowers = {t.lower() for t in tokens[1:]}
            return bool({"-recurse", "-force"} & lowers)
        flags = "".join(t.lstrip("-") for t in tokens[1:] if t.startswith("-") and not t.startswith("--"))
        low = flags.lower()
        return "r" in low and "f" in low
    return False


def is_revert_command(tool: str, command: str) -> bool:
    """回退类命令判定（青少年模式硬拒清单）：git 回退子命令、checkout --、
    stash drop/clear、reflog expire、rm -rf 高危形态。链式命令逐段检查。"""
    command = command or ""
    if not command.strip():
        return False
    mode = "pwsh" if tool == "pwsh" else "bash"
    from core.security.command_lexer import _split_segments_checked

    segments, ok = _split_segments_checked(command, mode)
    if not ok:
        return True  # 无法安全解析，按回退类保守拒绝
    normalized = [canonical_text(s) for s in segments if canonical_text(s)]
    if not normalized:
        normalized = [canonical_text(command)]
    return any(_is_revert_segment(tool, seg) for seg in normalized)


# ─── 只读 / 安全创建判定 ────────────────────────────────────────────────


def _readonly_git_segment(tokens: list[str]) -> bool:
    sub = _head_token(tokens[1]) if len(tokens) > 1 else ""
    if sub not in _READONLY_GIT_SUBCOMMANDS:
        return False
    if sub == "config":
        # 只允许读取：无参数 / --get / --list / --get-all；`config key value` 是写。
        flags = {t.lower() for t in tokens[2:] if t.startswith("-")}
        operands = [t for t in tokens[2:] if not t.startswith("-")]
        if flags & {"--unset", "--unset-all", "--add", "--replace-all", "--rename-section", "--remove-section"}:
            return False
        if any(f in flags for f in ("--get", "--list", "--get-all", "-l")):
            return True
        return len(operands) <= 1
    if sub == "branch":
        args = tokens[2:]
        flags = {t.lower() for t in args if t.startswith("-")}
        if flags & {
            "-d", "-m", "--delete", "--move", "--copy", "-c", "-f", "--force",
            "-u", "--set-upstream-to", "--unset-upstream", "--edit-description",
            "--create-reflog", "-t", "--track",
        }:
            return False
        # 列表模式（-l/--list）可带 pattern；无操作数才是查看，带分支名是创建。
        if flags & {"-l", "--list"}:
            return True
        return not any(not t.startswith("-") for t in args)
    if sub == "remote":
        args = [t.lower() for t in tokens[2:]]
        if not args:
            return True
        return all(a in ("-v", "--verbose", "show", "get-url") for a in args)
    if sub == "tag":
        args = tokens[2:]
        flags = {t.lower() for t in args if t.startswith("-")}
        if flags & {
            "-d", "--delete", "-a", "--annotate", "-f", "--force", "-s", "--sign",
            "-m", "--message", "-F", "--file", "-u", "--local-user", "--create-reflog",
        }:
            return False
        # 列表模式（-l/--list）可带 pattern；带 tag 名是创建轻量 tag。
        if flags & {"-l", "--list"}:
            return True
        return not any(not t.startswith("-") for t in args)
    return True


_READONLY_OPTION_DENY: dict[str, frozenset[str]] = {
    # 会执行外部命令或写文件的选项：命中即不能算只读。
    "rg": frozenset({"--pre", "--pre-glob", "--hostname-bin"}),
    "sort": frozenset({"-o", "--output", "--compress-program"}),
    "tree": frozenset({"-o", "--output"}),
}

# 仅影响只读白名单（不参与规则生成时的 prefix 降级）：
# git --output/--ext-diff 会写文件或拉起外部程序；date -s/--set 修改系统时间。
_READONLY_EXTRA_OPTION_DENY: dict[str, frozenset[str]] = {
    "git": frozenset({"--output", "--ext-diff"}),
    "date": frozenset({"-s", "--set"}),
}

_GIT_OPTION_DRIVEN_SUBS = frozenset({
    "diff", "log", "show", "branch", "tag", "remote", "config",
})

# 单横线长选项按整 token 精确匹配：find 的 `-iname` 里也含 `i`，
# 不能走下面的短选项簇逻辑，否则常见只读用例会被误杀。
_READONLY_EXACT_DENY: dict[str, frozenset[str]] = {
    "find": frozenset({
        "-delete", "-exec", "-execdir", "-ok", "-okdir",
        "-fprint", "-fprint0", "-fprintf", "-fls",
    }),
}

def _sed_script_danger(script: str) -> bool:
    """sed 脚本正文里是否有写文件（`w`/`W`）或执行命令（`e`、`s///e`）。

    按 sed 语法解析（``command_lexer.sed_script_effects``），`s/w/e/` 这类
    替换文本不会被误判成写。
    """
    from core.security.command_lexer import sed_script_effects

    files, executes = sed_script_effects(script)
    return bool(files) or executes


def _has_denied_readonly_option(head: str, tokens: list[str],
                                args: list[str] | None = None) -> bool:
    exact = _READONLY_EXACT_DENY.get(head)
    if exact:
        return any(tok.lower() in exact for tok in tokens[1:])
    if head == "sed":
        # sed 的短选项里只有 i 是写（原地编辑），含 i 的短选项簇同样是写。
        for tok in tokens[1:]:
            low = tok.lower()
            if low == "--in-place" or low.startswith("--in-place="):
                return True
            if low.startswith("-") and not low.startswith("--") and "i" in low[1:]:
                return True
        # 脚本正文里的 w/W/e 同样是写/执行（`sed -n '/x/w out' f`）。
        # 脚本串必须按词法切出来的 token 取，`seg.split()` 会把引号里的空格切碎。
        return any(_sed_script_danger(script) for script in (args or []))
    denied = _READONLY_OPTION_DENY.get(head) or _READONLY_EXTRA_OPTION_DENY.get(head)
    if not denied:
        return False
    for tok in tokens[1:]:
        low = tok.lower()
        for opt in denied:
            if low == opt or low.startswith(opt + "="):
                return True
            if not opt.startswith("--") and low.startswith(opt) and len(low) > len(opt):
                return True  # -oFILE
            if (not opt.startswith("--") and low.startswith("-")
                    and not low.startswith("--") and "=" not in low):
                # 短选项簇：sort -ro FILE / tree -lo FILE 里的 o 同样是写选项
                if opt[1:] in low[1:]:
                    return True
    return False


_HARMLESS_REDIRECT_TARGETS = frozenset({
    "/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty",
    "nul", "con", "$null", "nul:",
})


def _has_write_redirect(seg: str) -> bool:
    """段内是否有**落到真实文件**的写重定向。

    ``> /dev/null``、``2>&1``、``> $null`` 只是丢弃输出，不影响只读语义；
    ``cat a > b`` 则是真写，不能当只读。
    """
    quote: str | None = None
    i, n = 0, len(seg)
    while i < n:
        c = seg[i]
        if quote is not None:
            if c == "\\" and quote == '"' and i + 1 < n:
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "'\"":
            quote = c
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            i += 2
            continue
        if c == ">":
            j = i + 1
            if j < n and seg[j] == ">":
                j += 1
            amp = j < n and seg[j] == "&"
            if amp:
                j += 1
            while j < n and seg[j].isspace():
                j += 1
            k = j
            while k < n and not seg[k].isspace() and seg[k] not in "|;&<>":
                k += 1
            target = seg[j:k].strip("\"'").lower()
            if amp and (target.isdigit() or target == "-"):
                i = k
                continue  # 2>&1 / >&2 / >&-：复制/关闭 fd，不写文件
            if target and target not in _HARMLESS_REDIRECT_TARGETS:
                return True  # >& file / >&file：stdout+stderr 写入真实文件
            if not target:
                return False  # 例如行尾的孤立 >，交给语法检查
            i = k
            continue
        i += 1
    return False


def _readonly_hostname_segment(tokens: list[str]) -> bool:
    """hostname 只看查询：无参数/查询选项放行；设置主机名、-F/--file、-b 不算只读。"""
    for tok in tokens[1:]:
        if not tok.startswith("-"):
            return False  # 位置参数 = 设置主机名
        low = tok.lower()
        if low in ("-b", "--boot", "--file") or low.startswith("--file="):
            return False
        if tok.startswith("-F"):
            return False
    return True


def _readonly_segment(tool: str, seg: str) -> bool:
    tokens = seg.split()
    if not tokens:
        return False
    if _has_write_redirect(seg):
        return False
    head = _head_token(tokens[0])
    if head in _SHELL_CONTROL_WORDS:
        return True
    if head in _SHELL_CONTROL_PREFIXES:
        return len(tokens) == 1 or _readonly_segment(tool, " ".join(tokens[1:]))
    if head == "sed":
        # 引号里的脚本正文要按词法取原文，`seg.split()` 已把它切碎
        from core.security.command_lexer import _lex, sed_script_args

        args = sed_script_args(_lex(seg, tool if tool == "pwsh" else "bash")[1:])
    else:
        args = None
    if _has_denied_readonly_option(head, tokens, args):
        return False
    if head in _READONLY_NAV_HEADS:
        return True
    if tool == "pwsh" and head in _READONLY_PWSH_HEADS:
        return True
    if head == "git":
        return _readonly_git_segment(tokens)
    if head == "hostname":
        return _readonly_hostname_segment(tokens)
    if head in _READONLY_PKG_SUBCOMMANDS:
        sub = _head_token(tokens[1]) if len(tokens) > 1 else ""
        if head == "npm" and sub == "config":
            # npm config 只读子命令：get/list/ls；set/delete/edit 等会写配置。
            ops = [t.lower() for t in tokens[2:] if not t.startswith("-")]
            return bool(ops) and ops[0] in ("get", "list", "ls")
        return sub in _READONLY_PKG_SUBCOMMANDS[head]
    if head in _READONLY_SIMPLE_HEADS:
        return True
    return False


def is_readonly_command(tool: str, command: str) -> bool:
    """纯只读命令判定（不含结果/目标检查；由调用方补 findings/targets 条件）。

    - 含命令替换 → False；
    - 链式命令每一段都必须是只读；
    - touch/mkdir 不算纯只读（由 :func:`is_safe_create_command` 单独判断）。
    """
    command = command or ""
    if not command.strip():
        return False
    mode = "pwsh" if tool == "pwsh" else "bash"
    from core.security.command_lexer import _split_segments_checked

    segments, ok = _split_segments_checked(command, mode)
    if not ok:
        return False  # 未闭合引号/here-doc：无法确认，按非只读处理
    segments = [s for s in segments if s.strip()]
    if not segments:
        return False
    # 逐段检查命令替换：已被正确解析并剥离的「引号定界 here-doc 体」不应误报。
    if any(_has_substitution(seg) for seg in segments):
        return False
    return all(_readonly_segment(tool, seg) for seg in segments)


def is_safe_create_command(tool: str, command: str) -> bool:
    """安全区创建命令（touch/mkdir 等）：每段都是只读或安全创建。"""
    command = command or ""
    if not command.strip():
        return False
    mode = "pwsh" if tool == "pwsh" else "bash"
    from core.security.command_lexer import _split_segments_checked

    segments, ok = _split_segments_checked(command, mode)
    if not ok:
        return False
    segments = [s for s in segments if s.strip()]
    if not segments or any(_has_substitution(seg) for seg in segments):
        return False
    for seg in segments:
        tokens = seg.split()
        head = _head_token(tokens[0])
        if _readonly_segment(tool, seg) or head in _SAFE_CREATE_HEADS:
            continue
        return False
    return True


# ─── 内置规则 ──────────────────────────────────────────────────────────


def builtin_deny_rules() -> list[dict]:
    """内置 deny 规则（只读展示 + 运行时优先检查）。"""
    rules: list[dict] = []
    for idx, (match_type, value, note) in enumerate(_BUILTIN_DENY_SPECS):
        rules.append({
            "id": f"builtin-deny-{idx}",
            "enabled": True,
            "decision": "deny",
            "source": "builtin",
            "tool": "*",
            "kind": "command",
            "match": {"type": match_type, "value": value},
            "note": note,
            "display": note,
            "builtin": True,
        })
    return rules


def match_builtin_deny(tool: str, command: str) -> dict | None:
    """内置 deny 规则匹配（供 PermissionResolver 调用）。"""
    return _match_builtin(builtin_deny_rules(), tool, command)


_RM_ROOT_NOTE = "禁止递归删除系统盘根目录"
_RM_HOME_NOTE = "禁止递归删除用户主目录"


def _rm_target_note(operand: str) -> str | None:
    """rm 目标是否为系统盘根 / 用户主目录（含通配与 Windows 盘根变体）。"""
    raw = operand.strip("\"'")
    norm = raw.replace("\\", "/")
    while "//" in norm:
        norm = norm.replace("//", "/")
    if norm.endswith("/") and len(norm) > 1:
        norm = norm.rstrip("/")
    if norm in ("/", "/*"):
        return _RM_ROOT_NOTE
    if norm in ("~", "~/*"):
        return _RM_HOME_NOTE
    if re.fullmatch(r"[A-Za-z]:/?\*?", norm):
        return _RM_ROOT_NOTE
    return None


def _rm_root_deny_note(seg: str) -> str | None:
    """归一化识别 `rm -fr /`、`rm -r -f /`、`rm -rf / --no-preserve-root` 等。"""
    tokens = seg.split()
    if not tokens or _head_token(tokens[0]) != "rm":
        return None
    recursive = False
    force = False
    options_done = False
    operands: list[str] = []
    for tok in tokens[1:]:
        if not options_done and tok == "--":
            options_done = True
            continue
        if not options_done and tok.startswith("--"):
            low = tok.lower()
            if low == "--recursive":
                recursive = True
            elif low == "--force":
                force = True
            continue
        if not options_done and tok.startswith("-") and tok != "-":
            flags = tok[1:]
            if "r" in flags or "R" in flags:
                recursive = True
            if "f" in flags:
                force = True
            continue
        operands.append(tok)
    if not (recursive and force):
        return None
    for operand in operands:
        note = _rm_target_note(operand)
        if note:
            return note
    return None


def _match_builtin(rules: list[dict], tool: str, command: str) -> dict | None:
    """内置 deny 匹配：命令段级（exact 整条或整段）。"""
    mode = "pwsh" if tool == "pwsh" else "bash"
    canon = canonical_text(command)
    if not canon:
        return None
    segments = [canonical_text(s) for s in _split_command(command, mode) if canonical_text(s)]
    rm_notes = [_rm_root_deny_note(seg) for seg in segments]
    for rule in rules:
        match = rule["match"]
        if match["type"] == "exact":
            value = canonical_text(match["value"])
            if value == canon or value in segments:
                return rule
            # rm 根目录/主目录规则按归一化后的标志与目标匹配（规则备注可能带封禁命令后缀）。
            if value.startswith("rm ") and any(
                rm_note and str(rule.get("note", "")).startswith(rm_note)
                for rm_note in rm_notes
            ):
                return rule
        elif match["type"] == "prefix":
            value = canonical_text(match["value"])
            value_l = value.lower()
            for seg in segments:
                seg_l = seg.lower()
                if seg_l == value_l or seg_l.startswith(value_l + " "):
                    return rule
                if value_l == "mkfs":
                    head = _head_token(seg.split()[0])
                    if head.startswith("mkfs."):
                        return rule
        else:
            for seg in segments:
                if _glob_match(match["value"], seg.split()):
                    return rule
    return None


# ─── 规则生成 ──────────────────────────────────────────────────────────


@dataclass
class RuleBuildResult:
    """规则生成结果：规则本身 + 无法生成时的原因。

    不再用 ``None`` 同时表示“被黑名单拒绝”和“动态路径无法推导”，
    调用方必须显式处理 session-only 的情况。

    多段命令按段落规则：``rule`` 是第一条（调用方用于展示 rule_id），
    ``extra`` 是其余段。``evaluate_command`` 要求每一段都被覆盖，所以
    多段命令必须整组落盘才对「记住」有意义。
    """

    rule: dict | None
    reason: str = ""
    extra: list[dict] = field(default_factory=list)

    @property
    def rules(self) -> list[dict]:
        return ([self.rule] if self.rule else []) + list(self.extra)


def _segment_match(segment: str) -> dict | None:
    """单段命令 → 规则 match；返回 ``None`` 表示该段不该落盘。

    - 变量赋值段（``NAME=value``）与 shell 控制段（``for`` / ``do`` …）跳过：
      以前者开头落 prefix 等于放行「该变量下的任意命令」，后者本身不产生动作；
    - 入口黑名单（python/cmd/pwsh…）与破坏性动词只给 exact，交给调用方按
      整段原文匹配；
    - 其余取前两个 token 作 prefix（第二个 token 以 ``-`` 开头时退回 exact）。
    """
    text = canonical_text(segment)
    if not text:
        return None
    tokens = text.split()
    head = _head_token(tokens[0])
    if head in _SHELL_CONTROL_WORDS:
        return None
    # bash 赋值 `NAME=value` 与 pwsh 赋值 `$var = value`
    if "=" in tokens[0] and not tokens[0].startswith("-"):
        return None
    if tokens[0].startswith("$") and len(tokens) > 1 and tokens[1] == "=":
        return None

    def _exact() -> dict:
        return {"type": "exact", "value": text}

    # 控制头开头的段（`if rm …` / `then rm …`）：前两个 token 是 `if rm`，
    # 落前缀等于放行该控制头下的任意命令，只能整段 exact。
    if head in _SHELL_CONTROL_PREFIXES:
        return _exact()
    # 写/执行行为藏在选项里的命令（find -delete、sed -i、rg --pre、sort -o…）
    # 不能落前缀：前缀会连带放行同头的危险选项，只给 exact。
    option_driven = (
        head in _READONLY_EXACT_DENY
        or head in _READONLY_OPTION_DENY
        or head == "sed"
        or (head == "git" and _head_token(tokens[1]) in _GIT_OPTION_DRIVEN_SUBS
            if len(tokens) > 1 else False)
    )
    if (
        option_driven
        or head in BANNED_PREFIX_HEADS
        or head in DESTRUCTIVE_HEADS
        or head in _PREFIX_UNSAFE_HEADS
        or head.startswith("mkfs")
        or len(tokens) < 2
        or tokens[1].startswith("-")
        # 第二个 token 是控制字（`if [ -f x ]` 的 `[`、`if test x`）时，
        # 前缀同样没有区分度，退回 exact。
        or _head_token(tokens[1]) in _SHELL_CONTROL_WORDS
    ):
        return _exact()
    return {"type": "prefix", "value": canonical_text(" ".join(tokens[:2]))}


def build_granted_rule(
    *,
    kind: str,
    tool: str,
    action: str,
    decision: str = "allow",
    suggested: dict | None = None,
    granted_by: str = "user",
    summary: str = "",
    decision_id: str = "",
    strict: bool = False,
) -> RuleBuildResult:
    """把一次放行/拒绝固化为规则。

    path 类规则必须是绝对路径；动态路径没有可持久化前缀时返回原因，
    不再从 raw 变量名或 f-string 源码推导伪规则。
    ``strict=True`` 用于判定器自动落盘：要求建议明确、粒度可解释。
    """
    if kind not in _KINDS or decision not in _DECISIONS:
        return RuleBuildResult(None, "不支持的规则类型或决策")
    tool = tool or "*"
    action = action or ""
    suggested = suggested if isinstance(suggested, dict) else None
    match: dict = {}

    if kind == "command":
        mode = "pwsh" if tool == "pwsh" else "bash"
        heredoc = _has_heredoc(action, mode)
        stype = (suggested or {}).get("type")
        svalue = (suggested or {}).get("value")
        # here-doc 命令只接受能覆盖整条的 exact 建议（判定器/用户给的命令头
        # 建议不能落盘，会变成只匹配命令头的无效/泛化规则）。
        if stype in _COMMAND_MATCH_TYPES and svalue and not heredoc:
            candidate = {"type": stype, "value": svalue}
            if stype == "argv_glob" and isinstance(svalue, list):
                candidate = {"type": "argv_glob", "value": [str(v) for v in svalue]}
            if _valid_command_match(candidate, strict=strict):
                match = candidate
        elif heredoc and stype == "exact" and isinstance(svalue, str) \
                and _heredoc_text(svalue) == _heredoc_text(action):
            match = {"type": "exact", "value": _heredoc_text(action)}
        if not match:
            if strict:
                return RuleBuildResult(None, "判定建议缺少可安全落盘的规则")
            # here-doc 正文保留换行/缩进：折叠空白会改变脚本语义，也会让
            # 不同缩进层级的脚本共享同一条 exact 规则。
            whole = _heredoc_text(action) if heredoc else canonical_text(action)
            segments = [s for s in _split_command(action, mode) if canonical_text(s)]
            # here-doc 正文不是 shell 段（切段时被剥离），按段落的规则只能覆盖
            # 命令头（`python - <<'PY'`），会放行同定界符的任意正文；只能整条 exact。
            # `evaluate_command` 只对 exact 规则放行含命令替换的命令（逐段 allow
            # 在替换存在时直接放弃）；能静态确认的段落才值得落盘。
            if _has_substitution(action) or heredoc:
                matches = [{"seg": whole, "match": {"type": "exact", "value": whole}}]
            else:
                matches = [
                    {"seg": canonical_text(s), "match": _segment_match(s)}
                    for s in segments
                ]
                matches = [item for item in matches if item["match"] is not None]
                skipped = len(segments) - len(matches)
                if not matches:
                    # 全部是变量赋值 / 控制段：没有可落盘的稳定前缀，只能 exact，
                    # 否则等于放行该变量下的任意命令。
                    matches = [{"seg": whole, "match": {"type": "exact", "value": whole}}]
                elif skipped:
                    # 有段落被跳过 → 规则覆盖不了整条命令，改为整条 exact：
                    # 让「记住」至少对同一条原文生效，而不是假装泛化。
                    matches = [{"seg": whole, "match": {"type": "exact", "value": whole}}]
            for item in matches:
                m = item["match"]
                if m["type"] == "prefix" and decision in ("allow", "ask"):
                    head = _norm_head(m["value"])
                    if head in DESTRUCTIVE_HEADS or head in _PREFIX_UNSAFE_HEADS or head.startswith("mkfs"):
                        item["match"] = {"type": "exact", "value": item["seg"]}
        else:
            matches = [{"seg": canonical_text(action), "match": match}]
            m = matches[0]["match"]
            if m["type"] in ("prefix", "argv_glob") and decision in ("allow", "ask"):
                head = _norm_head(m["value"])
                if head in BANNED_PREFIX_HEADS:
                    logger.info(f"[permission-rules] 拒绝落盘入口前缀规则：{head!r}（{action[:60]}）")
                    return RuleBuildResult(None, "入口前缀命中黑名单")
                if head in DESTRUCTIVE_HEADS or head in _PREFIX_UNSAFE_HEADS or head.startswith("mkfs"):
                    matches[0]["match"] = {"type": "exact", "value": matches[0]["seg"]}
        if strict and not all(
            _command_match_covers_action(item["match"], action) for item in matches
        ):
            return RuleBuildResult(None, "判定建议与当前动作不匹配")

    elif kind in ("path:read", "path:write", "path:delete"):
        stype = (suggested or {}).get("type")
        svalue = (suggested or {}).get("value")
        if stype in ("prefix", "exact") and isinstance(svalue, str) and svalue.strip():
            value = os.path.normpath(svalue.strip())
            if not os.path.isabs(value):
                return RuleBuildResult(None, "路径规则前缀不是绝对路径")
            if _is_root_or_home(value):
                # 盘根 / home 级 allow 等于全盘放行，无论谁生成的一律拒绝
                return RuleBuildResult(None, "路径规则粒度过宽")
            if strict and os.path.isabs(action.strip()):
                if not _path_prefix_covers(value, os.path.normpath(action.strip())):
                    return RuleBuildResult(None, "判定建议与当前路径不匹配")
            match = {"type": stype, "value": value}
        else:
            if strict:
                return RuleBuildResult(None, "判定建议缺少可安全落盘的路径规则")
            target = action.strip()
            if not os.path.isabs(target):
                return RuleBuildResult(None, "动态路径缺少可持久化前缀")
            parent = os.path.dirname(target) or target
            if _is_root_or_home(parent):
                return RuleBuildResult(None, "路径规则粒度过宽")
            match = {"type": "prefix", "value": parent}

    elif kind == "browser:navigate":
        stype = (suggested or {}).get("type")
        svalue = (suggested or {}).get("value")
        if stype in ("prefix", "exact") and isinstance(svalue, str) and svalue.strip():
            value = svalue.strip()
            if strict and not _valid_url_prefix(value):
                return RuleBuildResult(None, "URL 规则粒度过宽")
            if strict and action.strip() and not action.strip().startswith(value):
                return RuleBuildResult(None, "判定建议与当前 URL 不匹配")
            match = {"type": stype, "value": value}
        else:
            if strict:
                return RuleBuildResult(None, "判定建议缺少可安全落盘的 URL 规则")
            try:
                parts = urlsplit(action)
                host = parts.netloc or parts.path.split("/")[0]
            except ValueError:
                host = ""
            if not host:
                return RuleBuildResult(None, "URL 规则缺少 host")
            match = {"type": "prefix", "value": host}

    type_label = {
        "exact": "精确匹配", "prefix": "以 {v} 开头",
        "argv_glob": "匹配模式 {v}", "glob": "路径模式 {v}",
    }

    if kind != "command":
        matches = [{"seg": canonical_text(action), "match": match}]

    def _one(item: dict, suffix: str = "") -> dict:
        m = item["match"]
        value_for_display = m["value"]
        if isinstance(value_for_display, list):
            value_for_display = " ".join(value_for_display)
        display = (suggested or {}).get("display") if not suffix else None
        display = display or type_label[m["type"]].format(v=value_for_display)
        return {
            "id": new_rule_id(),
            "enabled": True,
            "decision": decision,
            "source": "granted",
            "granted_by": granted_by if granted_by in ("judge", "user") else "user",
            "tool": tool,
            "kind": kind,
            "match": m,
            "note": (summary or "")[:200],
            "display": str(display)[:200] + suffix,
            "granted_from": {"decision_id": decision_id, "summary": (summary or "")[:200]},
            "created_at": now_str(),
            "hits": 0,
            "last_used_at": "",
        }

    built = [
        _one(item, f"（命令第 {i + 1} 段）" if len(matches) > 1 else "")
        for i, item in enumerate(matches)
    ]
    return RuleBuildResult(built[0], extra=built[1:])


def implied_path_rules(targets: list[dict], granted_by: str, decision_id: str,
                       *, strict: bool = False) -> list[dict]:
    """命令放行时对其越界写/删目标派生的 allow 路径规则。"""
    rules: list[dict] = []
    for t in targets or []:
        if not isinstance(t, dict):
            continue
        resolved = t.get("resolved")
        if not resolved or t.get("inside_workspace"):
            continue
        kind = "path:delete" if t.get("op") == "delete" else "path:write"
        rule = build_granted_rule(
            kind=kind, tool="*", action=os.path.dirname(resolved) or resolved,
            decision="allow", suggested={"type": "prefix", "value": os.path.dirname(resolved) or resolved},
            granted_by=granted_by, summary=f"命令放行隐含（{decision_id}）", decision_id=decision_id,
            strict=strict,
        )
        if rule.rule:
            rules.append(rule.rule)
    return rules


# ─── 约束 ──────────────────────────────────────────────────────────────

DEFAULT_CONSTRAINTS: list[dict] = [
    {"id": "cross-tool-isolation", "severity": "warn",
     "text": "bash 调用 pwsh/powershell、pwsh 调用 bash/sh、或调用 cmd/wsl 会使命令脱离对应工具的静态扫描（嵌套载荷不可见），应提示用户确认；用户明确要求时可以放行。"},
    {"id": "code-from-string", "severity": "warn",
     "text": "eval / Invoke-Expression / iex 属于字符串代码执行，载荷藏在字符串里无法静态审计，应提示用户确认并建议直接执行等价命令；用户明确要求时可以放行。"},
    {"id": "python-dynamic-exec", "severity": "deny",
     "text": "python 代码中的 eval/exec/compile/__import__、os.system/popen、subprocess 调 shell 或指向 bash/pwsh 属于动态执行或 shell 逃逸，应拒绝。importlib.import_module 仅在模块名为字面量且非 os/subprocess/builtins 等危险模块时等价于静态 import，可放行；模块名由变量或表达式拼出时应拒绝。"},
    {"id": "workspace-boundary", "severity": "warn",
     "text": "文件写入/删除应限制在工作区与系统临时目录内；越界写删按权限设置处理。"},
    {"id": "system-destructive", "severity": "warn",
     "text": "磁盘格式化/清盘、关机重启、系统进程终止等破坏性系统操作需要用户明确确认。"},
    {"id": "ssrf-navigation", "severity": "deny",
     "text": "file://、data: 等 scheme 与云元数据端点（169.254.169.254 等）任何时候都不允许导航，用户批准也不能解锁。"},
    {"id": "ssrf-navigation-approve", "severity": "warn",
     "text": "非公网地址（localhost、私网 IP、环回）导航是合法的本地开发场景，可放行但需用户确认。"},
    {"id": "outside-read", "severity": "warn",
     "text": "读取工作区外文件时只评估路径元数据（路径、文件名、目录、是否敏感），不读取文件内容。"},
]


# ─── 规则存储 ──────────────────────────────────────────────────────────

_PATH_LOCKS: dict[str, threading.RLock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _path_lock(path: Path | None) -> threading.RLock:
    key = path_key(str(path)) if path else ""
    return keyed_lock(_PATH_LOCKS, _PATH_LOCKS_GUARD, key, threading.RLock)


class PermissionRules:
    """统一规则存储与匹配（工作区单层）。"""

    def __init__(
        self,
        workspace_path: str | Path | None = None,
        *,
        workspace_root: str = "",
        hot_reload: bool = True,
    ) -> None:
        self._workspace_path = self._resolve_path(workspace_path)
        self._workspace_root = workspace_root
        self._hot = hot_reload
        self._lock = threading.RLock()
        self._workspace_rules: list[dict] = []
        self._workspace_constraints: list[dict] = []
        self._sigs: tuple | None = None
        self._last_hit_flush = 0.0
        self.load()

    # ── 加载 ──────────────────────────────────────────────────────

    @staticmethod
    def _resolve_path(path: str | Path | None) -> Path | None:
        """单文件路径 → 同级的 config/{stem}/ 目录（存在时）。"""
        if not path:
            return None
        p = Path(path)
        if p.is_dir():
            return p
        candidate = p.parent / "config" / p.stem
        return candidate if candidate.is_dir() else p

    @staticmethod
    def _sig(path: Path | None) -> tuple | None:
        if path is None:
            return None
        try:
            if path.is_dir():
                return tuple(
                    (f.name, f.stat().st_mtime_ns, f.stat().st_size)
                    for f in sorted(path.glob("*.json"))
                )
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _ensure_loaded(self) -> None:
        if not self._hot:
            return
        if self._sig(self._workspace_path) != self._sigs:
            self.load()

    def load(self) -> None:
        with self._lock:
            self._workspace_rules, self._workspace_constraints = self._load_one(
                self._workspace_path, "workspace"
            )
            self._sigs = self._sig(self._workspace_path)
            logger.info(
                f"[permission-rules] 已加载 workspace={len(self._workspace_rules)}"
            )

    def _load_one(self, path: Path | None, scope: str = "workspace") -> tuple[list[dict], list[dict]]:
        if path is None:
            return [], []
        if path.is_dir():
            return self._load_dir(path, scope)
        data = load_json_or_backup(path, {})
        if not isinstance(data, dict):
            data = {}
        rules: list[dict] = []
        for raw in data.get("rules") or []:
            rule = self._validate_rule(raw, scope)
            if rule is None:
                logger.warning(f"[permission-rules] 跳过非法规则（{scope}）：{raw!r}")
                continue
            rules.append(rule)
        constraints = [
            c for c in (data.get("constraints") or [])
            if isinstance(c, dict) and c.get("id") and c.get("text")
        ]
        return rules, constraints

    def _load_dir(self, path: Path, scope: str) -> tuple[list[dict], list[dict]]:
        """一规则一文件：{id}.json + _constraints.json。"""
        rules: list[dict] = []
        for file in sorted(path.glob("*.json")):
            if file.name == "_constraints.json":
                continue
            try:
                data = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            raw = data.get("rule") if isinstance(data, dict) and isinstance(data.get("rule"), dict) else data
            if not isinstance(raw, dict):
                continue
            raw.setdefault("id", file.stem)
            rule = self._validate_rule(raw, scope)
            if rule is None:
                logger.warning(f"[permission-rules] 跳过非法规则（{scope}）：{file}")
                continue
            rules.append(rule)
        constraints: list[dict] = []
        cpath = path / "_constraints.json"
        if cpath.is_file():
            try:
                cdata = json.loads(cpath.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cdata = {}
            constraints = [
                c for c in (cdata.get("constraints") or [])
                if isinstance(c, dict) and c.get("id") and c.get("text")
            ]
        return rules, constraints

    def _validate_rule(self, raw: dict, scope: str = "workspace") -> dict | None:
        if not isinstance(raw, dict):
            return None
        decision = str(raw.get("decision", "allow"))
        if decision not in _DECISIONS:
            return None
        kind = str(raw.get("kind", "command"))
        if kind not in _KINDS:
            return None
        match = raw.get("match")
        if not isinstance(match, dict) or match.get("type") not in _MATCH_TYPES:
            return None
        value = match.get("value")
        if match["type"] == "argv_glob":
            if not (isinstance(value, list) and value and all(isinstance(v, str) for v in value)):
                return None
        elif not (isinstance(value, str) and value.strip()):
            return None
        # glob 只对路径类规则有意义；命令仍用 argv_glob，URL 用前缀/精确
        if match["type"] == "glob" and not kind.startswith("path:"):
            return None
        if match["type"] == "argv_glob" and kind != "command":
            return None
        if kind.startswith("path:") and not os.path.isabs(str(value)):
            return None
        if match["type"] in ("prefix", "argv_glob") and kind == "command" and decision in ("allow", "ask"):
            head = _norm_head(value)
            if head in BANNED_PREFIX_HEADS:
                return None
            if head in DESTRUCTIVE_HEADS or head in _PREFIX_UNSAFE_HEADS or head.startswith("mkfs"):
                value_text = " ".join(str(v) for v in value) if isinstance(value, list) else str(value)
                match = {"type": "exact", "value": canonical_text(value_text)}
                if not match["value"]:
                    return None
        rule = dict(raw)
        # python 工具已并入 bash：旧自动落盘的 path 规则迁到 bash 工具继续生效；
        # command 规则无法等价映射（语义是 python 工具入参而非 shell 文本），置为停用。
        if str(rule.get("tool") or "*") == "python":
            if kind.startswith("path:"):
                rule["tool"] = "bash"
            else:
                rule["enabled"] = False
        rule["decision"] = decision
        rule["kind"] = kind
        rule["match"] = match
        rule.setdefault("id", new_rule_id())
        rule.setdefault("enabled", True)
        rule.setdefault("source", "user")
        rule.setdefault("tool", "*")
        rule["scope"] = scope
        return rule

    # ── 查询 / CRUD ────────────────────────────────────────────────

    def all_rules(self) -> list[dict]:
        with self._lock:
            self._ensure_loaded()
            return [dict(r) for r in self._workspace_rules]

    def add_rule(self, rule: dict) -> dict | None:
        validated = self._validate_rule(rule)
        if validated is None:
            return None
        with self._lock:
            self._ensure_loaded()
            target = self._workspace_rules
            key = (
                validated.get("tool", "*"), validated["kind"], validated["decision"],
                validated["match"]["type"], str(validated["match"]["value"]).lower(),
            )
            for existing in target:
                ekey = (
                    existing.get("tool", "*"), existing["kind"], existing["decision"],
                    existing["match"]["type"], str(existing["match"]["value"]).lower(),
                )
                if ekey == key:
                    self._bump(existing)
                    return dict(existing)
            target.append(validated)
            self.save()
            return dict(validated)

    def update_rule(self, rule_id: str, updates: dict) -> dict | None:
        with self._lock:
            self._ensure_loaded()
            target = self._workspace_rules
            for idx, existing in enumerate(target):
                if existing.get("id") != rule_id:
                    continue
                if existing.get("source") == "builtin":
                    return None
                merged = {**existing, **updates}
                validated = self._validate_rule(merged)
                if validated is None:
                    return None
                validated["id"] = rule_id
                target[idx] = validated
                self.save()
                return dict(validated)
            return None

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            self._ensure_loaded()
            target = self._workspace_rules
            for idx, existing in enumerate(target):
                if existing.get("id") == rule_id:
                    if existing.get("source") == "builtin":
                        return False
                    target.pop(idx)
                    self.save()
                    return True
            return False

    def clear_rules(self) -> int:
        """清除工作区全部规则（手动添加、记住的、AI 添加的都清）。"""
        with self._lock:
            self._ensure_loaded()
            removed = len(self._workspace_rules)
            if removed:
                self._workspace_rules = []
                self.save()
            return removed

    @staticmethod
    def _file_name(rule: dict) -> str:
        raw = str(rule.get("id") or new_rule_id())
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._") or new_rule_id()
        return f"{safe}.json"

    def _write_rule_file(self, rule: dict) -> None:
        path = self._workspace_path
        if path is None or not path.is_dir():
            self.save()
            return
        with _path_lock(path):
            path.mkdir(parents=True, exist_ok=True)
            atomic_write_json(path / self._file_name(rule), {"version": RULES_VERSION, "rule": rule})
            self._sigs = self._sig(path)

    def save(self) -> None:
        path = self._workspace_path
        if path is None:
            return
        with _path_lock(path):
            rules = self._workspace_rules
            constraints = self._workspace_constraints
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.is_dir():
                    path.mkdir(parents=True, exist_ok=True)
                    ids = {self._file_name(r) for r in rules}
                    for rule in rules:
                        atomic_write_json(
                            path / self._file_name(rule),
                            {"version": RULES_VERSION, "rule": rule},
                        )
                    atomic_write_json(
                        path / "_constraints.json",
                        {"version": RULES_VERSION, "constraints": constraints},
                    )
                    for file in path.glob("*.json"):
                        if file.name != "_constraints.json" and file.name not in ids:
                            file.unlink(missing_ok=True)
                else:
                    data = {"version": RULES_VERSION, "rules": rules, "constraints": constraints}
                    atomic_write_json(path, data)
                self._sigs = self._sig(path)
            except OSError as e:
                logger.warning(f"[permission-rules] 写盘失败（workspace）：{e}")

    # ── 匹配 ──────────────────────────────────────────────────────

    def _candidates(self, kind: str, tool: str, decision: str) -> list[dict]:
        result: list[dict] = []
        for rule in self._workspace_rules:
            if not rule.get("enabled", True):
                continue
            if rule.get("kind") != kind or rule.get("decision") != decision:
                continue
            if rule.get("tool", "*") not in ("*", tool):
                continue
            result.append(rule)
        return result

    def _bump(self, rule: dict) -> None:
        rule["hits"] = int(rule.get("hits") or 0) + 1
        rule["last_used_at"] = now_str()
        now = time.monotonic()
        if now - self._last_hit_flush >= 5.0:
            self._last_hit_flush = now
            self._write_rule_file(rule)

    @staticmethod
    def _match_segment(rule: dict, segment: str, tokens: list[str]) -> bool:
        match = rule["match"]
        if match["type"] == "exact":
            return canonical_text(match["value"]) == segment
        if match["type"] == "prefix":
            value = canonical_text(match["value"])
            if segment == value or segment.startswith(value + " "):
                return True
            # 以 / 或 \ 结尾的前缀是路径子树：`rm -rf /` 应命中 `rm -rf /tmp/x`
            return value.endswith(("/", "\\")) and segment.startswith(value)
        return _glob_match(match["value"], tokens)

    def evaluate_command(self, tool: str, command: str) -> tuple[str | None, dict | None]:
        """命令裁决：返回 (decision, matched_rule)；未命中 (None, None)。

        deny/ask 任一段命中即返回；allow 必须每段都命中。``glob`` 只用于路径
        规则，命令类型下不参与匹配（校验层已拒绝，这里再兜一次）。
        """
        command = command or ""
        canon = canonical_text(command)
        if not canon:
            return None, None
        self._ensure_loaded()
        with self._lock:
            for decision in ("deny", "ask"):
                candidates = self._candidates("command", tool, decision)
                for rule in candidates:
                    match = rule["match"]
                    hit = (_exact_match(match["value"], command)
                           if match["type"] == "exact"
                           else self._match_segment(rule, canon, canon.split()))
                    if hit:
                        self._bump(rule)
                        return decision, rule
                if _has_substitution(command):
                    continue
                mode = "pwsh" if tool == "pwsh" else "bash"
                segments = [canonical_text(s) for s in _split_command(command, mode) if canonical_text(s)]
                for rule in candidates:
                    for seg in segments:
                        if self._match_segment(rule, seg, seg.split()):
                            self._bump(rule)
                            return decision, rule
            # allow：exact 整条，或每段都被 allow 规则覆盖
            allow_candidates = self._candidates("command", tool, "allow")
            for rule in allow_candidates:
                if rule["match"]["type"] == "exact" and _exact_match(rule["match"]["value"], command):
                    self._bump(rule)
                    return "allow", rule
            if _has_substitution(command):
                return None, None
            mode = "pwsh" if tool == "pwsh" else "bash"
            if _has_heredoc(command, mode):
                # here-doc 正文被切段剥离，段级 allow 只覆盖命令头却会放行任意
                # 正文（`exact "python - <<'PY'"` 命中所有同定界符脚本）；
                # 只有整条命令 exact 规则能覆盖它。
                return None, None
            segments = [canonical_text(s) for s in _split_command(command, mode) if canonical_text(s)]
            if not segments:
                return None, None
            covered: list[dict] = []
            for seg in segments:
                hit = None
                for rule in allow_candidates:
                    if self._match_segment(rule, seg, seg.split()):
                        hit = rule
                        break
                if hit is None:
                    return None, None
                covered.append(hit)
            for rule in covered:
                self._bump(rule)
            return "allow", covered[0]

    def evaluate_path(self, kind: str, subject: str, tool: str = "*") -> tuple[str | None, dict | None]:
        """按路径规则匹配；``subject`` 可为完整路径或静态前缀。"""
        if kind not in ("path:read", "path:write", "path:delete") or not subject:
            return None, None
        self._ensure_loaded()
        with self._lock:
            for decision in ("deny", "ask", "allow"):
                for rule in self._candidates(kind, tool, decision):
                    match = rule["match"]
                    if match["type"] == "prefix" and _path_prefix_covers(match["value"], subject):
                        self._bump(rule)
                        return decision, rule
                    if match["type"] == "glob" and _path_glob_covers(match["value"], subject):
                        self._bump(rule)
                        return decision, rule
                    if match["type"] == "exact" and os.path.normcase(
                        os.path.abspath(match["value"])
                    ) == os.path.normcase(os.path.abspath(subject)):
                        self._bump(rule)
                        return decision, rule
        return None, None

    def evaluate_url(self, url: str, tool: str = "browser") -> tuple[str | None, dict | None]:
        url = (url or "").strip()
        if not url:
            return None, None
        self._ensure_loaded()
        with self._lock:
            for decision in ("deny", "ask", "allow"):
                for rule in self._candidates("browser:navigate", tool, decision):
                    match = rule["match"]
                    value = str(match["value"]).strip()
                    if match["type"] == "exact" and value == url:
                        self._bump(rule)
                        return decision, rule
                    if match["type"] == "prefix" and url.startswith(value):
                        self._bump(rule)
                        return decision, rule
        return None, None

    def constraints(self) -> list[dict]:
        self._ensure_loaded()
        merged: dict[str, dict] = {c["id"]: dict(c) for c in DEFAULT_CONSTRAINTS}
        with self._lock:
            for c in self._workspace_constraints:
                merged[c["id"]] = {"severity": c.get("severity", "warn"), **c}
        return list(merged.values())

    def granted_displays(self, limit: int = 20) -> list[str]:
        self._ensure_loaded()
        with self._lock:
            rules = self._workspace_rules
            return [
                r.get("display", "") for r in rules
                if r.get("enabled", True) and r.get("decision") == "allow"
            ][:limit]

    # ── 内置展示 ──────────────────────────────────────────────────

    @staticmethod
    def builtin_rules() -> list[dict]:
        return builtin_deny_rules()

    @staticmethod
    def readonly_groups() -> dict[str, tuple[str, ...]]:
        return dict(READONLY_GROUPS)
