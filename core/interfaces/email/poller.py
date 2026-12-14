"""轮询循环：游标推进、UIDVALIDITY 处理、批量上限与拦截统计。

每轮（默认 60s）：

1. 读游标（文件不存在 = 首次启动 → 跳过历史，§3.7）
2. executor 里跑 IMAP 扫描（先头部过滤，放行的才下载全文）
3. 逐封处理：被拦截的计数；放行的交给 ``inbound``
4. **逐封推进游标**——处理到第 N 封时崩溃，重启只会从 N+1 继续

额度与去重是进程内的有状态闸门（``filter.RateLimiter`` / ``filter.SeenIds``）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from functools import partial

from core.interfaces.email.client import EmailAuthError, EmailClientError, PollResult
from core.interfaces.email.cursor import (
    CursorData,
    load_cursor,
    record_ignored,
    save_cursor,
)
from core.interfaces.email.filter import (
    REASON_LABELS,
    RateLimiter,
    SeenIds,
    check_headers,
    sender_address,
)
from core.interfaces.email.runtime import EmailRuntime

logger = logging.getLogger(__name__)

# 同一 UID 连续下载失败达到此上限后跳过（毒消息不能永久堵住整个账号）
_FETCH_FAILURE_LIMIT = 3


class Poller:
    """一个账号的 INBOX 轮询循环（跑在宿主 loop 上，IMAP 走 executor）。"""

    def __init__(self, runtime: EmailRuntime, handler) -> None:
        self._rt = runtime
        self._handler = handler
        cfg = runtime.cfg
        self._limiter = RateLimiter(
            per_sender_per_hour=cfg.turns_per_sender_per_hour,
            per_account_per_day=cfg.turns_per_account_per_day,
        )
        self._seen = SeenIds()
        self._stopped = False

    async def run(self) -> None:
        """轮询循环（不抛异常：失败记状态，下一轮自然重试）。"""
        while not self._stopped:
            try:
                await self._poll_once()
            except EmailAuthError as e:
                self._set_error(str(e))
                logger.error(f"[email/poller] 账号 {self._rt.account_id} 认证失败：{e}")
            except EmailClientError as e:
                self._set_error(str(e))
                logger.warning(f"[email/poller] 账号 {self._rt.account_id} 轮询失败：{e}")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — 循环必须活下去
                self._set_error("轮询异常")
                logger.exception(f"[email/poller] 账号 {self._rt.account_id} 轮询异常")
            await asyncio.sleep(self._rt.cfg.poll_interval_seconds)

    async def stop(self) -> None:
        self._stopped = True

    # ── 单轮 ────────────────────────────────────────────────────────

    async def _poll_once(self) -> None:
        rt = self._rt
        cfg = rt.cfg
        if rt.client is None:
            return

        cursor = load_cursor(rt.account_id)
        last_uid = cursor.last_uid if cursor is not None else None
        uidvalidity = cursor.uidvalidity if cursor is not None else 0

        loop = asyncio.get_running_loop()
        result: PollResult = await loop.run_in_executor(
            None,
            partial(
                rt.client.poll,
                last_uid=last_uid,
                uidvalidity=uidvalidity,
                max_messages=cfg.max_messages_per_poll,
                classify=self._classify,
            ),
        )

        cursor = cursor or CursorData()
        if result.reset:
            cursor.uidvalidity = result.uidvalidity
            cursor.last_uid = result.last_uid
            save_cursor(rt.account_id, cursor)
            logger.info(
                f"[email/poller] 账号 {rt.account_id} 首次启动或 UIDVALIDITY 变化，"
                f"跳过历史邮件（游标重置到 UID {result.last_uid}）"
            )
            self._set_ok(cursor)
            return

        cursor.uidvalidity = result.uidvalidity
        for item in result.items:
            if item.reason == "fetch_failed":
                # 瞬时下载失败不能当「已处理」推进游标：保留该 UID 及之后的消息，
                # 下一轮从 last_uid 重新拉取；否则这封信永久消失。
                uid_key = str(item.uid)
                attempts = int(cursor.fetch_failures.get(uid_key, 0)) + 1
                if attempts < _FETCH_FAILURE_LIMIT:
                    cursor.fetch_failures[uid_key] = attempts
                    save_cursor(rt.account_id, cursor)
                    self._set_error("邮件下载失败")
                    logger.warning(
                        f"[email/poller] 账号 {rt.account_id} 下载失败，"
                        f"保留 UID {item.uid} 等待下一轮重试（{attempts}/{_FETCH_FAILURE_LIMIT}）"
                    )
                    return
                # 连续失败达到上限：判定为毒消息，记拦截并跳过，避免永久卡住。
                cursor.fetch_failures.pop(uid_key, None)
                cursor.last_uid = max(cursor.last_uid, item.uid)
                record_ignored(rt.account_id, "fetch_failed", item.sender)
                logger.error(
                    f"[email/poller] 账号 {rt.account_id} UID {item.uid} 连续 "
                    f"{attempts} 次下载失败，已跳过"
                )
                save_cursor(rt.account_id, cursor, fsync=False)
                continue
            if item.reason:
                record_ignored(rt.account_id, item.reason, item.sender)
                logger.info(
                    f"[email/poller] 已拦截来信（{REASON_LABELS.get(item.reason, item.reason)}）："
                    f"{item.sender or '(未知发件人)'} · UID {item.uid}"
                )
            else:
                await self._handler.handle(item)
            # 逐封推进但跳过 fsync：崩溃/重启后不会重放已处理的邮件，
            # 同时避免每封一次磁盘同步把宿主 loop 卡住（默认 50 封/轮）。
            cursor.last_uid = max(cursor.last_uid, item.uid)
            for old_uid in list(cursor.fetch_failures):
                try:
                    if int(old_uid) <= cursor.last_uid:
                        cursor.fetch_failures.pop(old_uid, None)
                except (TypeError, ValueError):
                    cursor.fetch_failures.pop(old_uid, None)
            save_cursor(rt.account_id, cursor, fsync=False)

        save_cursor(rt.account_id, cursor, fsync=True)
        self._set_ok(cursor)

    def _classify(self, msg, size: int) -> str | None:
        """头部闸 → 去重 → 额度（在 executor 线程里执行）。"""
        cfg = self._rt.cfg
        reason = check_headers(
            msg,
            size=size,
            allowed_senders=cfg.allowed_senders,
            max_inbound_bytes=cfg.max_inbound_bytes,
        )
        if reason:
            return reason
        if self._seen.seen_or_add(str(msg.get("Message-ID") or "")):
            return "duplicate"
        if not self._limiter.allow(sender_address(msg)):
            return "rate_limited"
        return None

    # ── 观测 ────────────────────────────────────────────────────────

    def _set_ok(self, cursor: CursorData) -> None:
        self._rt.status = {
            "last_poll_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "last_error": "",
            "last_uid": cursor.last_uid,
            "uidvalidity": cursor.uidvalidity,
        }

    def _set_error(self, message: str) -> None:
        status = dict(self._rt.status or {})
        status["last_error"] = message
        status.setdefault("last_poll_at", "")
        self._rt.status = status

