"""微信接入端生命周期：每个账号一个宿主线程 + 宿主 loop。

**线程模型**（与 QQ 一致）：每个账号起一个守护线程跑
``asyncio.new_event_loop()``，这个 loop 就是宿主 loop——长轮询、入站回合、
出站发送都在它上面。iLink 没有 SDK，所以**没有**第二个传输线程。

**多账号**（设计 §5.3）：``_hosts`` 按 account_id 持有宿主；start / stop /
running 的 ``account_id`` 参数为 None 时作用于**全部**账号。

**没有沙箱开关**：iLink 是纯 HTTP，端点由配置的 ``base_url`` 决定（登录时
服务端可能把接入点改到别的机房，那个值记在账号凭证文件里、启动时优先生效）。
每个 host 持有**独立的 cfg 实例**，这里的改写不会串到别的账号。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from contextlib import suppress

from core.interfaces.common.host import HostBase
from core.interfaces.common.owner import OwnerTracker
from core.interfaces.common.service import (
    accounts_running,
    start_accounts,
    stop_accounts,
)
from core.interfaces.wechat.account import load_account
from core.interfaces.wechat.config import WechatConfig, load_wechat_accounts
from core.interfaces.wechat.context_token import ContextTokenStore
from core.interfaces.wechat.protocol import WechatAuthError
from core.interfaces.wechat.state import load_account_state

logger = logging.getLogger(__name__)

_hosts: dict[str, "WechatHost"] = {}
_lock = threading.Lock()


class WechatHost(HostBase):
    """一个账号的宿主：拥有宿主 loop、runtime、长轮询任务与入站处理器。"""

    _thread_prefix = "wechat"
    _log_tag = "wechat"

    def __init__(self, cfg: WechatConfig) -> None:
        super().__init__(cfg)
        self.runtime = None
        self.poller = None
        self._poll_task: asyncio.Task[None] | None = None

    async def _async_start(self) -> None:
        from core.interfaces.wechat.client import WechatClient
        from core.interfaces.wechat.inbound import InboundHandler
        from core.interfaces.wechat.outbound import OutboundSender
        from core.interfaces.wechat.poller import Poller
        from core.interfaces.wechat.typing import TypingManager

        account = load_account(self.cfg.id)
        if not account.has_token():
            self.ready = False
            logger.warning(
                f"[wechat/service] 账号 {self.cfg.label or self.cfg.id} 尚未扫码登录，微信接入端不启动"
            )
            return

        # 登录时服务端可能把接入点换到别的机房，以账号凭证里的为准。
        # cfg 是本账号独立实例（§3.4），改写不会串到别的账号。
        if account.base_url:
            self.cfg.base_url = account.base_url

        client = WechatClient(self.cfg, token=account.bot_token)
        tokens = ContextTokenStore(
            max_age_seconds=self.cfg.context_token_max_age_seconds,
            budget=self.cfg.context_message_budget,
        )
        runtime = _build_runtime(
            account_id=self.cfg.id,
            cfg=self.cfg,
            account=account,
            tokens=tokens,
            client=client,
            loop=asyncio.get_running_loop(),
        )
        runtime.typing = TypingManager(self.cfg, client)
        runtime.outbound = OutboundSender(self.cfg, client, tokens)

        owner = OwnerTracker(runtime.state, log_tag="wechat")
        handler = InboundHandler(runtime, owner)
        poller = Poller(runtime, handler)

        self.runtime = runtime
        self.poller = poller
        self._poll_task = asyncio.create_task(self._run_poller(poller))
        self.ready = True
        logger.info(f"[wechat/service] 账号 {self.cfg.label or self.cfg.id} 已启动，开始长轮询")

    async def _run_poller(self, poller) -> None:
        """跑长轮询；登录失效时给出可操作的提示而不是抛栈。"""
        try:
            await poller.run()
        except WechatAuthError:
            logger.error(
                f"[wechat/service] 账号 {self.cfg.id} 登录已失效，请到设置页重新扫码登录"
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(f"[wechat/service] 账号 {self.cfg.id} 长轮询异常退出")
        finally:
            self.ready = False
            # 轮询协程退出后宿主 loop 仍在 run_forever；不主动 stop 会泄漏
            # 线程 + loop + httpx 连接池，下一次 start_accounts 还会再起一个。
            # stop() 主动停止时 _async_stop 正在收尾，不能再排一次 loop.stop，
            # 否则 run_until_complete(_async_stop) 会被提前打断。
            if not self._stopping:
                self.request_loop_stop()

    async def _async_stop(self) -> None:
        if self.poller is not None:
            with suppress(Exception):
                await self.poller.stop()
        if self._poll_task is not None:
            self._poll_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._poll_task
            self._poll_task = None
        runtime = self.runtime
        if runtime is not None:
            if runtime.typing is not None:
                with suppress(Exception):
                    await runtime.typing.stop_all()
            if runtime.client is not None:
                with suppress(Exception):
                    await runtime.client.aclose()
        self.runtime = None
        self.poller = None


def _build_runtime(*, account_id, cfg, account, tokens, client, loop):
    """装配运行时容器（单独一层便于测试替换 client）。"""
    from core.interfaces.wechat.runtime import WechatRuntime

    return WechatRuntime(
        account_id=account_id,
        cfg=cfg,
        state=load_account_state(account_id),
        account=account,
        tokens=tokens,
        loop=loop,
        client=client,
    )


# ─── 模块级启停（幂等；account_id 为 None 时作用于全部账号） ──────────


def start_wechat_interface(account_id: str | None = None) -> bool:
    """启动微信接入端：启动所有（或指定）enabled 且已扫码登录的账号。

    返回是否至少启动了一个账号。未启用 / 未登录 / 已在跑的账号静默跳过。
    """

    def _not_ready(cfg) -> str | None:
        if load_account(cfg.id).has_token():
            return None
        return "已启用但尚未扫码登录"

    def _idle_hint() -> str:
        accounts = load_wechat_accounts()
        if not accounts:
            return "wechat 段无账号，跳过启动"
        if not any(a.enabled for a in accounts):
            return "无 enabled 账号，跳过启动"
        return ""

    return start_accounts(
        account_id=account_id,
        hosts=_hosts,
        lock=_lock,
        load_accounts=load_wechat_accounts,
        host_cls=WechatHost,
        not_ready=_not_ready,
        log_tag="wechat",
        idle_hint=_idle_hint,
    )


def stop_wechat_interface(account_id: str | None = None) -> None:
    """停止微信接入端（幂等）。account_id 为 None 时停止全部。"""
    stop_accounts(account_id=account_id, hosts=_hosts, lock=_lock, log_tag="wechat")


def wechat_interface_running(account_id: str | None = None) -> bool:
    """是否有账号在跑。account_id 为 None 时指「任一账号」。"""
    return accounts_running(account_id=account_id, hosts=_hosts, lock=_lock)


def deliver_wechat_text(account_id: str, user_id: str, text: str) -> bool:
    """后台唤醒回合向微信私聊推送文本（复用 context_token 与 defer 队列）。"""
    with _lock:
        host = _hosts.get(account_id)
    rt = getattr(host, "runtime", None) if host is not None else None
    if rt is None or rt.outbound is None or rt.loop is None or rt.loop.is_closed():
        return False
    from core.interfaces.wechat.sanitize import sanitize_wechat_text
    from core.text_chunk import chunk_markdown

    clean = sanitize_wechat_text(text)
    chunks = chunk_markdown(clean, limit=rt.cfg.text_chunk_limit)
    if not chunks:
        return False

    async def _send() -> bool:
        for chunk in chunks:
            if not await rt.outbound.send_text(user_id, chunk, reserve=0):
                return False
        return True

    try:
        return bool(
            asyncio.run_coroutine_threadsafe(_send(), rt.loop).result(timeout=60))
    except Exception as e:  # noqa: BLE001 —— 推送失败只记日志
        logger.warning(f"[wechat/service] 主动推送失败（account={account_id}）：{e}")
        return False
