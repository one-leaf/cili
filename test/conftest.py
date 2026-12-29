"""Shared test fixtures."""

import os
import secrets
import shutil
import sys
from pathlib import Path

import pytest

# 添加项目根目录到路径
project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_dir)

import core.paths as paths_mod
from core.session.session_runner import SessionRunner
from core.tools import create_tools
from test.support import make_dgx_config  # noqa: E402


@pytest.fixture(scope="session")
def _test_workspace_dir(tmp_path_factory):
    """会话级测试工作区：放在 pytest 临时目录，不污染项目根。"""
    return tmp_path_factory.mktemp("cili-test-workspace")


@pytest.fixture(scope="session")
def test_workspace(_test_workspace_dir):
    """创建临时测试工作目录（pytest 临时目录，不落项目根）。"""
    yield str(_test_workspace_dir)


@pytest.fixture(scope="session", autouse=True)
def _isolate_workspaces_index(_test_workspace_dir):
    """隔离 workspaces.json：测试期间重定向到临时索引，避免读写真实数据。

    get_workspace_data_dir() 等路径函数从临时索引解析，测试 workspace_uuid
    映射到 test_workspace 目录（{test_workspace}/.cili/）。

    不依赖 test_workspace fixture（部分测试模块覆盖为 function-scope，
    会造成 ScopeMismatch），改为内部计算相同的测试目录路径。
    """
    import core.config as config_mod
    import core.ws.workspaces as workspaces_mod

    original = config_mod.WORKSPACES_JSON
    original_index = paths_mod.workspaces_json_path
    test_dir = str(_test_workspace_dir)
    original_root_env = os.environ.get("CILI_WORKSPACES_ROOT")
    original_skip_migration = os.environ.get("CILI_SKIP_LAYOUT_MIGRATION")
    os.environ["CILI_WORKSPACES_ROOT"] = test_dir
    os.environ["CILI_SKIP_LAYOUT_MIGRATION"] = "1"
    config_mod.reset_workspaces_root_cache()

    import core.ws.workspace_wizard as wizard_mod
    original_parent = wizard_mod.WORKSPACE_PARENT
    wizard_mod.WORKSPACE_PARENT = Path(test_dir)

    tmp_index = Path(test_dir) / ".test_workspaces.json"
    if os.path.exists(tmp_index):
        os.unlink(tmp_index)
    config_mod.WORKSPACES_JSON = tmp_index
    # workspaces 现在从 paths 取索引路径；同一个重定向必须同时落在两处。
    paths_mod.workspaces_json_path = lambda: tmp_index
    # 注册固定测试工作区（tools/temp 工具 fixture 使用），
    # 未注册 uuid 会回落真实默认工作区（PROJECT_ROOT/workspace/.cili），需避免
    for test_uuid in ("test", "test-workspace", "test-uuid"):
        config_mod.upsert_workspace_entry({
            "uuid": test_uuid,
            "workspace_name": "test" if test_uuid == "test" else f"Test {test_uuid}",
            "directory": test_dir,
        })
    # 再注册一个名为 Default 的工作区（目录同为 .test）：
    # - ensure_default_workspace() 按名字命中它直接返回，不再往真实
    #   PROJECT_ROOT/workspace 建工作区（QQ/微信指令测试经它解析）；
    # - 未知 uuid 的回落（get_workspace_data_dir 的 Default 兜底）也因此全部落 .test。
    config_mod.upsert_workspace_entry({
        "uuid": "test-default",
        "workspace_name": "Default",
        "directory": test_dir,
        # 显式关闭：ensure_default_workspace() 命中此条目时按「显式关闭不回填」
        # 直接返回，避免测试期间触发 git 初始化子进程
        "git_enabled": False,
        "memory_enabled": False,
    })
    # 补强：拦截 get_workspace_data_dir 的回落路径，
    # 未注册 uuid 不再回落至真实 Default 工作区，而是指向测试目录
    _original_get_workspace_data_dir = workspaces_mod.get_workspace_data_dir

    def _safe_get_workspace_data_dir(workspace_uuid: str) -> Path:
        result = _original_get_workspace_data_dir(workspace_uuid)
        # 已登记的工作区按索引解析，不再做兜底改写（测试自己可能临时改索引）
        if workspaces_mod.find_workspace_entry(workspace_uuid):
            return result
        real_default = workspaces_mod.workspaces_root() / "default" / ".cili"
        if result == real_default:
            return Path(test_dir) / ".cili"
        return result

    workspaces_mod.get_workspace_data_dir = _safe_get_workspace_data_dir
    config_mod.get_workspace_data_dir = _safe_get_workspace_data_dir
    yield
    config_mod.get_workspace_data_dir = _original_get_workspace_data_dir
    workspaces_mod.get_workspace_data_dir = _original_get_workspace_data_dir
    wizard_mod.WORKSPACE_PARENT = original_parent
    config_mod.WORKSPACES_JSON = original
    paths_mod.workspaces_json_path = original_index
    if original_root_env is None:
        os.environ.pop("CILI_WORKSPACES_ROOT", None)
    else:
        os.environ["CILI_WORKSPACES_ROOT"] = original_root_env
    if original_skip_migration is None:
        os.environ.pop("CILI_SKIP_LAYOUT_MIGRATION", None)
    else:
        os.environ["CILI_SKIP_LAYOUT_MIGRATION"] = original_skip_migration
    config_mod.reset_workspaces_root_cache()
    if os.path.exists(tmp_index):
        os.unlink(tmp_index)


