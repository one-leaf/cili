"""会话级待答队列（PendingHub）：严格 FIFO、原子结算、持久化投影与通知。

- 纯叶子：不 import 其它 core 模块；通知 / 时钟 / store_path / handler 全部注入。
- 决议流程：锁内抢占 ``pending → resolving`` 并落盘决定 → 锁外调用 handler
  （可能做权限副作用 / 审计）→ 成功后再锁内 finalize（移除、持久化、广播、唤醒）。
- handler 失败：恢复 ``pending`` 并保留已记决定，抛 ``HandlerFailed``。
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import store as pending_store
from .model import (
    DECISIONS,
    STATE_PENDING,
    STATE_RESOLVED,
    STATE_RESOLVING,
    AlreadyHandled,
    HandlerFailed,
    PendingInteraction,
    PendingNotFound,
    PendingResolution,
)

logger = logging.getLogger(__name__)

ResolutionHandler = Callable[[PendingInteraction, PendingResolution], None]
NotifyCallback = Callable[[dict[str, Any]], None]


class PendingHub:
    """一个会话一个实例。所有状态变更在同一把 RLock 下串行。"""

    def __init__(
        self,
        session_key: str,
        *,
        store_path: Path | str | None = None,
        session_id: str = "",
        notify: NotifyCallback | None = None,
        clock: Callable[[], float] | None = None,
        now_str: Callable[[], str] | None = None,
    ) -> None:
        self.session_key = str(session_key or "")
        self.session_id = str(session_id or "")
        self._store_path = Path(store_path) if store_path else None
        self._notify = notify
        self._clock = clock or time.time
        self._now_str = now_str or (lambda: time.strftime("%Y-%m-%d %H:%M:%S"))
        self._lock = threading.RLock()
        self._items: dict[str, PendingInteraction] = {}
        self._resolved_items: dict[str, PendingInteraction] = {}
        self._events: dict[str, threading.Event] = {}
        self._resolutions: dict[str, PendingResolution] = {}
        self._handlers: dict[str, ResolutionHandler] = {}
        self._cancel_epoch = 0

    # ── 配置 ──────────────────────────────────────────────────

    def set_notify(self, notify: NotifyCallback | None) -> None:
        with self._lock:
            self._notify = notify

    def set_store_path(self, store_path: Path | str | None) -> None:
        with self._lock:
            self._store_path = Path(store_path) if store_path else None

    @property
    def store_path(self) -> Path | None:
        with self._lock:
            return self._store_path

    @property
    def cancel_epoch(self) -> int:
        """全量取消代次：每次 cancel_all 递增，用于发现「取消后才登记」的竞态。"""
        with self._lock:
            return self._cancel_epoch

    def now(self) -> float:
        return float(self._clock())

    # ── 查询 ──────────────────────────────────────────────────

    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._items)

    def has_request(self, request_id: str) -> bool:
        with self._lock:
            return request_id in self._items

    def get(self, request_id: str) -> PendingInteraction | None:
        with self._lock:
            return self._items.get(request_id)

    def list_items(self) -> list[PendingInteraction]:
        with self._lock:
            return [self._items[k] for k in self._sorted_ids_unlocked()]

    def _sorted_ids_unlocked(self) -> list[str]:
        return sorted(
            self._items,
            key=lambda rid: self._items[rid].sort_key(),
        )

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            ids = self._sorted_ids_unlocked()
            cards = [self._items[rid].to_card().to_dict() for rid in ids]
        return {
            "pending": cards,
            "head_request_id": cards[0]["request_id"] if cards else None,
            "total": len(cards),
        }

    def head_request_id(self) -> str | None:
        with self._lock:
            ids = self._sorted_ids_unlocked()
            return ids[0] if ids else None

    # ── 注册与等待 ────────────────────────────────────────────

    def register(
        self,
        item: PendingInteraction,
        handler: ResolutionHandler | None = None,
    ) -> PendingInteraction:
        if not item.request_id:
            raise ValueError("pending request_id 不能为空")
        if not item.created_at:
            item.created_at = self.now()
        if not item.session_key:
            item.session_key = self.session_key
        item.state = STATE_PENDING
        with self._lock:
            if item.request_id in self._items or item.request_id in self._resolutions:
                raise AlreadyHandled(f"request_id 已存在: {item.request_id}")
            self._items[item.request_id] = item
            self._events[item.request_id] = threading.Event()
            if handler is not None:
                self._handlers[item.request_id] = handler
            self._persist_unlocked()
            snapshot = self._snapshot_unlocked()
        self._emit(snapshot)
        return item

    def wait(self, request_id: str, timeout: float | None = None) -> PendingResolution | None:
        with self._lock:
            event = self._events.get(request_id)
            if event is None:
                if request_id in self._resolutions:
                    return self._resolutions[request_id]
                raise PendingNotFound(f"未知待答请求: {request_id}")
        if not event.wait(timeout):
            return None
        with self._lock:
            return self._resolutions.get(request_id)

    # ── 决议 / 超时 / 取消 ────────────────────────────────────

    def resolve(
        self,
        request_id: str,
        resolution: PendingResolution,
        *,
        source: str | None = None,
        run_handler: bool = True,
        force: bool = False,
    ) -> PendingResolution:
        """原子结算一条请求。先抢占状态，handler 在锁外执行，成功后 finalize。

        ``force=True`` 用于取消 / 超时 / 停止：handler 异常也会 finalize 并唤醒等待者，
        避免留下孤儿 waiter。
        """
        if source:
            resolution.source = source
        with self._lock:
            item = self._items.get(request_id)
            if item is None:
                if request_id in self._resolutions:
                    raise AlreadyHandled(f"待答请求已结算: {request_id}")
                raise PendingNotFound(f"未知待答请求: {request_id}")
            if item.state != STATE_PENDING:
                raise AlreadyHandled(f"待答请求正在处理或已结算: {request_id}")
            item.state = STATE_RESOLVING
            if resolution.decision is None and resolution.outcome:
                # 极少数调用只给 outcome；decision 保持 None 由 handler / 恢复兜底
                pass
            if resolution.decision is not None and resolution.decision not in DECISIONS:
                item.state = STATE_PENDING
                raise ValueError(f"非法审批决定: {resolution.decision!r}")
            item.decision = resolution.decision
            item.outcome = resolution.outcome
            handler = self._handlers.get(request_id) if run_handler else None
            self._persist_unlocked()
            snapshot_resolving = self._snapshot_unlocked()
        # resolving 状态对外快照暂不改卡片展示（仍在队列首）；是否广播由 finalize 统一做
        _ = snapshot_resolving

        handler_error: Exception | None = None
        if handler is not None:
            try:
                handler(item, resolution)
            except Exception as exc:  # noqa: BLE001 —— handler 失败保持待答
                logger.exception("[pending] resolution handler 失败: %s", request_id)
                handler_error = exc

        if handler_error is not None and not force:
            with self._lock:
                current = self._items.get(request_id)
                if current is not None and current.state == STATE_RESOLVING:
                    current.state = STATE_PENDING
                    # 保留 decision / outcome 字段供恢复审计，仅状态可重试
                    self._persist_unlocked()
                snapshot = self._snapshot_unlocked()
            self._emit(snapshot)
            raise HandlerFailed(str(handler_error)) from handler_error

        if handler_error is not None:
            resolution.error = resolution.error or str(handler_error)

        with self._lock:
            item = self._items.pop(request_id, None) or item
            item.state = STATE_RESOLVED
            if resolution.answer_text is not None:
                item.result_text = resolution.answer_text
            # 保留已决议记录，直到调用线程把 tool_result 落盘后 acknowledge：
            # 崩溃在「决议完成 → 批次结果 flush」窗口时仍能按记录恢复，不丢决定。
            self._resolved_items[request_id] = item
            self._resolutions[request_id] = resolution
            self._handlers.pop(request_id, None)
            event = self._events.pop(request_id, None)
            self._persist_unlocked()
            snapshot = self._snapshot_unlocked()
            if event is not None:
                event.set()
        self._emit(snapshot)
        return resolution

    def expire(self, request_id: str, *, now: float | None = None) -> PendingResolution:
        """审批超时：结算为 expired（不自动放行）。"""
        item = self.get(request_id)
        if item is None:
            raise PendingNotFound(f"未知待答请求: {request_id}")
        resolution = PendingResolution(outcome="expired", source="timeout", text="")
        return self.resolve(request_id, resolution, source="timeout", force=True)

    def cancel(
        self,
        request_id: str,
        *,
        outcome: str = "cancelled",
        source: str = "cancel",
        decision: str | None = None,
    ) -> PendingResolution:
        resolution = PendingResolution(outcome=outcome, decision=decision, source=source)
        return self.resolve(request_id, resolution, source=source, force=True)

    def cancel_all(
        self,
        *,
        outcome: str = "cancelled",
        source: str = "cancel",
        decision: str | None = None,
    ) -> int:
        """取消全部 pending（跳过正在 resolving 的项）；返回成功结算数量。"""
        with self._lock:
            self._cancel_epoch += 1
            ids = [rid for rid, it in self._items.items() if it.state == STATE_PENDING]
        count = 0
        for rid in ids:
            try:
                self.cancel(rid, outcome=outcome, source=source, decision=decision)
                count += 1
            except (AlreadyHandled, PendingNotFound):
                continue
            except Exception:  # noqa: BLE001 —— 单条失败不影响其余取消
                logger.exception("[pending] 取消失败: %s", rid)
        return count

    def acknowledge_tool_uses(self, tool_use_ids) -> int:
        """批次 tool_result 已落盘：清理对应已决议记录（保留 waiting 结果表）。"""
        ids = {str(x) for x in (tool_use_ids or ()) if x}
        if not ids:
            return 0
        with self._lock:
            done = [
                rid for rid, it in self._resolved_items.items()
                if str(it.tool_use_id or "") in ids
            ]
            for rid in done:
                self._resolved_items.pop(rid, None)
            if done:
                self._persist_unlocked()
        return len(done)

    def expire_due(self, *, now: float | None = None) -> int:
        """看门狗入口：到期（deadline_ts>0 且 <= now）的待答项结算为 expired。"""
        now = self.now() if now is None else float(now)
        with self._lock:
            due = [
                rid
                for rid, it in self._items.items()
                if it.state == STATE_PENDING
                and float(it.deadline_ts or 0) > 0
                and float(it.deadline_ts or 0) <= now
            ]
        count = 0
        for rid in due:
            try:
                self.expire(rid, now=now)
                count += 1
            except (AlreadyHandled, PendingNotFound):
                continue
        return count

    # ── 持久化与加载 ──────────────────────────────────────────

    def _persist_unlocked(self) -> None:
        if self._store_path is None:
            return
        items = [self._items[rid] for rid in self._sorted_ids_unlocked()]
        items.extend(
            sorted(self._resolved_items.values(), key=lambda it: it.sort_key())
        )
        payload = pending_store.build_payload(
            self.session_id,
            items,
            updated_at=self._now_str(),
        )
        try:
            pending_store.write_pending_file(self._store_path, payload)
        except Exception:  # noqa: BLE001 —— 落盘失败记日志，不破坏内存状态机
            logger.exception("[pending] 写入 pending.json 失败: %s", self._store_path)

    def _snapshot_unlocked(self) -> dict[str, Any]:
        ids = self._sorted_ids_unlocked()
        cards = [self._items[rid].to_card().to_dict() for rid in ids]
        return {
            "pending": cards,
            "head_request_id": cards[0]["request_id"] if cards else None,
            "total": len(cards),
        }

    def _emit(self, snapshot: dict[str, Any]) -> None:
        cb = self._notify
        if cb is None:
            return
        try:
            cb(snapshot)
        except Exception:  # noqa: BLE001 —— 通知失败不影响结算
            logger.exception("[pending] notify 回调失败")

    def load_records(self) -> list[PendingInteraction]:
        if self._store_path is None:
            return []
        return pending_store.load_pending_items(self._store_path)

    def clear_store(self) -> None:
        if self._store_path is None:
            return
        try:
            self._store_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("[pending] 清理 pending.json 失败: %s", self._store_path)

    def clear_memory(self) -> None:
        with self._lock:
            for event in self._events.values():
                event.set()
            self._items.clear()
            self._resolved_items.clear()
            self._events.clear()
            self._handlers.clear()
            self._resolutions.clear()
            self._cancel_epoch += 1
