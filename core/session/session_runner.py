"""统一 SessionRunner 类：合并原交互式/自主式执行引擎。

行为差异由角色 JSON（core/agents/{role}.json）驱动：
- ``mode=interactive``（master）→ 会话持久化、流式输出、ask_user/审批、可恢复循环
- ``mode=autonomous``（worker/lite）→ pinned 任务消息、自主执行、检查阶段/预算预警/进度持久化

系统提示词由 ``core/prompt/prompt_builder.build_system_prompt()`` 按角色 JSON 的
blocks 完整渲染；完整基线快照（system + active tools schema + user 层 ``user_blocks``）
落盘到 ``{session_dir}/baseline.jsonl``，请求视图在首条可锚定 user 前虚拟注入
``user_blocks``。模型取 ``config.{role}_model or config.model``。
"""

from __future__ import annotations

import copy
import logging
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from core.agent_stats import AgentStats
from core.config import Config
from core.interface_profile import resolve_profile
from core.kernel import Abort, Reject
from core.llm import create_llm_client
from core.llm import server_web_capabilities as capabilities
from core.output_sink import OutputSink, layer_sink
from core.prompt.prompt_builder import USER_LAYER_GENERATORS, build_system_prompt
from core.role_config import load_role
from core.security.runtime import build_permission_stack, build_permission_store_rules
from core.session import baseline
from core.session_runner_runtime import hooks_bridge
from core.session_runner_runtime.events import prepare_turn_boundary
from core.session_runner_runtime.loop import Loop, LoopPolicy
from core.time_utils import now_str
from core.tools import create_tools, get_tool_by_name
from core.tools.base import bind_turn_runtime
from core.tools.permission import (
    META_KEY,
    build_approved_actions_section,
)
from core.tools.registry import ask_user_allowed, workflow_tool_allowed
from core.tools.server_web import SERVER_TOOL_NAMES
from core.turn.exec_state import TERMINAL, ExecPhase, ExecStatus, is_terminal
from core.turn.handoff import user_input_text
from core.ws.workspaces import get_workspace_data_dir, get_workspace_sessions_dir

from .base_session_runner import BaseSessionRunner
from .session import (
    SessionIdentity,
    SessionStore,
    clear_turn_user_intent,
    default_branch_name,
    generate_short_id,
    set_turn_user_intent,
)

# 状态词表：status 只表达生命周期，终态之外一律 running。
# 阶段（phase：running/check/finalizing/done）只用于展示，绝不写进 status。
# 与 ``core.turn.exec_state.TERMINAL`` 同源：之前这里漏了 wrapup，后端词表与
# 前端 TERMINAL_STATUSES 不一致（前端早已把 wrapup 当终态）。
TERMINAL_STATUSES = frozenset(s.value for s in TERMINAL)

logger = logging.getLogger(__name__)


# ─── 接口专属工具（按回合门控） ────────────────────────────────────────
# 只有对应接入端驱动回合时，这些工具才对模型可见。
#
# 为什么门控必须按回合、不能按 runner：runner 创建一次就缓存在
# ``core/session_registry`` 里，而会话在 Web/QQ 之间**共享**——同一个 runner
# 可能这回合被 Web 驱动、下回合被 QQ 驱动。
#
# 为什么非本接口的专属工具要「既不在 active 也不在 deferred」：``tool_search``
# 的 ``deferred_tools`` 就是 ``_deferred_tools``，一旦落进去，模型在 Web 上也能
# 自己把它激活。所以要从可见集合里彻底摘掉。
def _interface_allows(tool, interface: str | None) -> bool:
    """接口专属工具只在声明它的接口回合可见（``Tool.interface_scoped``）。"""
    # 读类属性：测试替身（MagicMock 实例）不会把任意属性伪装成集合
    scoped = getattr(type(tool), "interface_scoped", frozenset())
    if not scoped:
        return True
    return (interface or "") in scoped


def _copy_referenced_tool_outputs(parent_dir: Path, fork_dir: Path,
                                  messages: list[dict]) -> int:
    """把快照消息引用到的外部工具输出文件复制到 fork 会话目录。

    ``tool_result.meta.output_path`` 指向会话根目录的 ``*.json/*.txt``（多模态
    结果与大文本输出）。不复制时 fork 侧会读成「工具正在执行中...」占位：既丢
    内容，也让请求前缀与父会话不同、破坏 prompt cache。只复制父会话目录内的文件。
    """
    root = parent_dir.resolve()
    seen: set[str] = set()
    copied = 0
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            output_path = str((block.get("meta") or {}).get("output_path") or "").strip()
            if not output_path or output_path in seen:
                continue
            seen.add(output_path)
            src = (parent_dir / output_path).resolve()
            if not src.is_relative_to(root) or not src.is_file():
                continue
            dst = fork_dir / output_path
            if dst.exists():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            copied += 1
    return copied


_SR_OPEN = "<system-reminder>"
_SR_CLOSE = "</system-reminder>"


