"""升级包文件树操作：内容感知复制、残余清理、回滚恢复。

供 updater（升级/回滚）与测试共用；不含网络与版本检查逻辑。
"""

from __future__ import annotations

import logging
import os
import shutil

logger = logging.getLogger(__name__)

# 版本控制目录：任意层级都不备份/覆盖（.cili/memory/.git 等嵌套仓库同属此列）。
# 与 exclude_dirs（data/workspace/workspaces 等用户数据目录，只在顶层生效）区分开：
# 数据目录名可能撞上代码包内的同名子包（如 core/ws 改名前的 core/workspace/），
# 不能按名字逐层匹配。
_VCS_DIRS = {".git"}


def _files_equal(a: str, b: str) -> bool:
    """两文件内容是否完全一致（先比大小，再逐块比对；读取失败视为不同）。"""
    try:
        if os.path.getsize(a) != os.path.getsize(b):
            return False
        with open(a, "rb") as fa, open(b, "rb") as fb:
            while True:
                ca = fa.read(1024 * 1024)
                cb = fb.read(1024 * 1024)
                if ca != cb:
                    return False
                if not ca:
                    return True
    except OSError:
        return False


def _copy_tree(src: str, dst: str, exclude_dirs: set[str],
               changes: dict | None = None, root: str | None = None,
               top_level: bool = True) -> None:
    """递归复制文件树，跳过 exclude_dirs 中的顶层目录。

    exclude_dirs 是用户数据目录名（data / workspace / workspaces / .git），
    只在根目录那一层生效；若按名字在任意层级匹配，代码包内同名子目录
    （core/workspace 因此曾整体跳过而不覆盖，后改名 core/ws）会被误跳过。

    内容未变的文件跳过写入（scripts/upgrade.ps1 用同样的规则，避免两套升级
    路径对同一份代码反复改写），避免改写未变更文件的 mtime，也减少对运行中
    文件的无谓写入。

    版本控制目录（_VCS_DIRS）在任意层级跳过。

    changes 传入 {"added": [], "updated": []} 时收集实际写入的文件（相对 root
    的路径，root 缺省取首次调用的 dst）；None 时不收集（备份/回滚路径）。
    """
    if root is None:
        root = dst
    for item in os.listdir(src):
        s = os.path.join(src, item)
        d = os.path.join(dst, item)
        if item in _VCS_DIRS or (top_level and item in exclude_dirs):
            continue
        if os.path.isdir(s):
            os.makedirs(d, exist_ok=True)
            _copy_tree(s, d, exclude_dirs, changes, root, top_level=False)
        elif os.path.exists(d) and _files_equal(s, d):
            continue
        else:
            if changes is not None:
                key = "updated" if os.path.exists(d) else "added"
                changes[key].append(os.path.relpath(d, root).replace("\\", "/"))
            shutil.copy2(s, d)


def _missing_files(src: str, dst: str, exclude_dirs: set[str]) -> list[str]:
    """src 中存在、dst 中缺失的文件（相对 src 的路径，至多 20 条）。

    升级覆盖后的完整性校验：任何包内文件没落到目标目录都说明覆盖不完整
    （旧版曾因排除名单按名字逐层匹配而漏掉整个包），应当回滚。
    exclude_dirs 与 _copy_tree 一致，只跳过顶层目录。
    """
    missing: list[str] = []
    for root, dirs, files in os.walk(src):
        at_top = os.path.abspath(root) == os.path.abspath(src)
        dirs[:] = [d for d in dirs if d not in _VCS_DIRS and not (at_top and d in exclude_dirs)]
        rel_root = os.path.relpath(root, src)
        for name in files:
            rel = os.path.normpath(os.path.join(rel_root, name))
            if not os.path.exists(os.path.join(dst, rel)):
                missing.append(rel.replace("\\", "/"))
                if len(missing) >= 20:
                    return missing
    return missing


def _prune_dir(dst_dir: str, src_dir: str, removed: list | None = None,
               root: str | None = None) -> None:
    """递归删除 dst_dir 中 src_dir 不存在的内容（共享代码目录内部的清理）。

    版本控制目录（_VCS_DIRS）保留：新代码包不含 .git，但磁盘上的嵌套仓库
    是本地数据，不能当成残余。

    removed 传入列表时收集被删除的条目（相对 root 的路径，root 缺省取首次
    调用的 dst_dir）；None 时不收集。
    """
    if root is None:
        root = dst_dir
    for item in os.listdir(dst_dir):
        s = os.path.join(dst_dir, item)
        if item in _VCS_DIRS:
            continue
        if not os.path.exists(os.path.join(src_dir, item)):
            if os.path.isdir(s) and not os.path.islink(s):
                shutil.rmtree(s)
            else:
                os.remove(s)
            if removed is not None:
                removed.append(os.path.relpath(s, root).replace("\\", "/"))
        elif os.path.isdir(s) and not os.path.islink(s):
            _prune_dir(s, os.path.join(src_dir, item), removed, root)


def _prune_stale_files(dst: str, src: str, exclude_dirs: set[str],
                       removed: list | None = None) -> None:
    """删除升级前存在、但新版本代码包已移除的残余文件/目录。

    覆盖语义只处理"新增/覆盖"，不处理"删除"，导致旧版曾发布、新版已移除的
    文件（以及 __pycache__ 等生成物）成为残余；本函数补齐删除语义。

    仅清理新版本仍保留的代码目录内部（如 core/cron.d/ 下被移除的配置）；
    顶层本地目录（.claude/、reference/、.pytest_cache/、__pycache__/ 等不在
    代码包中的目录）与本地顶层文件整体保留，避免误删用户本地资源。
    exclude_dirs 与 _copy_tree 一致，只作用于顶层目录。

    removed 传入列表时收集被删除文件的相对路径（相对 dst）。
    """
    top_src_dirs = set()
    if os.path.isdir(src):
        for name in os.listdir(src):
            if os.path.isdir(os.path.join(src, name)):
                top_src_dirs.add(name)
    for item in os.listdir(dst):
        if item in exclude_dirs:
            continue
        abs_item = os.path.join(dst, item)
        if os.path.isdir(abs_item) and not os.path.islink(abs_item):
            # 本地目录（新代码包中不存在）整体保留，不进入清理
            if item not in top_src_dirs:
                continue
            _prune_dir(abs_item, os.path.join(src, item), removed, dst)
        # 顶层文件：新版本仍在的文件已由覆盖阶段处理；本地独有文件一律保留
