"""执行日志的写入：快照组装、进度保存、终态落盘。

原实现是 ``SessionRunner._snapshot`` / ``_save_progress`` / ``_finalize``。

**拆分说明**（P1 第 5 步）：
- 「组装快照」``snapshot()`` 是纯函数（无副作用），完整搬到本模块。
- ``save_progress()`` / ``finalize()`` 保留在 SessionRunner 上做薄委托——
  它们的 18 个调用点分散在 loop / executor，各自携带不同的 phase/force 参数，
  不是「同一行为在不同时机触发」，硬塞进钩子会把「什么时候写」的决策藏起来。
- 事件发布（``session_progress``）仍由 SessionRunner 的 ``_event_publisher`` 持有，
  本模块只提供节流逻辑的纯部分。
"""

from __future__ import annotations

import logging

from core.kernel.turn_context import as_turn_context
from core.session.session import build_exec_log_data
from core.session.session_format import INDEX_FILE

logger = logging.getLogger(__name__)

# 进度事件节流窗口（秒）
PROGRESS_EVENT_INTERVAL = 0.5


def snapshot(
    runner,
    iterations: int,
    status: str,
    *,
    phase: str = "",
    current_tool: str = "",
    summary: str = "",
    exit_reason: str = "",
    final: bool = False,
) -> dict:
    """构造完整的执行日志快照；进度与收尾共用同一 schema。

    ``status`` 只表达生命周期（running + 终态集合）；``phase`` 表达当前阶段，
    仅供展示。纯粹的表单组装，不读写磁盘。
    """
    from core.time_utils import now_str

    runner = as_turn_context(runner)
    started_at = runner.started_at
    metadata = {
        "parent_session_id": runner.master_session_id,
        "session_id": runner.session_id,
        "started_at": started_at.strftime("%Y-%m-%d %H:%M:%S") if started_at else "",
        "ended_at": now_str() if final else None,
        "duration_seconds": runner.elapsed_seconds(),
        "status": status,
        "phase": phase,
        "exit_reason": exit_reason,
        "epoch": runner.epoch,
        "max_epochs": runner.max_epochs,
        "stats": runner.stats(iterations).to_dict(),
        # 每个 runner 只记自己的（含 epoch 播种后的累计）用量；
        # 会话总量在读取时聚合子执行记录，工具层不做任何转发
        "usage": runner.get_usage(),
        "max_iterations": runner.max_iterations,
        "current_tool": current_tool,
        "model": getattr(runner.model, "name", ""),
    }
    return build_exec_log_data(
        exec_id=runner.exec_id,
        session_id=runner.session_id,
        task=runner.task,
        metadata=metadata,
        summary=summary,
        messages=runner.messages,
    )


def write_snapshot(runner, log_data: dict, *, summary: str = "") -> None:
    """把快照落到 session metadata 或旧格式 index.json。

    两种存储形态的差异收在这里：新格式改 ``session.metadata`` 并 ``save()``，
    旧格式写 ``index.json``（messages 拆到 epochs/{n}.messages.jsonl）。
    """
    from core.fs_utils import atomic_write_json

    runner = as_turn_context(runner)
    if runner.session is not None:
        # 新格式：状态写 exec 会话 metadata，三件套随 session.save() 落盘
        runner.session.metadata.update(log_data.get("metadata") or {})
        runner.session.metadata["task"] = runner.task or ""
        if summary:
            runner.session.metadata["summary"] = summary
        # metadata 是就地修改，必须标脏否则 save() 版本比对短路
        runner.session.mark_dirty()
        runner.session.save()
    else:
        log_file = runner.session_dir / INDEX_FILE
        log_data.pop("messages", None)
        runner.persist_exec_messages()
        atomic_write_json(log_file, log_data)


def should_emit_progress(last_at: float, now: float, *, force: bool) -> bool:
    """进度事件节流判断（纯逻辑，便于测试）。"""
    return force or now - last_at >= PROGRESS_EVENT_INTERVAL