@pytest.fixture(autouse=True)
def _isolate_policy_temp_root(tmp_path_factory, monkeypatch):
    """把进程 TMP/TEMP 重定向到 pytest 隔离目录。

    PathPolicy 把系统临时目录列为写/删安全区（bash /tmp、pwsh $env:TEMP 的
    真实落点），而 pytest 的 tmp_path 就在系统 %TEMP% 下——不隔离的话，
    「区外待审」用例的目标会被白名单吞掉。重定向后 tmp_path 与白名单根
    互不为祖先，路径门测试语义保持。
    """
    root = tmp_path_factory.mktemp("policy-temp-root")
    monkeypatch.setenv("TMP", str(root))
    monkeypatch.setenv("TEMP", str(root))


@pytest.fixture(scope="session")
def config():
    """加载测试配置（使用 DGX 本地端点，Anthropic 协议）。"""
    return make_dgx_config("anthropic")


@pytest.fixture(autouse=True)
def _isolate_pip_ini(tmp_path_factory, monkeypatch):
    """把 deps Python 的 pip.ini 指向临时文件。

    保存 system 段的用例会触发 pip 镜像同步，只隔离 setting.json 不够——
    不隔离就会把开发机真实的 ``data/deps/python/pip.ini`` 覆盖成本次运行的值。
    """
    import core.platform.pip_mirror as pip_mirror_mod

    pip_ini = tmp_path_factory.mktemp("pip-ini") / "pip.ini"
    monkeypatch.setattr(pip_mirror_mod, "pip_ini_path", lambda: pip_ini)
    return pip_ini


@pytest.fixture
def tools(test_workspace):
    """创建工具实例（权限默认放行，仅权限相关用例自行注入 policy/store）。

    产品默认 ``default_mode=ai``，无审批通道时非只读命令会被 fail-closed 拒绝；
    本 fixture 服务的是「不测权限」的工具用例，因此显式给一套放行配置。
    """
    # 使用测试专用 UUID，避免创建 "default" 目录
    test_uuid = "test-workspace"
    from core.approval.permission_settings import PermissionConfig
    from core.security.permission_policy import PermissionResolver
    from core.security.permission_state import PermissionStore

    cfg = PermissionConfig.from_dict({
        "default_mode": "allow",
        "outside": {"read": "allow", "write": "allow", "delete": "allow", "navigate": "allow"},
    })
    store = PermissionStore()
    policy = PermissionResolver(
        cfg, None, store, workspace_root=test_workspace, cwd=test_workspace,
    )
    yield create_tools(
        cwd=test_workspace, workspace_uuid=test_uuid,
        permission_store=store, permission_policy=policy,
    )
    # 清理测试产生的 .cili 数据目录
    test_data_dir = os.path.join(test_workspace, ".cili")
    if os.path.exists(test_data_dir):
        shutil.rmtree(test_data_dir, ignore_errors=True)


