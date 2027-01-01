"""图片预算与降级：请求级退役、软线批量降级、degrade 的记账。

原实现散在 ``TurnExecutor`` 的 ``_image_budget_limits`` / ``_apply_image_budget`` /
``_append_budget_notice`` / ``_demote_oldest_images`` 里。

**拆分边界**（P2 第 2 步，与 persistence / llm_retry 同一标准）：

- 搬出：配置读取、预算应用与提示拼接、按软线批量降级（纯逻辑 + 集合记账）。
- 留在 executor：``_project_resolved_messages`` / ``_demote_current_turn_images`` /
  ``_demote_oldest_images`` 这类「边降边量、量一次重算一次」的循环——它们读
  ``_estimate_request_body_size`` 和 ``build_projected_messages``，属度量控制流。
  把 executor 传进提供者会形成反向依赖，比留在原地更糟。

``_mark_old_images_invalid`` / ``_mark_all_images_invalid`` 也保留在 executor：
它们直接原地改写 ``runner.messages`` 块列表并依赖 ``_estimate_request_body_size``，
是「改消息体」而非「算预算」，归入工具结果与上下文处理更自然。
"""

from __future__ import annotations

from core.kernel.turn_context import as_turn_context
from core.media.image_pipeline import apply_image_budget as _apply_budget


def budget_limits(runner) -> dict[str, int]:
    """读取 ``setting.json -> images`` 的请求预算参数。"""
    runner = as_turn_context(runner)
    cfg = getattr(runner.config, "images", None)

    def _int(name: str, default: int) -> int:
        try:
            return max(0, int(getattr(cfg, name, default)))
        except (TypeError, ValueError):
            return default

    return {
        "max_images": _int("max_images_per_request", 100) or 100,
        "hard_limit": _int("outbound_image_hard_limit", 100) or 100,
        "max_bytes": _int("max_request_image_bytes", 20 * 1024 * 1024),
        "eviction_batch": _int("eviction_batch", 4) or 4,
        "eviction_floor": _int("eviction_floor", 3),
    }


def apply_budget(
    runner,
    messages: list[dict],
    *,
    latch: bool,
    demoted_ids: set[str] | None = None,
    retired_ids: set[str] | None = None,
) -> list[dict]:
    """请求级图片预算：退役最旧的图片载体并推进统一水位。

    所有载体（含图 tool_result 整组；旧顶层图片块按块）按同一序列从旧到新
    参与数量/字节预算；不再有 reserved 例外与独立 ``retired_image_carriers``
    latch。``latch=True`` 时把本次新退役的最后一个载体写为水位
    ``state.json.context.pruned_images.demoted_until`` 并追加预算提示。
    """
    runner = as_turn_context(runner)
    limits = budget_limits(runner)
    demoted = set(demoted_ids or ())
    if not demoted and retired_ids:
        demoted = set(retired_ids)
    if demoted_ids is None and retired_ids is None:
        from core.media.image_budget import demoted_carrier_ids

        demoted = demoted_carrier_ids(runner, messages)
    result = _apply_budget(
        messages,
        max_images=limits["max_images"],
        hard_limit=limits["hard_limit"],
        max_bytes=limits["max_bytes"],
        eviction_batch=limits["eviction_batch"],
        eviction_floor=limits["eviction_floor"],
        demoted_ids=demoted,
    )
    if latch and result.newly_retired_ids:
        from core.media.image_budget import set_image_watermark

        set_image_watermark(runner, result.newly_retired_ids[-1])
        if result.removed_images:
            append_budget_notice(messages, result)
    return messages


def append_budget_notice(messages: list[dict], result) -> None:
    """把本次退役的提示追加到最后一条 user 消息（请求副本，不落盘）。"""
    paths = result.removed_paths[:3]
    shown = ", ".join(f'"{p}"' for p in paths)
    more = (
        f" (+{len(result.removed_paths) - len(paths)} more)"
        if len(result.removed_paths) > len(paths) else ""
    )
    detail = f": {shown}{more}" if shown else ""
    notice = (
        f"[image budget] {result.removed_images} earlier image(s) were removed "
        f"from this request to stay within provider limits{detail}. "
        'Use read("<path>") to view one again.'
    )
    for msg in reversed(messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            content.append({"type": "text", "text": notice})
        elif isinstance(content, str):
            msg["content"] = [
                {"type": "text", "text": content},
                {"type": "text", "text": notice},
            ]
        return

