"""上下文预算：usage 锚点计量与阈值线（唯一真源）。

纯函数模块，不依赖 runner：执行器（每轮请求前触发）与 /context（无 runner
的会话列表路径）共用同一口径。

计量口径：最后一条带有效 ``_meta.context_usage`` 的 assistant 消息的
provider 实际 total，加上其后新增消息的估算增量；图片投影变化按固定
``IMAGE_REFERENCE_SAVING_TOKENS`` / 张扣减。同 epoch 内指纹不一致（延迟工具
激活 / 网关摘工具导致 system+tools 前缀变化）时，退回最近一条「同模型 + 同端点」
锚点并按两端 overhead 差额修正，而不是整段回退到全量估算（全量估算对中文内容
常低估一半以上，会让请求越过窗口才触发压缩）。没有可用锚点时退回全量估算
（消息投影 token + overhead）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from core.compression import approx_token_count, count_messages_tokens

# ─── 阈值常数（used 口径：used >= line 触发）─────────────────────────
OUTPUT_RESERVE_MAX_TOKENS = 20_000  # 预留输出的上限
COMPACT_BUFFER_TOKENS = 13_000      # L2 触发缓冲
WARNING_BUFFER_TOKENS = 20_000      # 警告缓冲（相对 L2 线）
L1_BUFFER_TOKENS = 50_000           # L1 图片降级触发缓冲
L1_HYSTERESIS_TOKENS = 10_000       # L1 降级目标线下探量（防跨线反复触发）
BLOCKING_BUFFER_TOKENS = 3_000      # 阻断缓冲
MAX_CONSECUTIVE_COMPACT_FAILURES = 3  # L2 连续失败熔断
# 图片由内联变引用时每张扣减的固定值（保守下界）
IMAGE_REFERENCE_SAVING_TOKENS = 750
CONTEXT_USAGE_VERSION = 1


@dataclass(frozen=True)
class ContextBudget:
    used: int
    max_tokens: int
    output_reserve: int
    effective_window: int
    remaining: int
    l1_line: int
    l1_target: int
    warn_line: int
    compact_line: int
    block_line: int
    source: str = "estimate"  # "usage" | "estimate"

    @property
    def ratio(self) -> float:
        return self.used / self.max_tokens if self.max_tokens > 0 else 0.0


def compute_budget(
    used: int,
    max_tokens: int,
    max_output_tokens: int | None = None,
    *,
    source: str = "estimate",
) -> ContextBudget:
    """按窗口与输出预留计算各阈值线（小窗口按比例钳制 buffer）。"""
    used = max(0, int(used or 0))
    try:
        window = int(max_tokens or 0)
    except (TypeError, ValueError):
        window = 0
    if window <= 0:
        return ContextBudget(
            used=used, max_tokens=0, output_reserve=0, effective_window=0,
            remaining=0, l1_line=0, l1_target=0, warn_line=0,
            compact_line=0, block_line=0, source=source,
        )
    try:
        max_out = int(max_output_tokens or 0)
    except (TypeError, ValueError):
        max_out = 0
    reserve = max(0, min(max_out, OUTPUT_RESERVE_MAX_TOKENS, window // 4))
    effective = window - reserve

    warn_buffer = min(COMPACT_BUFFER_TOKENS + WARNING_BUFFER_TOKENS, int(effective * 0.25))
    l1_buffer = min(L1_BUFFER_TOKENS, int(effective * 0.30))
    compact_buffer = min(COMPACT_BUFFER_TOKENS, int(effective * 0.08))
    blocking_buffer = min(BLOCKING_BUFFER_TOKENS, int(effective * 0.02))
    l1_hysteresis = min(L1_HYSTERESIS_TOKENS, int(effective * 0.05))

    l1_line = effective - l1_buffer
    return ContextBudget(
        used=used,
        max_tokens=window,
        output_reserve=reserve,
        effective_window=effective,
        remaining=max(0, window - used),
        l1_line=l1_line,
        l1_target=l1_line - l1_hysteresis,
        warn_line=effective - warn_buffer,
        compact_line=effective - compact_buffer,
        block_line=effective - blocking_buffer,
        source=source,
    )


def _same_endpoint(usage: dict, model: str, base_url: str) -> bool:
    """松弛锚点匹配：同模型 + 同端点（前缀指纹不同也可比，只差 overhead）。"""
    if not model or not base_url:
        return False
    u_model = str(usage.get("model") or "").strip()
    u_base = str(usage.get("base_url") or "").strip().rstrip("/").lower()
    cur_base = base_url.strip().rstrip("/").lower()
    return bool(u_model) and bool(u_base) and u_model == model.strip() and u_base == cur_base


def _usage_matches(
    usage: dict,
    *,
    fingerprint: str | None,
    epoch: int,
    model: str = "",
    base_url: str = "",
    allow_relaxed: bool = False,
) -> bool:
    """usage 锚点是否可用于当前请求（epoch/总量/指纹或同端点松弛）。"""
    if int(usage.get("epoch") or 0) != int(epoch or 0):
        return False
    if int(usage.get("total") or 0) <= 0:
        return False
    if fingerprint is None or usage.get("fingerprint") == fingerprint:
        return True
    return bool(allow_relaxed and _same_endpoint(usage, model, base_url))


def match_server_usage(
    usage: dict | None,
    *,
    fingerprint: str | None,
    epoch: int,
    model: str = "",
    base_url: str = "",
    allow_relaxed: bool = False,
) -> dict | None:
    """校验 state.json.context.usage 锚点是否可用于当前请求；可用返回 usage。"""
    if not isinstance(usage, dict):
        return None
    if not _usage_matches(
        usage, fingerprint=fingerprint, epoch=epoch, model=model,
        base_url=base_url, allow_relaxed=allow_relaxed,
    ):
        return None
    return usage


def find_usage_anchor(
    messages: list[dict],
    *,
    fingerprint: str | None,
    epoch: int,
    model: str = "",
    base_url: str = "",
    allow_relaxed: bool = False,
) -> tuple[int, dict] | None:
    """旧格式兼容：从原始消息视图尾部向前找最后一条带有效 context_usage 的 assistant 消息。

    新格式（state.json.context.usage）由 ``measure_context(server_usage=...)``
    直接使用，不再写入消息行 meta。
    ``fingerprint`` 为 None 时跳过指纹校验（无 runner 的只读路径）。
    ``allow_relaxed`` 时，指纹不一致但「同模型 + 同端点」的锚点也可用（取最新
    的可用锚点；前缀变化由调用方按 overhead 差额修正）。
    """
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        meta = msg.get("_meta")
        if not isinstance(meta, dict):
            continue
        usage = meta.get("context_usage")
        if not isinstance(usage, dict):
            continue
        if _usage_matches(
            usage, fingerprint=fingerprint, epoch=epoch, model=model,
            base_url=base_url, allow_relaxed=allow_relaxed,
        ):
            return idx, usage
    return None


def _last_assistant_index(messages: list[dict]) -> int | None:
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            return idx
    return None


def _message_index_by_id(messages: list[dict] | None, message_id: str) -> int | None:
    if not message_id or not messages:
        return None
    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        meta = msg.get("_meta")
        if isinstance(meta, dict) and str(meta.get("id") or "") == message_id:
            return idx
    return None


def image_reference_saving(
    inline_images: Any,
    *,
    demoted_paths: set[str] | None = None,
    image_mode: str = "full",
    current_turn_id: str = "",
    force_reference: bool = False,
    inline_keys: set[str] | None = None,
) -> int:
    """锚点请求里曾内联的图片，当前已变引用的张数 × 固定扣减。

    ``inline_keys`` 给出当前请求投影后仍内联的图片 key 集合时，以集合差集为准
    （覆盖降级、回合滚动、请求级图片预算退役等全部变化原因）；未提供时退回按
    demoted/回合/force_reference 规则判断。
    """
    if not isinstance(inline_images, list) or not inline_images:
        return 0
    demoted = demoted_paths or set()
    saved = 0
    for entry in inline_images:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key") or "")
        if not key:
            continue
        if inline_keys is not None:
            referenced = key not in inline_keys
        else:
            referenced = force_reference or key in demoted
            if (
                image_mode == "current_turn"
                and current_turn_id
                and str(entry.get("turn_id") or "") != current_turn_id
            ):
                referenced = True
        if referenced:
            saved += IMAGE_REFERENCE_SAVING_TOKENS
    return saved


def measure_context(
    messages: list[dict],
    *,
    raw_messages: list[dict] | None = None,
    server_usage: dict | None = None,
    fingerprint: str | None,
    epoch: int,
    overhead: int = 0,
    demoted_paths: set[str] | None = None,
    image_mode: str = "full",
    current_turn_id: str = "",
    force_reference: bool = False,
    inline_keys: set[str] | None = None,
    count: Callable[[list[dict]], int] | None = None,
    model: str = "",
    base_url: str = "",
) -> tuple[int, str]:
    """返回 (used, source)。

    新格式优先用 ``server_usage``（state.json.context.usage 最新锚点）：锚点
    total 已含上一请求的 prompt+output，delta 取投影消息中最后一条 assistant
    之后的新消息；锚点不可定位/失效时退回全量估算。
    旧格式（无 server_usage）兼容从 ``raw_messages`` 消息 meta 的
    ``context_usage`` 定位锚点（delta 同样取其后投影切片）。

    同 epoch 内找不到指纹一致的锚点时，若给了 ``model`` / ``base_url``，退回
    同端点的松弛锚点：按「锚点 total - 锚点 overhead + 当前 overhead」修正前缀
    变化（需锚点记录了 ``overhead_tokens``）。"""
    counter = count or count_messages_tokens
    anchor: tuple[int, dict] | None = None
    matched = match_server_usage(
        server_usage,
        fingerprint=fingerprint,
        epoch=epoch,
        model=model,
        base_url=base_url,
        allow_relaxed=True,
    )
    if matched is not None:
        anchor_id = str(matched.get("anchor_message_id") or "")
        if anchor_id:
            # 新格式：按消息 id 精确定位锚点（投影消息已剥 _meta，需查 raw_messages）。
            idx = _message_index_by_id(raw_messages, anchor_id)
            if idx is None:
                idx = _message_index_by_id(messages, anchor_id)
            if idx is not None and len(messages) > idx:
                anchor = (idx, matched)
        else:
            idx = _last_assistant_index(messages)
            if idx is not None:
                anchor = (idx, matched)
    if anchor is None:
        anchor = find_usage_anchor(
            raw_messages if raw_messages is not None else messages,
            fingerprint=fingerprint,
            epoch=epoch,
            model=model,
            base_url=base_url,
            allow_relaxed=True,
        )
    if anchor is not None:
        idx, usage = anchor
        if len(messages) > idx:
            delta = counter(messages[idx + 1:])
            saving = image_reference_saving(
                usage.get("inline_images"),
                demoted_paths=demoted_paths,
                image_mode=image_mode,
                current_turn_id=current_turn_id,
                force_reference=force_reference,
                inline_keys=inline_keys,
            )
            total = int(usage.get("total") or 0)
            exact = fingerprint is None or usage.get("fingerprint") == fingerprint
            if not exact:
                anchor_overhead = int(usage.get("overhead_tokens") or 0)
                if anchor_overhead > 0 and overhead:
                    total = total - anchor_overhead + int(overhead)
            return max(0, total + delta - saving), "usage"
    return counter(messages) + int(overhead or 0), "estimate"


def approx_messages_tokens(messages: list | None) -> int:
    """消息列表的粗略文本 token（用于尚未入历史的附件/附带消息）。"""
    total = 0
    for msg in messages or []:
        content = msg.get("content", "") if isinstance(msg, dict) else msg
        if isinstance(content, str):
            total += approx_token_count(content)
        elif isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    total += approx_token_count(str(block.get("text") or ""))
    return total
