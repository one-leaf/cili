"""会话注册表：接口无关的 SessionRunner 池 + 运行认领 + Attachment 记录。

从 ``web/deps.py`` 下沉，使各接入端（Web / QQ / ...）共享同一份 runner 池与
会话运行权认领逻辑。原先这些状态被 web 独占，第二个接入端只能反向依赖 web
或复制一份池子（导致会话无法真正共享）。

生命周期：当前仍以 LRU 淘汰为主（``evict_idle``），Attachment 仅作记录；
待接入端显式 attach/detach 后（D 阶段）再切换为引用计数驱动。
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from core.attachment import Attachment
from core.config import load_config
from core.teen.teen_mode import get_teen_mode

from .session import SessionStore, session_key, split_session_key

if TYPE_CHECKING:  # 仅类型标注：runner 类在 session_runner，运行期导入会成环
    from .session_runner import SessionRunner

# Attachment 定义在 core/attachment.py（接口层唯一的共享抽象）；
# 此处再导出，避免打断既有 ``from .session_registry import Attachment`` 调用方。
__all__ = ["Attachment", "HostedSession", "SessionRegistry", "registry", "session_key"]

logger = logging.getLogger(__name__)

DEFAULT_MAX_RUNNERS = 20

# runner 构造由装配点注入（core.session.session_runner 定义类后自注册），
# 本模块不 import session_runner——否则 session_registry ↔ session_runner 成环。
_runner_factory: Callable[..., Any] | None = None


def set_runner_factory(factory: Callable[..., Any]) -> None:
    """装配点调用：登记 master runner 构造函数（签名同 SessionRunner.__init__）。"""
    global _runner_factory
    _runner_factory = factory


def new_runner(**kwargs) -> "SessionRunner":
    """按已注册的工厂构造 SessionRunner（不 import 具体类，避免与 workflows 等成环）。"""
    if _runner_factory is None:
        raise RuntimeError("session_registry: runner 工厂未注册（需先 from . import session_runner）")
    return _runner_factory(**kwargs)


@dataclass
class HostedSession:
    """注册表托管的一个会话：runner 实例 + 附着的接入端集合。"""
    key: str
    runner: SessionRunner
    attachments: dict[str, Attachment] = field(default_factory=dict)


class SessionRegistry:
    """master runner 池：懒创建、LRU 淘汰、运行权认领、接口附着。"""

    def __init__(self, max_runners: int = DEFAULT_MAX_RUNNERS):
        self.max_runners = max_runners
        self._hosted: dict[str, HostedSession] = {}
        self._access: dict[str, float] = {}
        # 执行中认领（防 send_message / answer_ask_user 并发双循环改写 messages）
        self._claims: set[str] = set()
        self._claims_lock = threading.Lock()
        # 接入端对注册表做多步操作（如遍历重载配置、删除工作区）时持此锁。
        # 必须用 threading 锁而非 asyncio.Lock（P0-2）：Web/QQ/WeChat 三个独立
        # event loop 共用本注册表，asyncio.Lock 被占用时另一 loop 的获取会抛
        # "is bound to a different event loop"（竞争路径触发，实测确认）。
        # 临界区内不得出现 await；调用方的 `async with` 已全部改为 `with`。
        self.lock = threading.RLock()
        # 保护 _hosted/_access/_attachment_index 的同步变更。
        # 不能用 asyncio.Lock：remove/attach/detach 等同步方法（含非事件循环
        # 线程调用）无法 await；临界区内不得出现 await。
        self._data_lock = threading.RLock()
        self._attachment_index: dict[str, str] = {}  # attachment_id -> session_key

    # ---------- 查询 ----------

    def get(self, key: str) -> SessionRunner | None:
        hosted = self._hosted.get(key)
        return hosted.runner if hosted else None

    def keys(self) -> list[str]:
        return list(self._hosted.keys())

    def items(self) -> list[tuple[str, SessionRunner]]:
        return [(k, h.runner) for k, h in self._hosted.items()]

    def __len__(self) -> int:
        return len(self._hosted)

    def __contains__(self, key: str) -> bool:
        return key in self._hosted

    # ---------- 生命周期 ----------

    async def get_or_create(
        self,
        workspace_uuid: str,
        session_id: str,
        workspace_dir: str,
        *,
        on_create: Callable[[SessionRunner], None] | None = None,
    ) -> SessionRunner:
        """取回或懒创建 runner。

        ``on_create`` 在新建 runner 时回调一次（接入端用于绑定 default_sink 等）。
        调用方负责 workspace 存在性校验（接口相关，不在此层）。

        青少年模式：受限工作区在此做接口无关的兜底拦截（Web / QQ / 微信 /
        cron 共用此池，逐个入口挂守卫必有遗漏，这里是最后防线）。
        """
        get_teen_mode().guard_workspace(workspace_uuid, source="registry")
        from core.ws.workspace_migration_state import is_workspace_migrating

        if is_workspace_migrating(workspace_uuid):
            raise RuntimeError("工作区数据迁移中，请稍后重试")
        key = session_key(workspace_uuid, session_id)

        # 快路径：已存在就直接返回，不碰重量级构造
        with self._data_lock:
            if key in self._hosted:
                self._access[key] = time.time()
                return self._hosted[key].runner

        # 读配置、加载会话、建工具、on_create 都可能做磁盘/网络 IO，必须在锁外；
        # 同时放到线程池，避免阻塞调用方的宿主事件循环（cron/QQ/微信）。
        self.evict_idle()

        new_session: list[bool] = []

        def _build_runner() -> "SessionRunner":
            config = load_config()
            from core.ws.workspaces import get_workspace_sessions_dir

            from .session_format import is_session_dir

            sessions_dir = get_workspace_sessions_dir(workspace_uuid)
            target_dir = sessions_dir / session_id
            existed = is_session_dir(target_dir)
            store = (
                SessionStore.load_session(session_id, sessions_dir) if existed else None
            )
            if store is None:
                store = SessionStore(session_id, sessions_dir)
                store.name = f"Session {session_id[:8]}"
                store.save(force=True)
            # 直接以目标会话构造，避免先加载「最新会话」再切换：构造期的
            # pending hub 绑定 / 崩溃恢复会误伤那个正在运行的会话。
            built = new_runner(
                config=config, role="master", cwd=workspace_dir,
                workspace_uuid=workspace_uuid, initial_session=store,
            )
            new_session.append(store is not None and not existed)
            if on_create is not None:
                on_create(built)
            return built

        runner = await asyncio.to_thread(_build_runner)

        # 只有登记是临界区；并发双构造时丢弃后到的 runner，避免资源泄漏。
        with self.lock:
            with self._data_lock:
                self._access[key] = time.time()
                if key in self._hosted:
                    try:
                        runner.close()
                    except Exception:
                        pass
                    winner = self._hosted[key].runner
                    self._ensure_pending_hub_registered(winner)
                    return winner
                self._register_mailbox(runner, session_id)
                self._hosted[key] = HostedSession(key=key, runner=runner)
                self._ensure_pending_hub_registered(runner)
        self._emit_session_lifecycle(runner, "session/start",
                                     reason="new" if new_session[0] else "resume")
        return runner

    def register_hosted(
        self,
        workspace_uuid: str,
        session_id: str,
        runner: SessionRunner,
        *,
        claim: bool = False,
        reason: str = "hosted",
    ) -> str:
        """Register an externally created runner (e.g. a fork or hosted branch).

        ``reason`` 原样进入 ``session/start`` 载荷：``fork``（分支副本）/ ``hosted``
        （工作流等宿主自建的 runner）。
        """
        get_teen_mode().guard_workspace(workspace_uuid, source="registry")
        from core.ws.workspace_migration_state import is_workspace_migrating

        if is_workspace_migrating(workspace_uuid):
            raise RuntimeError("工作区数据迁移中，请稍后重试")
        key = session_key(workspace_uuid, session_id)
        with self._data_lock:
            self.evict_idle()
            self._hosted[key] = HostedSession(key=key, runner=runner)
            self._access[key] = time.time()
            if claim:
                with self._claims_lock:
                    self._claims.add(key)
        self._emit_session_lifecycle(runner, "session/start", reason=reason)
        return key

    @staticmethod
    def _emit_session_lifecycle(runner: Any, hook: str, **payload: Any) -> None:
        """分发会话级生命周期钩子（emit；无监听器零影响）。

        钩子总线在 runner 上，注册表本身不持有总线；测试替身（SimpleNamespace）
        没有该属性时静默跳过。
        """
        bus = getattr(runner, "_hook_bus", None)
        if bus is None:
            return
        try:
            bus.emit(hook, state=runner, exec_id=getattr(runner, "_exec_id", ""), **payload)
        except Exception:  # noqa: BLE001 —— 生命周期观察点不得影响会话创建
            logger.exception("[SessionRegistry] %s 分发失败", hook)

    @staticmethod
    def _ensure_pending_hub_registered(runner: Any) -> None:
        """并发双构造后确保胜出 runner 的 hub 已登记（败者 close 会撤销自己的）。"""
        try:
            from core.pending.lookup import get_hub, register_hub

            hub = getattr(runner, "pending_hub", None)
            key = str(getattr(runner, "pending_session_key", "") or "")
            if hub is not None and key and get_hub(key) is not hub:
                register_hub(key, hub, owner=runner)
        except Exception:  # noqa: BLE001 —— 登记失败不阻断会话返回
            logger.debug("[SessionRegistry] 登记 pending hub 失败", exc_info=True)

    def _attach_requested_session(self, runner: SessionRunner, session_id: str) -> None:
        """把 runner 从默认会话切到请求的 session_id（已存在则加载，否则新建）。"""
        if session_id == runner.current_session_id:
            return
        from .session_format import is_session_dir

        session_dir = runner.sessions_dir / session_id
        if is_session_dir(session_dir):
            runner.switch_session(session_id)
            logger.info(f"Loaded existing session: {session_id}")
            return
        # 新会话：为请求的 id 直接新建 SessionStore 并立即落盘，
        # 避免默认会话 index.json 不迁移、旧目录 rmdir 静默失败残留（W15）
        old_session_dir = runner.session.session_dir
        new_store = SessionStore(session_id, runner.sessions_dir)
        new_store.name = f"Session {session_id[:8]}"
        new_store.save(force=True)  # 新会话首次落盘：跳过脏标记短路
        runner.attach_session(new_store)
        # 删除空的旧默认会话目录，避免孤立目录（仅当目录确实为空时）
        if old_session_dir.exists() and old_session_dir != new_store.session_dir:
            try:
                if not any(old_session_dir.iterdir()):
                    old_session_dir.rmdir()
            except OSError:
                pass
        logger.info(f"Creating new session: {session_id}")

    def _register_mailbox(self, runner: SessionRunner, session_id: str) -> None:
        """注册会话到 AgentMailbox（支持跨会话消息传递）。"""
        try:
            from core.agent_mailbox import get_agent_mailbox
            mbus = get_agent_mailbox()
            mbus.register_session(session_id, runner.session.name)
            mbus.register_agent(session_id, session_id)
        except Exception as e:
            logger.warning(f"Failed to register session with AgentMailbox: {e}")

    def evict_idle(self) -> None:
        """超过上限时淘汰最久未访问的非运行中 runner。

        跳过已 claim 但尚未进入 is_running 的 runner —— 否则会在「认领成功」
        与「循环真正启动」之间的窗口里把它淘汰掉。
        """
        evicted: list[HostedSession] = []
        with self._data_lock:
            # 快照、选择与 pop 全程持 _claims_lock：claim() 需拿同一把锁，无法
            # 插进「快照之后、pop 之前」的窗口（TOCTOU，审查 P1-31）。pop 前
            # 再显式复核目标 key，防御未来重构重新拉开窗口。
            # 循环淘汰直至回落上限（审查 P1-3：一次只淘汰一个，突发负载后会
            # 长期超限）
            from core.pending.lookup import has_live_pending

            with self._claims_lock:
                while len(self._hosted) > self.max_runners:
                    idle_keys = [
                        k for k, h in self._hosted.items()
                        if k not in self._claims
                        and not h.runner.is_running()
                        and not has_live_pending(h.runner)
                    ]
                    if not idle_keys:
                        break
                    oldest = min(idle_keys, key=lambda k: self._access.get(k, 0))
                    if oldest in self._claims:
                        break
                    logger.info(f"[master runner LRU] 淘汰闲置 master runner: {oldest}")
                    hosted = self._hosted.pop(oldest)
                    self._access.pop(oldest, None)
                    for aid in list(hosted.attachments):
                        self._attachment_index.pop(aid, None)
                    evicted.append(hosted)
        for hosted in evicted:
            try:
                hosted.runner.cleanup()
            except Exception as e:
                logger.warning(f"[master runner LRU] 清理被淘汰的 master runner 失败: {e}")

    def remove(self, key: str) -> SessionRunner | None:
        """移除并清理单个会话（供删除会话使用）。"""
        # 移除会话必须同时释放执行权；否则后台 runner（如子代理）
        # 结束时移除自己后，_claims 永久残留，用户后续消息只能排队而无人消费。
        with self._claims_lock:
            self._claims.discard(key)
        with self._data_lock:
            hosted = self._hosted.pop(key, None)
            self._access.pop(key, None)
            if hosted is None:
                return None
            for aid in list(hosted.attachments):
                self._attachment_index.pop(aid, None)
        # session/end 必须在 cleanup 之前发：cleanup 之后 runner 不再可用。
        self._emit_session_lifecycle(hosted.runner, "session/end", reason="removed")
        try:
            hosted.runner.cleanup()
        except Exception as e:
            logger.warning(f"[SessionRegistry] 清理 runner {key} 失败: {e}")
        return hosted.runner

    def remove_workspace(self, workspace_uuid: str) -> None:
        """移除某工作区的全部会话（供删除/重置工作区使用）。

        冻结 / 删除 / 迁移前先取消并唤醒每个会话的 live pending，再摘除 runner。
        """
        from .pending_lifecycle import cancel_pending_for_runner, wait_runner_idle

        prefix = f"{workspace_uuid}:"
        with self._data_lock:
            keys = [k for k in self._hosted if k.startswith(prefix)]
        for key in keys:
            runner = self.get(key)
            if runner is not None:
                cancel_pending_for_runner(runner, source="workspace")
                stop = getattr(runner, "stop", None)
                if callable(stop):
                    try:
                        stop()
                    except Exception:  # noqa: BLE001 —— 停止失败仍继续移除
                        pass
                wait_runner_idle(runner, timeout=1.0)
            self.remove(key)

    def shutdown_all(self) -> None:
        """停止并清理全部 runner（供各接入端进程退出时调用）。

        关闭协议：先对全部 runner 发停止并唤醒 pending / 协调器 → 限时等待回合线程
        把取消结果配对落盘 → 再 cleanup（避免 cleanup 关闭资源早于等待线程收尾）。
        """
        with self._data_lock:
            hosted_list = list(self._hosted.items())
            self._hosted.clear()
            self._access.clear()
            self._attachment_index.clear()
        for key, hosted in hosted_list:
            try:
                hosted.runner.stop()
            except Exception as e:
                logger.warning(f"[SessionRegistry] 停止 master runner {key} 失败: {e}")
        try:
            from core.platform.thread_launcher import wait_for_threads

            wait_for_threads(timeout=3.0)
        except Exception:  # noqa: BLE001 —— 等待线程失败不阻断清理
            logger.debug("[SessionRegistry] 等待回合线程失败", exc_info=True)
        for key, hosted in hosted_list:
            try:
                hosted.runner.cleanup()
            except Exception as e:
                logger.warning(f"[SessionRegistry] 清理 master runner {key} 失败: {e}")

    # ---------- 运行权认领 ----------

    def claim(self, key: str) -> bool:
        """原子认领会话执行权（关闭 is_running 检查到 run 启动之间的 TOCTOU 窗口）。"""
        with self._claims_lock:
            if key in self._claims:
                return False
            runner = self.get(key)
            if runner is not None and runner.is_running():
                return False
            self._claims.add(key)
            return True

    def release(self, key: str) -> None:
        with self._claims_lock:
            self._claims.discard(key)

    def is_idle(self, key: str) -> bool:
        with self._claims_lock:
            if key in self._claims:
                return False
            runner = self.get(key)
            if runner is not None and runner.is_running():
                return False
            return True

    def any_running(self) -> bool:
        """是否存在已认领运行权或正在运行的会话（升级自动重启的空闲判定）。

        claims 命中即视为忙——覆盖「已认领但尚未进入 is_running」的窗口；
        否则逐个检查 runner 的 is_running。
        """
        with self._claims_lock:
            if self._claims:
                return True
        return any(h.runner.is_running() for h in list(self._hosted.values()))

    def running_session_ids(self, workspace_uuid: str) -> set[str]:
        """某工作区内正在执行的会话 id 集合（侧栏活动标记用，只读）。

        口径与 ``any_running`` 一致：认领即算忙，覆盖「已认领但尚未进入
        is_running」的窗口。

        两把锁分别取、不嵌套：``remove()`` 是 claims→data、``evict_idle()`` 是
        data→claims，嵌套取锁会形成锁序反转死锁；轮询端点每 5s 调到，不能冒这
        个险。分两次取快照的窗口里 runner 被淘汰只会让标记晚 5s 消失或提前消失，
        对 UI 无影响。``is_running()`` 只读一个 bool，放锁外调用。
        """
        prefix = f"{workspace_uuid}:"
        with self._claims_lock:
            claimed = {k for k in self._claims if k.startswith(prefix)}
        with self._data_lock:
            hosted = list(self._hosted.items())
        running = {
            k for k, h in hosted if k.startswith(prefix) and h.runner.is_running()
        }
        return {split_session_key(k)[1] for k in claimed | running}

    # ---------- Attachment（多接口附着；D 阶段接入路由） ----------

    def attach(
        self,
        key: str,
        interface: str,
        attachment_id: str,
        meta: dict | None = None,
    ) -> Attachment:
        with self._data_lock:
            hosted = self._hosted.get(key)
            if hosted is None:
                raise KeyError(f"Session not hosted: {key}")
            att = Attachment(
                attachment_id=attachment_id,
                interface=interface,
                session_key=key,
                meta=dict(meta or {}),
            )
            hosted.attachments[attachment_id] = att
            self._attachment_index[attachment_id] = key
            return att

    def detach(self, attachment_id: str) -> None:
        with self._data_lock:
            key = self._attachment_index.pop(attachment_id, None)
            if key is None:
                return
            hosted = self._hosted.get(key)
            if hosted is not None:
                hosted.attachments.pop(attachment_id, None)

    def attachments(self, key: str) -> list[Attachment]:
        hosted = self._hosted.get(key)
        return list(hosted.attachments.values()) if hosted else []


# 模块级单例（各接入端共享同一份 runner 池）
registry = SessionRegistry()
