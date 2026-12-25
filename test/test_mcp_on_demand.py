"""MCP on-demand 加载测试：配置/目录/加载器/注册代重绑/恢复/门控。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from core.config import MCPConfig
from core.mcp.mcp_client import MCPProvider
from core.session import baseline
from core.session.session import SessionStore
from core.tools.mcp import MCPToolWrapper
from core.tools.mcp_loader import (
    MCP_CATALOG_MAX_BYTES,
    MCPLoadToolsTool,
    render_mcp_catalog,
    resolve_loader_tool_name,
    summarize_description,
)
from test.support import make_dgx_config

PROJECT_DIR = Path(__file__).resolve().parent.parent


# ─── 替身 ──────────────────────────────────────────────────────────────


class FakeMCPProvider:
    """最小 MCPProvider 替身：按工作区提供 eager/on-demand wrapper 与注册代。"""

    def __init__(self, workspace: str = "test-workspace"):
        self.workspace = workspace
        self.eager: list[MCPToolWrapper] = []
        self.on_demand: dict[str, list[MCPToolWrapper]] = {}
        self.ensure_calls: list = []
        self._gens: dict[tuple[str, str], int] = {}
        self._ws_gens: dict[str, int] = {}
        self.output = "ok"

    def ensure_connected(self, workspace_uuid, servers):
        self.ensure_calls.append((workspace_uuid, dict(servers)))

    def generation(self, workspace_uuid, server_name=None):
        if server_name is not None:
            return self._gens.get((workspace_uuid, server_name), 0)
        return self._ws_gens.get(workspace_uuid, 0)

    def bump(self, server_name: str | None = None, workspace_uuid: str | None = None):
        workspace_uuid = workspace_uuid or self.workspace
        if server_name is not None:
            key = (workspace_uuid, server_name)
            self._gens[key] = self._gens.get(key, 0) + 1
        self._ws_gens[workspace_uuid] = self._ws_gens.get(workspace_uuid, 0) + 1

    def get_wrappers(self, workspace_uuid):
        return sorted(list(self.eager), key=lambda w: w.name)

    def on_demand_servers(self, workspace_uuid):
        result: dict[str, list[MCPToolWrapper]] = {}
        for name in sorted(self.on_demand):
            wrappers = [
                w for w in self.on_demand[name]
                if getattr(w, "_tool_name", "") != "load_tools"
            ]
            if wrappers:
                result[name] = sorted(
                    wrappers, key=lambda w: getattr(w, "_tool_name", w.name)
                )
        return result

    def get_on_demand_wrapper(self, workspace_uuid, server_name, raw_name):
        for wrapper in self.on_demand.get(server_name, []):
            if getattr(wrapper, "_tool_name", "") == raw_name and raw_name != "load_tools":
                return wrapper
        return None

    def on_demand_wrapper_names(self, workspace_uuid):
        return {
            w.name
            for wrappers in self.on_demand.values()
            for w in wrappers
        }

    async def execute_tool(self, *args, **kwargs):
        return SimpleNamespace(is_error=False, output=self.output)

    def run_in_loop(self, coro, timeout=60):
        coro.close()
        return SimpleNamespace(is_error=False, output=self.output)


def make_wrapper(
    provider,
    server: str,
    raw: str,
    *,
    desc: str = "desc",
    props: dict | None = None,
) -> MCPToolWrapper:
    return MCPToolWrapper(
        provider=provider,
        workspace_uuid=getattr(provider, "workspace", "test-workspace"),
        server_name=server,
        tool_name=raw,
        description=desc,
        parameters={"type": "object", "properties": props or {}},
        tool_timeout=5,
    )


def _fake_create_tools(role_cfg, **kwargs):
    from core.tools.tool_search import ToolSearchTool

    return [
        ToolSearchTool(
            cwd=kwargs.get("cwd", "."),
            workspace_uuid=kwargs.get("workspace_uuid", ""),
        )
    ]


def make_runner(
    tmp_path,
    monkeypatch,
    provider,
    *,
    servers: dict[str, MCPConfig] | None = None,
    session=None,
    role: str = "master",
):
    import core.mcp.mcp_client as mcp_client
    import core.mcp.mcp_store as mcp_store
    from core.session.session_runner import SessionRunner

    if servers is None:
        servers = {"srv": MCPConfig(url="http://x/mcp", tool_loading="on-demand")}
    if session is None:
        session = SessionStore.create_new_session(tmp_path / "sessions", "S")
    monkeypatch.setattr(mcp_client, "get_provider", lambda: provider)
    monkeypatch.setattr(mcp_store, "load_mcp_servers", lambda workspace_uuid: dict(servers))
    config = make_dgx_config("anthropic")
    with patch("core.session.session_runner.create_llm_client", return_value=MagicMock()), \
         patch("core.session.session_runner.create_tools", side_effect=_fake_create_tools):
        runner = SessionRunner(
            config,
            role=role,
            cwd=str(tmp_path),
            workspace_uuid=provider.workspace,
            initial_session=session,
        )
    return runner, session


def _tool(runner, name: str):
    from core.tools import get_tool_by_name

    return get_tool_by_name(runner.tools, name)


def _tool_names(runner):
    return {t.name for t in runner.tools}


def _baseline_lines(session) -> list[str]:
    path = session.session_dir / "baseline.jsonl"
    if not path.exists():
        return []
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ─── 配置 / 路由 / 前端 ──────────────────────────────────────────────


class TestConfigAndFrontend:
    def test_config_tool_loading_roundtrip_and_default(self):
        assert MCPConfig().tool_loading == "eager"
        cfg = MCPConfig.from_dict({"url": "http://x/mcp", "tool_loading": "on-demand"})
        assert cfg.tool_loading == "on-demand"
        assert cfg.to_dict()["tool_loading"] == "on-demand"
        assert MCPConfig.from_dict(cfg.to_dict()) == cfg
        # 非法值回退 eager
        assert MCPConfig.from_dict({"tool_loading": "weird"}).tool_loading == "eager"
        assert MCPConfig(tool_loading="weird").tool_loading == "eager"
        # 缺省旧配置仍是 eager
        assert MCPConfig.from_dict({"url": "http://x/mcp"}).tool_loading == "eager"

    def test_routes_get_put_tool_loading(self, tmp_path, monkeypatch):
        import asyncio

        import web.routes_config as routes
        from core.mcp.mcp_store import load_mcp_servers

        ws_uuid = "mcp-on-demand-routes"
        ws_dir = tmp_path / "ws"
        ws_dir.mkdir()
        import core.config as config_mod
        config_mod.upsert_workspace_entry({
            "uuid": ws_uuid,
            "workspace_name": ws_uuid,
            "directory": str(ws_dir),
        })
        reloads = []

        class FakeProvider:
            def reload(self, workspace, servers, force=False):
                reloads.append((workspace, servers))

            def status(self, workspace):
                return {"srv": {"status": "connected", "tool_count": 2}}

            def server_tools(self, workspace, name):
                return []

            def ensure_connected_async(self, workspace, servers):
                pass

            def generation(self, workspace, server_name=None):
                return 0

        monkeypatch.setattr(routes, "get_provider", lambda: FakeProvider())
        monkeypatch.setattr(routes, "reload_all_runners", lambda: None)
        monkeypatch.setattr(
            routes, "require_workspace_data_dir", lambda workspace: tmp_path / "ws" / ".cili"
        )
        request = SimpleNamespace(headers={})
        body = routes.McpServersUpdateRequest(workspace=ws_uuid, servers={
            "srv": {
                "url": "http://srv/mcp",
                "tool_loading": "on-demand",
                "tool_timeout": 10,
            },
        })
        asyncio.run(routes.update_mcp_servers(request, body))
        saved = load_mcp_servers(ws_uuid)["srv"]
        assert saved.tool_loading == "on-demand"
        assert reloads[0][1]["srv"].tool_loading == "on-demand"

        data = asyncio.run(routes.get_mcp_servers(workspace=ws_uuid))
        assert data["servers"]["srv"]["tool_loading"] == "on-demand"

    def test_frontend_has_tool_loading_dropdown(self):
        js = (PROJECT_DIR / "web" / "static" / "mcp-settings.js").read_text(encoding="utf-8")
        html = (PROJECT_DIR / "web" / "static" / "index.html").read_text(encoding="utf-8")
        assert "mcp-tool-loading" in html
        assert 'value="on-demand"' in html
        assert "tool_loading" in js
        assert "on-demand" in js
        node = shutil.which("node")
        if node:
            subprocess.run(
                [node, "--check", str(PROJECT_DIR / "web" / "static" / "mcp-settings.js")],
                check=True,
                capture_output=True,
            )


# ─── Provider 注册代 / 分派 / 目录查询 ─────────────────────────────────


class TestProviderOnDemand:
    def test_publish_eager_vs_on_demand_and_generation(self):
        provider = MCPProvider()
        ws = "ws-provider"
        eager_cfg = MCPConfig(url="http://e/mcp", tool_loading="eager")
        od_cfg = MCPConfig(url="http://o/mcp", tool_loading="on-demand")
        eager_wrappers = provider._build_wrappers(
            ws, "esrv", eager_cfg,
            [SimpleNamespace(name="echo", description="e", inputSchema={"type": "object"})],
        )
        od_wrappers = provider._build_wrappers(
            ws, "osrv", od_cfg,
            [
                SimpleNamespace(name="alpha", description="a", inputSchema={"type": "object"}),
                SimpleNamespace(name="load_tools", description="own", inputSchema={"type": "object"}),
                SimpleNamespace(name="beta", description="b", inputSchema={"type": "object"}),
            ],
        )
        assert provider.generation(ws) == 0
        provider._publish_ready((ws, "esrv"), eager_cfg, eager_wrappers)
        provider._publish_ready((ws, "osrv"), od_cfg, od_wrappers)
        assert provider.generation(ws, "esrv") == 1
        assert provider.generation(ws, "osrv") == 1
        assert provider.generation(ws) == 2

        # get_wrappers 只返回 eager 服务器
        assert [w.name for w in provider.get_wrappers(ws)] == ["mcp_esrv_echo"]
        # on_demand_servers 仅 on-demand，排除自有 load_tools，按工具名排序
        od = provider.on_demand_servers(ws)
        assert list(od) == ["osrv"]
        assert [w._tool_name for w in od["osrv"]] == ["alpha", "beta"]
        assert provider.on_demand_wrapper_names(ws) == {
            "mcp_osrv_alpha", "mcp_osrv_beta", "mcp_osrv_load_tools",
        }
        assert provider.get_on_demand_wrapper(ws, "osrv", "alpha").name == "mcp_osrv_alpha"
        assert provider.get_on_demand_wrapper(ws, "osrv", "load_tools") is None
        assert provider.get_on_demand_wrapper(ws, "esrv", "echo") is None

        # server_tools 预览：on-demand 排除自有 load_tools；eager 保留全部
        assert [t["name"] for t in provider.server_tools(ws, "osrv")] == [
            "mcp_osrv_alpha", "mcp_osrv_beta",
        ]
        assert [t["name"] for t in provider.server_tools(ws, "esrv")] == ["mcp_esrv_echo"]

        # 撤回后不再提供并推进注册代
        provider._unpublish_generation((ws, "osrv"))
        assert provider.on_demand_servers(ws) == {}
        assert provider.generation(ws, "osrv") == 2
        assert provider.generation(ws) == 3

    def test_whitelist_filters_wrappers_and_catalog(self, caplog):
        provider = MCPProvider()
        cfg = MCPConfig(url="http://o/mcp", tool_loading="on-demand", enabled_tools=["alpha"])
        wrappers = provider._build_wrappers(
            "ws", "osrv", cfg,
            [
                SimpleNamespace(name="alpha", description="a", inputSchema={"type": "object"}),
                SimpleNamespace(name="beta", description="b", inputSchema={"type": "object"}),
                SimpleNamespace(name="load_tools", description="own", inputSchema={"type": "object"}),
            ],
        )
        assert [w._tool_name for w in wrappers] == ["alpha"]
        # 服务器自有 load_tools 不进目录并告警（仅配置为 on-demand 时）
        assert any("load_tools" in rec.message for rec in caplog.records)
        provider._publish_ready(("ws", "osrv"), cfg, wrappers)
        assert [w._tool_name for w in provider.on_demand_servers("ws")["osrv"]] == ["alpha"]

    def test_only_own_load_tools_server_not_listed(self):
        provider = MCPProvider()
        cfg = MCPConfig(url="http://o/mcp", tool_loading="on-demand")
        wrappers = provider._build_wrappers(
            "ws", "empty", cfg,
            [SimpleNamespace(name="load_tools", description="own", inputSchema={})],
        )
        provider._publish_ready(("ws", "empty"), cfg, wrappers)
        assert provider.on_demand_servers("ws") == {}

    def test_wrapper_without_description_has_no_catalog_summary(self):
        provider = MCPProvider()
        cfg = MCPConfig(url="http://o/mcp", tool_loading="on-demand")
        wrappers = provider._build_wrappers(
            "ws", "srv", cfg,
            [SimpleNamespace(name="alpha", description="", inputSchema={})],
        )
        assert wrappers[0]._original_description == ""
        # schema 描述仍回退原始工具名，但目录不渲染成 "- alpha: alpha"
        assert wrappers[0].description.startswith("alpha\n")
        provider._publish_ready(("ws", "srv"), cfg, wrappers)
        text = render_mcp_catalog(
            provider.on_demand_servers("ws"), {"srv": "mcp_srv_load_tools"}
        )
        assert "- alpha\n" in text + "\n"
        assert "- alpha: alpha" not in text


# ─── 目录渲染 / 预算 ───────────────────────────────────────────────────


def _catalog_wrapper(raw: str, desc: str = "", name: str | None = None):
    return SimpleNamespace(
        _tool_name=raw,
        _original_description=desc,
        name=name or f"mcp_srv_{raw}",
        description=desc,
    )


class TestCatalogRender:
    def test_order_format_and_summary_truncation(self):
        servers = {
            "b": [_catalog_wrapper("zeta", "second line\nignored"), _catalog_wrapper("alpha", "")],
            "a": [_catalog_wrapper("tool", "  many   spaces " + "y" * 300 + "\nline2 ")],
        }
        text = render_mcp_catalog(servers, {"a": "mcp_a_load_tools", "b": "mcp_b_load_tools"})
        assert text.index("### a") < text.index("### b")
        assert text.index("- alpha") < text.index("- zeta")
        assert "- alpha\n" in text or text.endswith("- alpha")
        assert "- zeta: second line" in text
        assert "ignored" not in text
        summary = summarize_description("  many   spaces " + "y" * 300 + "\nline2 ", 160)
        assert summary.startswith("many spaces yyy")
        assert summary.endswith("…")
        assert len(summary) == 161
        assert summary in text
        assert "line2" not in text
        assert "mcp_a_load_tools" in text
        assert "Load tools" in text

    def test_budget_tiers_and_soft_cap(self, monkeypatch, caplog):
        wrappers = [
            _catalog_wrapper(f"tool_{i:02d}", "很长的描述" * 80)
            for i in range(8)
        ]
        servers = {"big": wrappers}
        loaders = {"big": "mcp_big_load_tools"}

        # 正常预算下保留完整 160 字摘要
        normal = render_mcp_catalog(servers, loaders)
        assert len(normal.encode("utf-8")) <= MCP_CATALOG_MAX_BYTES
        assert "很长的描述" * 10 in normal

        # 收紧预算：先压摘要（短摘要），再只留名字
        names_only = render_mcp_catalog(servers, loaders, max_bytes=100000)
        full_bytes = len(names_only.encode("utf-8"))
        short = render_mcp_catalog(servers, loaders, max_bytes=max(full_bytes - 1000, 1))
        assert len(short.encode("utf-8")) <= max(full_bytes - 1000, 1) or short != names_only
        min_names = render_mcp_catalog(servers, loaders, max_bytes=1)
        assert "- tool_00" in min_names
        assert "很长的描述" not in min_names
        assert "- tool_00:" not in min_names
        assert any("超过预算" in rec.message for rec in caplog.records)

    def test_monkeypatched_budget_constant(self, monkeypatch):
        servers = {"s": [_catalog_wrapper("t", "description " * 40)]}
        monkeypatch.setattr("core.tools.mcp_loader.MCP_CATALOG_MAX_BYTES", 1)
        text = render_mcp_catalog(servers, {"s": "mcp_s_load_tools"})
        assert "- t\n" in text + "\n"
        assert "description" not in text


# ─── SessionRunner：分派 / 目录 / 加载器 ───────────────────────────────


class TestRunnerOnDemand:
    def test_eager_vs_on_demand_dispatch_and_catalog(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        provider.eager = [make_wrapper(provider, "esrv", "echo", desc="eager echo")]
        provider.on_demand = {
            "srv": [
                make_wrapper(provider, "srv", "beta", desc="beta tool"),
                make_wrapper(provider, "srv", "alpha", desc="alpha tool"),
            ]
        }
        servers = {
            "esrv": MCPConfig(url="http://e/mcp", tool_loading="eager"),
            "srv": MCPConfig(url="http://o/mcp", tool_loading="on-demand"),
        }
        runner, _session = make_runner(tmp_path, monkeypatch, provider, servers=servers)

        names = _tool_names(runner)
        # eager 工具进 deferred 池，_eager_mcp_names 只取 eager
        assert "mcp_esrv_echo" in names
        assert runner._eager_mcp_names == {"mcp_esrv_echo"}
        assert "mcp_esrv_echo" in runner._base_deferred_names
        assert "mcp_esrv_echo" in {t.name for t in runner._deferred_tools}
        assert "mcp_esrv_echo" not in {t.name for t in runner._active_tools}

        # on-demand 工具加载前不进工具池/延迟池/tool_search 候选
        for n in ("mcp_srv_alpha", "mcp_srv_beta"):
            assert n not in names
            assert n not in runner._base_deferred_names
            assert n not in runner._deferred_names
        ts = _tool(runner, "tool_search")
        deferred_names = {t.name for t in ts.deferred_tools}
        searchable_names = {t.name for t in ts.searchable_tools}
        assert "mcp_srv_alpha" not in deferred_names
        assert "mcp_srv_alpha" not in searchable_names
        assert "mcp_esrv_echo" in deferred_names

        # 加载器常驻 active 并在 tools / ## Tools 中可见
        loader_name = "mcp_srv_load_tools"
        loader = _tool(runner, loader_name)
        assert isinstance(loader, MCPLoadToolsTool)
        assert loader_name in {t.name for t in runner._active_tools}
        assert loader_name in {s["name"] for s in runner.tool_schemas}
        prompt_parts = runner._build_system_prompt()
        assert any(loader_name in p for p in prompt_parts)

        # 目录位于动态区（DYNAMIC_BOUNDARY 之后），只列 on-demand，不含 eager
        from core.prompt.prompt_builder import DYNAMIC_BOUNDARY

        boundary = prompt_parts.index(DYNAMIC_BOUNDARY)
        catalog = runner.collect_mcp_catalog()
        assert catalog
        assert catalog in prompt_parts[boundary + 1:]
        assert not any(catalog in p for p in prompt_parts[:boundary])
        assert "### srv" in catalog
        assert "mcp_srv_load_tools" in catalog
        assert "- alpha: alpha tool" in catalog
        assert "- beta: beta tool" in catalog
        assert catalog.index("- alpha") < catalog.index("- beta")
        assert "esrv" not in catalog
        assert "mcp_esrv_echo" not in catalog

    def test_loader_batch_validation_and_activation(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        p1 = make_wrapper(provider, "srv", "alpha", desc="alpha", props={"x": {"type": "string"}})
        p2 = make_wrapper(provider, "srv", "beta", desc="beta")
        provider.on_demand = {"srv": [p1, p2]}
        runner, session = make_runner(tmp_path, monkeypatch, provider)
        loader = _tool(runner, "mcp_srv_load_tools")
        assert loader is not None

        # 初始基线落盘一条
        rec1 = runner.ensure_baseline_record()
        assert len(_baseline_lines(session)) == 1
        assert "mcp_srv_alpha" not in {t["name"] for t in rec1["state"]["tools"]}

        # 空列表 / 非法类型 / 空串 拒绝
        assert loader.execute(tools=[]).error
        assert loader.execute(tools=None).error
        assert loader.execute(tools="alpha").error
        assert loader.execute(tools=[""]).error
        assert loader.execute(tools=[1]).error

        # 任一未知整批拒绝，不注册任何工具
        bad = loader.execute(tools=["alpha", "nope"])
        assert bad.error
        assert "nope" in bad.output
        assert "alpha" in bad.output  # 列出可用名
        assert "mcp_srv_alpha" not in _tool_names(runner)
        assert runner._activated_names == set()
        assert len(_baseline_lines(session)) == 1

        # 重复去重并整批加载
        result = loader.execute(tools=["alpha", "alpha", "beta"])
        assert not result.error
        assert "Loaded:" in result.output
        assert "mcp_srv_alpha" in result.output and "mcp_srv_beta" in result.output
        assert "Already loaded:" not in result.output
        assert runner._activated_names == {"mcp_srv_alpha", "mcp_srv_beta"}
        assert "mcp_srv_alpha" in _tool_names(runner)
        assert "mcp_srv_beta" in _tool_names(runner)
        assert len([t for t in runner.tools if t.name == "mcp_srv_alpha"]) == 1

        # 浅拷贝绑定权限三件套（不改写 provider 共享 wrapper）
        bound = _tool(runner, "mcp_srv_alpha")
        assert bound is not p1
        assert bound.permission_store is runner.permission_store
        assert bound.permission_rules is runner.permission_rules
        assert bound.permission_policy is runner.permission_policy
        assert not hasattr(p1, "permission_store") or p1.permission_store is None

        # 加载后下一个主请求 tools 出现完整 schema；目录不变；加载器本身不写盘
        active_names = [s["name"] for s in runner.tool_schemas]
        assert "mcp_srv_alpha" in active_names
        schema = next(s for s in runner.tool_schemas if s["name"] == "mcp_srv_alpha")
        assert schema["input_schema"]["properties"]["x"]["type"] == "string"
        assert len(_baseline_lines(session)) == 1  # 加载回调不写基线
        rec2 = runner.ensure_baseline_record()
        assert rec2["id"] != rec1["id"]
        assert len(_baseline_lines(session)) == 2
        tools2 = {t["name"]: t for t in rec2["state"]["tools"]}
        assert "mcp_srv_alpha" in tools2 and "mcp_srv_beta" in tools2
        # 目录不变（加载不改变 mcp_catalog），但 ## Tools 静态段随 active 工具变化
        assert rec2["state"]["system"][-1] == rec1["state"]["system"][-1]
        assert "## MCP Servers (On-Demand)" in rec2["state"]["system"][-1]
        assert "mcp_srv_alpha" in "\n\n".join(rec2["state"]["system"])
        assert all("mcp_srv_alpha" not in part for part in rec1["state"]["system"])
        # 幂等：无变化不追加
        runner.ensure_baseline_record()
        assert len(_baseline_lines(session)) == 2

        # 再次加载返回 Already loaded；混合时两行分别列出
        again = loader.execute(tools=["alpha"])
        assert not again.error
        assert "Already loaded:" in again.output
        assert "Loaded:" not in again.output
        mixed = loader.execute(tools=["alpha", "beta"])
        assert "Already loaded: mcp_srv_alpha" in mixed.output
        # 混合且 beta 已加载 → 全部 Already loaded
        assert "Loaded:" not in mixed.output

        # 加载后直接调用不再被未加载检查拒绝（进入 wrapper；写/执行类仍走审批）
        provider.output = "hello"
        exec_res = runner._execute_tool("mcp_srv_alpha", {"x": "1"}, "call_1")
        assert "on-demand" not in exec_res["content"]
        assert "MCP 写/执行类工具需要确认" in exec_res["content"]

    def test_mixed_loaded_and_already(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        provider.on_demand = {
            "srv": [
                make_wrapper(provider, "srv", "alpha"),
                make_wrapper(provider, "srv", "beta"),
                make_wrapper(provider, "srv", "gamma"),
            ]
        }
        runner, _ = make_runner(tmp_path, monkeypatch, provider)
        loader = _tool(runner, "mcp_srv_load_tools")
        assert not loader.execute(tools=["alpha"]).error
        out = loader.execute(tools=["beta", "alpha"]).output
        assert "Loaded: mcp_srv_beta" in out
        assert "Already loaded: mcp_srv_alpha" in out
        assert runner._activated_names == {"mcp_srv_alpha", "mcp_srv_beta"}

    def test_loader_dedupes_wrapper_name_collision(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        provider.on_demand = {
            "srv": [
                make_wrapper(provider, "srv", "a.b"),
                make_wrapper(provider, "srv", "a_b"),
            ]
        }
        runner, _ = make_runner(tmp_path, monkeypatch, provider)
        loader = _tool(runner, "mcp_srv_load_tools")
        res = loader.execute(tools=["a.b", "a_b"])
        assert not res.error
        assert res.output.count("Loaded: mcp_srv_a_b") == 1
        assert sum(1 for t in runner.tools if t.name == "mcp_srv_a_b") == 1

    def test_unloaded_on_demand_direct_call_rejected(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        provider.on_demand = {"srv": [make_wrapper(provider, "srv", "alpha")]}
        runner, _ = make_runner(tmp_path, monkeypatch, provider)
        result = runner._execute_tool("mcp_srv_alpha", {}, "call_unloaded")
        assert result["is_error"]
        assert "on-demand" in result["content"]
        assert "mcp_srv_load_tools" in result["content"]
        assert "alpha" in result["content"]
        assert "mcp_srv_alpha" not in _tool_names(runner)

    def test_loader_name_conflict_fallback(self, tmp_path, monkeypatch, caplog):
        # 纯函数：正常 / 回退 / 数字后缀 + 告警
        assert resolve_loader_tool_name("srv", set()) == "mcp_srv_load_tools"
        assert resolve_loader_tool_name(
            "srv", {"mcp_srv_load_tools"}
        ) == "mcp_srv_load_mcp_tools"
        name = resolve_loader_tool_name(
            "srv", {"mcp_srv_load_tools", "mcp_srv_load_mcp_tools"}
        )
        assert name == "mcp_srv_load_mcp_tools_2"
        assert any("冲突" in rec.message for rec in caplog.records)
        # sanitize 后超长/非法字符
        assert resolve_loader_tool_name("my srv", set()) == "mcp_my_srv_load_tools"

        # runner 内跨服务器工具名冲突：服务器 srv_load 的工具 tools → mcp_srv_load_tools
        # 占用 srv 的默认加载器名，srv 加载器回退
        provider = FakeMCPProvider()
        provider.on_demand = {
            "srv": [make_wrapper(provider, "srv", "alpha")],
            "srv_load": [make_wrapper(provider, "srv_load", "tools")],
        }
        runner, _ = make_runner(tmp_path, monkeypatch, provider)
        assert runner._mcp_loader_names["srv"] == "mcp_srv_load_mcp_tools"
        assert runner._mcp_loader_names["srv_load"] == "mcp_srv_load_load_tools"
        assert "mcp_srv_load_mcp_tools" in _tool_names(runner)

        # 服务器自有 load_tools 不进目录，但其包装名参与加载器命名避让
        provider2 = FakeMCPProvider()
        provider2.on_demand = {
            "own": [
                make_wrapper(provider2, "own", "alpha"),
                make_wrapper(provider2, "own", "load_tools"),
            ]
        }
        runner2, _ = make_runner(tmp_path, monkeypatch, provider2)
        assert runner2._mcp_loader_names["own"] == "mcp_own_load_mcp_tools"
        cat = runner2.collect_mcp_catalog()
        assert "- alpha" in cat
        assert "load_tools" not in cat

    def test_catalog_budget_and_load_does_not_change_catalog(
        self, tmp_path, monkeypatch
    ):
        provider = FakeMCPProvider()
        provider.on_demand = {
            "srv": [
                make_wrapper(provider, "srv", f"tool_{i:02d}", desc="very long description " * 30)
                for i in range(10)
            ]
        }
        runner, _ = make_runner(tmp_path, monkeypatch, provider)
        cat_before = runner.collect_mcp_catalog()
        assert len(cat_before.encode("utf-8")) <= MCP_CATALOG_MAX_BYTES
        loader = _tool(runner, "mcp_srv_load_tools")
        assert not loader.execute(tools=["tool_00"]).error
        assert runner.collect_mcp_catalog() == cat_before

        monkeypatch.setattr("core.tools.mcp_loader.MCP_CATALOG_MAX_BYTES", 1)
        cat_tiny = runner.collect_mcp_catalog()
        assert "- tool_00\n" in cat_tiny + "\n" or cat_tiny.endswith("- tool_00")
        assert "very long description" not in cat_tiny


# ─── 注册代变化 / reload_config ────────────────────────────────────────


class TestGenerationAndRebind:
    def test_generation_change_rebinds_and_drops(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        old_alpha = make_wrapper(provider, "srv", "alpha", desc="old alpha")
        old_beta = make_wrapper(provider, "srv", "beta", desc="old beta")
        provider.on_demand = {"srv": [old_alpha, old_beta]}
        runner, session = make_runner(tmp_path, monkeypatch, provider)
        loader = _tool(runner, "mcp_srv_load_tools")
        assert not loader.execute(tools=["alpha", "beta"]).error
        runner.ensure_baseline_record()
        assert len(_baseline_lines(session)) == 1

        # 新代：alpha 仍提供但 schema/描述变化；beta 移除；gamma 新增
        new_alpha = make_wrapper(
            provider, "srv", "alpha", desc="new alpha", props={"new": {"type": "integer"}}
        )
        gamma = make_wrapper(provider, "srv", "gamma", desc="gamma")
        provider.on_demand = {"srv": [new_alpha, gamma]}
        provider.bump("srv")
        runner._apply_tool_visibility()

        names = _tool_names(runner)
        assert "mcp_srv_alpha" in names
        assert "mcp_srv_beta" not in names
        assert "mcp_srv_gamma" not in names
        assert "mcp_srv_load_tools" in names
        assert runner._activated_names == {"mcp_srv_alpha"}
        bound = _tool(runner, "mcp_srv_alpha")
        assert bound is not new_alpha  # 重绑为新代 wrapper 的浅拷贝
        assert bound._original_description == "new alpha"
        assert bound.parameters["properties"]["new"]["type"] == "integer"
        cat = runner.collect_mcp_catalog()
        assert "- alpha: new alpha" in cat
        assert "- beta" not in cat
        assert "- gamma: gamma" in cat
        # 下一次 ensure 采集追加新快照（beta 消失、alpha schema 更新）
        rec = runner.ensure_baseline_record()
        assert len(_baseline_lines(session)) == 2
        tools = {t["name"]: t for t in rec["state"]["tools"]}
        assert "mcp_srv_beta" not in tools
        assert tools["mcp_srv_alpha"]["input_schema"]["properties"]["new"]["type"] == "integer"

    def test_generation_change_adds_and_removes_loaders(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        provider.on_demand = {"one": [make_wrapper(provider, "one", "a")]}
        runner, _ = make_runner(tmp_path, monkeypatch, provider)
        assert "mcp_one_load_tools" in _tool_names(runner)
        assert "mcp_two_load_tools" not in _tool_names(runner)
        assert "### one" in runner.collect_mcp_catalog()
        runner._apply_tool_visibility()
        # mock wrappers 需要真实 name 属性（make_wrapper 已生成）
        loader_one = _tool(runner, "mcp_one_load_tools")
        assert not loader_one.execute(tools=["a"]).error
        assert "mcp_one_a" in _tool_names(runner)

        # 服务器删除 + 新 on-demand 服务器出现
        provider.on_demand = {"two": [make_wrapper(provider, "two", "b1")]}
        provider.bump("one")
        provider.bump("two")
        runner._apply_tool_visibility()
        names = _tool_names(runner)
        assert "mcp_one_a" not in names
        assert "mcp_one_load_tools" not in names
        assert "mcp_two_load_tools" in names
        assert runner._activated_names == set()
        cat = runner.collect_mcp_catalog()
        assert "### one" not in cat
        assert "### two" in cat
        assert "mcp_two_load_tools" in cat
        # 旧加载器对象即使被持有也不再有效（服务器已不在当前目录）
        old = loader_one.execute(tools=["a"])
        assert old.error
        # 新加载器接线可执行
        loader_two = _tool(runner, "mcp_two_load_tools")
        assert not loader_two.execute(tools=["b1"]).error
        assert "mcp_two_b1" in _tool_names(runner)

    def test_generation_offline_removes_loader_and_loaded_tools(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        provider.on_demand = {"srv": [make_wrapper(provider, "srv", "alpha")]}
        runner, _ = make_runner(tmp_path, monkeypatch, provider)
        assert not _tool(runner, "mcp_srv_load_tools").execute(tools=["alpha"]).error
        assert "mcp_srv_alpha" in _tool_names(runner)
        # 服务器断开（注册代撤回，on-demand 为空）
        provider.on_demand = {}
        provider.bump("srv")
        runner._apply_tool_visibility()
        names = _tool_names(runner)
        assert "mcp_srv_load_tools" not in names
        assert "mcp_srv_alpha" not in names
        assert runner._activated_names == set()
        assert runner.collect_mcp_catalog() == ""

    def test_reload_config_preserves_and_rebinds(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        provider.on_demand = {"srv": [make_wrapper(provider, "srv", "alpha", desc="v1")]}
        runner, _ = make_runner(tmp_path, monkeypatch, provider)
        assert not _tool(runner, "mcp_srv_load_tools").execute(tools=["alpha"]).error
        old_bound = _tool(runner, "mcp_srv_alpha")

        # 配置不变时 reload_config：激活保留并重绑当前代 wrapper
        with patch("core.config.load_config", return_value=make_dgx_config("anthropic")):
            runner.reload_config()
        assert "mcp_srv_load_tools" in _tool_names(runner)
        assert "mcp_srv_alpha" in _tool_names(runner)
        assert runner._activated_names == {"mcp_srv_alpha"}
        assert "mcp_srv_alpha" in {s["name"] for s in runner.tool_schemas}
        bound = _tool(runner, "mcp_srv_alpha")
        assert bound is not old_bound

        # 新代移除工具后 reload_config：激活与工具被过滤，加载器仍在
        provider.on_demand = {"srv": [make_wrapper(provider, "srv", "beta")]}
        provider.bump("srv")
        with patch("core.config.load_config", return_value=make_dgx_config("anthropic")):
            runner.reload_config()
        assert "mcp_srv_alpha" not in _tool_names(runner)
        assert "mcp_srv_beta" not in _tool_names(runner)
        assert runner._activated_names == set()
        assert "mcp_srv_load_tools" in _tool_names(runner)

    def test_tool_loading_change_moves_server_between_modes(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        wrapper = make_wrapper(provider, "srv", "alpha", desc="a")
        provider.on_demand = {"srv": [wrapper]}
        servers = {"srv": MCPConfig(url="http://o/mcp", tool_loading="on-demand")}
        runner, _ = make_runner(tmp_path, monkeypatch, provider, servers=servers)
        assert "mcp_srv_load_tools" in _tool_names(runner)
        assert not _tool(runner, "mcp_srv_load_tools").execute(tools=["alpha"]).error
        assert "mcp_srv_alpha" in _tool_names(runner)

        # 配置切回 eager：provider 模拟为只返回 eager wrappers、无 on-demand
        provider.on_demand = {}
        provider.eager = [wrapper]
        provider.bump("srv")
        servers = {"srv": MCPConfig(url="http://e/mcp", tool_loading="eager")}
        monkeypatch.setattr(
            "core.mcp.mcp_store.load_mcp_servers", lambda ws: dict(servers)
        )
        with patch("core.config.load_config", return_value=make_dgx_config("anthropic")):
            runner.reload_config()
        names = _tool_names(runner)
        assert "mcp_srv_load_tools" not in names
        assert "mcp_srv_alpha" in names
        assert runner._eager_mcp_names == {"mcp_srv_alpha"}
        assert "mcp_srv_alpha" in runner._base_deferred_names
        # reload 保留的激活仍在激活集合中 → 不入 deferred
        assert "mcp_srv_alpha" in runner._activated_names
        assert "mcp_srv_alpha" not in {t.name for t in runner._deferred_tools}
        assert runner.collect_mcp_catalog() == ""


# ─── 恢复 / fork / 丢弃 ────────────────────────────────────────────────


class TestRestoreAndFork:
    def test_restart_restores_loaded_on_demand_and_drops_missing(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        provider.on_demand = {
            "srv": [
                make_wrapper(provider, "srv", "alpha"),
                make_wrapper(provider, "srv", "beta"),
            ]
        }
        runner, session = make_runner(tmp_path, monkeypatch, provider)
        loader = _tool(runner, "mcp_srv_load_tools")
        assert not loader.execute(tools=["alpha"]).error
        runner.ensure_baseline_record()
        runner.session.save(force=True)

        # 用同一会话重建 runner（模拟重启）：只恢复当前仍提供的 alpha
        loaded = SessionStore.load_session(session.session_id, tmp_path / "sessions")
        assert loaded is not None
        provider2 = FakeMCPProvider()
        provider2.on_demand = {"srv": [make_wrapper(provider2, "srv", "alpha")]}
        runner2, _ = make_runner(tmp_path, monkeypatch, provider2, session=loaded)
        assert "mcp_srv_alpha" in _tool_names(runner2)
        assert "mcp_srv_beta" not in _tool_names(runner2)
        assert runner2._activated_names == {"mcp_srv_alpha"}
        assert "mcp_srv_alpha" in {s["name"] for s in runner2.tool_schemas}
        assert "mcp_srv_load_tools" in _tool_names(runner2)

        # 基线中记录了不再提供的名字 → 丢弃
        provider3 = FakeMCPProvider()
        provider3.on_demand = {"srv": [make_wrapper(provider3, "srv", "other")]}
        session2 = SessionStore.create_new_session(tmp_path / "sessions2", "S2")
        bad_state = {
            "system": ["SYS"],
            "tools": [{"name": "mcp_srv_gone", "description": "x", "input_schema": {}}],
            "user_blocks": [],
        }
        session2.append_baseline_record(
            baseline.make_record(bad_state, {"model": "m", "base_url": "u", "interface": "web"})
        )
        runner3, _ = make_runner(tmp_path, monkeypatch, provider3, session=session2)
        assert runner3._activated_names == set()
        assert "mcp_srv_gone" not in _tool_names(runner3)
        assert "mcp_srv_load_tools" in _tool_names(runner3)

    def test_fork_snapshot_restores_on_demand(self, tmp_path, monkeypatch):
        provider = FakeMCPProvider()
        provider.on_demand = {"srv": [make_wrapper(provider, "srv", "alpha")]}
        runner, session = make_runner(tmp_path, monkeypatch, provider)
        assert not _tool(runner, "mcp_srv_load_tools").execute(tools=["alpha"]).error
        runner.ensure_baseline_record()
        runner.add_message("user", "hi")
        runner.add_message("assistant", "hello")
        runner.session.save(force=True)

        with patch("core.session.session_runner.create_llm_client", return_value=MagicMock()), \
             patch("core.session.session_runner.create_tools", side_effect=_fake_create_tools):
            result = runner.fork_session(label="branch")
        assert result["mode"] == "snapshot"
        forked = SessionStore.load_session(result["session_id"], runner.sessions_dir)
        assert forked is not None
        assert (forked.session_dir / "baseline.jsonl").exists()
        from core.session.session import session_key
        from core.session.session_registry import registry

        key = session_key(provider.workspace, result["session_id"])
        child = registry.get(key)
        assert child is not None
        try:
            assert "mcp_srv_alpha" in _tool_names(child)
            assert child._activated_names == {"mcp_srv_alpha"}
        finally:
            registry.remove(key)
            child.cleanup()


# ─── 门控 / 青少年模式 ──────────────────────────────────────────────────


class TestGating:
    def test_role_mcp_false_has_no_loader_or_catalog(self, tmp_path, monkeypatch):
        import core.mcp.mcp_client as mcp_client
        import core.mcp.mcp_store as mcp_store
        from core.session.session_runner import SessionRunner

        provider = FakeMCPProvider()
        provider.on_demand = {"srv": [make_wrapper(provider, "srv", "alpha")]}
        config = MagicMock()
        config.model = MagicMock()
        config.system.max_iterations = 200
        monkeypatch.setattr(mcp_client, "get_provider", lambda: provider)
        monkeypatch.setattr(
            mcp_store, "load_mcp_servers",
            lambda ws: {"srv": MCPConfig(url="http://o/mcp", tool_loading="on-demand")},
        )
        with patch("core.session.session_runner.create_tools", return_value=[]), \
             patch("core.session.session_runner.create_llm_client", return_value=MagicMock()):
            runner = SessionRunner(
                config, role="lite", task="t", workspace_uuid=provider.workspace,
                cwd=str(tmp_path),
            )
        assert _tool_names(runner) == set()
        assert runner.collect_mcp_catalog() == ""
        assert provider.ensure_calls == []

    def test_teen_mode_denies_then_unlock_allows_and_lock_removes(
        self, tmp_path, monkeypatch, teen
    ):
        provider = FakeMCPProvider()
        provider.on_demand = {"srv": [make_wrapper(provider, "srv", "alpha")]}
        teen.enable("parent123")
        runner, _ = make_runner(tmp_path, monkeypatch, provider)
        assert "mcp_srv_load_tools" not in _tool_names(runner)
        assert runner.collect_mcp_catalog() == ""
        assert "mcp_srv_alpha" not in _tool_names(runner)

        # 解锁窗口内允许 MCP（与 rebuild 既有门控一致）
        teen.unlock("parent123")
        runner._apply_tool_visibility()
        assert "mcp_srv_load_tools" in _tool_names(runner)
        assert "### srv" in runner.collect_mcp_catalog()
        assert not _tool(runner, "mcp_srv_load_tools").execute(tools=["alpha"]).error
        assert "mcp_srv_alpha" in _tool_names(runner)

        # 重新锁定：加载器与已加载工具移除
        teen.lock()
        runner._apply_tool_visibility()
        assert "mcp_srv_load_tools" not in _tool_names(runner)
        assert "mcp_srv_alpha" not in _tool_names(runner)
        assert runner.collect_mcp_catalog() == ""
        assert runner._activated_names == set()
