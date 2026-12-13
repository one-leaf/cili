"""回合末交付 ``send_user_file`` 登记的文件（QQ / 微信共享骨架）。

两端只有两处实质差异，都用回调表达：

- **配额来源**：QQ 是「一条用户消息 4 次被动回复」，微信是 context_token 预算。
- **单个文件的发送**：上传方式、参数与预留额度各不相同。

骨架（`drain → 通道未就绪 → 配额清零 → 超限提示 → 逐件发送 → 回执`）完全一致，
包括「发不完不静默丢：给用户一条 ⚠️ 文案并把回执落进会话」这条产品规则。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from core.outbox import OutboxFile, drain_files, record_delivery_notice

logger = logging.getLogger(__name__)

SendFile = Callable[[OutboxFile], Awaitable[None]]
Notify = Callable[[str], Awaitable[None]]


@dataclass
class DeliveryOutcome:
    """一次交付的结果（供调用方断言/记录）。"""

    sent: list[str]
    skipped: list[str]


async def deliver_outbox(
    *,
    session_key: str,
    session,
    channel_ready: bool,
    quota_limit: Callable[[], int],
    send_file: SendFile,
    notify: Notify,
    log_tag: str,
    media_error_cls: type[Exception],
    quota_exhausted_text: str,
    quota_exhausted_reason: str,
) -> DeliveryOutcome:
    """按统一规则把待发文件交给用户。

    参数：

    - ``channel_ready``：发送通道是否就绪（SDK 未装 / 未登录时为 False）。
    - ``quota_limit``：当前还能发几个文件（已扣掉预留），返回值 ≤ 0 表示发不出。
    - ``media_error_cls``：单件发送失败时用它区分「可读错误」（给用户看文案）
      与「意外异常」（只记日志）。
    """
    files = drain_files(session_key)
    if not files:
        return DeliveryOutcome(sent=[], skipped=[])

    if not channel_ready:
        logger.warning(f"[{log_tag}] 发送通道未就绪，丢弃待发文件")
        record_delivery_notice(
            session, [], [f.path for f in files], "发送通道未就绪",
        )
        return DeliveryOutcome(sent=[], skipped=[f.path for f in files])

    limit = max(0, int(quota_limit()))
    if limit <= 0:
        await notify(quota_exhausted_text)
        record_delivery_notice(
            session, [], [f.path for f in files], quota_exhausted_reason,
        )
        return DeliveryOutcome(sent=[], skipped=[f.path for f in files])

    over = files[limit:]
    if over:
        await notify(f"⚠️ 本轮只能发 {limit} 个文件，其余 {len(over)} 个未发出。")

    sent: list[str] = []
    failed: list[str] = []
    for f in files[:limit]:
        try:
            await send_file(f)
            sent.append(f.path)
        except media_error_cls as e:
            logger.warning(f"[{log_tag}] 发送文件失败：{e}")
            failed.append(f.path)
            await notify(f"⚠️ {e}")
        except Exception as e:  # noqa: BLE001 —— 单个文件失败不影响其它
            failed.append(f.path)
            logger.exception(f"[{log_tag}] 发送文件异常：{e}")

    skipped = [f.path for f in over] + failed
    if skipped:
        record_delivery_notice(
            session, sent, skipped, "本轮配额不足" if over else "发送失败",
        )
    return DeliveryOutcome(sent=sent, skipped=skipped)