class SessionRunner(BaseSessionRunner):
    """统一 SessionRunner：interactive（master）/ autonomous（worker/lite）由角色配置分叉。"""

    def __init__(
        self,
        config: Config,
        role: str = "master",
        cwd: str | None = None,
        workspace_uuid: str = "",
        task: str = "",
        plan: list[str] | None = None,
        session_dir: Path | None = None,
        stop_check: Callable[[], bool] | None = None,
        exec_id: str = "",
        permission_store=None,
        permission_rules=None,
        max_consecutive_failures: int | None = None,
        delegation_depth: int = 0,
        run_mode: str | None = None,
        master_session_id: str = "",
        initial_session: SessionStore | None = None,
        epoch: int = 1,
        max_epochs: int = 1,
        stats_base: AgentStats | None = None,
        usage_base: dict | None = None,
        parent_model_ref: str | None = None,
    ):
        """Initialize SessionRunner.

        Args:
            config: 全局配置
            role: 角色名（master/worker/lite），决定工具白名单/行为开关/prompt
            cwd: 工作目录
            workspace_uuid: 工作区 UUID
            task: autonomous 模式的任务描述
            plan: autonomous 模式的可选执行计划
            session_dir: autonomous 模式的消息持久化目录
            stop_check: 返回 True 表示父代理已停止
            exec_id: autonomous 模式的执行 ID（作为 session 标识）
            permission_store: autonomous 模式共享的会话级权限存储
            permission_rules: autonomous 模式共享的权限规则引擎（core/security/permission_rules.py）
            max_consecutive_failures: 最大连续失败次数，None 时取角色配置
            delegation_depth: 委派深度（master=0；depth1 子代理仅可委派 lite；depth≥2 不可再委派）
            run_mode: 运行模式覆盖（interactive/autonomous），None 时取角色 JSON 的 mode
            initial_session: interactive 模式直接使用的会话（fork 分支用；跳过加载最新）
            stats_base: 续任前已归档 epoch 的累计统计；首轮为 None
            usage_base: 续任前已归档 epoch 的累计用量（含 per-model 分桶）；首轮为 None
            parent_model_ref: 父 runner 传下的当前模型引用（agent 工具委派时注入），
                与会话元数据覆盖同通道应用；仅在角色未显式配置模型时由调用方传入
        """
        self.role = role
        self.role_cfg = load_role(role, config)
        self.model = config.model_for_role(role)
        self.model_ref: str | None = self._role_model_ref(config)
        # _init_interactive 早于 BaseSessionRunner.__init__ 使用 config
        self.config = config
        self._cwd_init = os.path.abspath(cwd or os.getcwd())
        # run_mode 与 role 解耦：默认取角色 JSON 的 mode，接口层可显式覆盖
        # （例如将来 QQ 接口用 interactive 行为但非 master 画像）。
        self._mode = run_mode or self.role_cfg.mode
        self.delegation_depth = delegation_depth
        self.epoch = int(epoch)
        self.max_epochs = max(1, int(max_epochs))
        # 本次 run/resume 的驱动接口（"web"/"qq"/None）。None 等价于「无接口专属工具」，
        # 由接口层在 run() 前设置；决定接口专属工具（``Tool.interface_scoped``）的可见性。
        self._turn_interface: str | None = None
        # 最近一次声明过的接口：回合结束复位为 None 后，后台通知触发的恢复
        # （无接口层请求在场）沿用它，否则接口专属工具在恢复回合里全部不可见。
        self._last_turn_interface: str | None = None
        # 本次回合是否有接口专属 sink（Web 后台 / IM 输出）。
        # 无专属 sink 的后台/自动恢复回合，出站文件由 default_sink 兜底交付。
        self._turn_has_custom_sink = False
        self._turn_iterations = 0  # 单个用户轮次内的累计迭代（跨 ask_user/session resume 不重置）
        # 恢复循环互斥：后台完成回调可能来自多个线程，防止同一 runner 双循环
        self._resume_lock = threading.Lock()
        # 工具调用累计计数（每批工具调用数累加）
        self._tool_call_count = 0
        self._stats_base = stats_base or AgentStats()
        self._usage_base = usage_base or {}
        self._finalized = False
        # 执行日志 JSONL 追加游标（count=已写消息数，last=上一条已写消息对象）
        self._exec_msg_state: dict = {"count": None, "last": None}
        # 事件发布回调（由 agent_tool / background 注入，用于广播 session_progress）
        self._event_publisher = None
        # session_progress 事件节流：距上次发送不足 0.5s 则跳过，避免高频 SSE 事件堵塞前端
        self._last_progress_event_time: float = 0.0

        if self._mode == "interactive":
            self._init_interactive(workspace_uuid, initial_session=initial_session)
            init_session_dir = self.sessions_dir / self.current_session_id
            # master session id：master 为自身会话 id（LLM 后端会话头按它聚合）
            self.master_session_id = master_session_id or self._session_id
        else:
            self._init_autonomous(task, plan, exec_id, session_dir, stop_check,
                                  master_session_id)
            init_session_dir = session_dir

        super().__init__(
            config=config,
            workspace_uuid=workspace_uuid,
            cwd=self._cwd_init,
            session_dir=init_session_dir,
            stop_check=stop_check,
            max_iterations=self.role_cfg.max_iterations,
        )
        # autonomous：把消息/用量挂到 exec SessionStore（interactive 由 _init_interactive 处理）
        if self._mode != "interactive" and getattr(self, "session", None) is not None:
            self.messages = self.session.messages
            self._usage = self.session.get_usage()
        if self._usage_base:
            # epoch 续任播种：本 runner 的用量从上一 epoch 累计值继续，
            # 使 exec 日志里的 usage 始终是整个 AgentRun 的累计值
            self.context.merge_usage(self._usage_base)

        self._apply_initial_model(config, parent_model_ref)

        # 钩子总线：装配期注册提供者并冻结，分发期无锁。
        # P1 起内联关注点逐个搬进 core/runtime/providers，由这里统一装配。
        # 先赋 None：__init__ 后半段（工具装配等）出错时 loop 仍可干净退出。
        self._hook_bus = None

        # 统一循环编排层（Step 4）：交互/自主共用同一骨架，参数实时读 runner/role_cfg
        self.loop = Loop(
            self,
            LoopPolicy(
                runner=self,
                mode=self._mode,
                on_max_iterations="soft" if self._mode == "interactive" else "hard",
            ),
        )

        # Create LLM client（角色模型；输出上限来自模型配置的 max_output_tokens）
        self.client = self._build_client(self.model)

        self._init_mode_runtime(
            config, permission_store, permission_rules, max_consecutive_failures
        )
        self._init_permission_stack(config, init_session_dir)
        self._bind_approval_runtime()

        self._streaming = self.role_cfg.streaming
        # prompt section 缓存：仅保留纯渲染缓存（技能段、本回合记忆段等）
        self._prompt_section_cache: dict[str, object] = {}
        # 统一基线内存状态：最后一条已验证的基线记录 + 激活集合
        self._last_baseline_record: dict | None = None
        self._activated_names: set[str] = set()
        self._role_deferred_names: set[str] = set(self.role_cfg.deferred_tools)
        self._eager_mcp_names: set[str] = set()
        self._base_deferred_names: set[str] = set(self._role_deferred_names)
        # MCP on-demand 运行时状态（注册代同步、加载器、已附加工具名）
        self._mcp_provider = None
        self._mcp_attached_names: set[str] = set()
        self._mcp_loader_names: dict[str, str] = {}
        self._mcp_on_demand_servers: dict[str, list] = {}
        self._mcp_generation: int | None = None
        self._mcp_gate_key: tuple | None = None
        self._activation_lock = threading.Lock()
        self._rebuild_tools()
        # 会话绑定恢复：清空基线/激活内存 → 模型 → workflow → 从基线恢复激活
        self._bind_session_runtime(apply_session_model_fallback=False)

    # ─── mode 专属初始化 ────────────────────────────────────────────

    def _apply_initial_model(self, config: Config, parent_model_ref: str | None) -> None:
        """确定初始模型：会话级模型覆盖优先，未覆盖时用角色默认模型。

        parent_model_ref：父 runner 的当前模型引用（agent 工具委派），与
        会话元数据覆盖同通道应用；解析失败时同样回退角色默认模型。
        """
        role = self.role
        saved_ref = self._session_model_ref() or parent_model_ref
        self.model_ref = self._role_model_ref(config)
        if saved_ref:
            try:
                self.model = config.resolve_model(saved_ref)
                self.model_ref = saved_ref
            except Exception as e:
                logger.warning(
                    f"[SessionRunner:{role}] 会话模型 {saved_ref!r} 不可用，"
                    f"回退角色模型: {e}"
                )
                self.model = config.model_for_role(role)
        else:
            self.model = config.model_for_role(role)

    def _init_mode_runtime(self, config: Config, permission_store,
                           permission_rules, max_consecutive_failures) -> None:
        """按 mode 装配权限存储/规则、sink 与 autonomous 预算状态。"""
        if self._mode == "interactive":
            # 权限三件套：会话级存储 + 统一规则引擎（当前工作区规则）+ 裁决器。
            # 根/子代理共享 store 与 rules 实例（子代理经 agent_tool 透传）。
            _store_rules = build_permission_store_rules(
                config,
                workspace_uuid=self.workspace_uuid,
                cwd=self._cwd_init,
                permission_store=permission_store,
                permission_rules=permission_rules,
            )
            self.permission_store = _store_rules.store
            self.permission_rules = _store_rules.rules
            # IMPORTANT: Share messages list with session (not copy!)
            self.messages = self.session.messages
            self._usage = self.session.get_usage()
            # default_sink 由 web 层在创建 runner 时设置（工具实时输出 + 事件总线广播），
            # 用于后台 session 完成后自动恢复循环。sink 为本次运行的活动 sink。
            self.default_sink = OutputSink()
            self.sink = self.default_sink
            self._bind_pending_hub()
            self._recover_pending_on_load()
        else:
            self.permission_store = permission_store
            self.permission_rules = permission_rules
            self.max_consecutive_failures = (
                max_consecutive_failures
                if max_consecutive_failures is not None
                else self.role_cfg.max_consecutive_failures
            )
            self._budget_warn_triggered = False
            self._budget_final_triggered = False
            self._wrapup_triggered = False
            self._started_at: datetime | None = None

    def _init_permission_stack(self, config: Config, init_session_dir) -> None:
        """统一裁决器与 lite 判定器：interactive 与 autonomous 都具备判定能力；
        有无「询问用户」通道由 role_cfg.approval 决定（master=True，worker/lite=False）。
        """
        _stack = build_permission_stack(
            config,
            workspace_uuid=self.workspace_uuid,
            cwd=self._cwd_init,
            role=self.role,
            has_user_channel=bool(self.role_cfg.approval),
            session_dir=init_session_dir,
            permission_store=self.permission_store,
            permission_rules=self.permission_rules,
        )
        self.permission_policy = _stack.resolver
        self.permission_judge = _stack.judge
        self.permission_cfg = _stack.config

    def _init_interactive(self, workspace_uuid: str,
                          initial_session: SessionStore | None = None) -> None:
        """interactive（master）：会话持久化 + SessionStore。"""
        self.sessions_dir = get_workspace_sessions_dir(workspace_uuid)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)

        if initial_session is not None:
            self.session = initial_session
            self.sessions_dir = initial_session.sessions_dir
            self.current_session_id = initial_session.session_id
        else:
            self.session = SessionStore("", self.sessions_dir)
            self.current_session_id = ""

            # Load or create session
            sessions = SessionStore.list_sessions(self.sessions_dir)
            if sessions:
                latest = max(sessions, key=lambda s: s.get("updated_at", ""))
                sid = latest["session_id"]
                loaded = SessionStore.load_session(sid, self.sessions_dir)
                if loaded:
                    self.session = loaded
                    self.current_session_id = sid
                else:
                    self._create_default_session()
            else:
                self._create_default_session()

        self._session_id = self.current_session_id

        # Register master with message_bus so sub-agents can send messages to it
        try:
            from core.agent_mailbox import get_agent_mailbox
            mbus = get_agent_mailbox()
            mbus.register_agent(self.current_session_id, self.current_session_id)
        except Exception as e:
            logger.warning(f"Failed to register master with AgentMailbox: {e}")


    def _init_autonomous(
        self,
        task: str,
        plan: list[str] | None,
        exec_id: str,
        session_dir: Path | None,
        stop_check: Callable[[], bool] | None,
        master_session_id: str = "",
    ) -> None:
        """autonomous（worker/lite）：task/plan/exec_id 独立执行。"""
        self.task = task
        self.plan = plan
        self._exec_id = exec_id
        self._session_id = exec_id
        # master session id：创建方透传，LLM 后端会话头按它聚合（含子代理）
        self.master_session_id = master_session_id
        # 创建 session 引用，供工具获取 session_id 和 session_dir
        self._session_ref = SessionIdentity(exec_id, session_dir,
                                        master_session_id=master_session_id)
        # 新格式：exec 目录就是 SessionStore 的 session_dir（messages.jsonl +
        # index.json commits + meta.json），与主会话同构；旧 run.json / epochs/
        # 不再读取/迁移。
        if session_dir is not None:
            exec_dir = Path(session_dir)
            session = SessionStore(exec_id, exec_dir.parent)
            session.name = f"{self.role} {exec_id}"
            session.metadata.update({
                "exec_id": exec_id,
                "task": task,
                "role": self.role,
                "parent_session_id": master_session_id,
            })
            session.save(force=True)
            self.session = session
        logger.debug(f"[SessionRunner:{self.role}] Session ID set to: {exec_id}")

    def _create_default_session(self) -> None:
        """Create a new default session."""
        session = SessionStore.create_new_session(self.sessions_dir, "Default")
        self.session = session
        self.current_session_id = session.session_id

    # ─── 模型选择（会话级覆盖） ─────────────────────────────────

    def _role_model_ref(self, config: "Config | None" = None) -> str | None:
        """角色默认模型引用（未配置时由 Config 统一兜底）。"""
        cfg = config or self.config
        try:
            return cfg.role_refs().get(self.role)
        except Exception:
            return None

    def _session_model_ref(self) -> str | None:
        """会话元数据里的模型覆盖；非交互模式或未设置时返回 None。"""
        if getattr(self, "_mode", "") != "interactive":
            return None
        session = getattr(self, "session", None)
        meta = getattr(session, "metadata", None) if session is not None else None
        if not isinstance(meta, dict):
            return None
        ref = meta.get("model_ref")
        return ref.strip() if isinstance(ref, str) and ref.strip() else None

    def _build_client(self, model):
        """按模型配置创建客户端（输出上限由模型配置的 max_output_tokens 决定）。"""
        # 工作区敏感词规则：上行请求（对话/压缩/总结/子代理）统一在此挂上
        return create_llm_client(model, sensitive_dir=get_workspace_data_dir(self.workspace_uuid))

    def _set_model_runtime(self, ref: str) -> None:
        """替换运行时模型与客户端（不落盘；调用方负责持久化）。"""
        model = self.config.resolve_model(ref)
        new_client = self._build_client(model)
        old_client = getattr(self, "client", None)
        self.client = new_client
        self.model = model
        self.model_ref = ref
        if old_client is not None:
            try:
                old_client.close()
            except Exception:
                pass
        # 模型相关工具（DeepSeek 服务端联网）随模型切换重算可见性；
        # 工具重建前（_active_tools 尚未生成）跳过。
        if hasattr(self, "_active_tools"):
            self._apply_tool_visibility()

    def set_model(self, ref: str) -> None:
        """切换当前 runner 使用的模型（会话级运行时覆盖）。"""
        ref = (ref or "").strip()
        if not ref:
            raise ValueError("model_ref 不能为空")
        if ref not in self.config.available_refs():
            raise ValueError(f"未知模型引用: {ref}")
        if ref == getattr(self, "model_ref", None) and getattr(self, "client", None) is not None:
            return
        self._set_model_runtime(ref)

    def _apply_session_model(self, *, fallback_to_role: bool = True) -> None:
        """会话切换后应用其模型覆盖；覆盖失效时按 fallback_to_role 回退角色默认模型。"""
        if getattr(self, "_mode", "") != "interactive":
            return
        saved_ref = self._session_model_ref()
        fallback_ref = self._role_model_ref() if fallback_to_role else None
        for ref in (saved_ref, fallback_ref):
            if not ref or ref == getattr(self, "model_ref", None):
                continue
            try:
                self._set_model_runtime(ref)
                return
            except Exception as e:
                logger.warning(f"[SessionRunner:{self.role}] 应用模型 {ref!r} 失败: {e}")

    def _rebuild_tools(self) -> None:
        """Create tool instances from role whitelist and wire callbacks."""
        sm = self.session if self._mode == "interactive" else self._session_ref
        self.tools = create_tools(
            self.role_cfg,
            cwd=self.cwd,
            workspace_uuid=self.workspace_uuid,
            session=sm,
            config=self.config,
            permission_store=self.permission_store,
            permission_rules=self.permission_rules,
            permission_policy=self.permission_policy,
        )

        # MCP 动态工具：配置按工作区存放（{workspace}/.cili/mcp/），仅注入当前工作区的
        # 服务器。eager 服务器全部工具进 deferred 池（tool_search 激活）；on-demand
        # 服务器只注册常驻加载器 + system 目录，工具由加载器按需绑定进 runner。
        # 青少年模式：外部 MCP 工具是绕过审批/路径管道的旁路，默认禁用（解锁窗口内可用），
        # 加载器与目录共用同一门控（由 _sync_mcp_runtime 统一处理）。
        self._role_deferred_names = set(self.role_cfg.deferred_tools)
        self._mcp_attached_names = set()
        self._mcp_loader_names = {}
        self._mcp_on_demand_servers = {}
        self._mcp_generation = None
        self._mcp_gate_key = None
        self._mcp_provider = None
        self._init_mcp_provider()
        self._sync_mcp_runtime(force=True)

        # 服务端联网工具（web_search / web_fetch）：注入实时模型（切模型后立即生效）与
        # 能力缺失回调（上游拒绝后重算可见性，后续轮次不再下发）。
        for tool in self.tools:
            self._wire_tool_callbacks(tool)
            self._bind_tool_runtime(tool)

        # 延迟池基准：角色声明的 deferred + eager MCP 工具名。_role_deferred_names
        # 不可被面板绑定改写；_base_deferred_names 每次由二者合成（_sync_workflow_tool
        # 只在此基础上处理 workflow）。_rebuild_tools 不重置 _activated_names，只按当前
        # 可激活池过滤后重算可见性。
        self._base_deferred_names = self._compose_base_deferred_names()
        self._filter_activated_names()
        self._apply_tool_visibility()

        # 校验 deferred_tools 白名单：deferred_tools 按「工具 name」匹配（非注册键），
        # 未匹配到任何已加载工具的条目会静默失效，故显式告警。
        # 用已实例化工具 + tools 白名单校验：接口/模型门控的 deferred 工具与
        # 无账号时不实例化的可选工具（mail）不应误告警。
        # role JSON 的 tools 用注册键，deferred_tools 用工具 name；两者现已统一为 todo_write。
        known_deferred = {t.name for t in self.tools} | set(self.role_cfg.tools)
        for name in self.role_cfg.deferred_tools:
            if name not in known_deferred:
                logger.warning(
                    f"[SessionRunner:{self.role}] deferred_tools 中的 {name!r} 未匹配到任何已加载工具"
                    f"（按工具 name 匹配；注册键与工具名应一致）"
                )

        # Wire tool_search: activation callback（deferred 列表由 _apply_tool_visibility 维护）
        ts = get_tool_by_name(self.tools, "tool_search")
        if ts:
            ts.on_load = self._activate_tools

        # Wire agent tool: set delegation depth for all modes
        agent_tool = get_tool_by_name(self.tools, "agent")
        if agent_tool:
            agent_tool.delegation_depth = self.delegation_depth
            # 子代理继承父 runner 当前模型引用（含输入框切换的会话级覆盖）。
            # provider 形式在 spawn 时取实时值：中途切模型，之后新委派的
            # 子代理跟随新模型
            agent_tool.parent_model_ref = lambda: getattr(self, "model_ref", None)
            # subagent/start / subagent/end 在委派方总线上分发
            agent_tool.hook_bus = self._hook_bus

        if self._mode == "interactive":
            # Wire agent callbacks
            if agent_tool:
                agent_tool.stop_check = lambda: self._stopped
                agent_tool.on_session_start = (
                    lambda exec_id, task_summary: self.sink.on_session_start(exec_id, task_summary)
                )
                agent_tool.on_session_complete = (
                    lambda exec_id, status: self.sink.on_session_complete(exec_id, status)
                )
                # 后台 session 完成后自动恢复 master 循环
                agent_tool.on_background_complete = self._handle_background_session_complete

            # shell 后台任务完成同样自动恢复（此前只有 agent 有通知，
            # bash 工具却对外宣称「会自动通知」，模型只能 read/sleep 轮询）。
            # 回调挂在 Tool 基类属性上，由 BackgroundMixin 完成后触发。
            for tool in self.tools:
                tool.on_background_complete = self._handle_background_session_complete

        self._sync_workflow_tool()
        self._build_hook_bus()

    def _build_hook_bus(self) -> None:
        """装配钩子总线：注册提供者后冻结。

        放在 ``__init__`` 末尾，确保提供者注册时 runner 已完全可用
        （工具、会话、权限三件套都就位）。
        """
        from core.kernel import HookBus
        from core.runtime.providers import register_all

        bus = HookBus()
        register_all(bus)
        bus.freeze()
        self._hook_bus = bus
        # _rebuild_tools 早于本方法执行，agent 工具在首轮拿不到总线；
        # 总线就绪后补挂，subagent/* 事件才有人收。
        agent_tool = get_tool_by_name(self.tools, "agent")
        if agent_tool is not None:
            agent_tool.hook_bus = bus

    # ─── MCP 运行时（eager / on-demand 分派与注册代同步）──────────────

    def _mcp_role_allowed(self) -> bool:
        """角色允许 MCP 且未被青少年模式禁用（解锁窗口内可用）。"""
        role_cfg = getattr(self, "role_cfg", None)
        if role_cfg is None or not getattr(role_cfg, "mcp", False):
            return False
        from core.teen.teen_mode import get_teen_mode
        teen = get_teen_mode()
        return not (
            teen.is_enabled()
            and (teen.policy().get("mcp_tools") or "deny") == "deny"
            and not teen.is_unlocked()
        )

    def _init_mcp_provider(self) -> None:
        """按工作区 MCP 配置初始化并连接 provider（仅角色允许时）。"""
        if not self._mcp_role_allowed():
            return
        workspace_uuid = getattr(self, "workspace_uuid", "") or ""
        try:
            from core.mcp.mcp_store import load_mcp_servers
            mcp_servers = load_mcp_servers(workspace_uuid)
        except Exception:
            mcp_servers = {}
        if not mcp_servers:
            return
        try:
            from core.mcp.mcp_client import get_provider
            provider = get_provider()
            provider.ensure_connected(workspace_uuid, mcp_servers)
            self._mcp_provider = provider
        except Exception as exc:  # noqa: BLE001 —— MCP 可选，失败降级无 MCP
            logger.warning(f"[SessionRunner:{self.role}] MCP 初始化失败: {exc}")

    def _compose_base_deferred_names(self) -> set[str]:
        """延迟池基准：角色 deferred + eager MCP 名（面板绑定时移除 workflow）。"""
        base = set(getattr(self, "_role_deferred_names", set())) | set(
            getattr(self, "_eager_mcp_names", set())
        )
        if (
            getattr(self, "role", "") == "master"
            and getattr(self, "_mode", "") == "interactive"
            and "workflow" in base
        ):
            metadata = getattr(getattr(self, "session", None), "metadata", None)
            if isinstance(metadata, dict) and isinstance(metadata.get("workflow_panel"), dict):
                base.discard("workflow")
        return base

    def _wire_tool_callbacks(self, tool) -> None:
        set_model_provider = getattr(tool, "set_model_provider", None)
        if callable(set_model_provider):
            set_model_provider(lambda: self.model)
        set_missing = getattr(tool, "set_capability_missing_handler", None)
        if callable(set_missing):
            set_missing(self._apply_tool_visibility)
        set_runtime_provider = getattr(tool, "set_runtime_provider", None)
        if callable(set_runtime_provider):
            set_runtime_provider(lambda: self)

    def _bind_tool_runtime(self, tool) -> None:
        """统一构造后绑定回合运行时。"""
        try:
            bind_turn_runtime(
                tool,
                approval_runtime=getattr(self, "approval_runtime", None),
                interaction_runtime=getattr(self, "interaction_runtime", None),
            )
        except Exception:  # noqa: BLE001 —— 绑定失败不阻断建工具
            logger.debug("[SessionRunner:%s] 绑定工具 runtime 失败", self.role, exc_info=True)

    def _bind_approval_runtime(self) -> None:
        """构造交互式执行模型的权限运行时。"""
        if getattr(self, "_mode", "") != "interactive":
            self.approval_runtime = None
            return
        from core.approval.approval_runtime import PermissionRuntime
        from core.security.permission_context import build_judge_context

        def _judge_context(permission, call_ctx):
            tool_input = getattr(call_ctx, "tool_input", None) or {}
            tool_calls = [{
                "id": str(getattr(call_ctx, "tool_use_id", "") or ""),
                "name": str(
                    getattr(call_ctx, "tool_name", "")
                    or permission.get("tool") or ""
                ),
                "input": tool_input,
            }]
            return build_judge_context(self, permission, tool_calls, None)

        def _record_usage(usage):
            try:
                self.context.update_usage(
                    input_tokens=int(usage.get("input_tokens", 0) or 0),
                    output_tokens=int(usage.get("output_tokens", 0) or 0),
                    api_calls=int(usage.get("api_calls", 1) or 1),
                    cache_read_tokens=int(usage.get("cache_read_tokens", 0) or 0),
                    cache_creation_tokens=int(usage.get("cache_creation_tokens", 0) or 0),
                    model=str(usage.get("model", "") or ""),
                )
            except Exception:  # noqa: BLE001 —— 用量记账失败不影响判定
                logger.debug("[SessionRunner:%s] 判定用量记账失败", self.role, exc_info=True)

        self.approval_runtime = PermissionRuntime(
            store=self.permission_store,
            rules=self.permission_rules,
            judge=self.permission_judge,
            resolver=self.permission_policy,
            permission_cfg=self.permission_cfg,
            session_dir=self.session_dir,
            session_key=getattr(self, "pending_session_key", ""),
            interface=str(self._turn_interface or ""),
            judge_context_factory=_judge_context,
            record_usage=_record_usage,
            on_stop=self.stop,
            has_channel=bool(getattr(self.role_cfg, "approval", False)),
        )

    def _bind_pending_hub(self) -> None:
        """按当前会话绑定会话级待答中心（pending.json 存于会话目录）。"""
        from core.pending import PendingHub
        from core.pending.lookup import (
            get_hub,
            get_hub_owner,
            register_hub,
            unregister_hub,
        )
        from core.pending.store import pending_path

        old_hub = getattr(self, "pending_hub", None)
        old_key = getattr(self, "pending_session_key", "")
        if old_hub is not None:
            try:
                old_hub.cancel_all(outcome="cancelled", source="cancel")
            except Exception:  # noqa: BLE001 —— 旧会话取消失败不阻断切换
                logger.debug("[SessionRunner:%s] 旧待答中心取消失败", self.role, exc_info=True)
            unregister_hub(old_key, old_hub)
        key = f"{self.workspace_uuid}:{self.current_session_id}"
        session_dir = getattr(self, "session_dir", None)
        hub = PendingHub(
            key,
            session_id=self.current_session_id,
            store_path=pending_path(session_dir) if session_dir else None,
            notify=self._on_pending_snapshot,
        )
        self.pending_session_key = key
        self.pending_hub = hub
        existing = get_hub(key)
        existing_owner = get_hub_owner(key)
        if (
            existing is not None
            and existing is not old_hub
            and existing_owner is not None
            and existing_owner is not self
        ):
            # 另一个活跃 runner 持有同一会话：不覆盖其 hub，也不触发恢复
            logger.debug(
                "[SessionRunner:%s] 会话 %s 已有活跃 pending hub，跳过注册",
                self.role, key,
            )
            return
        register_hub(key, hub, owner=self)

    def _recover_pending_on_load(self) -> None:
        """live 加载后执行待答崩溃恢复（只读历史 / 非交互式不调用）。"""
        if getattr(self, "_mode", "") != "interactive":
            return
        try:
            from core.pending.lookup import get_hub
            from core.session.pending_recovery import recover_session_pending

            hub = getattr(self, "pending_hub", None)
            key = getattr(self, "pending_session_key", "")
            if hub is None:
                return
            current = get_hub(key) if key else None
            if current is not None and current is not hub:
                # 该会话由其它活跃 runner 持有，不能把 live pending 当死记录恢复
                return
            stats = recover_session_pending(self.session, hub)
            if any(stats.values()):
                logger.info(
                    "[SessionRunner:%s] 待答恢复完成: %s (session=%s)",
                    self.role, stats, getattr(self, "current_session_id", ""),
                )
        except Exception:  # noqa: BLE001 —— 恢复失败不阻断 runner 加载
            logger.exception(
                "[SessionRunner:%s] 待答恢复失败 (session=%s)",
                self.role, getattr(self, "current_session_id", ""),
            )

    def _on_pending_snapshot(self, snapshot: dict) -> None:
        """待答队列快照 → 当前输出 sink（默认 sink 转发到全局事件流）。"""
        sink = getattr(self, "sink", None) or getattr(self, "default_sink", None)
        cb = getattr(sink, "on_pending_update", None)
        if callable(cb):
            try:
                cb(snapshot)
            except Exception:  # noqa: BLE001 —— 推送失败不影响待答状态机
                logger.debug("[SessionRunner:%s] 推送待答快照失败", self.role, exc_info=True)

    def _notify_stop(self) -> None:
        """stop() 的非阻塞唤醒钩子：协调器 / 待答中心取消全部等待。"""
        coord = getattr(self, "_active_tool_coordinator", None)
        if coord is not None:
            try:
                coord.request_stop()
            except Exception:  # noqa: BLE001
                pass
        hub = getattr(self, "pending_hub", None)
        if hub is not None:
            try:
                hub.cancel_all(outcome="cancelled", source="cancel")
            except Exception:  # noqa: BLE001
                pass

    def _bind_mcp_wrapper(self, wrapper):
        """浅拷贝 provider 共享 wrapper 并挂本 runner 的权限三件套（不改共享对象）。"""
        bound = copy.copy(wrapper)
        bound.permission_store = self.permission_store
        bound.permission_rules = self.permission_rules
        bound.permission_policy = self.permission_policy
        bound.permission_gated = True
        return bound

    def _append_mcp_tool(self, tool) -> None:
        if any(t.name == tool.name for t in self.tools):
            return
        self.tools.append(tool)
        self._mcp_attached_names.add(tool.name)
        if getattr(self, "_mode", "") == "interactive":
            tool.on_background_complete = self._handle_background_session_complete
        tool.set_interface_profile(resolve_profile(self))
        self._wire_tool_callbacks(tool)
        self._bind_tool_runtime(tool)

    def _on_demand_offered_map(self) -> dict:
        out = {}
        for wrappers in getattr(self, "_mcp_on_demand_servers", {}).values():
            for wrapper in wrappers:
                out[wrapper.name] = wrapper
        return out

    def _sync_mcp_runtime(self, *, force: bool = False) -> None:
        """检查 provider 注册代并同步 MCP 附加工具（加载器 / eager / 已加载 on-demand）。

        以 workspace 级 generation 为廉价快照检查：无变化直接返回；变化时移除旧
        MCP 附加工具后按当前代重建（已加载 on-demand 仍提供的保留、缺失的丢出激活
        集合与工具池）。读取在 provider 简单锁内完成，不做 IO/LLM。
        """
        if not hasattr(self, "tools"):
            return
        if not hasattr(self, "_mcp_attached_names"):
            self._mcp_attached_names = set()
        if not hasattr(self, "_mcp_loader_names"):
            self._mcp_loader_names = {}
        if not hasattr(self, "_mcp_on_demand_servers"):
            self._mcp_on_demand_servers = {}
        if not hasattr(self, "_activated_names"):
            self._activated_names = set()
        if not hasattr(self, "_role_deferred_names"):
            self._role_deferred_names = set(
                getattr(getattr(self, "role_cfg", None), "deferred_tools", set()) or set()
            )
        if not hasattr(self, "_eager_mcp_names"):
            self._eager_mcp_names = set()

        allowed = self._mcp_role_allowed()
        if allowed and getattr(self, "_mcp_provider", None) is None:
            self._init_mcp_provider()
        provider = getattr(self, "_mcp_provider", None)
        generation: int | None = None
        if allowed and provider is not None:
            gen_fn = getattr(provider, "generation", None)
            if callable(gen_fn):
                try:
                    generation = gen_fn(self.workspace_uuid)
                except Exception:
                    generation = None
            else:
                # 无 generation 接口的替身：无法廉价判断变化，每次可见性都同步
                generation = None
        else:
            generation = 0
        gate_key = (allowed, id(provider) if provider is not None else None)
        if (
            not force
            and gate_key == getattr(self, "_mcp_gate_key", None)
            and generation is not None
            and generation == getattr(self, "_mcp_generation", None)
        ):
            return

        eager_wrappers: list = []
        on_demand: dict[str, list] = {}
        if allowed and provider is not None:
            try:
                eager_wrappers = list(provider.get_wrappers(self.workspace_uuid))
            except Exception:
                eager_wrappers = []
            od_fn = getattr(provider, "on_demand_servers", None)
            if callable(od_fn):
                try:
                    raw_od = od_fn(self.workspace_uuid)
                except Exception:
                    raw_od = {}
                if isinstance(raw_od, dict):
                    for server_name in sorted(raw_od):
                        wrappers = list(raw_od.get(server_name) or [])
                        if not wrappers:
                            continue
                        on_demand[server_name] = sorted(
                            wrappers,
                            key=lambda w: str(
                                getattr(w, "_tool_name", "") or getattr(w, "name", "")
                            ),
                        )

        # 1. 移除旧 MCP 附加工具（eager、已加载 on-demand、加载器）
        old_attached = set(self._mcp_attached_names)
        if old_attached:
            self.tools = [t for t in self.tools if t.name not in old_attached]
        self._mcp_attached_names = set()
        self._mcp_loader_names = {}
        self._mcp_on_demand_servers = on_demand if allowed else {}
        self._mcp_gate_key = gate_key
        self._mcp_generation = generation

        # 2. eager 名字（只取 eager 服务器）与延迟池基准
        self._eager_mcp_names = {w.name for w in eager_wrappers}
        self._base_deferred_names = self._compose_base_deferred_names()

        # 3. 附加 eager wrapper（仍 deferred，经 tool_search 激活）
        for wrapper in eager_wrappers:
            self._append_mcp_tool(self._bind_mcp_wrapper(wrapper))

        # 4. 每台 on-demand 服务器一个常驻加载器（与目录同门控）
        offered_names = {
            w.name for wrappers in self._mcp_on_demand_servers.values() for w in wrappers
        }
        existing_names = (
            {t.name for t in self.tools}
            | offered_names
            | set(self._role_deferred_names)
        )
        if provider is not None:
            names_fn = getattr(provider, "on_demand_wrapper_names", None)
            if callable(names_fn):
                try:
                    existing_names |= set(names_fn(self.workspace_uuid) or ())
                except Exception:
                    pass
        from core.tools.mcp_loader import MCPLoadToolsTool, resolve_loader_tool_name

        for server_name in sorted(self._mcp_on_demand_servers):
            loader_name = resolve_loader_tool_name(server_name, existing_names)
            existing_names.add(loader_name)
            loader = MCPLoadToolsTool(
                server_name=server_name,
                loader_name=loader_name,
                on_load=self._load_mcp_tools,
                cwd=getattr(self, "cwd", "."),
                workspace_uuid=getattr(self, "workspace_uuid", ""),
                session=getattr(self, "session", None),
                permission_store=getattr(self, "permission_store", None),
                permission_rules=getattr(self, "permission_rules", None),
                permission_policy=getattr(self, "permission_policy", None),
            )
            self._mcp_loader_names[server_name] = loader_name
            self._append_mcp_tool(loader)

        # 5. 过滤激活集合（on-demand 当前提供名视为可激活），再重绑已加载 wrapper
        self._activated_names &= self._activatable_deferred_names()
        offered_map = self._on_demand_offered_map()
        for name in sorted(set(self._activated_names) & set(offered_map)):
            self._append_mcp_tool(self._bind_mcp_wrapper(offered_map[name]))

    def _load_mcp_tools(self, server_name: str, raw_names: list[str]):
        """执行 on-demand 加载器：整批校验 → 绑定 wrapper → 加入激活集合并返回。"""
        from core.tools.result import ToolResult

        self._sync_mcp_runtime()
        if not self._mcp_role_allowed():
            return ToolResult(f"Error: MCP server '{server_name}' is not available", error=True)
        wrappers = self._mcp_on_demand_servers.get(server_name)
        if wrappers is None:
            return ToolResult(
                f"Error: MCP server '{server_name}' is not connected or not in on-demand mode",
                error=True,
            )
        by_raw = {str(getattr(w, "_tool_name", "")): w for w in wrappers}
        unknown = [name for name in raw_names if name not in by_raw]
        if unknown:
            available = ", ".join(sorted(by_raw))
            return ToolResult(
                f"Error: unknown MCP tool(s) for server '{server_name}': "
                f"{', '.join(unknown)}. Available: {available}",
                error=True,
            )

        loaded: list[str] = []
        already: list[str] = []
        to_attach = []
        seen_attach: set[str] = set()
        lock = getattr(self, "_activation_lock", None)
        if lock is None:
            lock = self._activation_lock = threading.Lock()
        with lock:
            for raw_name in raw_names:
                wrapper = by_raw[raw_name]
                if wrapper.name in self._activated_names and get_tool_by_name(
                    self.tools, wrapper.name
                ) is not None:
                    already.append(wrapper.name)
                elif wrapper.name not in seen_attach:
                    seen_attach.add(wrapper.name)
                    to_attach.append(wrapper)
            for wrapper in to_attach:
                self._append_mcp_tool(self._bind_mcp_wrapper(wrapper))
                self._activated_names.add(wrapper.name)
                loaded.append(wrapper.name)
        if to_attach:
            self._apply_tool_visibility()
        parts: list[str] = []
        if loaded:
            parts.append("Loaded: " + ", ".join(loaded))
        if already:
            parts.append("Already loaded: " + ", ".join(already))
        return ToolResult("\n".join(parts))

    def collect_mcp_catalog(self) -> str:
        """渲染当前注册代 on-demand 服务器目录（与加载器同一门控）。"""
        self._sync_mcp_runtime()
        if not self._mcp_role_allowed() or not self._mcp_on_demand_servers:
            return ""
        if not self._mcp_loader_names:
            return ""
        from core.tools.mcp_loader import render_mcp_catalog
        return render_mcp_catalog(self._mcp_on_demand_servers, self._mcp_loader_names)

    def _sync_workflow_tool(self) -> None:
        """按会话切换 workflow 工具的 deferred 级别（只改延迟池，不改激活集合）。

        普通 master 会话使用 deferred 工具（tool_search 后激活，运行类动作）；
        工作流面板会话绑定当前工作流，直接激活（编辑与运行高频调用）。
        工具实例由 master 角色白名单统一创建，这里不再增删实例。
        """
        if self.role != "master" or self._mode != "interactive":
            return
        if get_tool_by_name(self.tools, "workflow") is None:
            return
        metadata = getattr(getattr(self, "session", None), "metadata", None)
        panel_bound = isinstance(metadata, dict) and isinstance(
            metadata.get("workflow_panel"), dict)
        if panel_bound:
            self._base_deferred_names.discard("workflow")
        elif "workflow" in self._role_deferred_names:
            # 按不可变的角色延迟集合补回，不能用已被改写的 _base_deferred_names 判断
            self._base_deferred_names.add("workflow")
        # 每次切换会话都重算：步骤执行会话即使 workflow 实例存在也要在 eligible 过滤掉
        self._apply_tool_visibility()

    def _eligible_tools(self) -> list:
        """本回合可用的工具：接口专属工具只在自己的接口下出现；
        服务端联网工具（web_search / web_fetch）按当前模型/协议/方言可见性过滤。"""
        model = getattr(self, "model", None)
        return [
            t for t in self.tools
            if _interface_allows(t, self._turn_interface)
            and (t.name not in SERVER_TOOL_NAMES or capabilities.tool_visible(t.name, model))
            and (t.name != "workflow" or workflow_tool_allowed(getattr(self, "session", None)))
            and (t.name != "ask_user" or ask_user_allowed(
                getattr(self, "session", None), self._turn_interface))
        ]

    def _activatable_deferred_names(self) -> set[str]:
        """当前可激活延迟工具名：角色延迟 + eager MCP eligible + on-demand 当前提供名。"""
        eager_eligible = {
            t.name for t in self._eligible_tools()
            if t.name in getattr(self, "_eager_mcp_names", set())
        }
        on_demand_names = {
            w.name
            for wrappers in getattr(self, "_mcp_on_demand_servers", {}).values()
            for w in wrappers
        }
        return set(self._role_deferred_names) | eager_eligible | on_demand_names

    def _filter_activated_names(self) -> None:
        """按当前可激活池过滤激活集合（不因面板绑定丢显式激活的 workflow）。"""
        if not hasattr(self, "_activated_names"):
            self._activated_names = set()
        self._activated_names &= self._activatable_deferred_names()

    def _apply_tool_visibility(self) -> None:
        """按当前驱动接口与激活集合重算 eligible → active/deferred → tool_schemas。

        active = eligible 中「不在延迟池或已激活」的工具；接口专属工具若不属于当前
        接口，**既不在 active 也不在 deferred**——放进 deferred 会被 tool_search 激活。
        """
        self._sync_mcp_runtime()
        eligible = self._eligible_tools()
        base = getattr(self, "_base_deferred_names", set())
        activated = getattr(self, "_activated_names", set())
        self._active_tools = [
            t for t in eligible if t.name not in base or t.name in activated
        ]
        self._deferred_tools = [
            t for t in eligible if t.name in base and t.name not in activated
        ]
        self._deferred_names = {t.name for t in self._deferred_tools}
        # 按 name 排序：tools 数组顺序影响 prompt cache 前缀的字节一致性
        # （内置工具顺序本已稳定，这里兜住 MCP/未来工具来源的顺序抖动，见设计文档 §3.2）
        self.tool_schemas = sorted(
            (t.to_schema() for t in self._active_tools),
            key=lambda s: s.get("name", ""),
        )
        # tool_search 可搜索当前可见的全部工具；deferred 列表用于区分“激活/已激活”
        ts = get_tool_by_name(self.tools, "tool_search")
        if ts:
            ts.deferred_tools = self._deferred_tools
            ts.searchable_tools = eligible

    def set_turn_interface(self, interface: str | None) -> None:
        """设置本次 run/resume 的驱动接口（接口层在 run() 前调用）。

        ``None`` = 未声明：不注入接口能力段（``interface_caps`` 块输出空），
        也无接口专属工具。早期「None 等价 Web」的说法已废弃——Web 路由显式传
        ``"web"``，未声明就保持沉默，否则「接口层忘了设置」会被默认值掩盖。

        顺序注意：先推送能力档案给接口感知的工具（``send_user_file`` 的 description
        随档案变化），再重建 ``tool_schemas``——schema 在重建时读工具描述，
        顺序反了会带上过期描述。
        """
        if interface:
            self._last_turn_interface = interface
        if interface == self._turn_interface:
            return
        self._turn_interface = interface
        self._push_interface_profile()
        self._apply_tool_visibility()
        logger.debug(
            f"[SessionRunner:{self.role}] 驱动接口 → {interface!r}；"
            f"active={[t.name for t in self._active_tools]}"
        )

    def _push_interface_profile(self) -> None:
        """把当前回合的能力档案推给全部工具（含 deferred）。

        接口感知的工具覆写 ``Tool.set_interface_profile`` 消费档案；其余工具
        用基类的空实现。``self.tools`` 是全量实例列表，deferred 工具被
        ``_activate_tools`` 激活时描述已是最新。
        """
        profile = resolve_profile(self)
        for tool in self.tools:
            tool.set_interface_profile(profile)

    def _activate_tools(self, names: list[str]) -> None:
        """把延迟工具加入激活集合并重算 tool_schemas（tool_search 激活回调）。"""
        lock = getattr(self, "_activation_lock", None)
        if lock is None:
            lock = self._activation_lock = threading.Lock()
        with lock:
            newly = [n for n in names if n in self._deferred_names]
            if not newly:
                return
            self._activated_names.update(newly)
        self._apply_tool_visibility()

    def _execute_tool(self, name: str, input_data: dict, tool_use_id: str) -> dict:
        """Override: 拒绝非本接口的专属工具和未加载的 deferred 工具。

        纵深防御：模型若硬调（例如历史消息里带过这个 tool_use），也直接拒绝，
        而不是让它在一个没有对应接入端的回合里执行。
        deferred 工具必须先在 tool_search 中加载；未加载直接调用返回错误提示。
        """
        if name in SERVER_TOOL_NAMES and not capabilities.tool_visible(
            name, getattr(self, "model", None)
        ):
            logger.warning(
                f"[SessionRunner:{self.role}] 当前模型不支持服务端联网工具 {name!r}，已拒绝"
            )
            return {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": f"Error: tool '{name}' is not available for the current model",
                "is_error": True,
                "meta": {"tool_name": name},
            }
        tool_obj = get_tool_by_name(self.tools, name) if self.tools else None
        if tool_obj is not None and not _interface_allows(tool_obj, self._turn_interface):
            logger.warning(
                f"[SessionRunner:{self.role}] 拒绝调用接口专属工具 {name!r}"
                f"（当前驱动接口 {self._turn_interface!r}）"
            )
            return {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": f"Error: tool '{name}' is not available in this context",
                "is_error": True,
                "meta": {"tool_name": name},
            }
        if name == "ask_user" and not ask_user_allowed(
            getattr(self, "session", None), self._turn_interface
        ):
            logger.warning(
                f"[SessionRunner:{self.role}] 当前会话/接口不支持 ask_user，已拒绝"
            )
            return {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": "Error: tool 'ask_user' is not available in this context",
                "is_error": True,
                "meta": {"tool_name": name},
            }
        if name in getattr(self, "_deferred_names", set()):
            return {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": (
                    f"Error: tool '{name}' is deferred and not loaded. "
                    f"Call tool_search(query='select:{name}') first."
                ),
                "is_error": True,
                "meta": {"tool_name": name},
            }
        if tool_obj is None:
            for server_name, wrappers in getattr(
                self, "_mcp_on_demand_servers", {}
            ).items():
                for wrapper in wrappers:
                    if wrapper.name != name:
                        continue
                    loader = getattr(self, "_mcp_loader_names", {}).get(server_name, "")
                    raw_name = getattr(wrapper, "_tool_name", name)
                    hint = (
                        f"Call {loader}(tools=['{raw_name}']) first."
                        if loader
                        else "Use the MCP loader tool first."
                    )
                    return {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": (
                            f"Error: tool '{name}' is on-demand (MCP server "
                            f"'{server_name}') and not loaded. {hint}"
                        ),
                        "is_error": True,
                        "meta": {"tool_name": name},
                    }
        return super()._execute_tool(name, input_data, tool_use_id)

    # ─── system prompt / 上下文 ─────────────────────────────────────

    def _build_system_prompt(self) -> list[str]:
        """完整 system prompt 渲染（角色 blocks + 动态区全部块）。"""
        return build_system_prompt(self)

    def _get_messages_with_header(self) -> list[dict]:
        """会话纯消息视图：有效消息 + turn 级投影，过滤旧格式基线残留（只读副本）。

        基线快照独立落盘；请求视图的 user_blocks 注入由 executor 按基线完成，
        这里不叠加任何注入内容。
        """
        return baseline.filter_legacy_messages(self.context.get_messages_with_header())

    def _add_attachment_messages(self, extra_messages: list[dict] | None) -> None:
        """附件消息各自独立落盘（带 ``meta.attachment`` / ``separate``）。"""
        for msg in extra_messages or []:
            self.add_message("user", msg.get("content"), meta=msg.get("meta"))

    def _build_user_layer_blocks(self) -> list[dict]:
        """项目指令/工作流面板 → ``{"kind", "text"}`` 有序块（已包 system-reminder 外壳）。"""
        blocks: list[dict] = []
        for layer in self.role_cfg.user_layers:
            if not layer.get("enabled", True):
                continue
            layer_type = str(layer.get("type") or "")
            gen = USER_LAYER_GENERATORS.get(layer_type)
            if gen is None:
                continue  # task/runtime 层运行时写入历史，不在此注入
            msg = gen(self)
            if not msg:
                continue
            content = msg.get("content", "")
            items = content if isinstance(content, list) else [
                {"type": "text", "text": str(content or "")}
            ]
            for block in items:
                if not isinstance(block, dict) or block.get("type") != "text":
                    continue
                text = str(block.get("text") or "").strip()
                if not text:
                    continue
                if not (text.startswith(_SR_OPEN) and text.endswith(_SR_CLOSE)):
                    text = f"{_SR_OPEN}\n{text}\n{_SR_CLOSE}"
                blocks.append({"kind": layer_type, "text": text})
        return blocks

    # ─── interactive（master）：会话管理 ────────────────────────────

    def _sync_to_session(self) -> None:
        """Sync metadata and usage to session (delegated to ConversationStore).

        Note: messages are shared (same reference), no need to sync them.
        """
        self.context.sync_to_session()

    # ─── 统一基线（baseline.jsonl） ─────────────────────────────────

    def collect_baseline_state(self) -> dict:
        """采集当前完整基线状态：system + active tools schema + user_blocks。"""
        self._apply_tool_visibility()
        state = {
            "system": build_system_prompt(self),
            "tools": list(getattr(self, "tool_schemas", []) or []),
            "user_blocks": self._build_user_layer_blocks(),
        }
        return baseline.normalize_state(state)

    def collect_baseline_request(self) -> dict:
        """采集当前请求身份与模型配置参数；client 缺失时模型/端点留空串。"""
        client = getattr(self, "client", None)
        model = getattr(self, "model", None)

        def _model_attr(name: str, default=None):
            value = getattr(model, name, None)
            if value is None:
                value = getattr(getattr(client, "config", None), name, default)
            return value

        return {
            "model": str(getattr(client, "model_name", "") or ""),
            "base_url": str(getattr(client, "base_url", "") or ""),
            "interface": str(self._turn_interface or ""),
            "model_ref": str(getattr(self, "model_ref", "") or ""),
            "protocol": str(_model_attr("protocol", "") or ""),
            "reasoning": str(_model_attr("reasoning", "") or ""),
            "model_type": str(_model_attr("model_type", "") or ""),
            "max_output_tokens": _model_attr("max_output_tokens", 0) or 0,
            "max_context_tokens": _model_attr("max_context_tokens", 0) or 0,
            "cache_control": str(_model_attr("cache_control", "") or ""),
        }

    def _session_last_baseline_record(self) -> dict | None:
        session = getattr(self, "session", None)
        if session is None:
            return None
        try:
            return session.last_baseline_record()
        except Exception:  # noqa: BLE001 —— 读取失败按无基线处理
            return None

    def _last_context_message_id(self) -> str | None:
        """当前上下文中最后一条有效消息 id（写 baseline.after_message_id 用）。"""
        from core.session.session import is_message_in_context

        messages = getattr(self, "messages", None) or []
        for msg in reversed(messages):
            if not isinstance(msg, dict) or not is_message_in_context(msg):
                continue
            mid = (msg.get("meta") or {}).get("id")
            if isinstance(mid, str) and mid:
                return mid
        return None

    def ensure_baseline_record(self, *, persist: bool = True) -> dict:
        """采集当前状态并与最后有效基线比较；变化/无记录才追加快照（幂等）。

        - 无 session（仅内存模式）：不写盘，更新内存 last；
        - 有 session 且 ``persist=False``：不写盘也不更新内存 last；
        - 写失败：本次仍返回生成的记录，但不更新内存 last，下次重试追加。
        """
        state = self.collect_baseline_state()
        request = self.collect_baseline_request()
        last = self._last_baseline_record
        if not baseline.is_valid_record(last):
            last = self._session_last_baseline_record()
        if baseline.is_valid_record(last) and not baseline.record_changed(last, state, request):
            self._last_baseline_record = last
            return last
        record = baseline.make_record(
            state, request, after_message_id=self._last_context_message_id(),
        )
        session = getattr(self, "session", None)
        if session is None:
            self._last_baseline_record = record
            return record
        if not persist:
            return record
        try:
            session.append_baseline_record(record)
        except Exception as e:  # noqa: BLE001 —— 写失败不阻断请求
            logger.warning(f"[SessionRunner:{self.role}] 追加基线记录失败: {e}")
            return record
        self._last_baseline_record = record
        return record

    def last_baseline_for_aux(self) -> dict | None:
        """最后一条基线记录（内存缓存优先、否则读盘）；只读，不采集不写。"""
        rec = getattr(self, "_last_baseline_record", None)
        if baseline.is_valid_record(rec):
            return rec
        rec = self._session_last_baseline_record()
        if baseline.is_valid_record(rec):
            self._last_baseline_record = rec
            return rec
        return None

    def ephemeral_baseline_record(self) -> dict:
        """按当前 runner 状态临时采集基线记录（不写盘、不覆盖内存 last）。"""
        return baseline.make_record(self.collect_baseline_state(), self.collect_baseline_request())

    def baseline_for_aux(self) -> dict:
        """辅助请求（摘要/建议/标题）基线：模型/端点匹配的最后记录，否则临时采集。"""
        last = self.last_baseline_for_aux()
        if baseline.is_valid_record(last) and self._baseline_request_matches(last):
            return last
        return self.ephemeral_baseline_record()

    def _baseline_request_matches(self, record: dict) -> bool:
        """记录的请求身份（model/base_url）与当前 client 一致；interface 只作审计。"""
        req = record.get("request") if isinstance(record, dict) else None
        if not isinstance(req, dict):
            return False
        client = getattr(self, "client", None)
        return (
            str(req.get("model") or "") == str(getattr(client, "model_name", "") or "")
            and (req.get("base_url") or "") == str(getattr(client, "base_url", "") or "")
        )

    def restore_active_from_baseline(self) -> None:
        """从最后基线恢复激活集合（只认可激活池），并始终重算可见性。

        无论是否有基线、恢复集合是否为空都在末尾调用一次 ``_apply_tool_visibility``：
        attach 到无基线新会话或 clear 后需要靠这次重算刷新 ``_active_tools``。
        on-demand 服务器当前提供的名字会重新绑定 wrapper 并加入激活集合；不再提供
        的名字丢弃。
        """
        record = self.last_baseline_for_aux()
        if baseline.is_valid_record(record):
            self._sync_mcp_runtime()
            recovered = baseline.active_names_from_state(record.get("state"))
            pool = {
                t.name for t in self._eligible_tools()
                if t.name in getattr(self, "_base_deferred_names", set())
            }
            offered_map = self._on_demand_offered_map()
            keep = {n for n in recovered if n in pool or n in offered_map}
            self._activated_names = set()
            for name in sorted(keep):
                if name in offered_map and get_tool_by_name(self.tools, name) is None:
                    self._append_mcp_tool(self._bind_mcp_wrapper(offered_map[name]))
            self._activated_names = set(keep)
        self._apply_tool_visibility()

    def _bind_session_runtime(self, *, apply_session_model_fallback: bool = True) -> None:
        """会话绑定恢复：清空基线/激活内存 → 模型 → workflow → 从基线恢复激活。"""
        self._activated_names = set()
        self._last_baseline_record = None
        # 强制下次可见性重算时同步 MCP 附件：清掉旧会话已加载的 on-demand wrapper
        self._mcp_generation = None
        self._apply_session_model(fallback_to_role=apply_session_model_fallback)
        self._sync_workflow_tool()
        self.restore_active_from_baseline()

    def reload_config(self) -> None:
        """Reload config from disk and recreate LLM client."""
        from core.config import load_config
        try:
            new_config = load_config()
            self.role_cfg = load_role(self.role, new_config)
            self.max_iterations = self.role_cfg.max_iterations
            # 先创建新客户端，成功后再替换并关闭旧的；
            # 否则创建失败后 self.client 指向已关闭的客户端，后续调用全部失败
            saved_ref = self._session_model_ref()
            default_ref = self._role_model_ref(new_config)
            new_model = None
            new_ref = None
            for ref in (saved_ref, default_ref):
                if not ref:
                    continue
                try:
                    new_model = new_config.resolve_model(ref)
                    new_ref = ref
                    break
                except Exception as e:
                    logger.warning(
                        f"[SessionRunner:{self.role}] 模型 {ref!r} 在重载后不可用: {e}"
                    )
            if new_model is None:
                new_model = new_config.model_for_role(self.role)
                new_ref = default_ref
            new_client = self._build_client(new_model)
            old_client = self.client
            self.client = new_client
            self.model = new_model
            self.model_ref = new_ref
            self.config = new_config
            _stack = build_permission_stack(
                new_config,
                workspace_uuid=self.workspace_uuid,
                cwd=self._cwd_init,
                role=self.role,
                has_user_channel=bool(self.role_cfg.approval),
                session_dir=getattr(self, "session_dir", None),
                permission_store=self.permission_store,
                permission_rules=self.permission_rules,
            )
            self.permission_policy = _stack.resolver
            self.permission_judge = _stack.judge
            self.permission_cfg = _stack.config
            self._bind_approval_runtime()
            old_client.close()
            self._rebuild_tools()
        except Exception as e:
            logger.warning(f"[SessionRunner:{self.role}] 重新加载配置失败: {e}")

    def run(self, *args, **kwargs):
        """统一入口：按 run_mode 分派。

        interactive → run(user_input, sink=OutputSink(...))（交互式聊天入口）
        autonomous → run() → dict（pinned 任务 → 循环 → 检查 → 兜底总结）
        """
        if self._mode == "interactive":
            return self._run_interactive(*args, **kwargs)
        self.current_turn_id = generate_short_id()
        self._wrapup_triggered = False
        self._turn_image_index.clear()
        try:
            return self.loop.run_autonomous()
        except Exception as exc:
            self._finalize("error", str(exc), self._turn_iterations)
            raise
        finally:
            if not self._finalized:
                self._finalize("error", "runner exited without finalize",
                               self._turn_iterations)

    def _run_interactive(
        self,
        user_input: str | list[dict],
        sink: OutputSink | None = None,
        streaming: bool = True,
        meta: dict | None = None,
        extra_messages: list[dict] | None = None,
    ) -> None:
        """Run one turn of the interactive session loop.

        ``meta`` 随 user 消息写入（队列合并批次带 ``queued_ids`` /
        ``merged_count``，供审计与前端整批清空队列条）。``extra_messages`` 是
        紧随真实用户消息的附件消息（各自独立 user 消息）。
        """
        self._stopped = False
        self._running = True
        self._turn_iterations = 0  # 新用户轮次清零，resume 路径保留累计
        # 新用户回合：上一回合图片转引用，当前回合图片重新嵌入。
        self.current_turn_id = generate_short_id()
        clear_turn_user_intent(self.session)  # 新回合才清；resume 同一回合需保留
        self._turn_image_index.clear()
        self._streaming = streaming
        self.sink = layer_sink(self.default_sink, sink)
        self._turn_has_custom_sink = sink is not None and sink is not self.default_sink

        # ── 回合准入（§4.2 #1，T4.3）──
        # 分发在本回合任何副作用之前：压缩、写 user 消息、建 baseline 都还没跑。
        # 监听器返回 Reject 即整回合作废——messages / jsonl / metadata 零变化，
        # 压缩的摘要开销也为零。事件监听器（drain 通知等）已移到 agent/pre-step。
        admission = hooks_bridge.waterfall(
            self, "turn/start", state=self,
            reason="new", interface=self._turn_interface,
            user_input=user_input_text(user_input),
        )
        if isinstance(admission, Reject):
            logger.info(f"[SessionRunner:{self.role}] 回合被拒绝: {admission.reason}")
            self._running = False
            return

        try:
            # 用户输入到达时先检查全压缩：把本次输入作为「下一阶段任务」
            user_text = user_input_text(user_input)
            if user_text:
                self.executor.maybe_full_compact_for_user_input(
                    user_text, extra_messages=extra_messages
                )

            # 新 user 落盘前把仅当前请求合法的尾部 system 转 pending，避免 system → user
            prepare_turn_boundary(self)
            # Add user message（loop.run_interactive 在回合前做 checkpoint save）。
            # 纯附件回合正文为空：不写空 user 消息（空文本块会被 provider 拒绝），
            # 附件消息自身就是本回合的 user 边界。
            if user_input:
                self.add_message("user", user_input, meta=meta)
            self._add_attachment_messages(extra_messages)
            # 权限判定用的回合意图：全量摘要后 recent_user_texts 可能已看不到本次输入
            intent = user_text.strip() or self._last_user_input_text().strip()
            set_turn_user_intent(self.session, self.current_turn_id, intent)

            self.loop.run_interactive()
        finally:
            self._running = False
            # 回合末 checkpoint：补写用量/列表缓存再落盘（context_overhead 由
            # baseline.jsonl 重算，不写 metadata/state）。正常路径 loop 内已存过
            # 一次，这里不是幂等 no-op——_sync_to_session 会置脏，save() 必然落盘。
            if getattr(self, "session", None) is not None:
                self._sync_to_session()
                self.session.save()
            # 落盘之后再通知，接入端重拉时才能拿到完整状态
            self.sink.on_turn_complete()

    # ─── master session fork ─────────────────────────────────────

    def fork_session(self, next_steps: str = "", label: str | None = None) -> dict:
        """Clone the completed-turn context of this master session into a sibling.

        Fork is a session-level operation, not a worker handoff. With an empty
        next_steps it only copies the current session snapshot. With a next-stage
        task it copies the snapshot (or falls back to a handoff document when
        the snapshot is too large) and starts that task.
        """
        if self.role != "master":
            return {"status": "error", "message": "fork is only available for master sessions"}
        existing = [s.get("name", "") for s in SessionStore.list_sessions(self.sessions_dir)]
        name = default_branch_name(self.session.name, label, existing)
        parent_new_format = getattr(self.session, "_new_format", False) is True
        store = SessionStore.create_new_session(
            self.sessions_dir, name,
            metadata={"forked_from": self.current_session_id or self._session_id},
            legacy_format=not parent_new_format,
        )
        # todo 按 session_id 存文件；fork 出新 session 时同步复制，分支后待办不丢
        try:
            from core.todo_store import copy_todos
            if copy_todos(self.current_session_id, store.session_id, self.workspace_uuid):
                logger.info("[fork] 已复制 todo 状态")
        except Exception as e:  # noqa: BLE001 —— 复制失败不阻断 fork
            logger.warning(f"[fork] 复制 todo 失败: {e}")
        # fork 继承父会话的模型覆盖（输入框切换的会话级模型随上下文一起带走）。
        # 只复制真实覆盖，不复制解析后的自当前模型：否则无覆盖的会话 fork 后
        # 会被钉死在当时的默认模型，之后全局改默认模型也跟随不到
        parent_ref = self._session_model_ref()
        if parent_ref:
            store.set_model_ref(parent_ref)
        snapshot = self.get_valid_messages(strip_meta=False)
        max_tokens = int(getattr(getattr(self.config, "system", None), "fork_max_tokens", 100000))
        try:
            token_estimate = self._count_messages_tokens(snapshot)
        except Exception:
            token_estimate = 0

        next_text = (next_steps or "").strip()
        mode = "snapshot"
        use_file_snapshot = parent_new_format and not (next_text and token_estimate > max_tokens)

        if parent_new_format and next_text and token_estimate > max_tokens:
            doc = self.executor.summarize_for_handoff(next_text, "fork context too large", "")
            if not doc or doc.startswith(("（摘要生成失败", "(摘要生成失败")):
                return {"status": "error", "message": "fork summary generation failed"}
            store.add_message("user", doc, meta={"fork": True, "handoff": True})
            mode = "handoff"
            token_estimate = 0
            store.save(force=True)
        elif use_file_snapshot:
            # 先把内存中未落盘的消息/状态写入源会话，再整文件复制
            try:
                self.session.save(force=True)
            except Exception as e:  # noqa: BLE001 —— 落盘失败仍按当前磁盘快照 fork
                logger.warning("[fork] 保存父会话失败: %s", e)
            # 新格式直接复制会话文件（路径相对 session_dir，无需改写）：
            # messages/checkpoints/baseline + attachments/tool-results（含回复 JSON）。
            from core.session import session_format as _sf

            src = self.session_dir
            dst = store.session_dir
            for fname in (
                _sf.MESSAGES_FILE, _sf.CHECKPOINTS_FILE, _sf.BASELINE_FILE,
            ):
                src_file = src / fname
                if src_file.is_file():
                    shutil.copy2(src_file, dst / fname)
            for dirname in (_sf.ATTACHMENTS_DIR, _sf.TOOL_RESULTS_DIR):
                src_dir = src / dirname
                if src_dir.is_dir():
                    shutil.copytree(src_dir, dst / dirname, dirs_exist_ok=True)
            # 兼容：新会话里若仍引用旧式根目录外部工具输出（输出文件/回复 txt），一并复制
            copied_legacy = _copy_referenced_tool_outputs(src, dst, snapshot)
            if copied_legacy:
                logger.info("[fork] 复制旧式工具输出文件 %d 个", copied_legacy)
            loaded_store = SessionStore.load_session(store.session_id, self.sessions_dir)
            if loaded_store is not None:
                store = loaded_store
            # 复制当前 context 态（epoch/invalidated/水位/usage 锚点）；运行态/列表缓存重置
            parent_ctx = self.session.get_context_state()
            copied_ctx = {
                "epoch": int(parent_ctx.get("epoch") or 0),
                "usage": copy.deepcopy(parent_ctx.get("usage")),
                "invalidated_ids": list(parent_ctx.get("invalidated_ids") or []),
                "pruned_images": copy.deepcopy(
                    parent_ctx.get("pruned_images") or {"demoted_until": None}
                ),
            }
            store._context_state = copied_ctx
            if parent_ref:
                store.metadata["model_ref"] = parent_ref
            else:
                store.metadata.pop("model_ref", None)
            # 新会话列表缓存按复制后的消息重新计算
            store.metadata["updated_at"] = now_str()
            store._bump_index_version()
            store.save(force=True)
        else:
            # 旧格式父会话：保持快照逐条复制兼容路径（image_refs/cache 输出重写）
            src_attachments = self.session_dir / "attachments"
            if src_attachments.is_dir():
                shutil.copytree(
                    src_attachments,
                    store.session_dir / "attachments",
                    dirs_exist_ok=True,
                )
            try:
                from core.ws.workspace_layout import legacy_tool_output_dir
                src_key = str(getattr(self, "_session_id", "") or self.current_session_id or "")
                src_cache = legacy_tool_output_dir(self.workspace_uuid, src_key)
                dst_cache = legacy_tool_output_dir(self.workspace_uuid, store.session_id)
                if src_cache.is_dir():
                    shutil.copytree(src_cache, dst_cache, dirs_exist_ok=True)
                    try:
                        from pathlib import Path as _Path
                        cwd = _Path(self.cwd).resolve()
                        src_prefixes = {str(src_cache), src_cache.resolve().relative_to(cwd).as_posix()}
                        dst_prefix = dst_cache.resolve().relative_to(cwd).as_posix()
                    except Exception:
                        src_prefixes = {str(src_cache)}
                        dst_prefix = str(dst_cache)
                    for msg in snapshot:
                        content = msg.get("content")
                        if not isinstance(content, list):
                            continue
                        for block in content:
                            if not isinstance(block, dict):
                                continue
                            refs = (block.get("meta") or {}).get("image_refs") or []
                            for ref in refs:
                                if isinstance(ref, dict) and ref.get("path"):
                                    value = str(ref["path"])
                                    for prefix in src_prefixes:
                                        if prefix and value.startswith(prefix):
                                            value = dst_prefix + value[len(prefix):]
                                            break
                                    ref["path"] = value
            except Exception as e:  # noqa: BLE001 —— 复制失败不阻断 fork
                logger.warning(f"[fork] 复制 cache 输出失败: {e}")
            if not next_text:
                for msg in snapshot:
                    store.add_message(
                        msg.get("role", "user"),
                        msg.get("content", ""),
                        meta={k: v for k, v in (msg.get("meta") or {}).items() if k != "seq"},
                    )
            elif token_estimate > max_tokens:
                doc = self.executor.summarize_for_handoff(next_text, "fork context too large", "")
                if not doc or doc.startswith(("（摘要生成失败", "(摘要生成失败")):
                    return {"status": "error", "message": "fork summary generation failed"}
                store.add_message("user", doc, meta={"fork": True, "handoff": True})
                mode = "handoff"
                token_estimate = 0
            else:
                for msg in snapshot:
                    store.add_message(
                        msg.get("role", "user"),
                        msg.get("content", ""),
                        meta={k: v for k, v in (msg.get("meta") or {}).items() if k != "seq"},
                    )
            if mode == "snapshot":
                self.session.copy_baseline_to(store.session_dir)
                copied_outputs = _copy_referenced_tool_outputs(
                    self.session_dir, store.session_dir, snapshot)
                if copied_outputs:
                    logger.info("[fork] 复制工具输出文件 %d 个", copied_outputs)
            store.save(force=True)

        clone = SessionRunner(
            self.config,
            role=self.role,
            cwd=self.cwd,
            workspace_uuid=self.workspace_uuid,
            initial_session=store,
            permission_store=self.permission_store,
            permission_rules=self.permission_rules,
        )
        clone.set_turn_interface(self._turn_interface)
        auto_run = bool((next_steps or "").strip())
        from .session_registry import registry
        key = registry.register_hosted(
            self.workspace_uuid, store.session_id, clone, claim=auto_run, reason="fork"
        )
        from core.default_sink import bind_default_sink
        bind_default_sink(clone, self.workspace_uuid, store.session_id)
        try:
            from core.agent_mailbox import get_agent_mailbox
            mbus = get_agent_mailbox()
            mbus.register_session(store.session_id, name)
            mbus.register_agent(store.session_id, store.session_id)
        except Exception as e:
            logger.warning(f"[fork] mailbox register failed: {e}")

        self._publish_fork_session_created(store.session_id, name, mode)
        result = {
            "status": "running" if auto_run else "idle",
            "session_id": store.session_id,
            "name": name,
            "mode": mode,
            "token_estimate": token_estimate,
        }
        if not auto_run:
            return result

        def _run() -> None:
            try:
                clone.run(user_input=next_steps, meta={"fork": True})
            except Exception as e:
                self._persist_clone_error(clone, e)
            finally:
                registry.release(key)

        threading.Thread(
            target=_run, daemon=True, name=f"fork-{store.session_id}"
        ).start()
        return result

    def _publish_fork_session_created(self, new_session_id: str,
                                      name: str, mode: str) -> None:
        try:
            from core.event_bus import get_event_bus
            get_event_bus().publish({
                "type": "session_fork_created",
                "workspace_uuid": self.workspace_uuid,
                "session_id": self.current_session_id,
                "new_session_id": new_session_id,
                "new_name": name,
                "mode": mode,
            })
        except Exception:
            logger.debug("[fork] session_fork_created publish failed", exc_info=True)

    def _persist_clone_error(self, clone: SessionRunner,
                             exc: BaseException) -> None:
        try:
            clone.session.add_message(
                "assistant", f"错误: {exc}",
                meta={"error_notice": True}, flush=True,
            )
            clone.session.save()
        except Exception:
            logger.warning("[fork] persist clone error failed", exc_info=True)

    def _settle_expired_approvals(self) -> int:
        """入口扫描：把已过期的审批占位结算为「超时未响应」（只结算，不恢复）。

        覆盖看门狗看不到的场景：runner 被 LRU 淘汰、服务重启后首次加载、
        看门狗停止期间到达的期限。新回合在投递排队消息前先结算，避免用户
        的新消息被误判为旧审批的答案。
        """
        if self._mode != "interactive":
            return 0
        try:
            from core.approval.approval_cards import settle_expired_approvals
            settled = settle_expired_approvals(
                self.session, permission_store=self.permission_store)
        except Exception as e:  # noqa: BLE001 —— 结算失败不能阻断回合启动
            logger.warning(f"[SessionRunner:{self.role}] 过期审批结算失败: {e}")
            return 0
        if settled:
            logger.info(
                f"[SessionRunner:{self.role}] 已结算 {len(settled)} 条过期审批"
                f"（session={getattr(self, 'current_session_id', '')}）"
            )
        return len(settled)

    def _resume_loop(self, sink: OutputSink | None = None,
                     interface: str | None = None, *, reason: str = "") -> None:
        """共享恢复路径：重新进入 interactive 循环，不重置本轮迭代计数。

        后台完成回调来自 agent_tool/background 多个线程；非阻塞锁保证同一
        runner 同时只有一个恢复循环（原先 is_running() 的 check-then-act 有竞态）。
        ``interface`` 非 None 时：拿到锁后声明驱动接口，循环结束再复位——
        只有真正执行恢复的线程才动接口，抢锁失败直接返回、不干扰在跑的回合。

        ``turn/resume`` 在这里分发（三条恢复路径的共同落点）：``reason`` 说明
        是谁触发的恢复（ask_user / notification / watchdog），空串表示未标注。
        """
        if not self._resume_lock.acquire(blocking=False):
            logger.warning(f"[SessionRunner:{self.role}] 恢复循环已在运行，忽略重复 resume")
            return
        try:
            if interface:
                self.set_turn_interface(interface)
            self._ensure_current_turn_id()
            self._stopped = False
            self._running = True
            self.sink = layer_sink(self.default_sink, sink)
            self._turn_has_custom_sink = sink is not None and sink is not self.default_sink
            # turn/resume：恢复一个带占位符的会话（§4.2 #14）。waterfall，监听器
            # 返回 None / Continue 即交棒；Abort 否决本次恢复（不发 LLM、不落盘）。
            decision = hooks_bridge.waterfall(self, "turn/resume", state=self, reason=reason)
            if isinstance(decision, Abort):
                # 未进入内层 try/finally：状态复位与锁释放要在这里自己做，
                # 否则 runner 会永远停在 _running=True（后续回合被误判为在跑）。
                logger.info(f"[SessionRunner:{self.role}] 恢复被拒绝: {decision.reason}")
                self._running = False
                self._turn_has_custom_sink = False
                self.sink = self.default_sink
                return
            try:
                # turn/start（reason="resume"）：恢复不是新输入的准入，user_input=None，
                # 监听器默认放行；此处不消费返回值（§十三 #11 只用于区分新/恢复回合）。
                hooks_bridge.waterfall(
                    self, "turn/start", state=self, reason="resume",
                    interface=self._turn_interface, user_input=None,
                )
                # 恢复复用 loop.run_interactive，turn/start 的 reason 标成 "resume"（§十三 #11）
                self.loop.run_interactive(reason="resume")
            finally:
                self._running = False
                # 回合末 checkpoint：补写用量并落盘（_sync_to_session 置脏，
                # save() 必然重写一次 index.json/meta.json，不是幂等 no-op）
                self._sync_to_session()
                self.session.save()
                # 落盘之后再通知，接入端重拉时才能拿到完整状态
                self.sink.on_turn_complete()
        finally:
            try:
                if interface:
                    self.set_turn_interface(None)
            finally:
                self._resume_lock.release()

    def resume_after_ask_user(self, sink: OutputSink | None = None) -> None:
        """恢复循环：用于历史占位会话（旧审批卡 / 工作流运行表单）结算后的继续。"""
        self._resume_loop(sink=sink, reason="ask_user")

    def _resume_interface(self) -> str | None:
        """恢复回合沿用的驱动接口：当前已声明则不动（None），否则回退最近一次。

        后台通知恢复没有接口层请求可依据；不沿用的话 ``interface_scoped``
        工具（send_user_file 等）在恢复回合里全部不可见、能力段为空。
        """
        if self._turn_interface is not None:
            return None
        return self._last_turn_interface

    def resume_from_notification(self, sink: OutputSink | None = None,
                                 interface: str | None = None) -> None:
        """恢复 interactive 循环以处理待处理的后台通知（不追加新用户消息）。

        供接口层在后台子代理完成、master 空闲时继续循环（/resume 端点）。
        有未答复的 ask_user/审批占位时拒绝恢复：先让用户处理卡片。
        ``interface``：接口层明确声明的驱动接口（如 Web 端点传 "web"）；
        未传时沿用最近一次驱动接口（见 :meth:`_resume_interface`）。
        """
        try:
            from core.approval.approval_cards import find_pending_ask_user
            from core.pending.lookup import has_live_pending
            if find_pending_ask_user(self.session) or has_live_pending(self):
                logger.info("[SessionRunner] 有待答复卡片，忽略通知恢复")
                return
        except Exception:  # noqa: BLE001
            logger.debug("[SessionRunner] 待答占位检查失败", exc_info=True)
        self._resume_loop(sink=sink, interface=interface or self._resume_interface(),
                          reason="notification")

    def _handle_background_session_complete(self, task_id: str, status: str) -> None:
        """后台 session 完成后自动恢复 master 循环（如果 master 空闲）。

        由后台 agent 与 shell 任务的 on_background_complete 回调触发。
        检查 message_bus 是否有未读通知，如果有且 master 空闲，则自动恢复循环。
        使用 default_sink（发布事件到全局事件总线）。

        回调签名统一为 ``(task_id, status)``；两者都先投递 mailbox 通知再触发，
        所以这里不依赖传入参数，只以「邮箱有没有未读」为准。
        """
        if self._mode != "interactive":
            return
        if self.is_running():
            # master 正在运行，不需要恢复（循环会在下次迭代时拾取通知）
            return
        # 有未答复的 ask_user/审批占位：回合处于「等待外部输入」，通知不能
        # 抢先恢复循环（否则模型会在卡片未答时继续执行）。
        try:
            from core.approval.approval_cards import find_pending_ask_user
            from core.pending.lookup import has_live_pending
            if find_pending_ask_user(self.session) or has_live_pending(self):
                return
        except Exception:  # noqa: BLE001 —— 检查失败按可恢复处理（与旧行为一致）
            logger.debug("[SessionRunner] 待答占位检查失败", exc_info=True)
        # 检查 message_bus 是否有未读通知
        try:
            from core.agent_mailbox import get_agent_mailbox
            mbus = get_agent_mailbox()
            if not mbus.has_unread(self._session_id):
                return  # 没有未读通知，不需要恢复
        except Exception:
            return
        # 使用 default_sink（发布到全局事件总线）
        logger.info(f"[SessionRunner:{self.role}] 后台任务 {task_id} 完成，自动恢复 master 循环")
        self._resume_loop(sink=self.default_sink, interface=self._resume_interface(),
                          reason="notification")

    def _image_history_mode(self) -> str:
        """当前图片历史策略：full | current_turn。"""
        config = getattr(self, "config", None)
        return getattr(getattr(config, "images", None), "history_mode", "current_turn")

    def _ensure_current_turn_id(self) -> None:
        """恢复路径沿用最近一条 user 消息的 turn_id；没有则新建。"""
        if self.current_turn_id:
            return
        for msg in reversed(self.messages):
            meta = msg.get("meta") or {}
            tid = meta.get("turn_id")
            if msg.get("role") == "user" and tid:
                self.current_turn_id = str(tid)
                return
        self.current_turn_id = generate_short_id()

    def attach_session(self, session_store: SessionStore) -> None:
        """把 runner 附着到一个 SessionStore（切换会话 / 新建会话共用）。

        同步 session/context 引用、messages、工具 session 引用、usage 与缓存基线，
        避免切换与新建两条路径各自重复实现（曾各写一份、易漏）。
        """
        self.session = session_store
        self.context.set_session(session_store)  # 同步 context 引用，保持一致
        self.current_session_id = session_store.session_id
        self._session_id = session_store.session_id
        self.master_session_id = session_store.session_id
        self.session_dir = session_store.session_dir
        # 判定器构造时绑定的默认会话目录，切会话后必须同步，否则 judge 审计写进旧会话
        judge = getattr(self, "permission_judge", None)
        if judge is not None:
            judge.session_dir = self.session_dir
        # 会话级批准与待决审批属于旧会话：就地清空（工具/裁决器/判定器共享同一 store）
        store = getattr(self, "permission_store", None)
        if store is not None and hasattr(store, "reset"):
            store.reset()
        self.messages = session_store.messages
        self._usage = session_store.get_usage()
        self.current_turn_id = ""
        self._bind_pending_hub()
        self._recover_pending_on_load()
        runtime = getattr(self, "approval_runtime", None)
        if runtime is not None:
            runtime.session_dir = self.session_dir
            runtime.session_key = self.pending_session_key
            runtime.interface = str(self._turn_interface or "")
        # 上一次请求的服务端实际值属于旧会话，清掉后由新会话 metadata / 下一次请求重建
        self._last_server_usage = None
        self._last_request_prefix = None
        self._turn_image_index.clear()
        self._ensure_current_turn_id()
        for tool in self.tools:
            tool.session = session_store
        # 切换会话后清除 prompt section 缓存（不同会话可能有不同上下文）
        self._prompt_section_cache.clear()
        # 重置缓存基线（不同会话的 cache_read 不可比），但保留累计统计
        self.cache_state.reset_after_compact()
        # 会话级模型覆盖 + 工作流面板工具 + 从统一基线恢复激活集合
        self._bind_session_runtime()

    def switch_session(self, session_id: str) -> None:
        """Switch to a different (existing) session."""
        loaded = SessionStore.load_session(session_id, self.sessions_dir)
        if loaded:
            self.attach_session(loaded)
            logger.info(f"Switched to session: {session_id}")
            hooks_bridge.emit(
                self, "session/start", state=self,
                exec_id=getattr(self, "_exec_id", ""), reason="switch",
            )
            return
        logger.warning(f"Session not found: {session_id}")

    def get_usage(self) -> dict[str, float]:
        """返回 usage 统计（只读，不回写 session）。

        此前实现先 _sync_to_session() 再读：从未运行过 LLM 调用的 runner
        （重启/淘汰重建后的首次 /context 等）会把已持久化的速度覆盖为 0。
        速度由 ConversationStore 按调用计速并随 _usage 持久化，直接读取即可。
        """
        return self.context.get_usage()

    def close(self) -> None:
        """丢弃未入池的 runner 时注销它可能占用过的 hub（不覆盖别人持有的）。"""
        try:
            from core.pending.lookup import unregister_hub

            hub = getattr(self, "pending_hub", None)
            if hub is not None:
                unregister_hub(getattr(self, "pending_session_key", ""), hub)
        except Exception:  # noqa: BLE001 —— 注销失败不阻断关闭
            logger.debug("[SessionRunner:%s] 注销待答中心失败", self.role, exc_info=True)
        super().close()

    def cleanup(self) -> None:
        """Clean up resources before exit."""
        if self._mode == "interactive":
            self._sync_to_session()
            self.session.save()
        try:
            from core.pending.lookup import unregister_hub
            hub = getattr(self, "pending_hub", None)
            if hub is not None:
                hub.cancel_all(outcome="cancelled", source="cancel")
            unregister_hub(getattr(self, "pending_session_key", ""), hub)
        except Exception:  # noqa: BLE001 —— 待答清理失败不阻断清理
            logger.debug("[SessionRunner:%s] 待答中心清理失败", self.role, exc_info=True)
        super().close()
        from core.browser.browser_service import release_browser_session

        release_browser_session(
            getattr(self, "_session_id", "") or getattr(self, "current_session_id", ""))

    # ─── autonomous（worker/lite）：自主执行 ────────────────────────

    def _build_task_message(self) -> str:
        """Build task+plan as first user message (pinned, survives compression)."""
        lines = ["## Assigned Task", ""]

        lines.append("### Objective")
        lines.append("")
        lines.append(self.task)
        lines.append("")

        if self.plan:
            lines.append("### Execution Plan")
            lines.append("")
            for i, step in enumerate(self.plan, 1):
                lines.append(f"{i}. {step}")
            lines.append("")
            lines.append("Execute these steps in order. Report progress as you complete each step.")
            lines.append("")

        lines.append(
            f"Iteration budget: at most {self.max_iterations} tool-call rounds. "
            "Budget notices may appear near the limit — comply immediately."
        )
        lines.append("")

        # 下放主代理会话级批准的命令与工作区已落盘规则（共享同一实例，子代理可直接执行）
        approved_section = build_approved_actions_section(self.permission_store, self.permission_rules)
        if approved_section:
            lines.append(approved_section)

        return "\n".join(lines)

    @staticmethod
    def _downgrade_permission_result(result: dict) -> None:
        """autonomous 无 ask_user：把"需用户批准"的结果降级为普通错误，不挂起不询问。"""
        if META_KEY in result.get("meta", {}):
            result["is_error"] = True
            result["content"] = "该操作需要用户（主代理会话）批准，子代理无法执行，请换用非拦截方式或告知主代理。"
            result["meta"].pop(META_KEY, None)
            result["meta"].pop("ask_user_completed", None)
            # executor 已抑制该占位的 on_tool_result，批循环据此补发最终结果
            result["meta"]["permission_resolved"] = True

    def _elapsed_seconds(self) -> float:
        """Calculate elapsed seconds since start."""
        if self._started_at is None:
            return 0.0
        return (datetime.now() - self._started_at).total_seconds()

    def epoch_stats(self, iterations: int) -> AgentStats:
        """当前 epoch 的原始统计，用于 epoch 归档。"""
        return AgentStats(
            iterations=iterations,
            message_count=len(self.messages),
            tool_call_count=self._tool_call_count,
        )

    def stats(self, iterations: int) -> AgentStats:
        """整个 exec 的累计统计（stats_base + 当前 epoch）。"""
        return self._stats_base + self.epoch_stats(iterations)

    def _snapshot(self, iterations: int, status: str, *,
                  phase: str = "", current_tool: str = "", summary: str = "",
                  exit_reason: str = "", final: bool = False) -> dict:
        """构造执行日志快照（委托 persistence 提供者，见 §五）。"""
        from core.runtime.providers import persistence

        return persistence.snapshot(
            self, iterations, status,
            phase=phase, current_tool=current_tool, summary=summary,
            exit_reason=exit_reason, final=final,
        )

    def _save_progress(self, iterations: int, *, phase: str = "running",
                       current_tool: str = "", tool_calls: int | None = None,
                       force: bool = False) -> None:
        """保存执行进度（index.json + session_progress 事件）。

        Args:
            iterations: LLM 调用轮次数
            phase: 当前阶段（running/check/finalizing/done）；
                **不要**把阶段传给 status —— status 在整个执行期恒为 running
            current_tool: 正在执行的工具名
            tool_calls: 本批新增的工具调用数（累加到 _tool_call_count）
            force: 绕过 0.5s 事件节流（检查阶段进出等需要立即反馈的切换）
        """
        from core.runtime.providers import persistence

        # 累加工具调用计数：interactive 模式没有 exec_id 也要计数（fork 步骤统计要用）
        if tool_calls is not None and tool_calls > 0:
            self._tool_call_count += tool_calls

        # interactive 模式可能没有 _exec_id（只有 autonomous/worker 才有）
        exec_id = getattr(self, '_exec_id', None)
        if not self.session_dir or not exec_id:
            return

        # 供 agent 工具的 status/list 读取（此前该属性从未赋值，状态永远显示 none）
        self._current_tool = current_tool

        log_data = persistence.snapshot(
            self, iterations, "running", phase=phase, current_tool=current_tool,
        )
        try:
            persistence.write_snapshot(self, log_data)
        except Exception as e:
            logger.warning(f"[SessionRunner:{self.role}] Failed to save progress: {e}")

        # 发布进度事件供前端实时更新 header（节流：每 0.5s 最多一次）
        if self._event_publisher:
            now = time.monotonic()
            if persistence.should_emit_progress(
                self._last_progress_event_time, now, force=force
            ):
                self._last_progress_event_time = now
                try:
                    self._event_publisher(
                        "session_progress",
                        exec_id=exec_id,
                        status="running",
                        phase=phase,
                        current_tool=current_tool,
                        epoch=self.epoch,
                        stats=self.stats(iterations).to_dict(),
                    )
                except Exception:
                    pass

    def is_terminal(self) -> bool:
        """本次执行是否已终结（``_finalize`` 写过终态）。

        ``wrapup`` 是终态（90% 收尾交付）。子代理状态汇总用它取代
        手写的状态集合比较。
        """
        return bool(self._finalized) and is_terminal(
            getattr(self, "_final_status", "") or ""
        )

    def _finalize(self, status: str, summary: str, iterations: int) -> None:
        """写入最终执行日志，幂等；同一个 runner 只写一次。

        ``status`` 必须是 ``ExecStatus`` 取值（终态）。原来的 ``handoff`` 例外
        已删除：它表示「未终结、由续任 epoch 接管」，而续任机制早已移除，
        没有任何调用方再传它。停机原因需要区分时用 ``exit_reason`` 表达。
        """
        from core.runtime.providers import persistence

        if self._finalized:
            return
        if status not in {e.value for e in ExecStatus}:
            raise ValueError(
                f"_finalize 收到未知 status={status!r}；"
                f"合法值：{sorted(e.value for e in ExecStatus)}"
            )
        self._finalized = True
        self._final_status = status
        if not self.session_dir:
            return
        log_data = persistence.snapshot(
            self, iterations, status, phase=ExecPhase.DONE.value, current_tool="",
            summary=summary, exit_reason=status, final=True,
        )
        try:
            self.session_dir.mkdir(parents=True, exist_ok=True)
            persistence.write_snapshot(self, log_data, summary=summary)
        except Exception as e:
            logger.warning(f"[SessionRunner:{self.role}] Failed to finalize: {e}")

    def _persist_exec_messages(self) -> None:
        """旧格式执行消息写入 ``epochs/{epoch}.messages.jsonl``（新格式走 session.save）。"""
        from .session import append_exec_messages, exec_messages_path

        if (not self.session_dir or not getattr(self, "_exec_id", None)
                or getattr(self, "session", None) is not None):
            return
        append_exec_messages(
            exec_messages_path(self.session_dir, self.epoch),
            self.messages,
            self._exec_msg_state,
        )


# ─── 装配点登记 ──────────────────────────────────────────────────────
# 会话注册表（core.session.session_registry）不 import 本模块（否则成环），
# 由本模块在类定义完成后把构造函数注入进去。
from .session_registry import set_runner_factory as _set_runner_factory  # noqa: E402

_set_runner_factory(SessionRunner)
