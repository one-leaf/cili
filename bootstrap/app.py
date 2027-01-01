"""启动编排：环境准备、运行时依赖、核心服务、入口。"""

from __future__ import annotations

import argparse
import json
import logging
import os
import site as _site
import sys

from bootstrap import (
    deps_python,
    launcher_repl,
    logging_setup,
    packages,
    paths,
    settings,
    shell_runtime,
    web_launcher,
    workspace_setup,
)

logger = logging.getLogger(__name__)


def isolate_user_site() -> None:
    """Disable user site-packages to avoid mixing with system Python.

    PYTHONNOUSERSITE 仅在解释器启动时（site 模块）被读取，这里设置已太晚，
    user site 已经进入 sys.path；需在此显式移除，保证第三方包只来自程序自带环境。

    只在 main() 启动时调用：测试会 import main，若在模块导入期移除 user site，
    同进程后续测试的 import（如 rich 依赖的 markdown_it）会因找不到 user-site
    包而失败（全量 pytest 的跨用例污染）。
    """
    os.environ["PYTHONNOUSERSITE"] = "1"
    _user_site = _site.getusersitepackages()
    if _user_site and _user_site in sys.path:
        sys.path.remove(_user_site)


def prepare_environment() -> None:
    """阶段一：编码、日志、目录、配置、会话迁移、安全校验。"""
    # Ensure UTF-8 encoding on Windows
    launcher_repl.configure_stdio_utf8()

    # 配置日志系统
    logging_setup.setup_logging()
    logger.info("日志系统已初始化")

    # 修复上次中断的工作区数据迁移（只做一致性收尾，不重新复制）
    try:
        from core.ws.workspace_relocation import recover_pending_migration

        recover_pending_migration()
    except Exception as e:  # noqa: BLE001
        print(f"[migration] Warning: workspace migration recovery failed: {e}")

    # 旧布局 workspace/ → workspaces/（逐项迁移；幂等）
    try:
        from core.ws.workspace_relocation import migrate_layout_to_workspaces

        layout = migrate_layout_to_workspaces()
        if layout.get("moved"):
            print(f"[migration] Moved workspace entries: {', '.join(layout['moved'])}")
        if layout.get("leftovers"):
            print(f"[migration] workspace/ leftovers: {', '.join(layout['leftovers'])}")
    except Exception as e:  # noqa: BLE001
        print(f"[migration] Warning: workspace layout migration failed: {e}")

    # 迁移旧 data/projects/ 到各工作区 .cili/（如需要），须在创建目录前执行
    workspace_setup.migrate_projects_to_cili()

    # Setup directories and settings
    workspace_setup.setup_directories()
    workspace_setup.migrate_legacy_cili_paths()
    workspace_setup.init_settings()

    # Migrate old session format to new format (optional, skip if missing)
    try:
        from core.migration import migrate_sessions_dir
        from core.ws.workspaces import (
            get_workspace_data_dir,
            load_workspaces_index,
        )
        migrated = 0
        for entry in load_workspaces_index():
            uuid = entry.get("uuid", "")
            migrated += migrate_sessions_dir(get_workspace_data_dir(uuid) / "sessions", workspace_uuid=uuid)
        if migrated > 0:
            print(f"[migration] Migrated {migrated} session(s) to new format")
    except ImportError:
        print("[migration] core/migration.py not found, skipping session migration")

    # Migrate old tools/cron.d data from data/cili/ to workspace-local directories
    try:
        from core.migration import migrate_legacy_data_dir_tools_and_cron
        migrate_legacy_data_dir_tools_and_cron()
    except Exception as e:
        print(f"[migration] Warning: tools/cron.d migration failed: {e}")

    # 接入端多账号迁移（设计 §9）：setting.json 的 qq/wechat 段、两侧 state、
    # 微信凭证与 QQ ws 会话文件。幂等，已迁移的形态直接跳过。
    try:
        from core.migration import migrate_interfaces_to_multi_account
        migrate_interfaces_to_multi_account()
    except Exception as e:
        print(f"[migration] Warning: interface multi-account migration failed: {e}")

    # 合并升级迁移（schema_version.json 幂等）：破坏性契约变更在 core/migrations/steps 登记
    try:
        from core.paths import data_dir, global_config_path, workspaces_json_path
        from core.ws.workspaces import get_workspace_data_dir

        DATA_DIR = data_dir()
        GLOBAL_CONFIG_PATH = global_config_path()
        WORKSPACES_JSON = workspaces_json_path()
        from core.migrations import run_pending
        from core.migrations.steps import (
            migrate_chatgpt_oauth_naming,
            migrate_cli_channel_to_web,
            migrate_legacy_file_urls,
            migrate_mcp_servers_to_workspace,
            migrate_permissions_to_workspaces,
            migrate_placeholder_meta,
            migrate_provider_interface_type,
            migrate_session_meta_completed,
            migrate_session_meta_key,
            migrate_tui_channel,
            migrate_workspace_paths_relative,
        )

        run_pending(
            [
                ("workspace_paths_relative",
                 lambda: migrate_workspace_paths_relative(WORKSPACES_JSON, GLOBAL_CONFIG_PATH)),
                ("provider_protocol_key",
                 lambda: migrate_provider_interface_type(GLOBAL_CONFIG_PATH)),
                ("chatgpt_oauth_naming",
                 lambda: migrate_chatgpt_oauth_naming(GLOBAL_CONFIG_PATH)),
                # 先归一化块级键名，后续步骤只读 meta 键
                ("session_meta_key",
                 lambda: migrate_session_meta_key(WORKSPACES_JSON, get_workspace_data_dir)),
                ("session_placeholder_meta",
                 lambda: migrate_placeholder_meta(WORKSPACES_JSON, get_workspace_data_dir)),
                # 必须在 session_placeholder_meta 之后：先补新键，再把 completed 拆干净
                ("session_meta_completed",
                 lambda: migrate_session_meta_completed(WORKSPACES_JSON, get_workspace_data_dir)),
                ("tui_channel_to_cli",
                 lambda: migrate_tui_channel(WORKSPACES_JSON, get_workspace_data_dir)),
                ("cli_channel_to_web",
                 lambda: migrate_cli_channel_to_web(WORKSPACES_JSON, get_workspace_data_dir)),
                ("legacy_file_urls",
                 lambda: migrate_legacy_file_urls(WORKSPACES_JSON, get_workspace_data_dir)),
                ("mcp_servers_workspace",
                 lambda: migrate_mcp_servers_to_workspace(
                     GLOBAL_CONFIG_PATH, WORKSPACES_JSON, get_workspace_data_dir)),
                ("permissions_workspace_scope",
                 lambda: migrate_permissions_to_workspaces(
                     GLOBAL_CONFIG_PATH, WORKSPACES_JSON, get_workspace_data_dir)),
            ],
            DATA_DIR,
        )
    except Exception as e:
        print(f"[migration] Warning: schema migrations failed: {e}")


