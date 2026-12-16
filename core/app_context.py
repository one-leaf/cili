"""应用上下文：集中持有各全局单例的启动/关闭。

原先单例的创建/启动/停止点横跨 ``main.py``、``web_api.lifespan`` 与各模块的
懒初始化（例如 cron 在 ``main.py`` 启动、却在 ``web_api`` 关闭），加入第二个
接入端后「谁启动 cron / 谁关浏览器」没有明确归属。这里统一为
``startup()`` / ``shutdown()``，各接入端进程都调用它（幂等，可重复调用）。

生命周期由 ``_SERVICES`` 规格表驱动：启动按表顺序，关闭先停接入端、再清理
runner 池、其余按启动逆序停止；新增服务只需在表里加一行。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


def _lazy(module: str, attr: str, *args: Any, **kwargs: Any) -> Callable[[], Any]:
    """延迟导入并调用 ``module.attr``（装配期不拉业务模块）。"""
    def invoke() -> Any:
        from importlib import import_module

        return getattr(import_module(module), attr)(*args, **kwargs)

    return invoke


def _lazy_factory(module: str, factory: str, method: str) -> Callable[[], Any]:
    """延迟导入 ``module.factory().method()``（如组织托管的 get/save 单例）。"""
    def invoke() -> Any:
        from importlib import import_module

        return getattr(getattr(import_module(module), factory)(), method)()

    return invoke


def _stop_chatgpt_oauth() -> None:
    from core.llm.chatgpt_oauth import shutdown_login, shutdown_tokens

    shutdown_login()
    shutdown_tokens()


@dataclass(frozen=True)
class _LifecycleEntry:
    name: str
    start: Callable[[], Any] | None = None
    stop: Callable[[], Any] | None = None
    fatal: bool = False
    ingress: bool = False          # 接入端：关闭时先停，不再接收新回合
    log_started: str | None = None  # start() 返回真值时记录该日志
    no_stop: str = ""              # 无 stop 的原因（一次性初始化 / daemon 线程）


# 启动顺序即表序；关闭时接入端优先，其余逆序。
_SERVICES: tuple[_LifecycleEntry, ...] = (
    _LifecycleEntry(
        "节点身份",
        start=_lazy("core.platform.node_identity", "ensure_node_identity"),
        no_stop="一次性初始化",
    ),
    _LifecycleEntry(
        "布局迁移",
        start=_lazy("core.ws.layout_migration", "ensure_layout_migrated"),
        fatal=True,
        no_stop="一次性迁移",
    ),
    _LifecycleEntry(
        "旧记忆索引清理",
        start=_lazy("core.memory.memory_service", "cleanup_legacy_index"),
        no_stop="一次性清理",
    ),
    _LifecycleEntry(
        "记忆月度维护",
        start=_lazy("core.memory.memory_service", "schedule_maintenance_check"),
        no_stop="daemon 线程自动退出",
    ),
    _LifecycleEntry(
        "浏览器服务",
        start=_lazy("core.browser.browser_service", "get_service"),
        stop=_lazy("core.browser.browser_service", "stop_browser_service"),
    ),
    _LifecycleEntry(
        "AgentMailbox",
        start=_lazy("core.agent_mailbox", "start_agent_mailbox"),
        stop=_lazy("core.agent_mailbox", "stop_agent_mailbox"),
    ),
    _LifecycleEntry(
        "教材数据同步",
        start=_lazy("core.textbooks.pack_sync", "start_background"),
        no_stop="daemon 线程自动退出",
    ),
    _LifecycleEntry(
        "组织同步",
        start=_lazy_factory("core.org", "get_org_service", "startup"),
        stop=_lazy_factory("core.org", "get_org_service", "shutdown"),
    ),
    _LifecycleEntry(
        "Cron 调度器",
        start=_lazy("core.cron", "start_scheduler"),
        stop=_lazy("core.cron", "stop_scheduler"),
    ),
    _LifecycleEntry(
        "审批看门狗",
        start=_lazy("core.approval.approval_watchdog", "start_approval_watchdog"),
        stop=_lazy("core.approval.approval_watchdog", "stop_approval_watchdog"),
    ),
    _LifecycleEntry(
        "QQ 接入端",
        start=_lazy("core.interfaces.qq", "start_qq_interface"),
        stop=_lazy("core.interfaces.qq", "stop_qq_interface"),
        ingress=True,
        log_started="[AppContext] QQ 接入端已启动",
    ),
    _LifecycleEntry(
        "微信接入端",
        start=_lazy("core.interfaces.wechat", "start_wechat_interface"),
        stop=_lazy("core.interfaces.wechat", "stop_wechat_interface"),
        ingress=True,
        log_started="[AppContext] 微信接入端已启动",
    ),
    _LifecycleEntry(
        "邮件接入端",
        start=_lazy("core.interfaces.email", "start_email_interface"),
        stop=_lazy("core.interfaces.email", "stop_email_interface"),
        ingress=True,
        log_started="[AppContext] 邮件接入端已启动",
    ),
)

# 懒启动的外部服务：启动期不主动拉起，但关闭时仍需收尾。
_STOP_ONLY_SERVICES: tuple[_LifecycleEntry, ...] = (
    _LifecycleEntry(
        "MCP provider",
        stop=_lazy("core.mcp.mcp_client", "stop_mcp_provider"),
    ),
    _LifecycleEntry(
        "流式线程池",
        stop=_lazy("core.stream_executor", "shutdown_stream_executor"),
    ),
    _LifecycleEntry(
        "ChatGPT OAuth 登录",
        stop=_stop_chatgpt_oauth,
    ),
)


class AppContext:
    """接口无关的应用级单例生命周期。"""

    def __init__(self) -> None:
        self._started = False
        self._shutdown = False

    # ---------- 启动 ----------

    def startup(self) -> None:
        """启动接口无关的服务（幂等）。"""
        if self._started:
            return
        self._started = True

        for entry in _SERVICES:
            if entry.start is None:
                continue
            try:
                result = entry.start()
                if entry.log_started and result:
                    logger.info(entry.log_started)
            except Exception as e:
                if entry.fatal:
                    logger.warning(f"[AppContext] 启动{entry.name}失败: {e}")
                    raise
                logger.warning(f"[AppContext] 启动{entry.name}失败: {e}")

    # ---------- 关闭 ----------

    @staticmethod
    def _stop_entry(entry: _LifecycleEntry) -> None:
        if entry.stop is None:
            return
        try:
            entry.stop()
        except Exception as e:
            logger.warning(f"[AppContext] 停止{entry.name}失败: {e}")

    def shutdown(self) -> None:
        """停止接入端、清理 runner 池并收尾各单例（幂等）。"""
        if self._shutdown:
            return
        self._shutdown = True

        # 1. 先停接入端（逆序）：不再接收新回合。
        for entry in reversed(_SERVICES):
            if entry.ingress:
                self._stop_entry(entry)

        # 2. 结束并保存运行中的 runner（master runner 池）。
        try:
            from core.session.session_registry import registry

            logger.info(f"[AppContext] 正在关闭，清理 {len(registry)} 个 master runner...")
            registry.shutdown_all()
        except Exception as e:
            logger.warning(f"[AppContext] 清理 runner 池失败: {e}")

        # 3. 其余服务按启动逆序停止，最后停懒启动的外部服务。
        for entry in reversed(_SERVICES):
            if not entry.ingress:
                self._stop_entry(entry)
        for entry in _STOP_ONLY_SERVICES:
            self._stop_entry(entry)

        logger.info("[AppContext] 资源清理完成")


# 模块级单例（各接入端共享）
app_context = AppContext()
