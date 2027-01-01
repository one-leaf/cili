"""入站链的最后一环：QQ 消息 → 会话回合。

对齐官方插件的 ``dispatch/``：把事件整理成 agent 能吃的入参，再交给
``core.turn.turn_dispatch``（接口无关的回合驱动）跑。

职责：
- 只处理单聊（``chat_scope == "c2c"``），群聊一律忽略
- owner 记录（自动绑定/刷新）→ 命令分流 → 普通消息进回合
- 附件落盘后：图片转 multimodal block，其余把路径写进文本
- 回合结束后取走 ``core.outbox`` 里的待发文件并上传发送
"""

from __future__ import annotations

import logging
from pathlib import Path

from core.interfaces.common.outbox_delivery import deliver_outbox
from core.interfaces.common.owner import OwnerTracker
from core.interfaces.common.session_claim import prepare_and_claim
from core.interfaces.common.turn_runner import TurnCallbacks, run_inbound_turn
from core.interfaces.qq import commands, media
from core.interfaces.qq.inbound_media import InboundMedia, process_attachments
from core.interfaces.qq.runtime import QQRuntime
from core.interfaces.qq.sink import QQSink
from core.interfaces.qq.state import bind_workspace, ensure_session

logger = logging.getLogger(__name__)

# QQ 的 message_type：103=引用消息（正文在 msg_elements 里）
_MSG_TYPE_QUOTED = 103


class InboundHandler:
    """把一条入站私聊消息跑成一个回合。"""

    def __init__(self, runtime: QQRuntime, owner: OwnerTracker) -> None:
        self._rt = runtime
        self._owner = owner

    # ── 入口 ────────────────────────────────────────────────────────

    async def handle(self, event) -> None:
        """处理一条入站事件（SDK 的 InboundEvent）。异常不外抛。"""
        try:
            await self._handle(event)
        except Exception:
            logger.exception("[qq/inbound] 处理入站消息失败")

    async def _handle(self, event) -> None:
        if str(getattr(event, "chat_scope", "") or "") != "c2c":
            # 群聊/频道一律忽略（本次范围仅私聊）
            return

        openid = str(getattr(event, "chat_id", "") or "")
        msg_id = str(getattr(event, "message_id", "") or "")
        if not openid or not msg_id:
            return

        # 记录本账号最近对话的对方（状态展示用，不是访问闸门）
        if not self._owner.track(openid):
            return

        account = self._rt.state
        chat = bind_workspace(account, openid, self._rt.cfg)

        text = self._extract_text(event)
        attachments = list(getattr(event, "attachments", None) or [])

        if not text and not attachments:
            return

        # 指令分流（不进入 AI 回合）
        if text.startswith("/"):
            reply = await commands.dispatch(self._rt, account, openid, text)
            if reply is not None:
                await self._send_text(openid, msg_id, reply)
                return

        # 新流程挂起中的提问：入站文本作为答案唤醒原工具调用，不再新起回合
        if text and self._try_live_pending(chat, text):
            return

        media_items = await self._download_attachments(attachments, chat)
        await self._run_turn(openid, msg_id, text, media_items)

    # ── 解析 ────────────────────────────────────────────────────────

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

    @staticmethod
    def _extract_text(event) -> str:
        """取消息正文。``message_type=103``（引用消息）正文在 ``msg_elements`` 里。"""
        content = str(getattr(event, "content", "") or "").strip()
        if content:
            return content
        if int(getattr(event, "message_type", 0) or 0) == _MSG_TYPE_QUOTED:
            parts = []
            for el in getattr(event, "msg_elements", None) or []:
                c = str(getattr(el, "content", "") or "").strip()
                if c:
                    parts.append(c)
            return "\n".join(parts).strip()
        return ""

    async def _download_attachments(self, attachments: list, chat) -> list[InboundMedia]:
        if not attachments:
            return []
        entry = chat.workspace_uuid
        from core.ws.workspaces import find_workspace_entry

        ws = find_workspace_entry(entry) or {}
        ws_dir = Path(ws.get("directory") or ".")
        return await process_attachments(
            attachments,
            workspace_dir=ws_dir,
            uploads_dir=ws_dir / "uploads",
            max_bytes=self._rt.cfg.max_inbound_bytes,
            client=self._rt.http,
        )

    # ── 回合 ────────────────────────────────────────────────────────

    async def _run_turn(
        self,
        openid: str,
        msg_id: str,
        text: str,
        media_items: list[InboundMedia],
    ) -> None:
        # 真要跑回合了：工作区没有会话时自动建一个（§3.6；指令路径不建）

        async def _notify(t: str) -> None:
            await self._send_text(openid, msg_id, t)

        async def _on_busy() -> None:
            await _notify("⏳ 上一轮还在执行，已排队…")

        prepared = await prepare_and_claim(
            state=self._rt.state,
            cfg=self._rt.cfg,
            account_id=self._rt.account_id,
            chat_id=openid,
            ensure_session=ensure_session,
            notify=_notify,
            on_busy=_on_busy,
        )
        if prepared is None:
            return
        key, runner, chat, workspace_dir = prepared

        async def _build(r):
            return QQSink(
                self._rt, openid, msg_id,
                base=getattr(r, "default_sink", None) or None,
            ).build()

        await run_inbound_turn(
            runner=runner, key=key, text=text, media_items=media_items,
            callbacks=TurnCallbacks(
                interface="qq",
                build_sink=_build,
                unsupported_text="暂不支持该消息类型。",
                notify=_notify,
            ),
        )

        await self._deliver_outbox(runner, openid, msg_id, key, workspace_dir)

    # ── 出站辅助 ────────────────────────────────────────────────────

    async def _send_text(self, openid: str, msg_id: str, text: str) -> None:
        """用 SDK 的 send_text 回一条普通消息（自带重试与长度截断）。"""
        if self._rt.api is None or not text:
            return
        try:
            await self._rt.api.send_text(
                "c2c", openid, text, reply_to=msg_id,
                markdown=self._rt.cfg.msg_format == "markdown",
            )
            # 普通文本回复同样消耗被动回复配额，必须记账，否则后续文件发送会超限
            if self._rt.limiter is not None:
                self._rt.limiter.record(msg_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[qq/inbound] 发送文本失败：{e}")

    async def _deliver_outbox(
        self, runner, openid: str, msg_id: str, key: str, workspace_root: str = ""
    ) -> None:
        """回合末交付 ``send_user_file`` 登记的文件（统一骨架见 common）。"""

        def _quota() -> int:
            limit = self._rt.cfg.max_outbound_files
            check = self._rt.limiter.check(msg_id)
            if check.allowed:
                # 流式消息已占 1 次被动回复；留 1 次给可能的提示文案
                return min(limit, max(0, check.remaining - 1))
            return 0

        async def _send(f) -> None:
            await media.send_user_file(
                self._rt.api, self._rt.uploader, openid, f.path,
                msg_id=msg_id, note=f.note, workspace_root=workspace_root or None,
            )
            self._rt.limiter.record(msg_id)

        async def _notify(text: str) -> None:
            await self._send_text(openid, msg_id, text)

        await deliver_outbox(
            session_key=key,
            session=runner.session,
            channel_ready=self._rt.api is not None and self._rt.uploader is not None,
            quota_limit=_quota,
            send_file=_send,
            notify=_notify,
            log_tag="qq/inbound",
            media_error_cls=media.MediaError,
            quota_exhausted_text="⚠️ 本轮回复次数已用尽，文件未能发送。",
            quota_exhausted_reason="本轮被动回复配额已用尽",
        )
