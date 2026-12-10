"""钩子点契约：常量、载荷与决策类型、回合结论。

纯数据，无 IO，只依赖 stdlib。设计见设计文档 §4.1–§4.4。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class HookSemantics(str, Enum):
    """四种调度语义（§4.1）。"""

    EMIT = "emit"            # 全部调用、忽略返回、异常吞掉
    WATERFALL = "waterfall"  # 顺序调用、短路改写、可交棒
    AROUND = "around"        # 中间件链、可包装
    SERIAL = "serial"        # 顺序调用、异常传播、只用于收口决策


#: 14 个钩子点（§4.2）。名称与语义绑死，新增必须同步设计文档。
HOOK_POINTS: dict[str, HookSemantics] = {
    "turn/start": HookSemantics.WATERFALL,
    "agent/pre-step": HookSemantics.WATERFALL,
    "agent/request": HookSemantics.WATERFALL,
    "llm/pre-call": HookSemantics.WATERFALL,
    "llm/error": HookSemantics.WATERFALL,
    "llm/stream": HookSemantics.EMIT,
    "tools/pre-execute": HookSemantics.SERIAL,
    "tools/execute": HookSemantics.AROUND,
    "tools/post-execute": HookSemantics.WATERFALL,
    "tools/result": HookSemantics.EMIT,
    "step/end": HookSemantics.EMIT,
    "turn/stopping": HookSemantics.SERIAL,
    "turn/end": HookSemantics.EMIT,
    "turn/resume": HookSemantics.WATERFALL,
}


# ─── 回合结论 ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Conclude:
    """工具提议结束本回合：本步之后不再发起请求（§2.13）。"""

    reason: str


@dataclass(frozen=True)
class Await:
    """工具提议结束并等待外部输入。``kind`` ∈ ask_user / approval / agent_wait。"""

    kind: str


Conclusion = Conclude | Await | None


# ─── 内核返回类型 ────────────────────────────────────────────────────


@dataclass
class TurnOutcome:
    """一次 ``run_turn`` / ``run_resume`` 的结果（§4.4）。

    ``status`` 的取值见 ``core.exec_state.ExecStatus``；interactive 只用 ``status``，
    autonomous 用全部字段。
    """

    status: str
    summary: str = ""
    stats: dict | None = None
    usage: dict | None = None
    extra: dict = field(default_factory=dict)


@dataclass(frozen=True)
class HookOutcome:
    """waterfall 监听器的返回值。``None``（未设置值）表示交棒给下一个监听器。"""

    value: object = None

    @property
    def set(self) -> bool:
        return self.value is not None
