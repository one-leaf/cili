"""统一 SessionRunner 类：合并原交互式/自主式执行引擎。

行为差异由角色 JSON（core/agents/{role}.json）驱动：
- ``mode=interactive``（master）→ 会话持久化、流式输出、ask_user/审批、可恢复循环
- ``mode=autonomous``（worker/lite）→ pinned 任务消息、自主执行、检查阶段/预算预警/进度持久化

系统提示词由 ``core/prompt_builder.build_system_prompt()`` 按角色 JSON 的
blocks 拼装；注入型 user 层（project_instructions/context）在 ``_get_messages_with_header``
中合并并做防连续 user 合并。模型取 ``config.{role}_model or config.model``。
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

from core import dynamic_context
from core.agent_stats import AgentStats
from core.approval_cards import ABORT_LABEL, APPROVE_LABEL, REJECT_LABEL, REMEMBER_LABEL
from core.base_session_runner import BaseSessionRunner
from core.config import (
    Config,
    get_workspace_data_dir,
    get_workspace_sessions_dir,
)
from core.fs_utils import atomic_write_json
from core.handoff import user_input_text
from core.interface_profile import resolve_profile
from core.llm import create_llm_client
from core.llm import deepseek_capabilities as capabilities
from core.output_sink import OutputSink, layer_sink
from core.permission_settings import get_permission_config
from core.prompt_builder import (
    USER_LAYER_GENERATORS,
    build_static_prompt,
)
from core.role_config import load_role
from core.security.permission_state import append_permission_audit
from core.security.runtime import build_permission_stack, build_permission_store_rules
from core.session import (
    SessionIdentity,
    SessionStore,
    build_exec_log_data,
    clear_turn_user_intent,
    default_branch_name,
    generate_short_id,
    set_turn_user_intent,
)
from core.session_runner_runtime.loop import (
    BUDGET_FINAL_PROMPT,
    BUDGET_FINAL_RATIO,
    BUDGET_WARN_PROMPT,
    BUDGET_WARN_RATIO,
    Loop,
    LoopPolicy,
)
from core.time_utils import now_str
from core.tools import create_tools, get_tool_by_name
from core.tools.deepseek_web import SERVER_TOOL_NAMES
from core.tools.permission import (
    META_KEY,
    build_approved_actions_section,
    build_permission_question,
)

# 状态词表：status 只表达生命周期，终态之外一律 running。
# 阶段（phase：running/check/handoff/finalizing）只用于展示，绝不写进 status。
TERMINAL_STATUSES = frozenset({
    "completed", "failed", "error", "timeout", "stopped",
})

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

    ``tool_result._meta.output_path`` 指向会话根目录的 ``*.json/*.txt``（多模态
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
            output_path = str((block.get("_meta") or {}).get("output_path") or "").strip()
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


def _strip_system_reminder(text: str) -> str:
    """去掉生成器产生的 ``<system-reminder>`` 外壳（项目指令/面板改为普通 block）。"""
    stripped = text.strip()
    opening = "<system-reminder>"
    closing = "</system-reminder>"
    if stripped.startswith(opening) and stripped.endswith(closing):
        return stripped[len(opening):-len(closing)].strip()
    return stripped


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
        # 本次回合是否有接口专属 sink（请求级 SSE / IM 输出）。
        # 无专属 sink 的后台/自动恢复回合，出站文件由 default_sink 兜底交付。
        self._turn_has_custom_sink = False
        self._turn_iterations = 0  # 单个用户轮次内的累计迭代（跨 ask_user/session resume 不重置）
        # 当前回合是否已提示待压缩 / 100% 强制压缩是否已失败（每回合重置）
        self._pending_compact_notified = False
        self._force_compact_failed = False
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

        # 会话级模型覆盖优先（用户从输入框切换的模型）；未覆盖时用角色默认模型。
        # parent_model_ref：父 runner 的当前模型引用（agent 工具委派），与
        # 会话元数据覆盖同通道应用；解析失败时同样回退角色默认模型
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

        # 统一循环编排层（Step 4）：交互/自主共用同一骨架，参数实时读 runner/role_cfg
        self.loop = Loop(
            self,
            LoopPolicy(
                runner=self,
                mode=self._mode,
                on_max_iterations="soft" if self._mode == "interactive" else "hard",
            ),
        )

        # Create LLM client（角色模型，max_tokens 取角色配置与模型上限的较小值）
        self.client = self._build_client(self.model)

        if self._mode == "interactive":
            # 权限三件套：会话级存储 + 统一规则引擎（全局层 + 工作区层）+ 裁决器。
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

        # 统一裁决器与 lite 判定器：interactive 与 autonomous 都具备判定能力；
        # 有无「询问用户」通道由 role_cfg.approval 决定（master=True，worker/lite=False）。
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

        self._streaming = self.role_cfg.streaming
        self._rebuild_tools()
        # prompt section 缓存：context 块等动态内容 session 内只算一次
        self._prompt_section_cache: dict[str, str] = {}
        # autonomous 用缓存的 system prompt（interactive 每轮在 run 入口重建，
        # 构造时构建只会白扫一次 skills/memory）
        self._system_prompt = self._build_system_prompt() if self._mode == "autonomous" else []

    # ─── mode 专属初始化 ────────────────────────────────────────────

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

        if getattr(self, "session", None) is not None:
            self.session.image_history_mode = self._image_history_mode()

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
        """按模型配置创建客户端，并应用角色级 max_tokens 上限。"""
        # 工作区敏感词规则：上行请求（对话/压缩/总结/子代理）统一在此挂上
        client = create_llm_client(model, sensitive_dir=get_workspace_data_dir(self.workspace_uuid))
        role_max_tokens = self.role_cfg.max_tokens
        if role_max_tokens and isinstance(model.max_output_tokens, int):
            client.max_tokens = min(role_max_tokens, model.max_output_tokens)
        return client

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

    def _apply_session_model(self) -> None:
        """会话切换后应用其模型覆盖；覆盖失效时回退角色默认模型。"""
        if getattr(self, "_mode", "") != "interactive":
            return
        saved_ref = self._session_model_ref()
        fallback_ref = self._role_model_ref()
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

        # MCP 动态工具（默认 deferred，tool_search 按需激活）：
        # 配置按工作区存放（{workspace}/.cili/mcp/），仅注入当前工作区的服务器。
        # provider 内部对配置签名做 diff，签名未变化不重连，每次 rebuild 开销很小。
        # 青少年模式：外部 MCP 工具不经过 cili 的路径/审批管道，是绕过旁路，
        # 默认禁用（解锁窗口内可用）。裁剪在重建时做，回合中不重挂。
        from core.teen_mode import get_teen_mode
        from core.tools.mcp import MCPToolWrapper
        teen = get_teen_mode()
        teen_mcp_denied = (teen.is_enabled()
                           and (teen.policy().get("mcp_tools") or "deny") == "deny"
                           and not teen.is_unlocked())
        if getattr(self.role_cfg, "mcp", False) and not teen_mcp_denied:
            from core.mcp_store import load_mcp_servers
            mcp_servers = load_mcp_servers(self.workspace_uuid)
            if mcp_servers:
                from core.mcp_client import get_provider
                provider = get_provider()
                provider.ensure_connected(self.workspace_uuid, mcp_servers)
                wrappers = provider.get_wrappers(self.workspace_uuid)
                # get_wrappers 返回 provider 缓存的共享对象；权限三件套是
                # per-runner 的，必须浅拷贝后再挂，不能改写共享 wrapper。
                for wrapper in (copy.copy(w) for w in wrappers):
                    wrapper.permission_store = self.permission_store
                    wrapper.permission_rules = self.permission_rules
                    wrapper.permission_policy = self.permission_policy
                    self.tools.append(wrapper)

        # DeepSeek 服务端联网工具：注入实时模型（切模型后立即生效）与
        # 能力缺失回调（上游拒绝后重算可见性，后续轮次不再下发）。
        for tool in self.tools:
            set_model_provider = getattr(tool, "set_model_provider", None)
            if callable(set_model_provider):
                set_model_provider(lambda: self.model)
            set_missing = getattr(tool, "set_capability_missing_handler", None)
            if callable(set_missing):
                set_missing(self._apply_tool_visibility)
            set_runtime_provider = getattr(tool, "set_runtime_provider", None)
            if callable(set_runtime_provider):
                set_runtime_provider(lambda: self)

        # 基础 deferred 集合：角色声明的 + MCP 动态工具（后者默认 deferred，
        # 由 tool_search 按需激活）。接口专属工具的过滤在 _apply_tool_visibility 里做。
        self._base_deferred_names: set[str] = set(self.role_cfg.deferred_tools) | {
            t.name for t in self.tools if isinstance(t, MCPToolWrapper)
        }
        self._deferred_names: set[str] = set(self._base_deferred_names)
        self._apply_tool_visibility()

        # 校验 deferred_tools 白名单：deferred_tools 按「工具 name」匹配（非注册键），
        # 未匹配到任何已加载工具的条目会静默失效，故显式告警。
        # role JSON 的 tools 用注册键，deferred_tools 用工具 name；两者现已统一为 todo_write。
        matched_deferred = {t.name for t in self._deferred_tools}
        for name in self.role_cfg.deferred_tools:
            if name not in matched_deferred:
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

        self._sync_workflow_tool()

    def _sync_workflow_tool(self) -> None:
        """工作流工具只注入工作流面板会话；普通 master/worker/lite 不加载。

        面板会话沿用 master 角色（编辑与运行共用同一对话），因此不能在角色
        白名单里静态声明 workflow 工具——否则普通会话也会带上完整 schema。
        """
        if self.role != "master" or self._mode != "interactive":
            return
        metadata = getattr(getattr(self, "session", None), "metadata", None)
        want = isinstance(metadata, dict) and isinstance(metadata.get("workflow_panel"), dict)
        current = get_tool_by_name(self.tools, "workflow") is not None
        if want == current:
            return
        if want:
            from core.tools.workflow import WorkflowTool

            tool = WorkflowTool(
                cwd=self.cwd,
                workspace_uuid=self.workspace_uuid,
                session=self.session,
            )
            tool.agent_role = self.role
            self.tools.append(tool)
        else:
            self.tools = [t for t in self.tools if t.name != "workflow"]
        self._apply_tool_visibility()

    def _eligible_tools(self) -> list:
        """本回合可用的工具：接口专属工具只在自己的接口下出现；
        DeepSeek 服务端联网工具只在 DeepSeek 模型 + Anthropic 协议下出现。"""
        deepseek_ok = capabilities.tools_visible(getattr(self, "model", None))
        return [
            t for t in self.tools
            if _interface_allows(t, self._turn_interface)
            and (deepseek_ok or t.name not in SERVER_TOOL_NAMES)
        ]

    def _apply_tool_visibility(self) -> None:
        """按当前驱动接口重算 eligible → active/deferred → tool_schemas。

        接口专属工具若不属于当前接口，**既不在 active 也不在 deferred**——
        放进 deferred 会被 tool_search 激活（其 deferred_tools 就是 _deferred_tools），
        模型就能在 Web 上把 QQ 专属工具调起来。
        """
        eligible = self._eligible_tools()
        self._deferred_tools = [t for t in eligible if t.name in self._deferred_names]
        self._active_tools = [t for t in eligible if t.name not in self._deferred_names]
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
        # 环境段缓存了工具可用性（temp 等）；工具集变化后失效，避免描述过期。
        # 缓存 key 带当天日期（env_context:YYYY-MM-DD），按前缀整体清除。
        cache = getattr(self, "_prompt_section_cache", None)
        if cache is not None:
            for key in [k for k in cache if k == "env_context" or k.startswith("env_context:")]:
                cache.pop(key, None)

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
        """Move named tools from deferred to active and rebuild tool_schemas."""
        newly = [n for n in names if n in self._deferred_names]
        if not newly:
            return
        self._deferred_names -= set(newly)
        self._apply_tool_visibility()

    def _execute_tool(self, name: str, input_data: dict, tool_use_id: str) -> dict:
        """Override: 拒绝非本接口的专属工具；否则自动激活 deferred 工具。

        纵深防御：模型若硬调（例如历史消息里带过这个 tool_use），也直接拒绝，
        而不是让它在一个没有对应接入端的回合里执行。
        """
        if name in SERVER_TOOL_NAMES and not capabilities.tools_visible(
            getattr(self, "model", None)
        ):
            logger.warning(
                f"[SessionRunner:{self.role}] 当前模型不支持 DeepSeek 联网工具 {name!r}，已拒绝"
            )
            return {
                "type": "tool_result",
                "tool_use_id": tool_use_id,
                "content": f"Error: tool '{name}' is not available for the current model",
                "is_error": True,
                "_meta": {"tool_name": name},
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
                "_meta": {"tool_name": name},
            }
        if name in getattr(self, "_deferred_names", set()):
            self._activate_tools([name])
        return super()._execute_tool(name, input_data, tool_use_id)

    # ─── system prompt / 上下文 ─────────────────────────────────────

    def _build_system_prompt(self) -> list[str]:
        """有会话（interactive / 已绑定 exec 的 autonomous）只返回静态块；
        无会话的兼容路径仍走完整 prompt（环境/记忆随 prompt 构建）。"""
        if getattr(self, "session", None) is not None:
            return build_static_prompt(self)
        from core.prompt_builder import build_system_prompt
        return build_system_prompt(self)

    def _get_messages_with_header(self) -> list[dict]:
        """有效消息 + 旧会话运行时叠加。

        项目指令/工作流面板已在 ``messages[0]`` 内（新会话落盘、旧会话 overlay），
        不再在请求期拼接 user 层注入。
        """
        if getattr(self, "_overlay_blocks", None) is not None:
            return dynamic_context.overlay_messages(self)
        return self.context.get_messages_with_header()

    def _add_attachment_messages(self, extra_messages: list[dict] | None) -> None:
        """附件消息各自独立落盘（带 ``_meta.attachment`` / ``separate``）。"""
        for msg in extra_messages or []:
            self.add_message("user", msg.get("content"), meta=msg.get("_meta"))

    def _build_user_layer_blocks(self) -> list[dict]:
        """项目指令/工作流面板 → 普通 text block（不包 ``<system-reminder>``）。"""
        blocks: list[dict] = []
        for layer in self.role_cfg.user_layers:
            if not layer.get("enabled", True):
                continue
            gen = USER_LAYER_GENERATORS.get(layer.get("type"))
            if gen is None:
                continue  # task/runtime 层运行时写入历史，不在此注入
            msg = gen(self)
            if not msg:
                continue
            content = msg.get("content", "")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = _strip_system_reminder(str(block.get("text") or ""))
                        if text:
                            blocks.append({"type": "text", "text": text})
            else:
                text = _strip_system_reminder(str(content or ""))
                if text:
                    blocks.append({"type": "text", "text": text})
        return blocks

    # ─── interactive（master）：会话管理 ────────────────────────────

    def _sync_to_session(self) -> None:
        """Sync metadata and usage to session (delegated to ConversationStore).

        Note: messages are shared (same reference), no need to sync them.
        """
        self.context.sync_to_session()

    def _snapshot_context_overhead(self) -> None:
        """记录系统提示词 + 工具 schema 的估算开销，供重启后 /context 读取。"""
        if getattr(self, "session", None) is None:
            return
        try:
            from core.compression import count_prompt_overhead

            system_text = "\n".join(self._build_system_prompt())
            info = count_prompt_overhead(
                system_text, getattr(self, "tool_schemas", None)
            )
            self.session.metadata["context_overhead"] = {
                **info,
                "model_ref": self.model_ref or "",
                "updated_at": now_str(),
            }
        except Exception:
            logger.debug(
                f"[SessionRunner:{self.role}] 记录 context_overhead 失败",
                exc_info=True,
            )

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
        self._reset_usage_anchor()
        self._pending_compact_notified = False
        self._force_compact_failed = False
        self._wrapup_triggered = False
        self._demoted_image_paths.clear()
        self._retired_image_carriers.clear()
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
        紧随真实用户消息的附件消息（各自独立 user 消息，位于环境 system 之前）。
        """
        self._stopped = False
        self._running = True
        self._turn_iterations = 0  # 新用户轮次清零，resume 路径保留累计
        self._pending_compact_notified = False
        self._force_compact_failed = False
        # 新用户回合：上一回合图片转引用，当前回合图片重新嵌入。
        self.current_turn_id = generate_short_id()
        clear_turn_user_intent(self.session)  # 新回合才清；resume 同一回合需保留
        self._reset_usage_anchor()
        self._demoted_image_paths.clear()
        self._retired_image_carriers.clear()
        self._turn_image_index.clear()
        self._streaming = streaming
        self.sink = layer_sink(self.default_sink, sink)
        self._turn_has_custom_sink = sink is not None and sink is not self.default_sink

        try:
            # 旧格式会话（首条 user 无 injected_blocks）重启/切换后 overlay 尚未建立：
            # 压缩前先建只读 overlay，否则 full compact 取不到 baseline/项目指令前缀。
            first_user = next(
                (m for m in getattr(self.session, "messages", [])
                 if m.get("role") == "user"), None,
            )
            if (first_user is not None
                    and (first_user.get("_meta") or {}).get("injected_blocks") is None):
                dynamic_context.ensure_baseline(self)
            # 用户输入到达时先检查全压缩：把本次输入作为「下一阶段任务」
            user_text = user_input_text(user_input)
            if user_text:
                self.runner.maybe_full_compact_for_user_input(user_text)

            # 新 user 落盘前把仅当前请求合法的尾部 system 转 pending，避免 system → user
            dynamic_context.prepare_turn_boundary(self)
            # Add user message（loop.run_interactive 在回合前做 checkpoint save）。
            # 纯附件回合正文为空：不写空 user 消息（空文本块会被 provider 拒绝），
            # 附件消息自身就是本回合的 user 边界。
            if user_input:
                self.add_message("user", user_input, meta=meta)
            self._add_attachment_messages(extra_messages)
            # 首次 flush 前把记忆/接口 baseline、项目指令与环境写进消息（旧会话只读叠加）
            dynamic_context.ensure_baseline(self)
            # 权限判定用的回合意图：全量摘要后 recent_user_texts 可能已看不到本次输入
            intent = user_text.strip() or self.runner._last_user_input_text().strip()
            set_turn_user_intent(self.session, self.current_turn_id, intent)

            self.loop.run_interactive()
            dynamic_context.sync_diff(self)
        finally:
            self._running = False
            # 异常兜底 checkpoint：脏数据落盘（正常路径已存过，此处短路）
            if getattr(self, "session", None) is not None:
                self._snapshot_context_overhead()
                self._sync_to_session()
                self.session.save()
            # 落盘之后再通知，接入端重拉时才能拿到完整状态
            self.sink.on_turn_complete()

    # ─── master session fork ─────────────────────────────────────

    def fork_session(self, next_steps: str = "", label: str | None = None, *,
                     metadata: dict | None = None,
                     run_sync: bool = False,
                     on_clone=None,
                     timeout_seconds: int = 0) -> dict:
        """Clone the completed-turn context of this master session into a sibling.

        Fork is a session-level operation, not a worker handoff. With an empty
        next_steps it only copies the current session snapshot. With a next-stage
        task it copies the snapshot (or falls back to a handoff document when
        the snapshot is too large) and starts that task.

        ``run_sync`` 供工作流编排器使用：在调用方线程同步执行并返回结果状态；
        ``on_clone`` 交出 clone 引用（用于停止）；``timeout_seconds`` 为同步模式
        的步骤超时；``metadata`` 合并进新会话的 metadata（工作流标记/hidden 等）。
        """
        if self.role != "master":
            return {"status": "error", "message": "fork is only available for master sessions"}
        existing = [s.get("name", "") for s in SessionStore.list_sessions(self.sessions_dir)]
        name = default_branch_name(self.session.name, label, existing)
        store = SessionStore.create_new_session(
            self.sessions_dir, name,
            metadata={"forked_from": self.current_session_id or self._session_id},
        )
        store.image_history_mode = self._image_history_mode()
        # 动态上下文快照随历史一起复制：否则 fork 会话没有对比基准，
        # sync_diff 永不触发，分支后 memory 变化不会通知模型。
        snapshot_meta = self.session.metadata.get(dynamic_context.DYNAMIC_SNAPSHOT_KEY)
        if isinstance(snapshot_meta, dict):
            store.metadata[dynamic_context.DYNAMIC_SNAPSHOT_KEY] = copy.deepcopy(snapshot_meta)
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
        # 工具图片 sidecar 在 session 目录；fork 必须复制，否则引用失效。
        src_attachments = self.session_dir / "attachments"
        if src_attachments.is_dir():
            shutil.copytree(
                src_attachments,
                store.session_dir / "attachments",
                dirs_exist_ok=True,
            )
        snapshot = self.get_valid_messages(strip_meta=False)
        # 工具输出/图片附件已迁到 cache；fork 复制到自己的 cache，并重写 image_refs。
        try:
            from core.workspace_layout import tool_output_dir
            src_key = str(getattr(self, "_session_id", "") or self.current_session_id or "")
            src_cache = tool_output_dir(self.workspace_uuid, src_key)
            dst_cache = tool_output_dir(self.workspace_uuid, store.session_id)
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
                        refs = (block.get("_meta") or {}).get("image_refs") or []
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
        max_tokens = int(getattr(getattr(self.config, "system", None), "fork_max_tokens", 100000))
        try:
            token_estimate = self._count_messages_tokens(snapshot)
        except Exception:
            token_estimate = 0

        next_text = (next_steps or "").strip()
        mode = "snapshot"
        if not next_text:
            # Empty next task: copy the session, do not summarize and do not auto-run.
            for msg in snapshot:
                store.add_message(
                    msg.get("role", "user"),
                    msg.get("content", ""),
                    meta={k: v for k, v in (msg.get("_meta") or {}).items() if k != "seq"},
                )
        elif token_estimate > max_tokens:
            doc = self.runner.summarize_for_handoff(next_text, "fork context too large", "")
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
                    meta={k: v for k, v in (msg.get("_meta") or {}).items() if k != "seq"},
                )
        if mode == "snapshot":
            # 外部工具输出（多模态 json / 大文本）随快照复制，避免 fork 读成占位
            copied_outputs = _copy_referenced_tool_outputs(
                self.session_dir, store.session_dir, snapshot)
            if copied_outputs:
                logger.info("[fork] 复制工具输出文件 %d 个", copied_outputs)
        if metadata:
            store.metadata.update(metadata)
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
        from core.session_registry import registry
        key = registry.register_hosted(
            self.workspace_uuid, store.session_id, clone, claim=auto_run
        )
        from core.default_sink import bind_default_sink
        bind_default_sink(clone, self.workspace_uuid, store.session_id)
        # on_clone 必须在默认 sink 绑定之后回调：工作流会在回调里替换 sink，
        # 把步骤的实时事件转发到结果会话（先回调会被 bind_default_sink 覆盖）。
        if on_clone is not None:
            try:
                on_clone(clone)
            except Exception as e:  # noqa: BLE001 —— 回调失败不阻断 fork
                logger.warning(f"[fork] on_clone callback failed: {e}")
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

        if run_sync:
            return self._run_fork_sync(clone, next_steps, key, timeout_seconds, result)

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

    def _run_fork_sync(self, clone: "SessionRunner", prompt: str, key: str,
                       timeout_seconds: int, result: dict) -> dict:
        """同步执行 fork 出来的 clone（工作流步骤）：返回 completed/error/timeout。"""
        holder: dict = {"error": None}

        def _run() -> None:
            try:
                clone.run(user_input=prompt, meta={"fork": True})
            except Exception as e:  # noqa: BLE001 —— 记录后由主线程判定
                holder["error"] = e
                self._persist_clone_error(clone, e)

        thread = threading.Thread(
            target=_run, daemon=True, name=f"fork-sync-{clone.current_session_id}")
        thread.start()
        if timeout_seconds and timeout_seconds > 0:
            thread.join(timeout_seconds)
        else:
            thread.join()

        timed_out = thread.is_alive()
        if timed_out:
            logger.warning("[fork] 步骤执行超时，停止 clone %s", clone.current_session_id)
            try:
                clone.stop()
            except Exception:  # noqa: BLE001
                pass
            thread.join(10)

        error = holder.get("error")
        try:
            from core.session_registry import registry
            registry.release(key)
        except Exception:  # noqa: BLE001
            pass

        result = dict(result)
        if timed_out:
            result["status"] = "timeout"
            result["error"] = "步骤超时"
        elif error is not None:
            result["status"] = "error"
            result["error"] = str(error)
        else:
            result["status"] = "completed"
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

    def _handle_permission_required(self, permission: dict) -> None:
        """合成审批卡询问用户是否批准，随后暂停循环等待回答。

        在批处理所有工具结果之后调用，保证消息配对正确：
        [assistant tool_use...] → [tool_result...] → [assistant ask_user tool_use] → [user ask_user 占位]

        卡片载荷（`_meta.pending_approval`）随消息落盘：含期限、发卡接口与
        auto_resume 快照，供看门狗超时结算/自动恢复与重启后重建。
        """
        approval_cfg = get_permission_config(self.config).approval
        now = time.time()
        pending_payload = dict(permission)
        pending_payload.update({
            "timeout_seconds": int(approval_cfg.timeout_seconds),
            "deadline_ts": (now + approval_cfg.timeout_seconds)
            if approval_cfg.timeout_seconds > 0 else 0,
            "auto_resume": approval_cfg.auto_resume,
            "interface": self._turn_interface or "",
            "created_at": now_str(),
        })
        self.permission_store.set_pending(pending_payload)
        # 审计：卡片询问（asked）——用户决定（decided）在 apply_answer 落
        append_permission_audit(self.session.session_dir, "asked", {
            "source": "system", "decision_id": permission.get("decision_id", ""),
            "tool": permission.get("tool", ""), "kind": permission.get("kind", "command"),
            "action": str(permission.get("command", ""))[:300],
            "deadline_ts": pending_payload.get("deadline_ts", 0),
        })

        ask_id = generate_short_id()
        options = [
            {"label": APPROVE_LABEL, "description": "批准后本会话内执行相同操作（含委派给子代理）不再询问。"},
        ]
        # 运行时路径无法生成可靠前缀，不能提供“一直允许”，否则会假报成功。
        if permission.get("dynamic_kind") != "opaque":
            options.append({
                "label": REMEMBER_LABEL,
                "description": "批准并写入此工作区（按展示的规则粒度），重启后仍自动放行同类操作。",
            })
        options.append({"label": REJECT_LABEL, "description": "拒绝执行该操作，Agent 可以换个方式继续。"})
        options.append({"label": ABORT_LABEL, "description": "终止当前任务，本次回合结束，不再自动继续。"})
        ask_input = {
            "questions": [
                {
                    "question": build_permission_question(permission),
                    "header": "权限确认",
                    "options": options,
                    # 展示意图：只影响前端渲染与 label → decision 的映射，不改变答案编码
                    "intent": {
                        "kind": "approval",
                        "approve": APPROVE_LABEL,
                        "always": REMEMBER_LABEL,
                        # opaque 动作无法生成持久规则：前端据此隐藏「一直允许」
                        "remember": permission.get("dynamic_kind") != "opaque",
                        "reject": REJECT_LABEL,
                        "abort": ABORT_LABEL,
                        # 展示元数据（前端倒计时用）；模型可见但无副作用
                        "deadline_ts": pending_payload.get("deadline_ts", 0),
                        "timeout_seconds": pending_payload.get("timeout_seconds", 0),
                    },
                }
            ]
        }
        # 手动补 assistant tool_use 块，避免悬挂 tool_result（否则 API 400 或触发 _pad_dangling_tool_results）
        self.add_message("assistant", [{"type": "tool_use", "id": ask_id, "name": "ask_user", "input": ask_input}])
        result = self._execute_tool("ask_user", ask_input, ask_id)
        # 审批载荷挂在占位 tool_result 上（_meta 发给 LLM 前会被剥除）：
        # 视觉上仍是 ask_user 卡，语义上可被前端/看门狗识别为审批。
        from core.approval_cards import APPROVAL_META_KEY
        result.setdefault("_meta", {}).update({
            "kind": "approval",
            APPROVAL_META_KEY: pending_payload,
        })
        self.add_message("user", [result])
        self._sync_to_session()
        self.session.save()

    def _settle_expired_approvals(self) -> int:
        """入口扫描：把已过期的审批占位结算为「超时未响应」（只结算，不恢复）。

        覆盖看门狗看不到的场景：runner 被 LRU 淘汰、服务重启后首次加载、
        看门狗停止期间到达的期限。新回合在投递排队消息前先结算，避免用户
        的新消息被误判为旧审批的答案。
        """
        if self._mode != "interactive":
            return 0
        try:
            from core.approval_cards import settle_expired_approvals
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
                     interface: str | None = None) -> None:
        """共享恢复路径：重新进入 interactive 循环，不重置本轮迭代计数。

        后台完成回调来自 agent_tool/background 多个线程；非阻塞锁保证同一
        runner 同时只有一个恢复循环（原先 is_running() 的 check-then-act 有竞态）。
        ``interface`` 非 None 时：拿到锁后声明驱动接口，循环结束再复位——
        只有真正执行恢复的线程才动接口，抢锁失败直接返回、不干扰在跑的回合。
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
            try:
                # 恢复路径（ask_user / 审批唤醒 / 重启后续跑）不经过 _run_interactive：
                # attach_session 已清 overlay，旧会话要在这里补 baseline/环境。
                dynamic_context.ensure_baseline(self)
                # loop.run_interactive 在回合前做 checkpoint save
                self.loop.run_interactive()
            finally:
                self._running = False
                # 异常兜底 checkpoint：脏数据落盘（正常路径已存过，此处短路）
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
        """Resume session loop after ask_user tool result has been injected."""
        self._resume_loop(sink=sink)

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
            from core.approval_cards import find_pending_ask_user
            if find_pending_ask_user(self.session):
                logger.info("[SessionRunner] 有待答复卡片，忽略通知恢复")
                return
        except Exception:  # noqa: BLE001
            logger.debug("[SessionRunner] 待答占位检查失败", exc_info=True)
        self._resume_loop(sink=sink, interface=interface or self._resume_interface())

    def _handle_background_session_complete(self, exec_id: str, status: str) -> None:
        """后台 session 完成后自动恢复 master 循环（如果 master 空闲）。

        由 AgentTool.on_background_complete 回调触发。
        检查 message_bus 是否有未读通知，如果有且 master 空闲，则自动恢复循环。
        使用 default_sink（发布事件到全局事件总线）。
        """
        if self._mode != "interactive":
            return
        if self.is_running():
            # master 正在运行，不需要恢复（循环会在下次迭代时拾取通知）
            return
        # 有未答复的 ask_user/审批占位：回合处于「等待外部输入」，通知不能
        # 抢先恢复循环（否则模型会在卡片未答时继续执行）。
        try:
            from core.approval_cards import find_pending_ask_user
            if find_pending_ask_user(self.session):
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
        logger.info(f"[SessionRunner:{self.role}] 后台 session {exec_id} 完成，自动恢复 master 循环")
        self._resume_loop(sink=self.default_sink, interface=self._resume_interface())

    def _image_history_mode(self) -> str:
        """当前图片历史策略：full | current_turn。"""
        config = getattr(self, "config", None)
        return getattr(getattr(config, "images", None), "history_mode", "current_turn")

    def _ensure_current_turn_id(self) -> None:
        """恢复路径沿用最近一条 user 消息的 turn_id；没有则新建。"""
        if self.current_turn_id:
            return
        for msg in reversed(self.messages):
            meta = msg.get("_meta") or {}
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
        self.messages = session_store.messages
        self._usage = session_store.get_usage()
        session_store.image_history_mode = self._image_history_mode()
        self.current_turn_id = ""
        self._reset_usage_anchor()
        # 上一次请求的服务端实际值属于旧会话，清掉后由新会话 metadata / 下一次请求重建
        self._last_server_usage = None
        self._last_request_prefix = None
        # 切会话后旧的只读 overlay 不再适用；下一次请求按新会话重建
        self._overlay_blocks = None
        self._overlay_user_layer = []
        self._overlay_env = ""
        self._demoted_image_paths.clear()
        self._retired_image_carriers.clear()
        self._turn_image_index.clear()
        self._ensure_current_turn_id()
        for tool in self.tools:
            tool.session = session_store
        # 工作流面板会话才挂 workflow 工具；普通会话切换后移除
        self._sync_workflow_tool()
        # 切换会话后清除 prompt section 缓存（不同会话可能有不同上下文）
        self._prompt_section_cache.clear()
        # 重置缓存基线（不同会话的 cache_read 不可比），但保留累计统计
        self.cache_state.reset_after_compact()
        # 会话级模型覆盖随会话切换（无覆盖则回退角色默认）
        self._apply_session_model()

    def switch_session(self, session_id: str) -> None:
        """Switch to a different (existing) session."""
        loaded = SessionStore.load_session(session_id, self.sessions_dir)
        if loaded:
            self.attach_session(loaded)
            logger.info(f"Switched to session: {session_id}")
        else:
            logger.warning(f"Session not found: {session_id}")

    def get_usage(self) -> dict[str, float]:
        """返回 usage 统计（只读，不回写 session）。

        此前实现先 _sync_to_session() 再读：从未运行过 LLM 调用的 runner
        （重启/淘汰重建后的首次 /context 等）会把已持久化的速度覆盖为 0。
        速度由 ConversationStore 按调用计速并随 _usage 持久化，直接读取即可。
        """
        return self.context.get_usage()

    def cleanup(self) -> None:
        """Clean up resources before exit."""
        if self._mode == "interactive":
            self._sync_to_session()
            self.session.save()
        super().close()
        from core.browser_service import release_browser_session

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

    def _inject_budget_notice(self, i: int) -> None:
        """迭代额度临近耗尽时注入预警 system 事件（final 优先，各只触发一次）。"""
        from core.session_runner_runtime.events import add_system_event

        if not self._budget_final_triggered and i >= int(self.max_iterations * BUDGET_FINAL_RATIO):
            self._budget_final_triggered = True
            add_system_event(
                self,
                BUDGET_FINAL_PROMPT.format(used=i, total=self.max_iterations),
                {"budget": "final", "scope": "turn"},
            )
        elif not self._budget_warn_triggered and i >= int(self.max_iterations * BUDGET_WARN_RATIO):
            self._budget_warn_triggered = True
            add_system_event(
                self,
                BUDGET_WARN_PROMPT.format(used=i, total=self.max_iterations),
                {"budget": "warn", "scope": "turn"},
            )

    @staticmethod
    def _downgrade_permission_result(result: dict) -> None:
        """autonomous 无 ask_user：把"需用户批准"的结果降级为普通错误，不挂起不询问。"""
        if META_KEY in result.get("_meta", {}):
            result["is_error"] = True
            result["content"] = "该操作需要用户（主代理会话）批准，子代理无法执行，请换用非拦截方式或告知主代理。"
            result["_meta"].pop(META_KEY, None)
            result["_meta"].pop("completed", None)
            result["_meta"].pop("ask_user_completed", None)
            # executor 已抑制该占位的 on_tool_result，批循环据此补发最终结果
            result["_meta"]["permission_resolved"] = True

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
        """构造完整的执行日志快照；进度与收尾共用同一 schema。

        ``status`` 只表达生命周期（running + 终态集合）；``phase`` 表达当前阶段
        （initializing/running/check/handoff/finalizing），仅供展示。
        """
        metadata = {
            "parent_session_id": getattr(self, "master_session_id", ""),
            "session_id": self._session_id,
            "started_at": self._started_at.strftime("%Y-%m-%d %H:%M:%S") if self._started_at else "",
            "ended_at": now_str() if final else None,
            "duration_seconds": self._elapsed_seconds(),
            "status": status,
            "phase": phase,
            "exit_reason": exit_reason,
            "epoch": self.epoch,
            "max_epochs": self.max_epochs,
            "stats": self.stats(iterations).to_dict(),
            # 每个 runner 只记自己的（含 epoch 播种后的累计）用量；
            # 会话总量在读取时聚合子执行记录，工具层不做任何转发
            "usage": self.context.get_usage(),
            "max_iterations": self.max_iterations,
            "current_tool": current_tool,
            "model": getattr(self.model, "name", ""),
        }
        return build_exec_log_data(
            exec_id=self._exec_id,
            session_id=self._session_id,
            task=self.task,
            metadata=metadata,
            summary=summary,
            messages=self.messages,
        )

    def _save_progress(self, iterations: int, *, phase: str = "running",
                       current_tool: str = "", tool_calls: int | None = None,
                       force: bool = False) -> None:
        """保存执行进度（index.json + session_progress 事件）。

        Args:
            iterations: LLM 调用轮次数
            phase: 当前阶段（initializing/running/check/handoff/finalizing）；
                **不要**把阶段传给 status —— status 在整个执行期恒为 running
            current_tool: 正在执行的工具名
            tool_calls: 本批新增的工具调用数（累加到 _tool_call_count）
            force: 绕过 0.5s 事件节流（检查阶段进出等需要立即反馈的切换）
        """
        # 累加工具调用计数：interactive 模式没有 exec_id 也要计数（fork 步骤统计要用）
        if tool_calls is not None and tool_calls > 0:
            self._tool_call_count += tool_calls

        # interactive 模式可能没有 _exec_id（只有 autonomous/worker 才有）
        exec_id = getattr(self, '_exec_id', None)
        if not self.session_dir or not exec_id:
            return

        # 供 agent 工具的 status/list 读取（此前该属性从未赋值，状态永远显示 none）
        self._current_tool = current_tool

        log_data = self._snapshot(
            iterations, "running", phase=phase, current_tool=current_tool
        )

        try:
            if getattr(self, "session", None) is not None:
                # 新格式：状态写 exec 会话 metadata，三件套随 session.save() 落盘
                self.session.metadata.update(log_data.get("metadata") or {})
                self.session.metadata["task"] = self.task or ""
                # metadata 是就地修改，必须标脏否则 save() 版本比对短路
                self.session.mark_dirty()
                self.session.save()
            else:
                log_file = self.session_dir / "index.json"
                log_data.pop("messages", None)
                self._persist_exec_messages()
                atomic_write_json(log_file, log_data)
        except Exception as e:
            logger.warning(f"[SessionRunner:{self.role}] Failed to save progress: {e}")

        # 发布进度事件供前端实时更新 header（节流：每 0.5s 最多一次）
        if self._event_publisher:
            now = time.monotonic()
            if force or now - self._last_progress_event_time >= 0.5:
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

    def _finalize(self, status: str, summary: str, iterations: int) -> None:
        """写入最终执行日志，幂等；同一个 runner 只写一次。

        ``handoff`` 不是终态：迭代耗尽但 AgentRun 会由续任 epoch 接管，
        对外仍记 running + phase=handoff（exit_reason 保留 handoff）。
        """
        if self._finalized:
            return
        self._finalized = True
        if not self.session_dir:
            return
        if status == "handoff":
            log_status, phase = "running", "handoff"
        else:
            log_status, phase = status, "done"
        log_data = self._snapshot(
            iterations, log_status, phase=phase, current_tool="", summary=summary,
            exit_reason=status, final=True,
        )
        try:
            self.session_dir.mkdir(parents=True, exist_ok=True)
            if getattr(self, "session", None) is not None:
                self.session.metadata.update(log_data.get("metadata") or {})
                self.session.metadata["task"] = self.task or ""
                self.session.metadata["summary"] = summary
                # 同上：就地改 metadata 后标脏，保证终态/摘要一定落盘
                self.session.mark_dirty()
                self.session.save()
            else:
                log_file = self.session_dir / "index.json"
                log_data.pop("messages", None)
                self._persist_exec_messages()
                atomic_write_json(log_file, log_data)
        except Exception as e:
            logger.warning(f"[SessionRunner:{self.role}] Failed to finalize: {e}")

    def _persist_exec_messages(self) -> None:
        """旧格式执行消息写入 ``epochs/{epoch}.messages.jsonl``（新格式走 session.save）。"""
        from core.session import append_exec_messages, exec_messages_path

        if (not self.session_dir or not getattr(self, "_exec_id", None)
                or getattr(self, "session", None) is not None):
            return
        append_exec_messages(
            exec_messages_path(self.session_dir, self.epoch),
            self.messages,
            self._exec_msg_state,
        )
