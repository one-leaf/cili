"""钩子点契约：钩子点名与调度语义。

纯数据，无 IO，只依赖 stdlib。设计见设计文档 §4.1–§4.2。

回合结论（``Conclude`` / ``Await``）定义在 ``core.tools.result``——它是工具
与循环共享的载体，不依赖内核；内核只认识钩子点，不解释结论。
"""

from __future__ import annotations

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
