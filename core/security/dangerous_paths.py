"""危险路径清单：工作区内也不让 agent 直接改写的敏感文件/目录。

这些路径一旦被改写，等于给 agent 自己扩权、或埋下下次执行时生效的代码：

- VCS 元数据与钩子（``.git/``、``.gitconfig``、``.gitmodules``）——钩子/助手可执行任意命令；
- shell 启动脚本（``.bashrc`` / ``.zshrc`` / ``.profile`` 等）；
- 目录即执行的配置（``.envrc``、``.vscode/``、``.idea/``）；
- cili 自身的工作区数据（``.cili/`` 下审批规则、技能、会话）——改审批规则就是自我提权。

判定放在 ``PermissionResolver.path_verdict`` 里，与 write/edit 工具、shell 重定向
目标、python 写入共用一处口径；**只判写/删**（读侧不拦，清单保护的是「改写」）。

命中是 ask 而非 deny：用户看到卡片后可以批准，批准按 ``decision_id`` 复用。
allow 规则与「安全区」都不能短路它——判定器可自动落盘 allow 规则，若能短路，
一次自动落盘就等于自批。``.cili/tmp``、``.cili/cache``、``.cili/workflows``、``.cili/web-tasks``
是工具内部暂存区、工作流定义（后者由 workflow 守卫单独拒绝）与网页任务脚本
（由 web_task 的 create/register 校验），不在此列。
"""

from __future__ import annotations

# 文件名（大小写不敏感）命中即保护。
DANGEROUS_FILES = frozenset({
    ".gitconfig", ".gitmodules",
    ".bashrc", ".bash_profile", ".bash_login", ".profile",
    ".zshrc", ".zprofile", ".zshenv", ".cshrc", ".tcshrc",
    ".envrc",  # direnv：进入目录即执行
})

# 目录名（大小写不敏感）命中即保护，含其全部子路径。
DANGEROUS_DIRS = frozenset({".git", ".vscode", ".idea"})

# ``.cili/`` 下不保护的子目录。
_CILI_EXEMPT = frozenset({"tmp", "cache", "workflows", "web-tasks"})


def dangerous_path_reason(resolved: str | None) -> str | None:
    """返回危险原因（中文，供审批卡展示）；不命中返回 None。

    入参应为解析后的绝对路径；按路径段判定，不 stat 文件系统。
    """
    if not resolved:
        return None
    parts = [p for p in str(resolved).replace("\\", "/").split("/") if p]
    lowered = [p.lower() for p in parts]

    for idx, name in enumerate(lowered):
        if name == ".cili":
            # 只看紧邻的子段：.cili/<子目录>；.cili 下直接放的配置文件（如
            # approval_rules.json）没有子目录，下一段就是文件名，同样保护。
            # 豁免目录只跳过这一段，继续扫描后面的嵌套敏感路径（如
            # .cili/tmp/x/.git/config 不能因为前缀是 .cili/tmp 就放行）。
            nxt = lowered[idx + 1] if idx + 1 < len(lowered) else ""
            if nxt in _CILI_EXEMPT:
                continue
            return "cili 工作区数据（审批规则/技能/会话）"
        if name in DANGEROUS_DIRS:
            return f"版本库/IDE 配置目录 {parts[idx]}"
        if name in DANGEROUS_FILES:
            return f"启动脚本或版本库配置 {parts[idx]}"

    return None
