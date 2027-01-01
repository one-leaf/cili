"""统一工具注册表：角色白名单驱动的工具实例化。

工具以声明表（``TOOL_SPECS``）描述：名字 → (模块, 类名, 是否需要 config,
是否需要权限)。``TOOL_REGISTRY`` 是惰性映射，只有真正取用某个工具时才导入它的
模块——这样 ``from core.tools import create_tools`` 不会把 34 个工具的重依赖
（pypdf / requests / imaplib / browser）全部拉起。create_tools() 按角色配置中的
tools 白名单顺序实例化。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Callable

from core.config import Config
from core.role_config import RoleConfig, load_role
from core.tools.base import Tool

logger = logging.getLogger(__name__)

@dataclass(frozen=True)
class ToolBuildContext:
    """工具实例化的统一入参（新增依赖只改这里）。"""

    role_cfg: RoleConfig
    cwd: str = "."
    workspace_uuid: str = ""
    session: Any = None
    config: Config | None = None
    permission_store: Any = None
    permission_rules: Any = None
    permission_policy: Any = None


Factory = Callable[[ToolBuildContext], Tool]


def _make_skill(ctx: ToolBuildContext) -> Tool:
    from core.tools.skill import SkillTool

    return SkillTool(
        role=ctx.role_cfg.name,
        cwd=ctx.cwd, workspace_uuid=ctx.workspace_uuid, session=ctx.session,
    )


def tool_factory(cls: type, *, needs_config: bool = False,
                 needs_permission: bool = False) -> Factory:
    def factory(ctx: ToolBuildContext) -> Tool:
        kwargs: dict[str, Any] = dict(
            cwd=ctx.cwd, workspace_uuid=ctx.workspace_uuid, session=ctx.session,
            permission_rules=ctx.permission_rules,
        )
        if needs_config:
            kwargs["config"] = ctx.config
        if needs_permission:
            kwargs["permission_store"] = ctx.permission_store
            kwargs["permission_policy"] = ctx.permission_policy
        return cls(**kwargs)
    return factory


# 工具声明表：工具名 → (所在模块, 类名, 是否需要 config, 是否需要权限)。
TOOL_SPECS: dict[str, tuple[str, str, bool, bool]] = {
    "read": ("core.tools.read", "ReadTool", False, True),
    "write": ("core.tools.write", "WriteTool", False, True),
    "edit": ("core.tools.edit", "EditTool", False, True),
    "bash": ("core.tools.bash", "BashTool", False, True),
    "pwsh": ("core.tools.pwsh", "PwshTool", False, True),
    "grep": ("core.tools.grep", "GrepTool", False, True),
    "glob": ("core.tools.glob", "GlobTool", False, True),
    "browser_web_search": ("core.tools.web_search", "WebSearchTool", True, False),
    # 服务端联网工具（客户端包装；按模型/协议/方言门控，见 core/llm/server_web_capabilities.py）
    "web_search": ("core.tools.server_web", "ServerWebSearchTool", False, False),
    "web_fetch": ("core.tools.server_web", "ServerWebFetchTool", False, False),
    "memory": ("core.tools.memory", "MemoryTool", False, False),
    "todo_write": ("core.tools.todo", "TodoWriteTool", False, False),
    "latex": ("core.tools.latex", "LatexTool", False, True),
    "message_bus": ("core.tools.message_bus", "MessageBusTool", False, False),
    "cron": ("core.tools.cron", "CronTool", False, False),
    "clock": ("core.tools.clock", "ClockTool", False, False),
    "read_tool_result": ("core.tools.read_tool_result", "ReadToolResultTool", False, False),
    "runtime_status": ("core.tools.runtime_status", "RuntimeStatusTool", True, False),
    "session_search": ("core.tools.session_search", "SessionSearchTool", False, False),
    "temp": ("core.tools.temp", "TempTool", False, False),
    # 收发邮件：无可用账号时在 create_tools 里整体裁掉（见下方门控）
    "mail": ("core.tools.mail", "MailTool", False, True),
    "pdf2markdown": ("core.tools.pdf2markdown", "PDF2MarkdownTool", True, True),
    "office2pdf": ("core.tools.office2pdf", "Office2PDFTool", False, True),
    "skill": ("core.tools.skill", "SkillTool", False, False),
    "ask_user": ("core.tools.ask_user", "AskUserTool", False, False),
    "workflow": ("core.tools.workflow", "WorkflowTool", False, False),
    "tool_search": ("core.tools.tool_search", "ToolSearchTool", False, False),
    "textbook_find": ("core.tools.textbook_find", "TextbookFindTool", False, False),
    "textbook_outline": ("core.tools.textbook_outline", "TextbookOutlineTool", False, False),
    "textbook_read": ("core.tools.textbook_read", "TextbookReadTool", False, False),
    "textbook_search": ("core.tools.textbook_search", "TextbookSearchTool", False, False),
    # 接口专属（按回合门控，仅声明它的接入端回合可见）：把工作区内文件发给用户
    "send_user_file": ("core.tools.send_user_file", "SendUserFileTool", False, False),
    # 全局收件箱通知（master / worker / workflow 可用）
    "send_notification": ("core.tools.send_notification", "SendNotificationTool", False, False),
    # 网页任务（网站测试/自动化脚本的创建、维护与执行；master / worker）
    "web_task": ("core.tools.web_task", "WebTaskTool", False, True),
}

# 不能按声明表造工厂的工具：需要额外的构造参数。
_SPECIAL_FACTORIES: dict[str, Factory] = {"skill": _make_skill}

# 浏览器工具是一组同类工具（一动作一工具）：模块给出类清单，批量展开。
_BROWSER_SPECS: dict[str, tuple[str, str, bool, bool]] = {}

# 由 register_tool() 登记的类（AgentTool 等：声明式表里没有，因依赖 session_runner
# 而不能被本模块顶层导入）。
_EXTRA_CLASSES: dict[str, type[Tool]] = {}

_CLASS_CACHE: dict[str, type[Tool]] = {}
_FACTORY_CACHE: dict[str, Factory] = {}


def _browser_specs() -> dict[str, tuple[str, str, bool, bool]]:
    """浏览器工具名 → 声明（首次取用该组工具时才导入浏览器模块）。"""
    if not _BROWSER_SPECS:
        from core.tools.browser.tools import BROWSER_TOOL_CLASSES

        _BROWSER_SPECS.update({
            cls.name: ("core.tools.browser.tools", cls.__name__, False, True)
            for cls in BROWSER_TOOL_CLASSES
        })
    return _BROWSER_SPECS


def _spec(name: str) -> tuple[str, str, bool, bool] | None:
    return TOOL_SPECS.get(name) or _browser_specs().get(name)


def _load_class(name: str) -> type[Tool] | None:
    """按声明导入工具类（结果缓存）；未声明返回 None。"""
    cls = _CLASS_CACHE.get(name) or _EXTRA_CLASSES.get(name)
    if cls is not None:
        return cls
    spec = _spec(name)
    if spec is None:
        return None
    from importlib import import_module

    cls = getattr(import_module(spec[0]), spec[1])
    _CLASS_CACHE[name] = cls
    return cls


def _all_names() -> Iterator[str]:
    yield from TOOL_SPECS
    yield from _browser_specs()
    yield from _EXTRA_CLASSES


def capability_tool_names(attr: str) -> frozenset[str]:
    """按类属性汇总工具名（如 ``mutates_workspace`` / ``streams_output``）。"""
    names: set[str] = set()
    for name in _all_names():
        cls = _load_class(name)
        if cls is not None and getattr(cls, attr, False):
            names.add(name)
    return frozenset(names)


class _LazyToolRegistry(Mapping[str, Factory]):
    """工具名 → 工厂的惰性映射：取用某个名字时才导入对应工具模块。"""

    def __getitem__(self, name: str) -> Factory:
        factory = _FACTORY_CACHE.get(name)
        if factory is not None:
            return factory
        if name in _SPECIAL_FACTORIES:
            factory = _SPECIAL_FACTORIES[name]
        else:
            spec = _spec(name)
            cls = _load_class(name)
            if spec is None or cls is None:
                raise KeyError(name)
            factory = tool_factory(
                cls, needs_config=spec[2], needs_permission=spec[3],
            )
        _FACTORY_CACHE[name] = factory
        return factory

    def __iter__(self) -> Iterator[str]:
        return _all_names()

    def __len__(self) -> int:
        return len(TOOL_SPECS) + len(_browser_specs()) + len(_EXTRA_CLASSES)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and (
            name in _FACTORY_CACHE or name in _SPECIAL_FACTORIES
            or _spec(name) is not None or name in _EXTRA_CLASSES
        )


TOOL_REGISTRY: Mapping[str, Factory] = _LazyToolRegistry()


def register_tool(cls: type[Tool], factory: Factory) -> None:
    """登记一个工具类与它的工厂（供装配点延迟注册需要重依赖的工具）。"""
    if _EXTRA_CLASSES.get(cls.name) is cls:
        return
    _EXTRA_CLASSES[cls.name] = cls
    _CLASS_CACHE[cls.name] = cls
    _FACTORY_CACHE[cls.name] = factory


def _ensure_external_tools() -> None:
    """补登记 registry 不能自己导入的工具（目前只有 AgentTool）。

    正常路径由 ``core.tools`` 包入口的 ``__getattr__`` 完成；直接导入本模块的
    调用方（测试、脚本）没有经过包入口，``create_tools`` 取不到时再补一次。
    延迟导入：agent → session_runner → ... → registry，顶层导入会成环。
    """
    if "agent" in _EXTRA_CLASSES:
        return
    from core.tools import _ensure_registry

    _ensure_registry()


def workflow_tool_allowed(session) -> bool:
    """工作流工具对当前会话是否可见（步骤执行会话绝不递归启动工作流）。

    可见性按当前会话动态判断（普通 master 会话 deferred，面板会话直接激活），
    不能在工具实例化阶段按初始会话裁掉实例——runner 切会话时不重建工具。
    """
    metadata = getattr(session, "metadata", None)
    if not isinstance(metadata, dict):
        return False
    return not isinstance(metadata.get("workflow"), dict)


def ask_user_allowed(session, interface: str | None = None) -> bool:
    """``ask_user`` 对当前会话 / 接口是否可见。

    cron 会话无人应答，隐藏；``pending_style == "none"`` 的接口（如邮件）没有
    回合内待答通道，也隐藏。按当前会话/接口动态判断（runner 切会话不重建工具）。
    """
    from core.cron.runtime import is_cron_run
    from core.interface_profile import pending_interaction_supported

    if is_cron_run(session):
        return False
    return pending_interaction_supported(interface)


def create_tools(
    role_cfg: RoleConfig | None = None,
    cwd: str = ".",
    workspace_uuid: str = "",
    session=None,
    config: Config | None = None,
    permission_store=None,
    permission_rules=None,
    permission_policy=None,
    role: str | None = None,
) -> list[Tool]:
    """按角色工具白名单实例化工具。"""
    if role_cfg is None:
        role_cfg = load_role(role or "master", config)

    ctx = ToolBuildContext(
        role_cfg=role_cfg, cwd=cwd, workspace_uuid=workspace_uuid, session=session,
        config=config, permission_store=permission_store,
        permission_rules=permission_rules, permission_policy=permission_policy,
    )
    tools: list[Tool] = []
    for name in role_cfg.tools:
        try:
            factory = TOOL_REGISTRY[name]
        except KeyError:
            # AgentTool 不能写进声明表（依赖 session_runner，会成环）：由包入口的
            # PEP 562 装配点登记。直接 import 本模块的调用方没经过那次登记，这里补一次。
            _ensure_external_tools()
            try:
                factory = TOOL_REGISTRY[name]
            except KeyError:
                logger.warning(f"[registry] 角色 {role_cfg.name!r} 白名单中的工具 {name!r} 未注册，已跳过")
                continue
        # 没有任何可用邮箱账号时工具整体不出现（有账号但都绑定其他工作区仍显示，
        # 调用时再返回「当前工作区无可用账号」，让模型能向用户解释原因）
        if name == "mail":
            from core.tools.mail import usable_accounts

            if not usable_accounts():
                continue
        try:
            tool = factory(ctx)
            tool.agent_role = role_cfg.name
            if getattr(tool, "permission_gated", None) is None:
                spec = _spec(name)
                tool.permission_gated = bool(spec[3]) if spec is not None else False
            tools.append(tool)
        except Exception:
            # 用 exception 保留堆栈：工具构造失败（如子类 __init__ 未透传 **kwargs）
            # 会让该工具静默缺席，只有堆栈能定位根因。
            logger.exception(f"[registry] 实例化工具 {name!r} 失败，已跳过")
    return tools


def get_tool_by_name(tools: list[Tool], name: str) -> Tool | None:
    """在角色工具列表中按 name 查找（工具数少，线性扫描即可）。"""
    for tool in tools:
        if tool.name == name:
            return tool
    return None
