"""入站链的最后一环：微信消息 → 会话回合。

与 ``core/interfaces/qq/inbound.py`` 同构：把消息整理成 agent 能吃的入参，再交给
``core.turn.turn_dispatch``（接口无关的回合驱动）跑。

职责：
- 只处理私聊——群聊与 bot 自己的消息在 ``poller.py`` 就已经丢掉了
- owner 记录（自动绑定/刷新）→ 命令分流 → 普通消息进回合
- 媒体落盘后：图片转 multimodal block，其余把路径写进正文
- 回合结束后取走 ``core.outbox`` 里的待发文件，加密上传后发送
- 用户再次说话（带来新 context_token）时，重放之前因配额受限被推迟的回复
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from core.interfaces.common.outbox_delivery import deliver_outbox
from core.interfaces.common.owner import OwnerTracker
from core.interfaces.common.session_claim import prepare_and_claim
from core.interfaces.common.turn_runner import TurnCallbacks, run_inbound_turn
from core.interfaces.wechat import commands, media
from core.interfaces.wechat.protocol import InboundMessage
from core.interfaces.wechat.runtime import WechatRuntime
from core.interfaces.wechat.sink import WechatSink
from core.interfaces.wechat.state import bind_workspace, ensure_session

logger = logging.getLogger(__name__)


class InboundHandler:
    """把一条入站私聊消息跑成一个回合。"""

    def __init__(self, runtime: WechatRuntime, owner: OwnerTracker) -> None:
        self._rt = runtime
        self._owner = owner

    # ── 入口 ────────────────────────────────────────────────────────

    async def handle(self, inbound: InboundMessage) -> None:
        """处理一条已解析的入站消息。异常不外抛。"""
        try:
            await self._handle(inbound)
        except Exception:
            logger.exception("[wechat/inbound] 处理入站消息失败")

    async def _handle(self, inbound: InboundMessage) -> None:
        user_id = inbound.from_user_id
        if not user_id:
            return

        # 记录本账号最近对话的对方（状态展示用，不是访问闸门）
        if not self._owner.track(user_id):
            return

        account = self._rt.state
        chat = bind_workspace(account, user_id, self._rt.cfg)

        # 用户又说话了 → 这就是新的 context_token；先把之前被推迟的回复补上。
        # 必须在命令分流之前：命令回复也要用这个 token 才发得出去。
        if inbound.context_token:
            self._rt.tokens.update(user_id, inbound.context_token)
            if self._rt.outbound is not None:
                await self._rt.outbound.replay_deferred(user_id)

        text = inbound.text.strip()
        if not text and not inbound.media:
            return

        # 指令分流（不进入 AI 回合）
        if text.startswith("/"):
            reply = await commands.dispatch(self._rt, account, user_id, text)
            if reply is not None:
                await self._send_text(user_id, reply)
                return

        # 新流程挂起中的提问：入站文本作为答案唤醒原工具调用，不再新起回合
        if text and self._try_live_pending(chat, text):
            return

        media_items, failed = await self._download_media(inbound, chat)
        if failed:
            note = f"[有 {failed} 个附件未能下载]"
            text = f"{text}\n{note}" if text else note
        await self._run_turn(user_id, text, media_items)

    # ── 媒体 ────────────────────────────────────────────────────────

    @staticmethod
    def _try_live_pending(chat, text: str) -> bool:
        """活跃 hub 有待答提问时直接用文本结算（不认领会话）。"""
        try:
            from core.interfaces.common.ask_user import try_resolve_live_pending
            from core.session.session_registry import registry, session_key

            ws, sid = getattr(chat, "workspace_uuid", ""), getattr(chat, "session_id", "")
            if not ws or not sid:
                return False
            runner = registry.get(session_key(ws, sid))
            if runner is None:
                return False
            return try_resolve_live_pending(runner, text)
        except Exception:  # noqa: BLE001 —— 失败按普通消息处理
            return False

    async def _download_media(self, inbound: InboundMessage, chat) -> tuple[list, int]:
        """下载入站媒体。返回 ``(已落盘的媒体, 失败个数)``。"""
        if not inbound.media:
            return [], 0

        from core.ws.workspaces import find_workspace_entry

        entry = find_workspace_entry(chat.workspace_uuid) or {}
        ws_dir = Path(entry.get("directory") or ".")

        from core.media.media_fetch import (
            ATTACHMENT_DOWNLOAD_CONCURRENCY,
            MAX_ATTACHMENTS_PER_MESSAGE,
        )

        sem = asyncio.Semaphore(ATTACHMENT_DOWNLOAD_CONCURRENCY)

        async def _download(ref):
            async with sem:
                return await media.download_media(
                    ref,
                    cfg=self._rt.cfg,
                    client=self._rt.client,
                    uploads_dir=ws_dir / "uploads",
                    workspace_dir=ws_dir,
                )

        # 同一条消息的多个媒体并发下载，但条数与并发都有上限。
        refs = list(inbound.media)[:MAX_ATTACHMENTS_PER_MESSAGE]
        results = await asyncio.gather(*(_download(ref) for ref in refs))
        items = [item for item in results if item is not None]
        return items, len(inbound.media) - len(items)

    # ── 回合 ────────────────────────────────────────────────────────

    async def _run_turn(self, user_id: str, text: str, media_items: list) -> None:
        # 真要跑回合了：工作区没有会话时自动建一个（§3.6；指令路径不建）

        async def _notify(t: str) -> None:
            await self._send_text(user_id, t)

        async def _on_busy() -> None:
            await _notify("⏳ 上一轮还在执行，已排队…")

        prepared = await prepare_and_claim(
            state=self._rt.state,
            cfg=self._rt.cfg,
            account_id=self._rt.account_id,
            chat_id=user_id,
            ensure_session=ensure_session,
            notify=_notify,
            on_busy=_on_busy,
        )
        if prepared is None:
            return
        key, runner, chat, _workspace_dir = prepared

        async def _before(_errors) -> None:
            # 回合内先亮出「正在输入…」——微信侧唯一的进度信号（sink 在回合末停）
            if self._rt.typing is not None:
                await self._rt.typing.start(user_id, self._rt.tokens.token(user_id))

        async def _build(r):
            return WechatSink(
                self._rt, user_id,
                base=getattr(r, "default_sink", None) or None,
            ).build()

        await run_inbound_turn(
            runner=runner, key=key, text=text, media_items=media_items,
            callbacks=TurnCallbacks(
                interface="wechat",
                before=_before,
                build_sink=_build,
                unsupported_text="暂不支持该消息类型。",
                notify=lambda t: self._send_text(user_id, t),
            ),
        )

        await self._deliver_outbox(runner, user_id, key, chat)

    # ── 出站辅助 ────────────────────────────────────────────────────

    async def _send_text(self, user_id: str, text: str) -> None:
        """用发送层回一条普通消息（自带 token 刷新与配额处理）。"""
        if not text or self._rt.outbound is None:
            return
        try:
            await self._rt.outbound.send_text(user_id, text)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[wechat/inbound] 发送文本失败：{e}")

    async def _deliver_outbox(self, runner, user_id: str, key: str, chat) -> None:
        """回合末交付 ``send_user_file`` 登记的文件（统一骨架见 common）。"""
        from core.ws.workspaces import find_workspace_entry

        entry = find_workspace_entry(chat.workspace_uuid) or {}
        workspace_root = str(entry.get("directory") or "")

        def _quota() -> int:
            # 留 1 条给可能的提示文案
            return min(
                self._rt.cfg.max_outbound_files,
                max(0, self._rt.outbound.budget_left(user_id, reserve=1)),
            )

        async def _send(f) -> None:
            await media.send_user_file(
                self._rt.outbound, user_id, f.path,
                workspace_root=workspace_root or None, reserve=1,
            )

        async def _notify(text: str) -> None:
            await self._send_text(user_id, text)

        await deliver_outbox(
            session_key=key,
            session=runner.session,
            channel_ready=self._rt.outbound is not None,
            quota_limit=_quota,
            send_file=_send,
            notify=_notify,
            log_tag="wechat/inbound",
            media_error_cls=media.MediaError,
            quota_exhausted_text="⚠️ 本轮发送配额已用尽，文件未能发送。",
            quota_exhausted_reason="本轮发送配额已用尽",
        )


# 测试按旧名导入；渲染与回映射的定义已合并到 core/interfaces/common/ask_user.py
