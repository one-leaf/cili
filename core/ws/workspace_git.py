"""工作区 Git 版本管理模块。

为工作区目录提供 Git 版本控制功能：
- 初始化 Git 仓库（创建 .gitignore）
- 自动提交变更（回合结束后触发）
- 提交信息使用用户原话，不调用模型
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
from pathlib import Path
from urllib.parse import quote, urlparse, urlunparse

from core.fs_utils import ensure_gitignore_entries
from core.paths import project_root

from .workspaces import find_workspace_entry, get_workspace_meta

logger = logging.getLogger(__name__)


# .gitignore 内容
_GITIGNORE_CONTENT = """# cili：仅以下三项保留本机，其余 .cili 内容参与同步（会话/记忆/MCP/workflow/cron/tools/敏感词）
.cili/tmp/
.cili/cache/
.cili/runtime/

# 系统 / 编辑器临时文件
.DS_Store
._*
.Spotlight-V100/
.Trashes/
.fseventsd/
[Tt]humbs.db
[Ee]hthumbs.db
[Dd]esktop.ini
$RECYCLE.BIN/
*.swp
*.swo
*~
*.bak
*.orig
*.rej
*.tmp
*.temp
.idea/
.vscode/
.vs/
*.suo
*.user

# Office / WPS 临时与锁文件（不影响正常的 .doc/.docx/.xls/.xlsx/.ppt/.pptx）
~$*
~WRL*.tmp
~*.tmp
.~lock.*#
*.wbk
*.xlk
*.asd

# 日志 / 环境变量（不忽略模板类 env 文件）
*.log
.env
.env.local
.env.*.local
.env.*
!.env.example
!.env.sample
!.env.template
!.env.dist
!.env.defaults

# 凭据 / 私钥
credentials.json
secrets.json
.npmrc
.pypirc
.netrc
*.pem
*.key
*.p12
*.pfx
id_rsa*
id_ed25519*

# Python
__pycache__/
*.py[cod]
*.so
.pytest_cache/
.mypy_cache/
.ruff_cache/
.hypothesis/
.coverage
.coverage.*
htmlcov/
.venv/
venv/
.tox/
.nox/
*.egg-info/
.ipynb_checkpoints/

# Node / 前端
node_modules/
npm-debug.log*
yarn-debug.log*
yarn-error.log*
.pnpm-debug.log*
coverage/
.next/
.nuxt/
.svelte-kit/
.turbo/
.parcel-cache/
dist/
build/

