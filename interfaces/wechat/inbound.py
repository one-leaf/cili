"""入站链的最后一环：微信消息 → 会话回合。

与 ``interfaces/qq/inbound.py`` 同构：把消息整理成 agent 能吃的入参，再交给
``core.turn_dispatch``（接口无关的回合驱动）跑。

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

from core.multimodal import build_attachment_messages, build_user_input
from core.outbox import drain_files, record_delivery_notice
from core.session_registry import registry
from core.turn_dispatch import execute_turn, prepare_turn
from interfaces.common.ask_user import resolve_answer
from interfaces.common.owner import OwnerTracker
from interfaces.common.session_claim import prepare_and_claim
from interfaces.wechat import commands, media
from interfaces.wechat.protocol import InboundMessage
from interfaces.wechat.runtime import WechatRuntime
from interfaces.wechat.sink import WechatSink
from interfaces.wechat.state import bind_workspace, ensure_session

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

        media_items, failed = await self._download_media(inbound, chat)
        if failed:
            note = f"[有 {failed} 个附件未能下载]"
            text = f"{text}\n{note}" if text else note
        await self._run_turn(user_id, text, media_items)

    # ── 媒体 ────────────────────────────────────────────────────────

    async def _download_media(self, inbound: InboundMessage, chat) -> tuple[list, int]:
        """下载入站媒体。返回 ``(已落盘的媒体, 失败个数)``。"""
        if not inbound.media:
            return [], 0

        from core.workspaces import find_workspace_entry

        entry = find_workspace_entry(chat.workspace_uuid) or {}
        ws_dir = Path(entry.get("directory") or ".")

        from core.media_fetch import (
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

        try:
            content = resolve_answer(runner, text) if text else ""
            user_input = build_user_input(content, media_items, runner)
            if user_input is None:
                await self._send_text(user_id, "暂不支持该消息类型。")
                return

            prepared_turn = prepare_turn(runner, content=content, user_input=user_input)
            prepared_turn.extra_messages = build_attachment_messages(media_items)
            # 按回合门控：只有微信驱动时 send_user_file 才可见
            runner.set_turn_interface("wechat")

            sink = WechatSink(
                self._rt, user_id,
                base=getattr(runner, "default_sink", None) or None,
            )
            cb = sink.build()

            # 回合内先亮出「正在输入…」——微信侧唯一的进度信号
            if self._rt.typing is not None:
                await self._rt.typing.start(user_id, self._rt.tokens.token(user_id))

            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, lambda: execute_turn(prepared_turn, cb))
        finally:
            runner.set_turn_interface(None)
            registry.release(key)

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
        """回合末取走 ``send_user_file`` 登记的文件并加密上传发送。

        受 ``max_outbound_files`` 与剩余发送预算双重限制——文本分片与出站文件共享
        同一个 context_token 的额度。**条数上限已在工具登记时校验过**，这里只剩
        「进度/正文吃掉预算」这个交付期才知道的变量；发不完的件不静默丢：给用户
        一条 ⚠️ 文案，并把交付回执落进会话（UI 可见、不进 LLM 上下文）。
        """
        files = drain_files(key)
        if not files:
            return
        if self._rt.outbound is None:
            logger.warning("[wechat/inbound] 发送层未就绪，丢弃待发文件")
            record_delivery_notice(runner.session, [], [f.path for f in files], "发送通道未就绪")
            return

        # 留 1 条给可能的提示文案
        limit = min(
            self._rt.cfg.max_outbound_files,
            max(0, self._rt.outbound.budget_left(user_id, reserve=1)),
        )
        if limit <= 0:
            await self._send_text(user_id, "⚠️ 本轮发送配额已用尽，文件未能发送。")
            record_delivery_notice(
                runner.session, [], [f.path for f in files], "本轮发送配额已用尽"
            )
            return

        over = files[limit:]
        if over:
            await self._send_text(
                user_id, f"⚠️ 本轮只能发 {limit} 个文件，其余 {len(over)} 个未发出。"
            )

        from core.workspaces import find_workspace_entry

        entry = find_workspace_entry(chat.workspace_uuid) or {}
        workspace_root = str(entry.get("directory") or "")

        sent: list[str] = []
        failed: list[str] = []
        for f in files[:limit]:
            try:
                await media.send_user_file(
                    self._rt.outbound, user_id, f.path,
                    workspace_root=workspace_root or None, reserve=1,
                )
                sent.append(f.path)
            except media.MediaError as e:
                logger.warning(f"[wechat/inbound] 发送文件失败：{e}")
                failed.append(f.path)
                await self._send_text(user_id, f"⚠️ {e}")
            except Exception as e:  # noqa: BLE001 — 单个文件失败不影响其它
                failed.append(f.path)
                logger.exception(f"[wechat/inbound] 发送文件异常：{e}")

        skipped = [f.path for f in over] + failed
        if skipped:
            record_delivery_notice(
                runner.session, sent, skipped, "本轮配额不足" if over else "发送失败"
            )


# 测试按旧名导入；渲染与回映射的定义已合并到 interfaces/common/ask_user.py
