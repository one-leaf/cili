"""钩子点契约：钩子点名与调度语义。

纯数据，无 IO，只依赖 stdlib。设计见设计文档 §4.1–§4.2。

回合结论（``Conclude`` / ``Await``）定义在 ``core.tools.result``——它是工具
与循环共享的载体，不依赖内核；内核只认识钩子点，不解释结论。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class HookSemantics(str, Enum):
    """四种调度语义（§4.1）。"""

    EMIT = "emit"            # 全部调用、忽略返回、异常吞掉
    WATERFALL = "waterfall"  # 顺序调用、短路改写、可交棒
    AROUND = "around"        # 中间件链、可包装
    SERIAL = "serial"        # 顺序调用、异常传播、只用于收口决策


@dataclass
class TurnStop:
    """``turn/stopping`` 的数据通道：监听器可追加 ``steer`` 让回合继续。

    ``conclusions`` 是本批工具结论（只读快照）；``steer`` 是待注入的消息
    文本列表——loop 分发后若 ``steer`` 非空，就把它作为 user 消息写入并继续
    循环（多跑一轮），否则按原语义关闭回合。
    """

    conclusions: list = field(default_factory=list)
    steer: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Enter:
    """``agent/pre-step`` 放行并追加消息：监听器可在此注入本轮额外上下文。

    ``messages`` 写入后立即成为本轮上下文的一部分；空列表等价于放行。
    """

    messages: tuple = ()


@dataclass(frozen=True)
class PredicateReject:
    """``agent/pre-step`` 否决：本步不请求模型，按关闭出口收口。"""

    reason: str


@dataclass(frozen=True)
class Continue:
    """``turn/resume`` 放行（默认）：恢复回合照常进行。"""


@dataclass(frozen=True)
class Abort:
    """``turn/resume`` 否决：监听器决定不恢复，调用方直接返回、不发 LLM。"""

    reason: str


@dataclass(frozen=True)
class Reject:
    """``turn/start`` 的准入否决：回合不成立，调用方直接返回、零副作用。"""

    reason: str


@dataclass
class RequestSpec:
    """``llm/pre-call`` 的请求规格：监听器可改请求，不改调用流程。

    构造点在 ``TurnExecutor.run_round`` 中、**压缩之后**——监听器看到的是真正
    要发出的请求。``None`` 字段表示「按默认推导」：``system`` 用本轮 system
    prompt，``messages`` 由对话管线现算，``max_tokens`` 用客户端默认值。
    监听器返回非 ``None`` 的 ``RequestSpec`` 即生效。
    """

    system: str | list[str] | None = None
    messages: Any = None
    max_tokens: int | None = None


#: ``agent/pre-step`` 的固定监听顺序（小者先）。顺序敏感，注册期按此排序。
PRE_STEP_LOOP_GUARD = 10       # 循环重复检测：先于一切注入
PRE_STEP_BUDGET = 20           # 额度预警
PRE_STEP_NOTIFICATIONS = 30    # 跨会话后台通知
PRE_STEP_USER_QUEUE = 40       # 排队用户消息投递
PRE_STEP_DEFAULT = 50


#: 已接线的钩子点：这些点在运行期真的有分发调用。
WIRED_HOOK_POINTS: dict[str, HookSemantics] = {
    "turn/start": HookSemantics.WATERFALL,
    "agent/pre-step": HookSemantics.WATERFALL,
    "llm/pre-call": HookSemantics.WATERFALL,
    "step/end": HookSemantics.EMIT,
    "turn/stopping": HookSemantics.SERIAL,
    "turn/end": HookSemantics.EMIT,
    "turn/resume": HookSemantics.WATERFALL,
    "session/start": HookSemantics.EMIT,
    "session/end": HookSemantics.EMIT,
    "subagent/start": HookSemantics.EMIT,
    "subagent/end": HookSemantics.EMIT,
}

#: 预留钩子点：契约已定、语义已写进设计文档，但当前没有分发点。
#: 声明而非删除，是因为它们对应设计文档 §4.2 的明确位置；接上时只需在
#: 对应位置加一次分发调用，语义表格不用重写。注册到这些点的监听器当下不会触发。
RESERVED_HOOK_POINTS: dict[str, HookSemantics] = {
    "agent/request": HookSemantics.WATERFALL,
    "llm/error": HookSemantics.WATERFALL,
    "llm/stream": HookSemantics.EMIT,
    "tools/pre-execute": HookSemantics.SERIAL,
    "tools/execute": HookSemantics.AROUND,
    "tools/post-execute": HookSemantics.WATERFALL,
    "tools/result": HookSemantics.EMIT,
}

#: 18 个钩子点全集（§4.2 + §十三 生命周期 4 点）。名称与语义绑死，新增必须同步设计文档。
HOOK_POINTS: dict[str, HookSemantics] = {**WIRED_HOOK_POINTS, **RESERVED_HOOK_POINTS}
