"""排队用户消息投递：在安全边界把排队批次合并成一条 user 消息。

原实现是 ``BaseSessionRunner._drain_queued_user_messages``。

**保留返回值语义**：两个调用点对它「投递了几条」的反应不同——
- 迭代顶部（``agent/pre-step``）：投了就投了，不看结果；
- 自然结束出口：投了就要 ``continue`` 继续循环。

所以这里导出 ``drain(runner) -> int``，由 loop 决定控制流。
hooks 只能表达「做还是不做」，表达不了「做完了要不要继续」。
"""

from __future__ import annotations

import logging

from core.kernel import HookBus
from core.session import generate_short_id, session_key

logger = logging.getLogger(__name__)


def drain(runner) -> int:
    """在安全边界合并投递当前排队批次；返回投递条数（0 = 队列为空/暂停）。

    只允许 interactive（master）回合调用：autonomous（worker/lite）没有
    用户入口，不消费用户队列。投递后消息立即 flush 进 jsonl，下一轮压缩
    与 LLM 调用可见；``_meta.queued_ids`` 供审计与前端整批清空队列条。
    """
    if getattr(runner, "_mode", "") != "interactive":
        return 0
    session_id = getattr(runner, "current_session_id", "") or getattr(runner, "_session_id", "")
    if not session_id:
        return 0

    key = session_key(runner.workspace_uuid, session_id)
    from core.turn_queue import merge_queued_turns, turn_queue

    items = turn_queue.drain_batch(key)
    if not items:
        return 0

    user_input, meta, extra_messages = merge_queued_turns(items)
    # 排队批次是新的用户输入：开启新回合，旧回合图片转引用。
    runner.current_turn_id = generate_short_id()
    runner._reset_usage_anchor()
    runner._pending_compact_notified = False
    runner._force_compact_failed = False
    runner._demoted_image_paths.clear()
    runner._retired_image_carriers.clear()
    runner._turn_image_index.clear()

    from core import dynamic_context

    dynamic_context.prepare_turn_boundary(runner)
    runner.add_message("user", user_input, meta=meta)
    for msg in extra_messages:
        runner.add_message("user", msg.get("content"), meta=msg.get("_meta"))
    dynamic_context.ensure_baseline(runner)

    from core.session import set_turn_user_intent

    # runner.runner 是 TurnExecutor（原实现里的 self.runner）；方法定义在它上面
    set_turn_user_intent(
        getattr(runner, "session", None), runner.current_turn_id,
        runner.runner._last_user_input_text().strip(),
    )
    runner.context.sync_to_session()
    session = getattr(runner, "session", None)
    if session is not None:
        session.flush()
    runner.sink.on_user_message({
        "item_ids": [it.item_id for it in items],
        "merged_count": len(items),
        "content": "\n\n".join(it.content for it in items if it.content),
        "interfaces": [it.interface for it in items],
        "has_images": any(it.has_images for it in items),
        "created_at": items[0].created_at,
    })
    return len(items)


def register(bus: HookBus) -> None:
    """挂 ``agent/pre-step``（迭代顶部）；自然结束出口仍由 loop 直接调 ``drain()``。"""

    def on_pre_step(state, **kw):
        drain(state)

    bus.on("agent/pre-step", on_pre_step, priority=40)

