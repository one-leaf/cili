#!/usr/bin/env python3
"""Cili Agent - A self-hosted Python coding agent with a web-based UI.

Usage:
    python main.py                     # Start web UI server
    python main.py --port 8080         # Start web UI on custom port

实现按职能拆分在 ``bootstrap/`` 包里（路径常量 / 日志 / 设置 / 工作区初始化 /
托管 Python / 依赖包 / shell 运行时 / 启动器自替换 / Web 启动器 / 编排）。
本文件只保留两件事：解释器路径的引导（必须在任何业务 import 之前完成），
以及把既有入口符号转发出去——``import main`` 与 ``python main.py`` 行为不变。
"""

from __future__ import annotations

import logging
import os
import sys

# Ensure deps Python site-packages is in sys.path (fix for embeddable Python).
# 仅当当前解释器就是 deps Python 时才插入：site-packages 里的二进制扩展
# （.pyd/.so）按 ABI 匹配当前版本，在其它 Python（如系统 Python 跑测试）下
# 插入 deps 的 3.11 专属 site-packages 会污染 sys.path，导致后续
# import（如 pydantic_core 的编译模块）因加载不到 ABI 匹配的扩展而失败。
logger = logging.getLogger(__name__)

_project_root = os.path.dirname(os.path.abspath(__file__))
_deps_python_dir = os.path.join(_project_root, "data", "deps", "python")
_deps_site_packages = os.path.join(_deps_python_dir, "Lib", "site-packages")
_deps_python_exe = os.path.join(_deps_python_dir, "python.exe")
_running_in_deps = (
    os.path.exists(_deps_python_exe)
    and os.path.normcase(os.path.realpath(sys.executable))
    == os.path.normcase(os.path.realpath(_deps_python_exe))
)
if _running_in_deps and _deps_site_packages not in sys.path:
    sys.path.insert(0, _deps_site_packages)
# Also add project root for imports
if _project_root not in sys.path:
    sys.path.insert(0, _project_root)

from bootstrap import app as _app  # noqa: E402
from bootstrap import deps_python as _deps_python  # noqa: E402
from bootstrap import launcher_repl as _launcher_repl  # noqa: E402
from bootstrap import logging_setup as _logging_setup  # noqa: E402
from bootstrap import packages as _packages  # noqa: E402
from bootstrap import paths as _paths  # noqa: E402
from bootstrap import settings as _settings  # noqa: E402
from bootstrap import shell_runtime as _shell_runtime  # noqa: E402
from bootstrap import web_launcher as _web_launcher  # noqa: E402
from bootstrap import workspace_setup as _workspace_setup  # noqa: E402

# 入口
main = _app.main

# ----- 路径常量（tests / 启动脚本从 main 读取）-----
_PROJECT_ROOT = _paths.PROJECT_ROOT
_CILI_DIR = _paths.CILI_DIR
_DEPS_DIR = _paths.DEPS_DIR
_DEPS_GIT_BASH = _shell_runtime.DEPS_GIT_BASH
_DEPS_PWSH_DIR = _shell_runtime.DEPS_PWSH_DIR
_DEPS_PWSH = _shell_runtime.DEPS_PWSH
_PWSH_VERSION = _shell_runtime.PWSH_VERSION
_PWSH_ZIP = _shell_runtime.PWSH_ZIP
_PWSH_GITHUB_URL = _shell_runtime.PWSH_GITHUB_URL
_PWSH_MIRROR_INDEX = _shell_runtime.PWSH_MIRROR_INDEX
_PWSH_FALLBACK_URLS = _shell_runtime.PWSH_FALLBACK_URLS
_PYTHON_EMBED_VERSION = _deps_python.PYTHON_EMBED_VERSION
_PYTHON_EMBED_SIZE = _deps_python.PYTHON_EMBED_SIZE
_PYTHON_EMBED_URLS = _deps_python.PYTHON_EMBED_URLS
_DEPS_PYTHON_DIR = _paths.DEPS_PYTHON_DIR
_DEPS_PYTHON_SCRIPTS = _paths.DEPS_PYTHON_SCRIPTS
_deps_python_exe = _paths.deps_python_exe
_running_in_deps = _paths.running_in_deps
_SETTING_FILE = _paths.SETTING_FILE
_LOG_DIR = _paths.LOG_DIR
_LOG_FILE = _paths.LOG_FILE
_ERROR_LOG_FILE = _paths.ERROR_LOG_FILE
_ACCESS_LOG_FILE = _paths.ACCESS_LOG_FILE
_LOG_MAX_BYTES = _paths.LOG_MAX_BYTES
_LOG_BACKUP_COUNT = _paths.LOG_BACKUP_COUNT
_MAX_SETUP_RESTARTS = _launcher_repl.MAX_SETUP_RESTARTS
_SETUP_RESTART_ENV = _launcher_repl.SETUP_RESTART_ENV
_MAX_ENV_REPAIRS = _launcher_repl.MAX_ENV_REPAIRS
_ENV_REPAIR_ENV = _launcher_repl.ENV_REPAIR_ENV
_ENV_FORCE_REPAIR_ENV = _launcher_repl.ENV_FORCE_REPAIR_ENV
_STARTUP_CRITICAL_DISTS = _packages.STARTUP_CRITICAL_DISTS
_PIP_MIRRORS = _settings.PIP_MIRRORS
_settings_cache = _settings.settings_cache
_settings_load_failed = _settings.settings_load_failed
_DEFAULT_MODEL = _workspace_setup.DEFAULT_MODEL
_IMPORT_PROBE_MARKER = _packages.IMPORT_PROBE_MARKER
_IMPORT_PROBE_SCRIPT = _packages.IMPORT_PROBE_SCRIPT
_EnvironmentBrokenError = _packages.EnvironmentBrokenError

