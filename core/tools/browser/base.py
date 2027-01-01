"""浏览器工具基类：薄封装既有 BrowserTool 动作分发器。"""

from __future__ import annotations

from core.tools.base import Tool
from core.tools.result import ToolResult

TARGET = {
    "type": "string",
    "description": (
        "Target element: a ref from browser_snapshot like 'e12' (iframe: 'f1e2'), "
        "'aria-ref=e12', or a CSS/role selector like '#submit'."
    ),
}
TAB = {
    "type": "integer",
    "description": "Tab index. Omit to use the current tab.",
}
FRAME = {
    "type": "integer",
    "description": "Deprecated. Snapshot refs are page-wide (iframe refs are fNeM).",
}


def schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required)}


class _DispatcherProxy:
    """把外层工具的动态属性（尤其是 attach 后的 session）同步给内部 dispatcher。"""

    def __init__(self, owner: "BrowserActionTool") -> None:
        self._owner = owner
        self._impl = None

    def _dispatcher(self):
        # 懒导入避免 registry <-> tools 的循环依赖
        from core.tools.browser_actions import BrowserTool

        owner = self._owner
        if self._impl is None:
            self._impl = BrowserTool(
                cwd=owner.cwd,
                workspace_uuid=owner.workspace_uuid,
                session=owner.session,
                permission_store=owner.permission_store,
                permission_rules=owner.permission_rules,
                permission_policy=owner.permission_policy,
            )
        impl = self._impl
        impl.cwd = owner.cwd
        impl.workspace_uuid = owner.workspace_uuid
        impl.session = owner.session
        impl.permission_store = owner.permission_store
        impl.permission_rules = owner.permission_rules
        impl.permission_policy = owner.permission_policy
        return impl

    def execute(self, **kwargs):
        return self._dispatcher().execute(**kwargs)


class BrowserActionTool(Tool):
    """共享动作分发器；子类只声明 name/description/parameters 与参数映射。"""

    group = "browser"
    action = ""
    # 浏览器工具不做权限审批门（导航策略由浏览器服务自身约束），
    # 由 executor 在 execute 前统一取得执行准入
    permission_gated = False
    search_keywords = ("浏览器", "网页", "浏览器操作", "chrome", "browser")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._actions = _DispatcherProxy(self)

    def _run(self, **kwargs) -> ToolResult:
        return self._actions.execute(action=self.action, **kwargs)