def ensure_runtime() -> None:
    """阶段二：Git Bash、deps Python、依赖安装（可能需要重启）、字体与浏览器检测。"""
    # Check Git Bash in deps
    if not shell_runtime.init_git_bash():
        print("[setup] Error: Git Bash not found", file=sys.stderr)
        sys.exit(1)

    # Ensure and expose the portable PowerShell 7 (soft dependency)
    shell_runtime.ensure_pwsh()
    shell_runtime.init_pwsh()

    # Ensure deps Python exists and is healthy
    if not deps_python.ensure_deps_python():
        print("[setup] Error: deps Python setup failed", file=sys.stderr)
        sys.exit(1)

    # 系统解释器直接启动且缺依赖时，先切到 deps Python，避免服务启动到一半崩溃
    launcher_repl.switch_to_deps_python_if_needed()

    # Ensure all required packages are installed
    # 启动异常恢复：新进程读一次深修复标记就清掉，避免后续重启反复全量探测
    force_repair = os.environ.pop(launcher_repl.ENV_FORCE_REPAIR_ENV, "") == "1"
    pip_mirrors = settings.get_pip_mirrors_ordered()
    pkg_success, pkg_installed = packages.install_packages(pip_mirrors, deep=force_repair)
    if not pkg_success:
        print("[setup] Error: failed to install required packages", file=sys.stderr)
        sys.exit(1)

    # If packages were newly installed, need to restart for imports to work
    if pkg_installed:
        launcher_repl.maybe_restart_after_install()

    # 把镜像源落到 deps Python 的 site 级 pip.ini：agent 从 bash 直接跑的
    # pip / python -m pip 与设置页保持一致，不再依赖用户目录里的 pip 配置
    sync_pip_ini()

    # Initialize mplfonts for CJK font support (if not already done)
    deps_python.init_mplfonts()

    # Auto-detect browser if not configured
    auto_detect_browser()


