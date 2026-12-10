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

from core.image_pipeline import apply_image_budget as _apply_budget
from core.kernel import HookBus

# 软线：图片降级 + 用户发言压缩；硬线（100%）在 compaction 提供者处理
IMAGE_DEMOTE_RATIO = 0.80


def budget_limits(runner) -> dict[str, int]:
    """读取 ``setting.json -> images`` 的请求预算参数。"""
    cfg = getattr(getattr(runner, "config", None), "images", None)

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
    retired_ids: set[str] | None = None,
) -> list[dict]:
    """请求级图片预算：退役最旧的含图 tool_result（用户上传图保留）。"""
    limits = budget_limits(runner)
    retired = retired_ids
    if retired is None:
        retired = getattr(runner, "_retired_image_carriers", None)
        if not isinstance(retired, set):
            retired = set()
            setattr(runner, "_retired_image_carriers", retired)
    result = _apply_budget(
        messages,
        max_images=limits["max_images"],
        hard_limit=limits["hard_limit"],
        max_bytes=limits["max_bytes"],
        eviction_batch=limits["eviction_batch"],
        eviction_floor=limits["eviction_floor"],
        retired_ids=retired,
    )
    if latch:
        retired.update(result.newly_retired_ids)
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


def register(bus: HookBus) -> None:
    """本模块暂不挂钩子：降级时机由 compression 流程按顺序调用。"""