# JVM / Rust / .NET 构建产物
*.class
target/
*.o
*.obj
*.pdb
"""

# 已有仓库补写 .gitignore 时追加的条目（与 _GITIGNORE_CONTENT 对应）
_IGNORE_ENTRIES = (
    ".cili/tmp/", ".cili/cache/", ".cili/runtime/",
    ".env.*", "!.env.example", "!.env.sample", "!.env.template",
    "!.env.dist", "!.env.defaults",
    "credentials.json", "secrets.json",
    ".npmrc", ".pypirc", ".netrc",
    "*.pem", "*.key", "*.p12", "*.pfx",
    "id_rsa*", "id_ed25519*",
)

# 疑似凭据文件名：提交前只告警，不阻断
_SECRET_PREFIXES = (
    ".env", "credentials.json", "secrets.json", ".npmrc", ".pypirc", ".netrc",
    "id_rsa", "id_ed25519",
)
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def _find_git() -> str | None:
    """定位 git 可执行文件：内置 deps git 优先，其次系统 PATH。"""
    root = project_root()
    candidates = [
        root / "data" / "deps" / "git" / "cmd" / "git.exe",
        root / "data" / "deps" / "git" / "mingw64" / "bin" / "git.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return shutil.which("git")


def _git_cmd(workspace_dir: str | Path, args: list[str], timeout: int = 60,
             env: dict | None = None, input: str | None = None) -> subprocess.CompletedProcess:
    """执行 git 命令。env=None 时继承当前环境。"""
    git = _find_git()
    if not git:
        raise FileNotFoundError("git not available")
    kwargs: dict = {}
    if input is not None:
        kwargs["input"] = input
    return subprocess.run(
        [git, *args],
        cwd=str(workspace_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        **kwargs,
    )


def _get_workspace_dir(workspace_uuid: str) -> Path | None:
    """获取工作区目录路径。"""
    entry = find_workspace_entry(workspace_uuid)
    if not entry:
        return None
    directory = entry.get("directory", "")
    if not directory:
        return None
    return Path(directory)


def _sanitize_gitignore(workspace_dir: Path) -> None:
    """校正已有仓库：.cili 纳入追踪，补齐忽略项（临时目录、凭据文件）。

    先移除再追加受管条目：保证 `.env.*` 一定排在 `!.env.example` 之前
    （gitignore 后匹配者生效），否则旧文件里残留的否定规则会失效。
    """
    ensure_gitignore_entries(
        workspace_dir,
        base_text=_GITIGNORE_CONTENT,
        remove=(".cili", ".cili/", *_IGNORE_ENTRIES),
        add=_IGNORE_ENTRIES,
    )


def ensure_workspace_gitignore(workspace_uuid: str) -> bool:
    """为已有仓库补写 .gitignore（不初始化仓库）；无仓库时返回 False。"""
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir or not (workspace_dir / ".git").is_dir():
        return False
    _sanitize_gitignore(workspace_dir)
    return True

def ensure_git_exclude(workspace_uuid: str, entries: tuple[str, ...] = ()) -> bool:
    """把本地排除项写进 .git/info/exclude（不进入提交历史）。"""
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir or not (workspace_dir / ".git").is_dir():
        return False
    path = workspace_dir / ".git" / "info" / "exclude"
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        # 共享工作区要求 .cili（会话/记忆）也同步：清掉历史遗留的 .cili 忽略项
        kept = [
            line for line in lines
            if not line.strip().startswith((".cili/", "!.cili/"))
        ]
        changed = len(kept) != len(lines)
        lines = kept
        known = {line.strip() for line in lines}
        for entry in entries:
            if entry not in known:
                lines.append(entry)
                known.add(entry)
                changed = True
        if changed or not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
        return True
    except OSError:
        logger.warning("[workspace-git] 写入 .git/info/exclude 失败", exc_info=True)
        return False


def is_git_initialized(workspace_uuid: str) -> bool:
    """检查工作区是否已初始化 Git 仓库。"""
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir:
        return False
    git_dir = workspace_dir / ".git"
    return git_dir.is_dir()


def init_workspace_git(workspace_uuid: str) -> tuple[bool, str]:
    """初始化工作区 Git 仓库。

    创建 .git 目录、.gitignore 文件，配置本地用户信息。

    Returns:
        (success, message)
    """
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir:
        return False, "工作区目录不存在"

    try:
        # 检查 git 是否可用
        git = _find_git()
        if not git:
            return False, "Git 未安装"

        # 检查是否已初始化
        if (workspace_dir / ".git").is_dir():
            # 已有仓库，仍检查 .gitignore 确保 .cili/ 未被排除
            _sanitize_gitignore(workspace_dir)
            return True, "Git 仓库已存在"

        # 初始化仓库
        result = _git_cmd(workspace_dir, ["init", "-q"])
        if result.returncode != 0:
            return False, f"git init 失败: {result.stderr.strip()}"

        # 配置本地用户信息
        _git_cmd(workspace_dir, ["config", "user.email", "cili@localhost"])
        _git_cmd(workspace_dir, ["config", "user.name", "cili"])

        # 创建/校正 .gitignore（.cili 纳入追踪；临时目录与常见凭据文件忽略）
        ensure_gitignore_entries(
            workspace_dir,
            base_text=_GITIGNORE_CONTENT,
            remove=(".cili", ".cili/"),
            add=_IGNORE_ENTRIES,
        )

        # 初始提交（添加 .gitignore）
        _git_cmd(workspace_dir, ["add", ".gitignore"])
        _git_cmd(workspace_dir, ["commit", "-q", "-m", "初始化：添加 .gitignore"])

        logger.info(f"[workspace-git] 初始化工作区 Git 仓库: {workspace_uuid}")
        return True, "Git 仓库初始化成功"

    except Exception as e:
        logger.error(f"[workspace-git] 初始化失败: {e}")
        return False, f"初始化失败: {e}"


_COMMIT_SUBJECT_MAX = 72


def _build_commit_message(user_text: str, session_id: str, diff_stat: str) -> str:
    """用用户原话作为提交信息，不调用模型。

    subject 取用户输入（空白折叠、超长截断）；body 附会话 ID 与变更统计，
    便于按请求回溯/恢复。
    """
    text = " ".join((user_text or "").split())
    if len(text) > _COMMIT_SUBJECT_MAX:
        text = text[: _COMMIT_SUBJECT_MAX - 1] + "…"
    lines = [text or "自动提交"]
    if session_id:
        lines.extend(["", f"Session: {session_id}"])
    stat_lines = diff_stat.strip().splitlines()
    if stat_lines:
        lines.append(f"Files: {stat_lines[-1].strip()}")
    return "\n".join(lines)


_ENV_TEMPLATES = (
    ".env.example", ".env.sample", ".env.template", ".env.dist", ".env.defaults",
)


def _looks_like_secret(path: str) -> bool:
    name = path.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name in _ENV_TEMPLATES or name.endswith(".pub"):
        return False
    return name.startswith(_SECRET_PREFIXES) or name.endswith(_SECRET_SUFFIXES)


def _staged_paths(workspace_dir: Path) -> list[str]:
    result = _git_cmd(workspace_dir, ["diff", "--cached", "--name-only", "-z"])
    if result.returncode != 0:
        return []
    return [name for name in result.stdout.split("\0") if name]


def _only_session_changes(paths: list[str]) -> bool:
    """本地模式：只有 .cili/sessions 变更时不算有意义的版本变更。"""
    return bool(paths) and all(path.startswith(".cili/sessions/") for path in paths)


def _warn_if_staged_secrets(paths: list[str]) -> None:
    hits = [path for path in paths if _looks_like_secret(path)]
    if hits:
        logger.warning(
            "[workspace-git] 提交包含疑似凭据文件: %s", ", ".join(hits[:10])
        )


# 远程推送单文件大小上限：超过上限的文件不提交/不推送远程，只留在本地
MAX_REMOTE_FILE_BYTES = 20 * 1024 * 1024


def _fmt_mb(size: int) -> str:
    return f"{size / (1024 * 1024):.1f}MB"


def _format_large_files(files: list[tuple[str, int]]) -> str:
    shown = "、".join(f"{path} ({_fmt_mb(size)})" for path, size in files[:5])
    if len(files) > 5:
        shown += f" 等 {len(files)} 个文件"
    return shown


def _gitignore_pattern(rel: str) -> str:
    """把相对路径转成 .gitignore 精确匹配条目（锚定根目录，转义通配符）。"""
    escaped = "".join("\\" + ch if ch in "\\*?[]" else ch for ch in rel)
    pattern = "/" + escaped
    if pattern.endswith(" "):
        pattern = pattern[:-1] + "\\ "
    return pattern


def _unstage_large_files(workspace_dir: Path) -> list[tuple[str, int]]:
    """把暂存区里超过上限的文件移出暂存区，并写入 .gitignore。

    文件保留在工作树，不进提交/推送；写入 .gitignore 后后续 add 会忽略它，
    也不会被 remote_wins 回退时的 `git clean -fd` 删掉。
    """
    large: list[tuple[str, int]] = []
    for rel in _staged_paths(workspace_dir):
        path = workspace_dir / rel
        try:
            if path.is_file():
                size = path.stat().st_size
                if size > MAX_REMOTE_FILE_BYTES:
                    large.append((rel, size))
        except OSError:
            continue
    if not large:
        return []
    names = [rel for rel, _ in large]
    has_head = _git_cmd(
        workspace_dir, ["rev-parse", "--verify", "-q", "HEAD"], timeout=10
    ).returncode == 0
    if has_head:
        _git_cmd(workspace_dir, ["reset", "-q", "--", *names], timeout=30)
    else:
        _git_cmd(workspace_dir, ["rm", "--cached", "-q", "--", *names], timeout=30)
    # 已跟踪文件的旧版本仍在索引里：gitignore 对已跟踪文件无效，只忽略新加入的文件
    tracked = set(
        _git_cmd(workspace_dir, ["ls-files", "-z", "--", *names], timeout=30)
        .stdout.split("\0")
    )
    patterns = tuple(
        _gitignore_pattern(rel) for rel in names if rel not in tracked
    )
    if patterns:
        ensure_gitignore_entries(workspace_dir, add=patterns)
        # 立刻按受管顺序规整，避免下次自动提交时 _sanitize_gitignore 重排再产生一次提交
        _sanitize_gitignore(workspace_dir)
    logger.warning(
        "[workspace-git] 超过 20MB 的文件不提交/不推送远程（新文件已写入 .gitignore）: %s",
        _format_large_files(large),
    )
    return large


def _find_pushed_large_files(workspace_dir: Path) -> list[tuple[str, int]]:
    """找出本次推送将带上的超过上限的文件（已在 origin 远程的旧对象不算）。"""
    args = ["rev-list", "--objects", "HEAD", "--not", "--remotes=origin"]
    # pull/fetch 用显式 refspec（如 `pull origin HEAD`）时只更新 FETCH_HEAD、
    # 不更新 origin/* 远程分支；一并排除 FETCH_HEAD，避免把远程已有的旧大文件
    # 误判为待推送。
    if _git_cmd(
        workspace_dir, ["rev-parse", "--verify", "-q", "FETCH_HEAD"], timeout=10
    ).returncode == 0:
        args.append("FETCH_HEAD")
    rev = _git_cmd(workspace_dir, args, timeout=60)
    if rev.returncode != 0:
        return []
    paths: dict[str, str] = {}
    for line in rev.stdout.splitlines():
        oid, _, path = line.partition(" ")
        if oid:
            paths[oid] = path
    if not paths:
        return []
    check = _git_cmd(
        workspace_dir,
        ["cat-file", "--batch-check=%(objecttype) %(objectname) %(objectsize)"],
        timeout=60,
        input="\n".join(paths) + "\n",
    )
    if check.returncode != 0:
        return []
    large: list[tuple[str, int]] = []
    for line in check.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3 or parts[0] != "blob":
            continue
        size = int(parts[2])
        if size > MAX_REMOTE_FILE_BYTES:
            large.append((paths.get(parts[1]) or parts[1][:12], size))
    return large


def _large_push_error(workspace_dir: Path) -> str | None:
    """推送前检查：包含超限大文件时返回错误提示（阻止整个推送）。"""
    large = _find_pushed_large_files(workspace_dir)
    if not large:
        return None
    return (
        f"包含超过 20MB 的文件，已停止推送远程: {_format_large_files(large)}"
        "（新文件不会再进入自动提交；历史提交中的超限文件需先从本地未推送提交里移除，注意先备份）"
    )


def _ensure_commit_identity(workspace_dir: Path) -> None:
    """已有仓库可能没有 user 配置（便携 git 无全局配置）→ 补本地兜底。

    `init_workspace_git` 只在新仓库分支写 user.name/email；用户自带的仓库
    或老工作区可能缺配置，导致每次 `git commit` 都以 128 失败且只在日志里。
    """
    email = _git_cmd(workspace_dir, ["config", "user.email"], timeout=10).stdout.strip()
    name = _git_cmd(workspace_dir, ["config", "user.name"], timeout=10).stdout.strip()
    if not email:
        _git_cmd(workspace_dir, ["config", "user.email", "cili@localhost"], timeout=10)
    if not name:
        _git_cmd(workspace_dir, ["config", "user.name", "cili"], timeout=10)


_GIT_LOCKS: dict[str, threading.RLock] = {}
_GIT_LOCKS_GUARD = threading.Lock()


def _workspace_lock(workspace_uuid: str) -> threading.RLock:
    with _GIT_LOCKS_GUARD:
        return _GIT_LOCKS.setdefault(workspace_uuid, threading.RLock())


def auto_commit_workspace(workspace_uuid: str, session_id: str = "",
                          sync_remote: bool = False, user_text: str = "") -> tuple[bool, str]:
    with _workspace_lock(workspace_uuid):
        return _auto_commit_workspace_locked(
            workspace_uuid, session_id, sync_remote, user_text
        )


def _auto_commit_workspace_locked(workspace_uuid: str, session_id: str = "",
                                  sync_remote: bool = False,
                                  user_text: str = "") -> tuple[bool, str]:
    """自动提交工作区变更。

    检查是否有文件变更，有则用用户原话作提交信息并提交。
    本地模式下只有会话记录变更时跳过（避免纯对话产生大量无意义提交）。
    如果 sync_remote=True 且配置了远程仓库，自动拉取、推送并解决冲突。

    Args:
        workspace_uuid: 工作区 UUID
        session_id: 当前会话 ID（写入提交信息 body）
        sync_remote: 是否同步远程仓库（拉取+推送+自动解决冲突）
        user_text: 本回合用户输入，作为提交信息 subject

    Returns:
        (success, message)
    """
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir:
        return False, "工作区目录不存在"

    try:
        # 检查 git 是否已初始化
        if not (workspace_dir / ".git").is_dir():
            # 尝试自动初始化
            ok, msg = init_workspace_git(workspace_uuid)
            if not ok:
                return False, msg
        else:
            # 老工作区/用户自带仓库：升级后自动补齐忽略项
            _sanitize_gitignore(workspace_dir)

        # 添加所有变更
        result = _git_cmd(workspace_dir, ["add", "-A"])
        if result.returncode != 0:
            return False, f"git add 失败: {result.stderr.strip()}"

        # 超过上限的大文件移出暂存区：只留本地，不进入提交与远程推送
        skipped_large = _unstage_large_files(workspace_dir)
        if skipped_large:
            _git_cmd(workspace_dir, ["add", "--", ".gitignore"], timeout=10)
        large_note = (
            f"；超过 20MB 未提交/未推送: {_format_large_files(skipped_large)}"
            if skipped_large else ""
        )

        # 检查是否有变更
        result = _git_cmd(workspace_dir, ["diff", "--cached", "--stat", "-M"])
        diff_stat = result.stdout.strip()
        if not diff_stat:
            return True, "无变更" + large_note

        ws_config = get_workspace_meta(workspace_uuid) or {}
        staged = _staged_paths(workspace_dir)
        # 本地模式：纯对话只改会话记录，不值得进版本历史；配了远程则保留
        # 每回合提交，会话数据需要同步到其他设备。
        if not ws_config.get("git_remote_url") and _only_session_changes(staged):
            # 不提交也别把会话流水留在暂存区，避免后续手动 commit 顺带带上
            if _git_cmd(workspace_dir, ["rev-parse", "--verify", "HEAD"], timeout=10).returncode == 0:
                _git_cmd(workspace_dir, ["reset", "-q", "--", ".cili/sessions"])
            else:
                _git_cmd(workspace_dir, ["rm", "-r", "--cached", "-q",
                                         "--ignore-unmatch", "--", ".cili/sessions"])
            return True, "仅会话记录变更，跳过提交" + large_note

        _warn_if_staged_secrets(staged)
        _ensure_commit_identity(workspace_dir)
        summary = _build_commit_message(user_text, session_id, diff_stat)

        # 执行提交
        result = _git_cmd(workspace_dir, ["commit", "-q", "-m", summary])
        if result.returncode != 0:
            return False, f"git commit 失败: {result.stderr.strip()}"

        subject = summary.splitlines()[0]
        logger.info(f"[workspace-git] 自动提交成功: {workspace_uuid} - {subject}")

        # 如果配置了远程仓库且需要同步
        if sync_remote and ws_config.get("git_remote_url"):
            if str(ws_config.get("git_sync_mode") or "") == "remote_wins":
                sync_ok, sync_msg = sync_remote_wins(
                    workspace_uuid,
                    str(ws_config.get("git_branch") or "main"),
                )
            else:
                sync_ok, sync_msg = _sync_with_remote(
                    workspace_uuid, workspace_dir
                )
            if sync_ok:
                return True, f"{subject}; {sync_msg}{large_note}"
            else:
                logger.warning(f"[workspace-git] 远程同步失败: {sync_msg}")
                return True, f"{subject}; 但远程同步失败: {sync_msg}{large_note}"

        return True, subject + large_note

    except Exception as e:
        logger.error(f"[workspace-git] 自动提交失败: {e}")
        return False, f"自动提交失败: {e}"


def _sync_with_remote(workspace_uuid: str, workspace_dir: Path) -> tuple[bool, str]:
    """同步远程仓库：拉取（自动解决冲突）+ 推送。

    冲突解决策略：拉取时使用 rebase，失败时回退到 --strategy-option=ours（本地优先）。

    Returns:
        (success, message)
    """
    from .workspaces import get_workspace_meta
    ws_config = get_workspace_meta(workspace_uuid) or {}
    if not ws_config.get("git_remote_url"):
        return False, "未配置远程仓库"

    try:
        _sync_remote_to_git(workspace_uuid)

        # 先尝试 rebase 方式拉取
        result = _git_net_cmd(workspace_dir, ["pull", "--rebase", "origin", "HEAD"], timeout=120)

        if result.returncode != 0:
            stderr = result.stderr.strip()
            # 如果没有上游分支，设置上游
            if "no tracking information" in stderr.lower() or "there is no tracking information" in stderr.lower():
                # 首次推送，设置上游分支
                block = _large_push_error(workspace_dir)
                if block:
                    return False, block
                _git_net_cmd(workspace_dir, ["push", "-u", "origin", "HEAD"], timeout=120)
                return True, "首次同步完成"

            # 如果有冲突，使用 ours 策略解决（保留本地版本）
            if "conflict" in stderr.lower() or "CONFLICT" in stderr:
                logger.warning("[workspace-git] 检测到冲突，使用 ours 策略解决")
                # 使用 ours 策略解决冲突（本地优先）。
                # 必须检查重试结果：此前返回值被丢弃，代码随后仍用旧的失败 result
                # 判定 → 冲突自动解决形同虚设，即使解决成功也直接报 pull 失败。
                _git_cmd(workspace_dir, ["rebase", "--abort"], timeout=30)
                retry = _git_net_cmd(
                    workspace_dir, ["pull", "--strategy-option=ours", "origin", "HEAD"], timeout=120
                )
                if retry.returncode != 0:
                    return False, f"冲突自动解决失败: {retry.stderr.strip()}"
            elif "Already up to date" in stderr or "Already up-to-date" in stderr:
                pass  # 继续推送
            else:
                return False, f"pull 失败: {stderr}"

        # 推送
        block = _large_push_error(workspace_dir)
        if block:
            return False, block
        result = _git_net_cmd(workspace_dir, ["push", "origin", "HEAD"], timeout=120)
        if result.returncode != 0:
            stderr = result.stderr.strip()
            if "Everything up-to-date" in stderr:
                return True, "已是最新"
            return False, f"push 失败: {stderr}"

        return True, "同步推送成功"

    except Exception as e:
        logger.error(f"[workspace-git] 远程同步失败: {e}")
        return False, f"同步失败: {e}"



# 凭证文件名（放在 .git/ 内：不会被提交，也不会被 `git remote -v` / `.git/config` 打印）
_CREDENTIALS_FILENAME = "cili-credentials"


def _clean_remote_url(remote_url: str) -> str:
    """去掉 URL 中的 userinfo，返回不含凭证的远程地址。

    origin 里存明文 token 会被 `git remote -v`、`.git/config`、各类 git 日志
    直接暴露；凭证改由 .git/cili-credentials + credential.helper 提供。
    SSH 地址无 userinfo，原样返回。
    """
    if not remote_url or remote_url.startswith(("git@", "ssh://")):
        return remote_url
    parsed = urlparse(remote_url)
    if not parsed.username and not parsed.password:
        return remote_url
    netloc = parsed.hostname or ""
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params,
                       parsed.query, parsed.fragment))


def _credentials_path(workspace_dir: str | Path) -> Path:
    return Path(workspace_dir) / ".git" / _CREDENTIALS_FILENAME


def _write_credentials_file(workspace_dir: str | Path, remote_url: str,
                            username: str, token: str) -> None:
    """把凭证写入 .git/cili-credentials（git credential-store 格式）。

    仅 HTTP(S) 远程需要；SSH 或未配置凭证时删除该文件，避免残留旧凭证。
    """
    path = _credentials_path(workspace_dir)
    if (not remote_url or remote_url.startswith(("git@", "ssh://"))
            or not (username or token)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return

    parsed = urlparse(remote_url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    netloc = parsed.hostname
    if parsed.port:
        netloc = f"{netloc}:{parsed.port}"
    # credential-store 解析时做百分号解码，故用户名/口令需转义
    line = f"{parsed.scheme}://{quote(username, safe='')}:{quote(token, safe='')}@{netloc}\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            f.write(line)
        try:
            os.chmod(path, 0o600)  # Windows 上基本无效，类 Unix 上限制为仅本人可读
        except OSError:
            pass
    except OSError as e:
        logger.warning(f"[workspace-git] 写入凭证文件失败: {e}")


def _git_net_cmd(workspace_dir: str | Path, args: list[str],
                 timeout: int = 60) -> subprocess.CompletedProcess:
    """执行需要访问远程的 git 命令（pull/push/fetch），凭证取自 .git/cili-credentials。

    origin 不再保存带 token 的 URL，故这些命令必须显式挂 credential.helper。
    用相对路径 `.git/xxx` 传 --file：_git_cmd 已把 cwd 设为工作区目录，
    这样即使工作区路径含空格也不会破坏 helper 参数解析。
    """
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GCM_INTERACTIVE": "Never",
    }
    # 始终清空全局 helper 链：组织工作区绝不弹系统凭据框。
    helper_args = ["-c", "credential.helper="]
    if _credentials_path(workspace_dir).is_file():
        helper = f"store --file=.git/{_CREDENTIALS_FILENAME}"
        # 只写 `-c credential.helper=store --file=...` 是「追加」，用户全局配置的
        # helper（store/manager）会先命中，取到的是全局凭据而非工作区 token。
        helper_args += ["-c", f"credential.helper={helper}"]
    return _git_cmd(
        workspace_dir, [*helper_args, *args], timeout=timeout, env=env
    )


def _pin_credential_helper(workspace_dir: str | Path) -> None:
    """把仓库本地 credential.helper 固定到工作区凭证文件。

    这样即使调用方忘了挂 -c credential.helper=，git 也不会落到系统
    Git Credential Manager 去弹窗；仓库内的所有 git 命令都用工作区令牌。
    """
    if not _credentials_path(workspace_dir).is_file():
        return
    _git_cmd(
        workspace_dir, ["config", "--local", "credential.helper", ""], timeout=10
    )
    _git_cmd(
        workspace_dir,
        [
            "config", "--local", "--add", "credential.helper",
            f"store --file=.git/{_CREDENTIALS_FILENAME}",
        ],
        timeout=10,
    )


def _mask_token(token: str) -> str:
    """脱敏 Token：保留前 4 位 + 后 4 位，中间用 * 替换。"""
    if not token:
        return ""
    if len(token) <= 8:
        return "*" * len(token)
    return token[:4] + "*" * (len(token) - 8) + token[-4:]


def set_git_remote(workspace_uuid: str, remote_url: str, username: str = "", token: str = "") -> tuple[bool, str]:
    """设置工作区的 Git 远程仓库。

    将 URL + 用户名 + Token 存入工作区配置，并设置 git remote origin。

    Returns:
        (success, message)
    """
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir:
        return False, "工作区目录不存在"

    try:
        # 更新工作区配置
        from .workspaces import get_workspace_meta, save_workspace_meta
        ws_config = get_workspace_meta(workspace_uuid)
        if not ws_config:
            return False, "工作区配置不存在"
        ws_config["git_remote_url"] = remote_url
        ws_config["git_username"] = username
        ws_config["git_token"] = token
        if not save_workspace_meta(workspace_uuid, ws_config):
            return False, "保存配置失败"

        if not remote_url:
            return True, "远程地址已清除"

        # 设置 git remote origin：URL 不含凭证，凭证另存 .git/cili-credentials
        if not (workspace_dir / ".git").is_dir():
            ok, msg = init_workspace_git(workspace_uuid)
            if not ok:
                return False, f"Git 初始化失败: {msg}"

        _write_credentials_file(workspace_dir, remote_url, username, token)
        _pin_credential_helper(workspace_dir)
        clean_url = _clean_remote_url(remote_url)

        # 检查是否已有 origin
        result = _git_cmd(workspace_dir, ["remote", "get-url", "origin"], timeout=10)
        if result.returncode == 0:
            # 已存在，更新
            result = _git_cmd(workspace_dir, ["remote", "set-url", "origin", clean_url], timeout=10)
        else:
            # 不存在，添加
            result = _git_cmd(workspace_dir, ["remote", "add", "origin", clean_url], timeout=10)

        if result.returncode != 0:
            return False, f"设置 remote 失败: {result.stderr.strip()}"

        logger.info(f"[workspace-git] 设置远程仓库: {workspace_uuid} → {remote_url}")
        return True, "远程仓库设置成功"

    except Exception as e:
        logger.error(f"[workspace-git] 设置远程仓库失败: {e}")
        return False, f"设置失败: {e}"


def get_git_remote_info(workspace_uuid: str) -> dict:
    """获取工作区 Git 远程仓库信息（脱敏）。

    Returns:
        {
            "remote_url": str,      # 原始 URL（不含凭证）
            "username": str,        # 用户名（明文）
            "has_token": bool,      # 是否配置了 Token
            "token_preview": str,   # Token 前 4 后 4 位
        }
    """
    from .workspaces import get_workspace_meta
    ws_config = get_workspace_meta(workspace_uuid) or {}
    remote_url = ws_config.get("git_remote_url", "")
    username = ws_config.get("git_username", "")
    token = ws_config.get("git_token", "")

    return {
        "remote_url": remote_url,
        "username": username,
        "has_token": bool(token),
        "token_preview": _mask_token(token),
    }


def git_pull(workspace_uuid: str) -> tuple[bool, str]:
    """从远程拉取变更。

    Returns:
        (success, message)
    """
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir:
        return False, "工作区目录不存在"

    try:
        # 同步远程地址到 git config
        _sync_remote_to_git(workspace_uuid)

        result = _git_net_cmd(workspace_dir, ["pull", "--rebase", "origin", "HEAD"], timeout=120)
        if result.returncode != 0:
            stderr = result.stderr.strip()
            stdout = result.stdout.strip()
            if "No remote" in stderr or "no tracking" in stderr:
                return False, "未配置远程仓库"
            if "Already up to date" in stderr or "Already up-to-date" in stderr:
                return True, "已是最新"
            # 首次拉取（没有上游分支），尝试 fetch + merge
            if "no tracking information" in stderr or "There is no tracking information" in stderr:
                return True, "远程仓库为空或无对应分支"
            return False, f"pull 失败: {stderr or stdout}"
        stdout = result.stdout.strip()
        return True, stdout or "拉取成功"
    except Exception as e:
        logger.error(f"[workspace-git] pull 失败: {e}")
        return False, f"pull 失败: {e}"


def sync_remote_wins(workspace_uuid: str, branch: str = "main") -> tuple[bool, str]:
    """远程权威同步：本地快照 → fetch → 快进/推送/远程优先合并。"""
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir:
        return False, "工作区目录不存在"
    with _workspace_lock(workspace_uuid):
        try:
            _sync_remote_to_git(workspace_uuid)

            added = _git_cmd(workspace_dir, ["add", "-A"])
            if added.returncode != 0:
                return False, f"本地快照 add 失败: {added.stderr.strip()}"
            if _unstage_large_files(workspace_dir):
                _git_cmd(workspace_dir, ["add", "--", ".gitignore"], timeout=10)
            diff = _git_cmd(workspace_dir, ["diff", "--cached", "--quiet"])
            if diff.returncode == 1:
                committed = _git_cmd(
                    workspace_dir,
                    ["commit", "-q", "-m", "组织同步前本地快照"],
                )
                if committed.returncode != 0:
                    return False, f"本地快照 commit 失败: {committed.stderr.strip()}"
            elif diff.returncode != 0:
                return False, f"检查本地变更失败: {diff.stderr.strip()}"

            fetched = _git_net_cmd(
                workspace_dir, ["fetch", "origin", branch], timeout=120
            )
            if fetched.returncode != 0:
                message = fetched.stderr.strip() or fetched.stdout.strip()
                if "couldn't find remote ref" in message.lower():
                    return _push_remote(workspace_dir, branch, set_upstream=True)
                return False, f"fetch 失败: {message}"

            local = _git_cmd(workspace_dir, ["rev-parse", "HEAD"])
            remote = _git_cmd(workspace_dir, ["rev-parse", "FETCH_HEAD"])
            if local.returncode != 0 or remote.returncode != 0:
                return False, "无法读取本地/远程提交"
            if local.stdout.strip() == remote.stdout.strip():
                return True, "已是最新"

            local_behind = _git_cmd(
                workspace_dir, ["merge-base", "--is-ancestor", "HEAD", "FETCH_HEAD"]
            ).returncode == 0
            if local_behind:
                return _reset_to_remote(workspace_dir, "已对齐远程")

            local_ahead = _git_cmd(
                workspace_dir, ["merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD"]
            ).returncode == 0
            if local_ahead:
                return _push_remote(workspace_dir, branch)

            merged = _git_cmd(
                workspace_dir,
                ["merge", "--no-edit", "--allow-unrelated-histories",
                 "-X", "theirs", "FETCH_HEAD"],
            )
            if merged.returncode != 0:
                _git_cmd(workspace_dir, ["merge", "--abort"])
                reset_ok, reset_msg = _reset_to_remote(
                    workspace_dir, "合并失败，已回退远程"
                )
                message = merged.stderr.strip() or merged.stdout.strip()
                if not reset_ok:
                    return False, f"合并失败且回退失败: {reset_msg}"
                return False, f"合并失败，{reset_msg}: {message[:300]}"
            return _push_remote(workspace_dir, branch)
        except Exception as e:  # noqa: BLE001
            logger.error(f"[workspace-git] remote_wins 同步失败: {e}")
            return False, f"同步失败: {e}"


def _push_remote(
    workspace_dir: Path, branch: str, *, set_upstream: bool = False
) -> tuple[bool, str]:
    block = _large_push_error(workspace_dir)
    if block:
        return False, block
    refspec = f"HEAD:refs/heads/{branch}"
    last_error = ""
    for _attempt in range(3):
        args = ["push"]
        if set_upstream:
            args.append("-u")
        args.extend(["origin", refspec])
        pushed = _git_net_cmd(workspace_dir, args, timeout=120)
        if pushed.returncode == 0:
            return True, "推送成功"
        last_error = pushed.stderr.strip() or pushed.stdout.strip()
        fetched = _git_net_cmd(
            workspace_dir, ["fetch", "origin", branch], timeout=120
        )
        if fetched.returncode != 0:
            break
        merged = _git_cmd(
            workspace_dir,
            ["merge", "--no-edit", "--allow-unrelated-histories",
             "-X", "theirs", "FETCH_HEAD"],
        )
        if merged.returncode != 0:
            _git_cmd(workspace_dir, ["merge", "--abort"])
            reset_ok, reset_msg = _reset_to_remote(
                workspace_dir, "推送冲突，已回退远程"
            )
            if not reset_ok:
                return False, f"push 失败且回退失败: {reset_msg}"
            return False, f"push 失败，{reset_msg}: {last_error[:500]}"
    if not set_upstream:
        reset_ok, reset_msg = _reset_to_remote(
            workspace_dir, "push 多次失败，已回退远程"
        )
        if reset_ok:
            return False, f"push 失败，{reset_msg}: {last_error[:500]}"
    return False, f"push 失败: {last_error[:500]}"


def _reset_to_remote(workspace_dir: Path, message: str) -> tuple[bool, str]:
    reset = _git_cmd(workspace_dir, ["reset", "--hard", "FETCH_HEAD"])
    if reset.returncode != 0:
        return False, f"reset 失败: {reset.stderr.strip()}"
    _git_cmd(workspace_dir, ["clean", "-fd"])
    return True, message


def git_push(workspace_uuid: str) -> tuple[bool, str]:
    """推送到远程仓库。

    Returns:
        (success, message)
    """
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir:
        return False, "工作区目录不存在"

    try:
        _sync_remote_to_git(workspace_uuid)

        block = _large_push_error(workspace_dir)
        if block:
            return False, block

        # 首次推送用 -u 设置上游跟踪
        result = _git_net_cmd(workspace_dir, ["push", "-u", "origin", "HEAD"], timeout=120)
        if result.returncode != 0:
            # 已有上游时回退到普通 push
            result = _git_net_cmd(workspace_dir, ["push", "origin", "HEAD"], timeout=120)
        if result.returncode != 0:
            stderr = result.stderr.strip()
            if "No remote" in stderr or "no upstream" in stderr:
                return False, "未配置远程仓库"
            if "Everything up-to-date" in stderr:
                return True, "已是最新，无需推送"
            return False, f"push 失败: {stderr}"
        return True, "推送成功"
    except Exception as e:
        logger.error(f"[workspace-git] push 失败: {e}")
        return False, f"push 失败: {e}"


def _sync_remote_to_git(workspace_uuid: str) -> None:
    """确保 git config 中的 origin URL 与 workspace config 一致。"""
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir or not (workspace_dir / ".git").is_dir():
        return

    from .workspaces import get_workspace_meta
    ws_config = get_workspace_meta(workspace_uuid) or {}
    remote_url = ws_config.get("git_remote_url", "")
    if not remote_url:
        return

    username = ws_config.get("git_username", "")
    token = ws_config.get("git_token", "")

    # 组织工作区只把令牌放在 .git/cili-credentials，不落 workspaces.json；
    # 因此 meta 里 token 为空时不要删除已有凭证文件。
    if token or not ws_config.get("org_managed"):
        _write_credentials_file(workspace_dir, remote_url, username, token)
    _pin_credential_helper(workspace_dir)
    clean_url = _clean_remote_url(remote_url)

    # 检查当前 remote origin 是否一致
    result = _git_cmd(workspace_dir, ["remote", "get-url", "origin"], timeout=10)
    current_url = result.stdout.strip() if result.returncode == 0 else ""
    if current_url != clean_url:
        if result.returncode == 0:
            _git_cmd(workspace_dir, ["remote", "set-url", "origin", clean_url], timeout=10)
        else:
            _git_cmd(workspace_dir, ["remote", "add", "origin", clean_url], timeout=10)


def get_workspace_git_status(workspace_uuid: str) -> dict:
    """获取工作区 Git 状态。

    Returns:
        {
            "enabled": bool,  # 是否启用
            "initialized": bool,  # 是否已初始化
            "commits": [...],  # 最近提交记录
        }
    """
    workspace_cfg = get_workspace_meta(workspace_uuid)
    enabled = bool(workspace_cfg.get("git_enabled", False))
    initialized = is_git_initialized(workspace_uuid)

    commits = []
    if initialized:
        workspace_dir = _get_workspace_dir(workspace_uuid)
        if workspace_dir:
            try:
                result = _git_cmd(
                    workspace_dir,
                    ["log", "--pretty=%h|%ct|%s", "-n", "10"],
                    timeout=10
                )
                if result.returncode == 0:
                    from datetime import datetime
                    for line in result.stdout.strip().splitlines():
                        if "|" not in line:
                            continue
                        parts = line.split("|", 2)
                        if len(parts) < 3:
                            continue
                        short_hash, ts, subject = parts
                        try:
                            date = datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
                        except (ValueError, OSError):
                            date = ""
                        commits.append({
                            "hash": short_hash,
                            "date": date,
                            "subject": subject
                        })
            except Exception as e:
                logger.warning(f"[workspace-git] 读取提交记录失败: {e}")

    return {
        "enabled": enabled,
        "initialized": initialized,
        "commits": commits,
    }


def commit_paths(workspace_uuid: str, paths: list[str], message: str,
                 push: bool = True, retries: int = 2) -> tuple[bool, str]:
    """只提交指定路径（维护状态文件的乐观锁用），可选 pull/push。

    本地无 Git 或无远程时退化为本地提交/无操作，不作为失败。
    """
    workspace_dir = _get_workspace_dir(workspace_uuid)
    if not workspace_dir:
        return False, "工作区目录不存在"
    if not is_git_initialized(workspace_uuid):
        return True, "git 未初始化（本地模式）"
    with _workspace_lock(workspace_uuid):
        try:
            _sync_remote_to_git(workspace_uuid)
            _ensure_commit_identity(workspace_dir)
            rels = [os.path.relpath(str(Path(p).resolve()), str(workspace_dir))
                    for p in paths]
            add = _git_cmd(workspace_dir, ["add", "--", *rels])
            if add.returncode != 0:
                return False, add.stderr.strip() or "git add 失败"
            commit = _git_cmd(workspace_dir, ["commit", "-m", message])
            if commit.returncode != 0:
                text = f"{commit.stdout}\n{commit.stderr}".lower()
                if "nothing to commit" in text or "no changes added" in text:
                    return True, "无变更"
                return False, commit.stderr.strip() or commit.stdout.strip()
            if not push:
                return True, "已提交"
            remotes = _git_cmd(workspace_dir, ["remote"]).stdout.split()
            if "origin" not in remotes:
                return True, "已提交（无远程）"

            # autostash：工作树里其他未提交改动（回合尚未自动提交）不应阻断维护同步。
            pull = _git_net_cmd(
                workspace_dir, ["pull", "--rebase", "--autostash", "origin", "HEAD"],
                timeout=120,
            )
            if pull.returncode != 0:
                text = f"{pull.stdout}\n{pull.stderr}".lower()
                if ("couldn't find remote ref" not in text
                        and "no tracking information" not in text):
                    return False, f"pull 失败: {pull.stderr.strip() or pull.stdout.strip()}"

            last_msg = "拉取成功"
            for _ in range(max(1, retries)):
                ok, last_msg = git_push(workspace_uuid)
                if ok:
                    return True, last_msg
            return False, last_msg
        except Exception as e:  # noqa: BLE001
            logger.warning("[workspace-git] commit_paths 失败: %s", e)
            return False, str(e)