@pytest.fixture
def runner(config, test_workspace):
    """创建 Master SessionRunner 实例"""
    import core.config as config_mod
    # 使用唯一的 workspace_uuid 避免测试冲突，并注册到临时索引
    test_uuid = secrets.token_hex(4)
    config_mod.upsert_workspace_entry({
        "uuid": test_uuid,
        "workspace_name": "Test Runner Workspace",
        "directory": test_workspace,
    })
    runner_instance = SessionRunner(config, role="master", cwd=test_workspace, workspace_uuid=test_uuid)
    yield runner_instance
    # 清理测试生成的 .cili 数据目录
    test_data_dir = os.path.join(test_workspace, ".cili")
    if os.path.exists(test_data_dir):
        shutil.rmtree(test_data_dir, ignore_errors=True)


@pytest.fixture(autouse=True)
def isolated_inbox(tmp_path, monkeypatch):
    """所有测试默认使用临时收件箱，避免 cron/workflow 用例写真实 data/cili。"""
    from core import inbox as inbox_mod

    store = inbox_mod.InboxStore(tmp_path / "inbox.jsonl")
    monkeypatch.setattr(inbox_mod, "_store", store)
    yield store


@pytest.fixture
def inbox_store(isolated_inbox):
    """显式引用隔离后的收件箱（保持测试可读性）。"""
    return isolated_inbox


@pytest.fixture
def cron_env(monkeypatch, tmp_path):
    """隔离的 cron 环境：独立 workspace + System 数据目录。"""
    import core.config as config_mod

    ws_uuid = f"cron-{secrets.token_hex(4)}"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    config_mod.upsert_workspace_entry({
        "uuid": ws_uuid,
        "workspace_name": ws_uuid,
        "directory": str(ws_dir),
    })
    monkeypatch.setattr(paths_mod, "system_data_dir", lambda: tmp_path / "system" / ".cili")

    from core.cron import engine as engine_mod

    engine_mod._engine = None
    yield {
        "workspace_uuid": ws_uuid,
        "workspace_dir": str(ws_dir),
        "root": tmp_path,
    }
    if engine_mod._engine is not None:
        engine_mod._engine.stop()
        engine_mod._engine = None
    config_mod.remove_workspace_entry(ws_uuid)


@pytest.fixture(autouse=True)
def isolated_org(tmp_path, monkeypatch):
    """隔离组织托管状态目录：org_dir 重定向到临时目录。

    store.org_dir() 走 core.paths.data_dir()（真实 data/cili/org），
    不隔离的话测试 teardown 的 clear_all() 会删掉真实设备的登录态。
    """
    from core.org import store as org_store_mod

    monkeypatch.setattr(org_store_mod, "org_dir", lambda: tmp_path / "org")


@pytest.fixture(autouse=True)
def isolated_teen(tmp_path):
    """临时 TeenModeManager：状态/审计/用量重定向到临时目录，替换全局单例。

    青少年模式默认读真实 data/cili/teen_mode.json，测试必须隔离（autouse：
    任何用例都不会误碰真实状态）；用后 set_teen_mode(None) 恢复懒加载单例。
    """
    from core.teen.teen_mode import TeenModeManager, set_teen_mode

    manager = TeenModeManager(
        state_path=tmp_path / "teen_mode.json",
        audit_path=tmp_path / "teen" / "audit.jsonl",
        usage_path=tmp_path / "teen" / "usage.json",
    )
    set_teen_mode(manager)
    yield manager
    set_teen_mode(None)


@pytest.fixture
def agent_tool(test_workspace):
    from unittest.mock import MagicMock

    from core.tools.agent import AgentTool

    tool = AgentTool(cwd=test_workspace, workspace_uuid="test-workspace")
    tool.session = MagicMock()
    tool.session.session_id = "root"
    tool.session.master_session_id = ""
    tool.session.session_dir = test_workspace
    tool.session.agent_logs._generate_exec_id.return_value = "exec_123"
    return tool


@pytest.fixture
def teen(isolated_teen):
    """兼容旧名字：与 autouse 的 isolated_teen 同一实例。"""
    return isolated_teen


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    """把全局配置指向临时文件，返回路径（避免读写真实 data/cili/setting.json）。"""
    import core.config as config_mod

    cfg_path = tmp_path / "setting.json"
    monkeypatch.setattr(config_mod, "GLOBAL_CONFIG_PATH", cfg_path)
    return cfg_path