def run_upgrade_apply_mode() -> None:
    """--apply-upgrade-only：在独立短进程中应用升级包后立即退出。

    start.ps1 启动循环在每次拉起服务前调用本模式：升级包在没有业务模块
    import 的干净进程里解压覆盖，服务进程从磁盘全新代码启动，不存在新旧
    代码混跑。依赖缺失（首次启动尚未装包）时导入失败退出非零码，由启动
    循环容忍并继续拉起服务（服务进程内的兜底应用在依赖就绪后生效）。
    """
    # 先切 UTF-8 再配置日志：logging 的 StreamHandler 绑定当前 sys.stderr，
    # 启动脚本按 UTF-8 捕获，编码不一致会让中文日志在控制台变成乱码
    launcher_repl.configure_stdio_utf8()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    from core.platform.updater import apply_pending_upgrade
    result = apply_pending_upgrade()
    if result is not None and result.get("success"):
        print(f"[setup] Upgrade applied: {result.get('message')}")
    elif result is not None:
        print(f"[setup] Upgrade apply failed: {result.get('error')}", file=sys.stderr)


def start_core_services() -> None:
    """启动接口无关的服务（cron / 浏览器 / MCP / AgentMailbox / 自动升级）。

    其他接入端（如将来的 QQ bot 入口）复用本函数，只需替换 web_launcher.start_web_interface。
    """
    # 应用脚本目录下已下载的升级包（服务进程内兜底；start.ps1 启动循环已在
    # 独立进程中先行应用，此处通常无包可应用）。包内版本不低于当前才解压覆盖
    # （版本一致也应用，用于修复文件损坏），然后继续启动。
    # 自动升级 / Web UI / 手动脚本都只负责下载 zip，覆盖统一收敛到启动时这一处。
    # 注意：本进程此前已 import 的模块在应用后仍是旧实现——start.ps1 托管时
    # 以退出码交回启动循环、以全新进程重新加载；直接 python main.py 启动时
    # 无循环接管，只能提示用户手动重启。
    try:
        from core.platform.updater import apply_pending_upgrade
        upgrade_result = apply_pending_upgrade()
    except Exception as e:
        upgrade_result = None
        logger.warning(f"应用升级包失败（按原版本继续启动）: {e}")
    if upgrade_result and upgrade_result.get("restart"):
        from core.platform import restart
        if restart.is_launcher_managed():
            logger.info(
                f"升级包已应用，以退出码 {restart.RESTART_EXIT_CODE} 交回启动循环加载新代码"
            )
            sys.exit(restart.RESTART_EXIT_CODE)
        logger.warning(
            "升级包已应用，但当前为直接启动（python main.py），已加载的模块仍是旧实现，"
            "建议改用 start.cmd 启动或稍后手动重启服务"
        )

    # 幂等：uvicorn lifespan 会再次调用，此时为空操作。
    from core.app_context import app_context
    app_context.startup()

    # 青少年模式：状态由 TeenModeManager 按需读文件（指纹缓存热重载），
    # 这里只做启动审计——检测「由开启变为关闭/文件丢失」的外部干预路径。
    try:
        from core.teen.teen_mode import get_teen_mode
        get_teen_mode().check_startup_state()
    except Exception as e:
        logger.warning(f"Teen mode startup check failed (ignored): {e}")

    # 启动定时自动升级（后台线程：启动后 5 分钟首次检查，之后每天检查一次）
    from core.platform.updater import start_auto_upgrade
    if auto_update_enabled():
        start_auto_upgrade()
        logger.info("自动升级已启动（启动后 5 分钟首次检查，之后每天一次；"
                    "可在 setting.json 设 system.auto_update=false 关闭）")
    else:
        logger.info("自动升级已关闭（system.auto_update=false）")


