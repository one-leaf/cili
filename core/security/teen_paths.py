"""受保护路径判定：青少年模式下系统数据与会话数据的写/删硬拒绝。

受保护清单集中在此（便于扩充）：
- ``data/cili/**``   —— 系统数据：setting.json、workspaces.json、teen_mode.json、
                        cron.d、工具状态等。agent 改这些等于改配置/关模式
- ``data/.cili/**``  —— system 工作区数据目录
- 各工作区 ``{directory}/.cili/**`` —— 会话、记忆、审批规则、执行日志
                        （``tmp/`` 子目录除外：临时文件不持久化；
                        ``web-tasks/`` 除外：网页任务脚本，由 web_task 自己的青少年门控制）

判定是**硬 deny**：属于模式语义本身，解锁窗口也不放行（对照：越界写/删
只是降级，解锁后可走正常审批）。模式关闭时一律返回 None（零行为差异）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from core import paths
from core.fs_utils import is_path_within, path_key
from core.ws.workspaces import load_workspaces_index, workspaces_root

logger = logging.getLogger(__name__)


def _norm(path: str | Path) -> str:
    return path_key(str(path))


def protected_roots() -> list[str]:
    """当前受保护根目录清单（含全部工作区的 .cili 数据目录）。"""
    roots = [_norm(paths.data_dir()), _norm(paths.system_data_dir()),
             _norm(workspaces_root() / "default" / ".cili")]
    seen = set(roots)
    try:
        entries = load_workspaces_index()
    except Exception:  # noqa: BLE001 —— 索引读不出时按静态根判定
        entries = []
    for entry in entries:
        directory = entry.get("directory")
        if not directory:
            continue
        root = _norm(Path(directory) / ".cili")
        if root not in seen:
            seen.add(root)
            roots.append(root)
    return roots


def teen_path_verdict(resolved: str | None, op: str) -> str | None:
    """受保护路径判定：resolved 落在受保护清单 → ``"deny"``；否则 None。

    模式关闭（或 resolved 无法解析）一律 None，由调用方走原有判定。
    op（write/delete）当前不做区分——两类操作同样硬禁。
    """
    if not resolved:
        return None
    from core.teen.teen_mode import get_teen_mode

    if not get_teen_mode().is_enabled():
        return None
    target = _norm(resolved)
    # 最长根优先：宽根（如 workspace/default/.cili）的 tmp 例外不能抢先
    # 放行嵌在它 tmp/ 里的更具体工作区数据目录（后者的 .cili 根更长）。
    for root in sorted(protected_roots(), key=len, reverse=True):
        if is_path_within(target, root):
            # tmp/：临时文件不持久化，放行
            # web-tasks/：网页任务脚本（web_task 工具在青少年解锁窗口内需要 edit
            #   script.py；任务创建/执行本身仍由 web_task 的 teen_web_task 门控制）
            for exempt in ("tmp", "web-tasks"):
                if is_path_within(target, _norm(os.path.join(root, exempt))):
                    return None
            return "deny"
    return None
