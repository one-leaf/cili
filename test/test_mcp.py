"""MCP 服务器支持测试（streamableHttp echo server 端到端）。

依赖 test/fixtures/mcp_echo_server.py（MCPServer streamable-http），用系统
python 拉起 uvicorn 子进程。MCP SDK 为异步，本模块通过 MCPProvider 后台
asyncio loop 桥接为同步 execute。
"""

import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_dir)

from core.config import MCPConfig
from core.mcp.mcp_client import (
    MCPProvider,
    _sanitize_mcp_tool_name,
    stop_mcp_provider,
)
from core.tools.base import UNTRUSTED_DATA_BEGIN, UNTRUSTED_DATA_END
from test.support import make_dgx_config

FIXTURE_SERVER = os.path.join(project_dir, "test", "fixtures", "mcp_echo_server.py")


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(port: int, timeout: float = 20) -> None:
    """轮询 /mcp 端点直到应用就绪（4xx 响应也视为就绪）。"""
    url = f"http://127.0.0.1:{port}/mcp"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                resp.read()
            return
        except urllib.error.HTTPError:
            return
        except (OSError, urllib.error.URLError):
            time.sleep(0.1)
    raise RuntimeError(f"echo server 未在 {timeout}s 内就绪 (port {port})")


@pytest.fixture(scope="module")
def echo_server_url():
    """拉起 streamableHttp echo server 子进程，返回 /mcp 端点 URL。"""
    port = _find_free_port()
    # main.py 导入时设置 PYTHONNOUSERSITE=1（持久化到 os.environ），子进程继承后
    # 会禁用 user site-packages，而 mcp 只装在 user site，导致子进程 ImportError。
    # 拉起子进程前剔除该变量，避免 test_commands.py 先 import main 时的串扰。
    child_env = {k: v for k, v in os.environ.items() if k != "PYTHONNOUSERSITE"}
    proc = subprocess.Popen(
        [sys.executable, FIXTURE_SERVER, "--port", str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=child_env,
    )
    try:
        _wait_ready(port)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture
def provider():
    p = MCPProvider(connect_timeout=15)
    p.start()
    yield p
    p.close()


def make_echo_config(echo_url: str, **overrides) -> MCPConfig:
    base = dict(
        url=echo_url,
        tool_timeout=10,
    )
    base.update(overrides)
    return MCPConfig(**base)


# ── MCPConfig 序列化 ──────────────────────────────────────────────────────

class _FakeMCPProvider:
    def run_in_loop(self, coro, timeout):
        coro.close()
        return type("R", (), {"is_error": False, "output": "ok"})()

    async def execute_tool(self, *args, **kwargs):
        return None


class TestMCPApprovalGate:
    def test_write_like_without_channel_is_rejected(self):
        from core.tools.mcp import MCPToolWrapper
        wrapper = MCPToolWrapper(
            _FakeMCPProvider(), "ws", "srv", "write_file",
            "", {}, tool_timeout=5,
        )
        result = wrapper.execute(path="x")
        assert result.error and "审批通道" in result.output

    def test_read_like_passes(self):
        from core.tools.mcp import MCPToolWrapper
        for name in ("read_file", "get_settings", "list_assets", "run_query",
                     "postgres_query", "getSettings"):
            wrapper = MCPToolWrapper(
                _FakeMCPProvider(), "ws", "srv", name,
                "", {}, tool_timeout=5,
            )
            result = wrapper.execute(path="x")
            assert not result.error, name

    def test_common_write_verbs_are_gated(self):
        from core.tools.mcp import MCPToolWrapper
        for name in ("merge_pull_request", "add_comment", "approve_pr",
                     "update_status", "set_user_status", "get_or_create_issue",
                     "list_and_delete", "updateRecord", "executeQuery"):
            wrapper = MCPToolWrapper(
                _FakeMCPProvider(), "ws", "srv", name,
                "", {}, tool_timeout=5,
            )
            result = wrapper.execute(path="x")
            assert result.error and "审批通道" in result.output, name

    def test_unknown_capability_fails_closed(self):
        from core.tools.mcp import MCPToolWrapper
        for name in ("eval", "request", "invoke", "sql", "graphql"):
            wrapper = MCPToolWrapper(
                _FakeMCPProvider(), "ws", "srv", name,
                "", {}, tool_timeout=5,
            )
            result = wrapper.execute(path="x")
            assert result.error and "审批通道" in result.output, name

    def test_scope_key_allows_whole_tool_for_session(self):
        """「一直允许」对 MCP = 本会话放行整个工具，不再按 payload 逐一审批。"""
        from core.tools.mcp import MCPToolWrapper
        from core.tools.permission import PermissionStore
        store = PermissionStore()
        wrapper = MCPToolWrapper(
            _FakeMCPProvider(), "ws", "srv", "delete_issue",
            "", {}, tool_timeout=5, permission_store=store,
        )
        first = wrapper.execute(issue="1")
        # 审批占位不是错误结果（conclusion=Await），以 meta 判定
        assert first.conclusion is not None
        approval = first.meta["permission_required"]
        assert approval["scope_key"] == wrapper._session_id()
        store.approve(approval["scope_key"], "delete_issue", kind="mcp")
        second = wrapper.execute(issue="2")
        assert second.conclusion is None and not second.error
        other = MCPToolWrapper(
            _FakeMCPProvider(), "ws", "srv", "create_issue",
            "", {}, tool_timeout=5, permission_store=store,
        )
        assert other.execute(title="x").conclusion is not None

    def test_missing_required_rejected_before_approval(self):
        from core.tools.mcp import MCPToolWrapper
        wrapper = MCPToolWrapper(
            _FakeMCPProvider(), "ws", "srv", "create_issue",
            "", {"type": "object", "required": ["title"]}, tool_timeout=5,
        )
        result = wrapper.execute(body="x")
        assert result.error and "缺少必填参数" in result.output

    def test_approved_write_like_passes(self):
        from core.tools.mcp import MCPToolWrapper

        class Store:
            def is_approved(self, decision_id):
                return True

        wrapper = MCPToolWrapper(
            _FakeMCPProvider(), "ws", "srv", "write_file",
            "", {}, tool_timeout=5,
        )
        wrapper.permission_store = Store()
        result = wrapper.execute(path="x")
        assert not result.error


def test_mcp_config_roundtrip():
    cfg = MCPConfig(
        url="http://localhost:3000/mcp",
        headers={"Authorization": "Bearer abcdefghijkl"},
        tool_timeout=10,
        enabled_tools=["*"],
    )
    d = cfg.to_dict()
    assert d["headers"] == {"Authorization": "Bearer abcdefghijkl"}
    assert d["tool_loading"] == "eager"
    cfg2 = MCPConfig.from_dict(d)
    assert cfg2 == cfg
    # 旧配置里的 stdio 字段被忽略；默认白名单为全部
    auto = MCPConfig.from_dict({"command": "npx", "type": "stdio"})
    assert auto.url == ""
    assert auto.enabled_tools == ["*"]
    assert auto.tool_loading == "eager"
    od = MCPConfig.from_dict(dict(d, tool_loading="on-demand"))
    assert od.tool_loading == "on-demand"
    assert od.to_dict()["tool_loading"] == "on-demand"
    assert MCPConfig.from_dict({"tool_loading": "weird"}).tool_loading == "eager"


def test_sanitize_tool_name():
    # - 是模型 API 合法字符，保留；空格等非法字符替换为 _
    assert _sanitize_mcp_tool_name("mcp_my-server_echo") == "mcp_my-server_echo"
    assert _sanitize_mcp_tool_name("mcp bad name") == "mcp_bad_name"
    assert _sanitize_mcp_tool_name("mcp_a_b_c") == "mcp_a_b_c"
    long = "mcp_" + "x" * 200 + "_echo"
    assert len(_sanitize_mcp_tool_name(long)) <= 64


# ── provider 连接 + wrapper 执行 ─────────────────────────────────────────

def test_provider_connect_and_wrappers(provider, echo_server_url):
    provider.ensure_connected("ws-a", {"echo": make_echo_config(echo_server_url)})
    assert provider.status("ws-a")["echo"]["status"] == "connected"
    assert provider.status("ws-b") == {}  # 工作区隔离：别的工区看不到
    wrappers = provider.get_wrappers("ws-a")
    assert len(wrappers) == 1
    w = wrappers[0]
    assert w.name == "mcp_echo_echo"
    assert w.parameters.get("type") == "object"
    assert "text" in w.parameters.get("properties", {})


def test_wrapper_execute(provider, echo_server_url):
    provider.ensure_connected("ws-a", {"echo": make_echo_config(echo_server_url)})
    w = provider.get_wrappers("ws-a")[0]
    result = w.execute(text="hi")
    assert not result.is_error
    assert "echo:hi" in result.output
    # 提示注入防护包裹
    assert UNTRUSTED_DATA_BEGIN in result.output
    assert UNTRUSTED_DATA_END in result.output


def test_execute_disconnected(provider):
    # 未连接的 server → 直接报错而非崩溃
    result = provider.run_in_loop(provider.execute_tool("ws-a", "nope", "echo", {"text": "x"}, 5))
    assert result.is_error


def test_ensure_connected_noop(provider, echo_server_url):
    """配置签名无变化时 ensure_connected 不重连（避免每次 rebuild 都重连）。"""
    cfg = make_echo_config(echo_server_url)
    provider.ensure_connected("ws-a", {"echo": cfg})
    first = provider.get_wrappers("ws-a")
    provider.ensure_connected("ws-a", {"echo": cfg})
    assert provider.get_wrappers("ws-a") is first or provider.get_wrappers("ws-a") == first


def test_open_session_requires_url(provider):
    # 未配置 url → 报错而非崩溃
    cfg = MCPConfig()
    result = provider.test_connect(cfg)
    assert result["status"] == "failed"
    assert "url" in result["error"]


# ── agent 注入（deferred） ───────────────────────────────────────────────

def test_agent_injection_deferred(tmp_path, echo_server_url, monkeypatch):
    try:
        cfg = make_dgx_config()
        echo_cfg = make_echo_config(echo_server_url)
        # MCP 配置按工作区读取；这里绕过文件存储，直接给 runner 工作区一份配置
        import core.mcp.mcp_store as mcp_store
        monkeypatch.setattr(
            mcp_store, "load_mcp_servers",
            lambda workspace_uuid: {"echo": echo_cfg} if workspace_uuid == current_uuid else {},
        )

        from core.session.session_runner import SessionRunner

        ws_uuid = secrets.token_hex(4)
        current_uuid = ws_uuid
        runner = SessionRunner(cfg, role="master", cwd=str(tmp_path), workspace_uuid=ws_uuid)
        try:
            # MCP 工具默认进 deferred，不污染 LLM 上下文
            assert any(t.name == "mcp_echo_echo" for t in runner._deferred_tools)
            assert not any(t.name == "mcp_echo_echo" for t in runner._active_tools)

            # tool_search 激活后进入 active，schema 出现在 tool_schemas
            runner._activate_tools(["mcp_echo_echo"])
            assert any(t.name == "mcp_echo_echo" for t in runner._active_tools)
            names = [s["name"] for s in runner.tool_schemas]
            assert "mcp_echo_echo" in names
        finally:
            runner.cleanup()
            base = os.path.join(project_dir, "data", "projects", ws_uuid)
            if os.path.exists(base):
                shutil.rmtree(base, ignore_errors=True)
    finally:
        stop_mcp_provider()


def test_on_demand_loader_and_catalog_end_to_end(tmp_path, echo_server_url, monkeypatch):
    """真实 echo server：on-demand 只注册加载器 + 目录，加载后下一基线含完整 schema。"""
    from core.tools import get_tool_by_name

    current_uuid = ""

    try:
        cfg = make_dgx_config()
        echo_cfg = make_echo_config(echo_server_url, tool_loading="on-demand")
        import core.mcp.mcp_store as mcp_store
        monkeypatch.setattr(
            mcp_store, "load_mcp_servers",
            lambda workspace_uuid: {"echo": echo_cfg} if workspace_uuid == current_uuid else {},
        )

        from core.session.session_runner import SessionRunner

        ws_uuid = secrets.token_hex(4)
        current_uuid = ws_uuid
        runner = SessionRunner(cfg, role="master", cwd=str(tmp_path), workspace_uuid=ws_uuid)
        try:
            assert get_tool_by_name(runner.tools, "mcp_echo_load_tools") is not None
            assert get_tool_by_name(runner.tools, "mcp_echo_echo") is None
            assert all(t.name != "mcp_echo_echo" for t in runner._deferred_tools)
            assert all(s["name"] != "mcp_echo_echo" for s in runner.tool_schemas)
            prompt = "\n\n".join(runner._build_system_prompt())
            assert "mcp_echo_load_tools" in prompt
            assert "- echo:" in prompt
            assert "echo:" in prompt or "原样回显" in prompt
            rec1 = runner.ensure_baseline_record(persist=False)
            assert "mcp_echo_echo" not in {t["name"] for t in rec1["state"]["tools"]}

            loader = get_tool_by_name(runner.tools, "mcp_echo_load_tools")
            res = loader.execute(tools=["echo", "echo"])
            assert not res.error
            assert "Loaded: mcp_echo_echo" in res.output
            assert get_tool_by_name(runner.tools, "mcp_echo_echo") is not None
            assert any(s["name"] == "mcp_echo_echo" for s in runner.tool_schemas)
            wrapper = get_tool_by_name(runner.tools, "mcp_echo_echo")
            result = wrapper.execute(text="hi")
            assert not result.is_error
            assert "echo:hi" in result.output
            rec2 = runner.ensure_baseline_record(persist=False)
            assert "mcp_echo_echo" in {t["name"] for t in rec2["state"]["tools"]}
            again = loader.execute(tools=["echo"])
            assert "Already loaded: mcp_echo_echo" in again.output
        finally:
            runner.cleanup()
            base = os.path.join(project_dir, "data", "projects", ws_uuid)
            if os.path.exists(base):
                shutil.rmtree(base, ignore_errors=True)
    finally:
        stop_mcp_provider()