def start_services(args: argparse.Namespace) -> None:
    """阶段三：核心服务 + Web 接入端。"""
    web_launcher.prepare_web_binding(args)
    start_core_services()
    web_launcher.start_web_interface(args)


def main() -> None:
    isolate_user_site()
    args = web_launcher.parse_args()
    if args.apply_upgrade_only:
        run_upgrade_apply_mode()
        return
    try:
        prepare_environment()
        ensure_runtime()
        start_services(args)
    except packages.EnvironmentBrokenError as exc:
        # 自检确认关键包不可导入、逐包重装无效：交启动器重建或提示人工处理
        launcher_repl.handle_broken_environment(exc)
    except Exception as exc:
        # 启动中途因环境损坏异常（如 ModuleNotFoundError / DLL 加载失败）：
        # 重启一次由新进程做深度自检与修复；非环境异常原样抛出
        if launcher_repl.is_environment_error(exc):
            launcher_repl.recover_environment(exc)
        raise


def sync_pip_ini() -> None:
    """把 setting.json 的 pip_mirror 写到 deps Python 的 site 级 pip.ini。

    配置解析失败时跳过：与 ``_save_pip_mirror`` 同一口径，不拿默认值覆盖
    用户已有的 pip.ini。
    """
    from core.platform.pip_mirror import sync_from_config

    config = settings.load_settings_cached()
    if settings.settings_load_failed:
        print("[setup] Warning: settings failed to load; skip pip mirror write")
        return
    if sync_from_config(config):
        print("[setup] pip mirror written to deps Python pip.ini")


def auto_update_enabled() -> bool:
    """读取 setting.json 的 system.auto_update，未配置时默认开启。"""
    try:
        config = settings.load_settings_cached()
        return bool(config.get("system", {}).get("auto_update", True))
    except Exception:
        return True


def auto_detect_browser() -> None:
    """检查 setting.json 中 browser_path，若为空或路径不存在则自动检测并写回。"""
    if not os.path.exists(paths.SETTING_FILE):
        return

    try:
        with open(paths.SETTING_FILE, "r", encoding="utf-8") as f:
            config = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        print(f"[setup] Warning: failed to read config for browser detection: {e}")
        return

    system = config.get("system", {})
    browser_path = system.get("browser_path", "")

    # 如果已配置且路径存在，跳过检测
    if browser_path and os.path.isfile(browser_path):
        return

    # 自动检测
    from core.config import _detect_browser_path
    detected = _detect_browser_path()
    if detected:
        system["browser_path"] = detected
        config["system"] = system
        try:
            with open(paths.SETTING_FILE, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=2, ensure_ascii=False)
            print(f"[setup] Browser auto-detected: {detected}")
        except OSError as e:
            print(f"[setup] Warning: failed to save browser config: {e}")
    else:
        print("[setup] No browser (Edge/Chrome) found on system")
