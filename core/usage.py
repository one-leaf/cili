"""用量统计的纯 dict 累加工具。

单一职责：把一份 usage 快照并入另一份（计数器 + per-model 分桶 + 来源分桶）。
速度滚动平均（prefill_speed / generation_speed 及权重）与本次累加无关，
不参与合并 —— 子执行的速度不能代表父级调用速度。

使用方：
- ``ConversationStore.merge_usage``：子代理用量并回父 runner（epoch 续任播种）
- ``core.session.session.usage_total_for_session_dir``：会话级用量聚合（读取时）
"""

from __future__ import annotations

from typing import Any

COUNTER_KEYS = (
    "input_tokens",
    "output_tokens",
    "api_calls",
    "cache_read_tokens",
    "cache_creation_tokens",
)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _cache_write(usage: dict[str, Any]) -> int:
    """缓存写入 token：UsageData.to_dict() 用 cache_write_tokens，会话统计字典用
    cache_creation_tokens；两种口径都认，避免日志漏计写入。"""
    return _int(usage.get("cache_creation_tokens")) or _int(usage.get("cache_write_tokens"))


def cache_hit_ratio(usage: dict[str, Any], protocol: str) -> float:
    """缓存比 = 缓存读取 / 全部输入 token。

    - Anthropic 协议：input_tokens 不含缓存，分母 = input + cache_read + cache_creation；
    - OpenAI 协议（含 Chat Completions / Responses）：input_tokens 含缓存命中，
      分母 = input_tokens；
    - 未知协议按 Anthropic 语义兜底；分母为 0 时返回 0。
    """
    read = _int(usage.get("cache_read_tokens"))
    inp = _int(usage.get("input_tokens"))
    if protocol in ("openai", "openai-compatible", "openai-responses"):
        total = inp
    else:
        total = inp + read + _cache_write(usage)
    return round(read / total, 4) if total > 0 else 0.0


def format_usage_summary(usage: dict[str, Any], protocol: str) -> str:
    """一行日志用的用量摘要：``in=完整输入 cache=命中(命中率) cw=写入 out=输出``。

    三处调用（主回合 / suggest / 标题）共用，保证日志口径一致：
    ``in`` 是协议感知的完整输入（缓存不重复计），命中率与 :func:`cache_hit_ratio` 同分母。
    """
    counters = {key: _int(usage.get(key)) for key in COUNTER_KEYS}
    write = _cache_write(usage)
    read = counters["cache_read_tokens"]
    inp = counters["input_tokens"]
    if protocol in ("openai", "openai-compatible", "openai-responses"):
        total = inp
    else:
        total = inp + read + write
    hit = cache_hit_ratio(usage, protocol)
    return (
        f"in={total:,} cache={read:,}({hit:.0%}) cw={write:,} "
        f"out={counters['output_tokens']:,}"
    )


def add_usage(target: dict[str, Any], extra: dict[str, Any] | None) -> dict[str, Any]:
    """把 ``extra`` 并入 ``target``（原地），返回 target。"""
    if not isinstance(extra, dict):
        return target
    for key in COUNTER_KEYS:
        target[key] = _int(target.get(key)) + _int(extra.get(key))
    models = extra.get("models")
    if isinstance(models, dict):
        target_models = target.setdefault("models", {})
        for name, bucket in models.items():
            if not isinstance(bucket, dict):
                continue
            entry = target_models.setdefault(str(name), {key: 0 for key in COUNTER_KEYS})
            for key in COUNTER_KEYS:
                entry[key] = _int(entry.get(key)) + _int(bucket.get(key))
    # 来源分桶（main / compact / subagent）：两级累加，口径与总数一致
    kinds = extra.get("kinds")
    if isinstance(kinds, dict):
        target_kinds = target.setdefault("kinds", {})
        for kind, bucket in kinds.items():
            if not isinstance(bucket, dict):
                continue
            entry = target_kinds.setdefault(str(kind), {key: 0 for key in COUNTER_KEYS})
            for key in COUNTER_KEYS:
                entry[key] = _int(entry.get(key)) + _int(bucket.get(key))
    return target
