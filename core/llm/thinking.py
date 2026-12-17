"""思考档位：统一档位模型 + 按模型可用集就近收窄。

应用层只认一套档位（``off/minimal/low/medium/high/xhigh/max``），模型差异收敛到
``ModelSpec.thinking_levels``；各协议适配器负责把档位翻译成自己的线上字段。

设计参照 pi 的 thinking level 体系：``getSupportedThinkingLevels`` 按模型声明算出
可用档，``clampThinkingLevel`` 把越界档位就近收窄而不是报错。
"""

from __future__ import annotations

from typing import Any

# 档位由低到高；顺序即收窄时的查找顺序
THINKING_LEVELS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

# 各协议缺省可用档位；xhigh/max 一律需模型显式声明
DEFAULT_LEVELS_BY_PROTOCOL: dict[str, tuple[str, ...]] = {
    "anthropic": ("off", "low", "medium", "high"),
    "openai": ("off", "minimal", "low", "medium", "high"),
    "openai-responses": ("off", "low", "medium", "high"),
}

DEFAULT_LEVEL = "medium"

# 连接探测 / 标题生成这类极小 max_tokens 的请求不携带思考参数（显式 off 除外）：
# 思考与正文共享输出预算，留给思考就写不出正文。
PROBE_MAX_TOKENS = 64


def is_probe_request(max_tokens: Any) -> bool:
    """是否为探测级请求（max_tokens 极小，不值得开思考）。"""
    return isinstance(max_tokens, int) and 0 < max_tokens <= PROBE_MAX_TOKENS


def is_valid_level(level: str) -> bool:
    """是否为合法档位名。"""
    return level in THINKING_LEVELS


def supported_levels(model: Any) -> list[str]:
    """模型可用的档位列表。

    优先用模型显式声明的 ``thinking_levels``；未声明时按协议缺省集。
    ``model_type == "chat"``（非推理模型）恒为 ``["off"]``。
    """
    if getattr(model, "model_type", "reasoning") == "chat":
        return ["off"]
    declared = getattr(model, "thinking_levels", None)
    if declared:
        # 过滤未知值并按档位顺序排序，避免配置笔误导致下拉顺序混乱
        levels = [lv for lv in THINKING_LEVELS if lv in set(declared)]
        if levels:
            return levels
    protocol = (getattr(model, "protocol", "") or "anthropic").lower()
    return list(DEFAULT_LEVELS_BY_PROTOCOL.get(protocol, DEFAULT_LEVELS_BY_PROTOCOL["anthropic"]))


def resolve_level(model: Any, requested: str | None) -> str:
    """把请求档位解析为模型实际可用的档位（就近收窄）。

    规则（与 pi 的 clampThinkingLevel 一致）：
    1. 请求档在可用集内 → 原样返回；
    2. 否则按档位顺序**向上**找最近的可用档；
    3. 再否则**向下**找最近的可用档；
    4. 都不匹配 → 取可用集第一个。

    空值 / 未知档位按缺省 ``medium`` 处理后再收窄。
    """
    levels = supported_levels(model)
    if not levels:
        return "off"
    wanted = requested if is_valid_level(requested or "") else DEFAULT_LEVEL
    if wanted in levels:
        return wanted

    start = THINKING_LEVELS.index(wanted)
    for level in THINKING_LEVELS[start + 1:]:
        if level in levels:
            return level
    for level in reversed(THINKING_LEVELS[:start]):
        if level in levels:
            return level
    return levels[0]


def thinking_disabled(model: Any, requested: str | None) -> bool:
    """思考是否应视为关闭（chat 模型或解析结果为 off）。"""
    return resolve_level(model, requested) == "off"
