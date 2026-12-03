"""应用上下文：集中持有各全局单例的启动/关闭。

原先单例的创建/启动/停止点横跨 ``main.py``、``web_api.lifespan`` 与各模块的
懒初始化（例如 cron 在 ``main.py`` 启动、却在 ``web_api`` 关闭），加入第二个
接入端后「谁启动 cron / 谁关浏览器」没有明确归属。这里统一为
``startup()`` / ``shutdown()``，各接入端进程都调用它（幂等，可重复调用）。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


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

        # 节点身份必须最先就绪：cron owner、课件记录、prompt 和后续布局迁移都依赖它。
        try:
            from core.node_identity import ensure_node_identity
            ensure_node_identity()
        except Exception as e:
            logger.warning(f"[AppContext] 初始化节点身份失败: {e}")

        # 布局迁移必须在任何会读写 .cili 的服务之前；失败停止启动，避免混合状态。
        from core.layout_migration import ensure_layout_migrated
        ensure_layout_migrated()

        # 旧 MEMORY.md 索引已废弃：备份后一次性删除（幂等）。
        try:
            from core.memory_service import cleanup_legacy_index
            cleanup_legacy_index()
        except Exception as e:
            logger.warning(f"[AppContext] 清理旧记忆索引失败: {e}")

        # 记忆月度维护检查（后台，每 6 小时；共享 lease 决定执行者）
        try:
            from core.memory_service import schedule_maintenance_check
            schedule_maintenance_check()
        except Exception as e:
            logger.warning(f"[AppContext] 启动记忆维护检查失败: {e}")

        # 浏览器服务实例（Playwright 延迟到首次操作时启动）
        try:
            from core.browser_service import get_service
            get_service()
        except Exception as e:
            logger.warning(f"[AppContext] 初始化浏览器服务失败: {e}")

        # AgentMailbox 单例
        try:
            from core.agent_mailbox import start_agent_mailbox
            start_agent_mailbox()
        except Exception as e:
            logger.warning(f"[AppContext] 启动 AgentMailbox 失败: {e}")

        # 教材数据包后台同步（cili-data Release；失败只告警，不影响启动）
        try:
            from core.textbooks.pack_sync import start_background as start_pack_sync
            start_pack_sync()
        except Exception as e:
            logger.warning(f"[AppContext] 启动教材数据同步失败: {e}")

        # 组织托管：已保存会话时后台静默恢复/同步（延迟启动，不阻塞启动）
        try:
            from core.org import get_org_service
            get_org_service().startup()
        except Exception as e:
            logger.warning(f"[AppContext] 启动组织同步失败: {e}")

        # Cron 调度器
        try:
            from core.cron import start_scheduler
            start_scheduler()
        except Exception as e:
            logger.warning(f"[AppContext] 启动 cron 调度器失败: {e}")

        # 审批看门狗：过期审批结算 + Web 端自动恢复
        try:
            from core.approval_watchdog import start_approval_watchdog
            start_approval_watchdog()
        except Exception as e:
            logger.warning(f"[AppContext] 启动审批看门狗失败: {e}")

        # 终端接入端能力档案：TUI 是纯客户端（cli.cmd），不驻留服务端进程，
        # 没有 start 函数可走——能力档案在此用 import 副作用注册，set_turn_interface("cli")
        # 的回合才能按 TUI 渲染 Response Surface（否则警告「未知接口」并按未声明处理）
        try:
            import clients.cli.profile  # noqa: F401
        except Exception as e:
            logger.warning(f"[AppContext] 注册 TUI 能力档案失败: {e}")

        # QQ 接入端（未启用 / 未装 SDK 时静默跳过；放最后——回合会用到上面的单例）
        try:
            from interfaces.qq import start_qq_interface
            if start_qq_interface():
                logger.info("[AppContext] QQ 接入端已启动")
        except Exception as e:
            logger.warning(f"[AppContext] 启动 QQ 接入端失败: {e}")

        # 微信接入端（未启用 / 未扫码登录时静默跳过）
        try:
            from interfaces.wechat import start_wechat_interface
            if start_wechat_interface():
                logger.info("[AppContext] 微信接入端已启动")
        except Exception as e:
            logger.warning(f"[AppContext] 启动微信接入端失败: {e}")

        # 邮件接入端（未启用 / 配置不完整时静默跳过）
        try:
            from interfaces.email import start_email_interface
            if start_email_interface():
                logger.info("[AppContext] 邮件接入端已启动")
        except Exception as e:
            logger.warning(f"[AppContext] 启动邮件接入端失败: {e}")

    # ---------- 关闭 ----------

    def shutdown(self) -> None:
        """停止全部单例并清理 runner 池（幂等）。"""
        if self._shutdown:
            return
        self._shutdown = True

        for name, stop in (
            ("流式线程池", self._stop_stream_executor),
            ("QQ 接入端", self._stop_qq),
            ("微信接入端", self._stop_wechat),
            ("邮件接入端", self._stop_email),
            ("AgentMailbox", self._stop_mailbox),
            ("浏览器服务", self._stop_browser),
            ("MCP provider", self._stop_mcp),
            ("cron 调度器", self._stop_cron),
            ("审批看门狗", self._stop_approval_watchdog),
            ("组织同步", self._stop_org),
            ("ChatGPT OAuth 登录", self._stop_chatgpt_oauth),
        ):
            try:
                stop()
            except Exception as e:
                logger.warning(f"[AppContext] 停止{name}失败: {e}")

        # runner 池（master runner 实例）
        try:
            from core.session_registry import registry
            logger.info(f"[AppContext] 正在关闭，清理 {len(registry)} 个 master runner...")
            registry.shutdown_all()
        except Exception as e:
            logger.warning(f"[AppContext] 清理 runner 池失败: {e}")
        logger.info("[AppContext] 资源清理完成")

    @staticmethod
    def _stop_mailbox() -> None:
        from core.agent_mailbox import stop_agent_mailbox
        stop_agent_mailbox()

    @staticmethod
    def _stop_stream_executor() -> None:
        from core.stream_executor import shutdown_stream_executor
        shutdown_stream_executor()

    @staticmethod
    def _stop_qq() -> None:
        from interfaces.qq import stop_qq_interface
        stop_qq_interface()

    @staticmethod
    def _stop_wechat() -> None:
        from interfaces.wechat import stop_wechat_interface
        stop_wechat_interface()

    @staticmethod
    def _stop_email() -> None:
        from interfaces.email import stop_email_interface
        stop_email_interface()

    @staticmethod
    def _stop_browser() -> None:
        from core.browser_service import stop_browser_service
        stop_browser_service()

    @staticmethod
    def _stop_mcp() -> None:
        from core.mcp_client import stop_mcp_provider
        stop_mcp_provider()

    @staticmethod
    def _stop_cron() -> None:
        from core.cron import stop_scheduler
        stop_scheduler()

    @staticmethod
    def _stop_approval_watchdog() -> None:
        from core.approval_watchdog import stop_approval_watchdog
        stop_approval_watchdog()

    @staticmethod
    def _stop_org() -> None:
        from core.org import get_org_service
        get_org_service().shutdown()

    @staticmethod
    def _stop_chatgpt_oauth() -> None:
        from core.llm.chatgpt_oauth import shutdown_login, shutdown_tokens
        shutdown_login()
        shutdown_tokens()


# 模块级单例（各接入端共享）
app_context = AppContext()