# ----- 函数（同上）-----
_isolate_user_site = _app.isolate_user_site
_prepare_environment = _app.prepare_environment
_ensure_runtime = _app.ensure_runtime
_run_upgrade_apply_mode = _app.run_upgrade_apply_mode
_start_core_services = _app.start_core_services
_sync_pip_ini = _app.sync_pip_ini
_auto_update_enabled = _app.auto_update_enabled
_auto_detect_browser = _app.auto_detect_browser

_setup_logging = _logging_setup.setup_logging

_load_settings_cached = _settings.load_settings_cached
_get_pip_mirrors_ordered = _settings.get_pip_mirrors_ordered
_save_pip_mirror = _settings.save_pip_mirror

_create_example_config = _workspace_setup.create_example_config
_ensure_system_workspace = _workspace_setup.ensure_system_workspace
_migrate_legacy_cili_paths = _workspace_setup.migrate_legacy_cili_paths
_setup_directories = _workspace_setup.setup_directories
_init_settings = _workspace_setup.init_settings
_move_if_exists = _workspace_setup.move_if_exists
_migrate_projects_to_cili = _workspace_setup.migrate_projects_to_cili

_get_deps_python = _paths.get_deps_python
_check_deps_python_healthy = _deps_python.check_deps_python_healthy
_ensure_deps_python = _deps_python.ensure_deps_python
_download_file = _deps_python.download_file
_install_deps_python = _deps_python.install_deps_python
_init_mplfonts = _deps_python.init_mplfonts

_version_tuple = _packages.version_tuple
_check_installed_packages = _packages.check_installed_packages
_load_requirements = _packages.load_requirements
_find_broken_packages = _packages.find_broken_packages
_requirement_dist_names = _packages.requirement_dist_names
_requirement_min_version = _packages.requirement_min_version
_find_broken_imports = _packages.find_broken_imports
_pip_install_one = _packages.pip_install_one
_install_packages = _packages.install_packages

_find_system_git_bash = _shell_runtime.find_system_git_bash
_init_git_bash = _shell_runtime.init_git_bash
_init_pwsh = _shell_runtime.init_pwsh
_ensure_pwsh = _shell_runtime.ensure_pwsh
_resolve_pwsh_download = _shell_runtime.resolve_pwsh_download
_install_pwsh = _shell_runtime.install_pwsh

_configure_stdio_utf8 = _launcher_repl.configure_stdio_utf8
_maybe_restart_after_install = _launcher_repl.maybe_restart_after_install
_switch_to_deps_python_if_needed = _launcher_repl.switch_to_deps_python_if_needed
_is_environment_error = _launcher_repl.is_environment_error
_recover_environment = _launcher_repl.recover_environment
_handle_broken_environment = _launcher_repl.handle_broken_environment

parse_args = _web_launcher.parse_args
_check_web_auth = _web_launcher.check_web_auth
_prepare_web_binding = _web_launcher.prepare_web_binding
_should_open_browser = _web_launcher.should_open_browser
_wait_for_server_ready = _web_launcher.wait_for_server_ready
_open_url_in_browser = _web_launcher.open_url_in_browser
_start_web_interface = _web_launcher.start_web_interface
_start_services = _app.start_services


if __name__ == "__main__":
    main()
