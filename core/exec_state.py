"""执行生命周期的状态词表。

一次执行（exec）在落盘的 ``index.json`` / 会话 metadata 里有两个维度：

- ``status``：生命周期。执行期恒为 ``running``，结束写入唯一终态。
- ``phase``：当前阶段，**仅供展示**，绝不写进 ``status``。

设计见 ``workspaces/default/docs/design/kernel-hooks-design.md`` §十二。
两个枚举都继承 ``str``，JSON 序列化后仍是普通字符串，前端无需改动。
"""

from __future__ import annotations

from enum import Enum


class ExecStatus(str, Enum):
    """落盘 ``status`` 的唯一词表。

    ``wrapup``：子代理迭代额度耗尽后的收尾交付，是一个独立终态而非 ``timeout``
    的变体——前端卡片已按「已收尾」单独展示。
    """

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    ERROR = "error"
    STOPPED = "stopped"
    TIMEOUT = "timeout"
    WRAPUP = "wrapup"


class ExecPhase(str, Enum):
    """落盘 ``phase`` 的唯一词表，仅供展示。

    阶段只描述「执行到了哪一步」。停机原因不在这里——需要区分的场景记在
    ``exit_reason``（例如 ``timeout`` 与 ``wrapup`` 都收在 ``status`` 里）。
    """

    RUNNING = "running"
    CHECK = "check"
    FINALIZING = "finalizing"
    DONE = "done"


#: 终态集合。``running`` 不在此列。
TERMINAL: frozenset[ExecStatus] = frozenset({
    ExecStatus.COMPLETED,
    ExecStatus.FAILED,
    ExecStatus.ERROR,
    ExecStatus.STOPPED,
    ExecStatus.TIMEOUT,
    ExecStatus.WRAPUP,
})


def is_terminal(status: ExecStatus | str) -> bool:
    """``status`` 是否是终态。

    接受字符串，便于只在部分调用点完成类型收紧的过渡期使用；未知字符串按非终态处理
    （执行中未知值更安全的解读是「还在跑」，避免误判结束）。
    """
    return status in TERMINAL
