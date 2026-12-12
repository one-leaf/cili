#!/usr/bin/env python3
"""Cili Agent - A self-hosted Python coding agent with a web-based UI.

Usage:
    python main.py                     # Start web UI server
    python main.py --port 8080         # Start web UI on custom port
"""

from __future__ import annotations

import argparse
import copy
import glob
import json
import logging
import os
import re
import shutil
import site as _site
import subprocess
import sys
import threading
import time
import webbrowser
import zipfile
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

logger = logging.getLogger(__name__)

def _isolate_user_site() -> None:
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

# Ensure deps Python site-packages is in sys.path (fix for embeddable Python).
# 仅当当前解释器就是 deps Python 时才插入：site-packages 里的二进制扩展
# （.pyd/.so）按 ABI 匹配当前版本，在其它 Python（如系统 Python 跑测试）下
# 插入 deps 的 3.11 专属 site-packages 会污染 sys.path，导致后续
# import（如 pydantic_core 的编译模块）因加载不到 ABI 匹配的扩展而失败。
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


# Project paths
_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_CILI_DIR = os.path.join(_PROJECT_ROOT, "data", "cili")
_DEPS_DIR = os.path.join(_PROJECT_ROOT, "data", "deps")
_DEPS_GIT_BASH = os.path.join(_DEPS_DIR, "git", "bin", "bash.exe")
_DEPS_PWSH_DIR = os.path.join(_DEPS_DIR, "pwsh")
_DEPS_PWSH = os.path.join(_DEPS_PWSH_DIR, "pwsh.exe")
_PWSH_VERSION = "7.6.11"   # 兜底下载用的 LTS 版本（支持到 2028-11）；镜像索引能解析时以实际版本为准
_PWSH_ZIP = f"PowerShell-{_PWSH_VERSION}-win-x64.zip"
_PWSH_GITHUB_URL = (
    f"https://github.com/PowerShell/PowerShell/releases/download/v{_PWSH_VERSION}/{_PWSH_ZIP}"
)
# github-release 镜像只同步最新版本目录、不留历史版本，钉死版本号会随上游发版 404。
# 启动时先从索引页解析出实际文件名（_resolve_pwsh_download），失败再用钉住版本的代理链兜底。
_PWSH_MIRROR_INDEX = [
    "https://mirrors.tuna.tsinghua.edu.cn/github-release/PowerShell/PowerShell/LatestRelease/",
    "https://mirrors.nju.edu.cn/github-release/PowerShell/PowerShell/LatestRelease/",
    "https://mirrors.bfsu.edu.cn/github-release/PowerShell/PowerShell/LatestRelease/",
]
_PWSH_FALLBACK_URLS = [
    f"https://gh-proxy.com/{_PWSH_GITHUB_URL}",
    f"https://ghfast.top/{_PWSH_GITHUB_URL}",
    f"https://ghproxy.net/{_PWSH_GITHUB_URL}",
    _PWSH_GITHUB_URL,
]
# 固定版本依赖包的字节数：下载后核对，拒收镜像返回的门户/错误 HTML 页或串包
_PYTHON_EMBED_VERSION = "3.11.9"
_PYTHON_EMBED_SIZE = 11_249_023
# 华为云偶发 403（WAF），阿里云 python-release 是同一个 embed 包（sha256 一致）
_PYTHON_EMBED_URLS = [
    f"https://mirrors.huaweicloud.com/python/{_PYTHON_EMBED_VERSION}/python-{_PYTHON_EMBED_VERSION}-embed-amd64.zip",
    f"https://mirrors.aliyun.com/python-release/windows/python-{_PYTHON_EMBED_VERSION}-embed-amd64.zip",
]

# Runtime Python directory (always use data/deps/python, embeddable mode)
_DEPS_PYTHON_DIR = os.path.join(_DEPS_DIR, "python")
_DEPS_PYTHON_SCRIPTS = os.path.join(_DEPS_PYTHON_DIR, "Scripts")


def _get_deps_python() -> str:
    """Get the deps Python executable path."""
    return os.path.join(_DEPS_PYTHON_DIR, "python.exe")

_SETTING_FILE = os.path.join(_CILI_DIR, "setting.json")
_LOG_DIR = os.path.join(_CILI_DIR, "logs")
_LOG_FILE = os.path.join(_LOG_DIR, "cili.log")
_ERROR_LOG_FILE = os.path.join(_LOG_DIR, "error.log")
_ACCESS_LOG_FILE = os.path.join(_LOG_DIR, "access.log")
_LOG_MAX_BYTES = 10 * 1024 * 1024
_LOG_BACKUP_COUNT = 5

# 依赖安装后自动重启上限：防止包持续被判为缺失时无限 execv 重启循环（W16）。
# 重启计数通过环境变量跨 os.execv 传递（execv 保留进程环境）。
_MAX_SETUP_RESTARTS = 3
_SETUP_RESTART_ENV = "CILI_SETUP_RESTART_COUNT"

# 启动异常后的环境修复次数上限：修复后仍因同类异常退出时不再重试，
# 保留原始 traceback 供排查。计数同样通过环境变量跨 os.execv 传递。
_MAX_ENV_REPAIRS = 1
_ENV_REPAIR_ENV = "CILI_ENV_REPAIR_COUNT"
# 由 _recover_environment 传给重启后的新进程：本次启动做深度自检（全量导入
# 探测）并强制重装损坏包。读取后即清除，避免后续重启反复全量探测。
_ENV_FORCE_REPAIR_ENV = "CILI_ENV_FORCE_REPAIR"

# 启动关键路径必须可导入的发行版：这些包损坏会让 main.py 启动到一半
# （import web.web_api / uvicorn）才抛 ModuleNotFoundError。每个启动都查，
# 故只取服务自身上必需的少量包；全量依赖探测只在异常修复时做（较慢）。
_STARTUP_CRITICAL_DISTS = ("fastapi", "uvicorn", "httpx", "pydantic")

# Preset pip mirror sources: {name: url}
_PIP_MIRRORS = {
    "pypi": "",  # Official PyPI (default, no -i flag)
    "huaweicloud": "https://repo.huaweicloud.com/repository/pypi/simple/",
    "aliyun": "https://mirrors.aliyun.com/pypi/simple/",
    "tsinghua": "https://pypi.tuna.tsinghua.edu.cn/simple/",
    "douban": "https://pypi.doubanio.com/simple/",
}

# Default model config values (shared across example, migration, and initial creation)
_DEFAULT_MODEL = {
    "name": "claude-sonnet-4-6",
    "protocol": "anthropic",
    "base_url": "https://api.anthropic.com",
    "max_output_tokens": 32768,
    "max_context_tokens": 200000,
    "multimodal": True,
    "temperature": 0.2,
}



def _setup_logging() -> None:
    """配置日志系统：输出到终端（stdout）+ 轮转文件。

    data/cili/logs/cili.log 为全量日志；error.log 单独收 ERROR 及以上。
    """
    # 创建根日志记录器
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # 清除已有的处理器（避免重复添加）
    root_logger.handlers.clear()

    # 日志格式
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

    # 控制台处理器（输出到 stdout）
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(logging.INFO)
    root_logger.addHandler(console_handler)

    # 文件处理器（10MB 轮转保留 5 份；UTF-8 保证中文可读）
    os.makedirs(_LOG_DIR, exist_ok=True)
    file_handler = RotatingFileHandler(
        _LOG_FILE,
        maxBytes=_LOG_MAX_BYTES,
        backupCount=_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(logging.INFO)
    root_logger.addHandler(file_handler)

    # 错误日志单独落盘（只收 ERROR 及以上）
    error_handler = RotatingFileHandler(
        _ERROR_LOG_FILE,
        maxBytes=_LOG_MAX_BYTES,
        backupCount=_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    error_handler.setFormatter(formatter)
    error_handler.setLevel(logging.ERROR)
    root_logger.addHandler(error_handler)

    # 降低第三方库的日志级别
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _create_example_config() -> None:
    """Create an example config file for reference with explanations."""
    example_file = os.path.join(os.path.dirname(_SETTING_FILE), "setting.example.json")
    if os.path.exists(example_file):
        return

    example_config = {
        "_comment": "Cili Agent 配置示例 - 复制为 setting.json 并修改",
        "providers": {
            "_comment": "接入层：一个凭据（api_key/base_url/协议）管理多个模型；api_key 支持 ${ENV_VAR} 引用环境变量",
            "bg": {
                "protocol": "anthropic",  # anthropic | openai（Chat Completions）| openai-responses
                "api_key": "sk-xxx",
                "auth_type": "auto",  # auto | bearer | x-api-key | none（认证头补充方式）
                "backend": "litellm",  # custom | codex | claude-code | opencode | openrouter | litellm（会话头自动填充）
                "base_url": "http://ai.example.com/llm",
                "headers": {},  # 附加请求头；值支持 {session_id} 占位符
                "models": {
                    "main": {  # 键 = 自由别名（agents 里的引用用它）
                        "name": "ac/qwen3.7-plus",  # 发给 API 的真实模型 ID；省略时用键名
                        "max_output_tokens": 36000,  # 单次响应最大输出 token
                        "max_context_tokens": 256000,  # 上下文工作预算
                        "model_type": "reasoning",  # reasoning（有思考档位）| chat（无思考设置）
                        "input": ["text", "image"],  # 输入模态：text/image/audio/video/pdf，必须含 text
                        "reasoning": "medium",  # 思考档位：off | minimal | low | medium | high | xhigh | max（越界档按模型可用集就近收窄）
                        "thinking_levels": ["off", "low", "medium", "high"],  # 可选：该模型实际支持的档位；省略按协议缺省集，xhigh/max 需显式声明
                        "cache_control": "auto",
                    },
                    "cheap": {
                        "name": "ac/qwen3.7-flash",
                        "max_output_tokens": 8192,
                    },
                },
            },
        },
        "agents": {
            "_comment": "角色 → 模型引用；worker/lite 省略时继承 master",
            "master": {"model": "bg/main"},
            "worker": {"model": "bg/main"},
            "lite": {"model": "bg/cheap"},
        },
        "system": {
            "_comment": "系统参数配置",
            "pip_mirror": "https://repo.huaweicloud.com/repository/pypi/simple/",  # Python 包镜像源，留空使用官方源
            "browser_path": "",  # 浏览器可执行文件路径，留空自动检测（Edge→Chrome）
            "allowed_ips": [],  # IP 白名单，留空仅允许本机访问。示例: ["192.168.1.100", "10.0.0.5"]
            "auto_update": True,  # 启动时自动检查 GitHub 新版本并升级，false 关闭
        }
    }

    try:
        with open(example_file, "w", encoding="utf-8") as f:
            json.dump(example_config, f, indent=2, ensure_ascii=False)
        print(f"[setup] Created example config: {example_file}")
    except Exception as e:
        print(f"[setup] Warning: failed to create example config: {e}")


def _ensure_system_workspace() -> None:
    """确保 workspaces.json 中存在 system 工作区条目，并创建 data/.cili/。

    system 工作区：directory = data/（与其他工作区一致，数据放 {directory}/.cili/）。
    """
    try:
        from core.paths import system_data_dir
        from core.workspaces import find_workspace_entry, upsert_workspace_entry

        if find_workspace_entry("system"):
            return
        system_data = system_data_dir()
        (system_data / "sessions").mkdir(parents=True, exist_ok=True)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        upsert_workspace_entry({
            "uuid": "system",
            "workspace_name": "System",
            "directory": str(Path(_PROJECT_ROOT) / "data"),
            "created_at": now,
            "updated_at": now,
            "system": True,  # Mark as system workspace
        })
        print(f"[setup] System workspace created: {system_data}")
    except Exception as e:
        print(f"[setup] Warning: failed to create system workspace: {e}")


def _migrate_legacy_cili_paths() -> None:
    """修复旧双 cili 路径：data/cili/cili/approval_rules.json → data/cili/approval_rules.json。"""
    legacy_dir = os.path.join(_project_root, "data", "cili", "cili")
    legacy_file = os.path.join(legacy_dir, "approval_rules.json")
    target = os.path.join(_project_root, "data", "cili", "approval_rules.json")
    if not os.path.exists(legacy_file) or os.path.exists(target):
        return
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.replace(legacy_file, target)
    try:
        os.rmdir(legacy_dir)
    except OSError:
        pass
    print("[migration] Moved legacy approval_rules.json out of data/cili/cili/")


def _setup_directories() -> None:
    """Create basic directories and ensure workspace index exists."""
    print("[setup] Creating directories...")
    os.makedirs(_CILI_DIR, exist_ok=True)

    # 工作区索引 + 默认工作区（含旧布局 workspace/ → workspace/default/ 迁移）
    _ensure_system_workspace()
    try:
        from core.workspace_migration import ensure_default_workspace
        ensure_default_workspace()
    except Exception as e:
        print(f"[setup] Warning: failed to ensure default workspace: {e}")

    _create_example_config()


def _init_settings() -> None:
    """Initialize settings file."""
    if os.path.exists(_SETTING_FILE):
        print(f"[setup] Config exists: {_SETTING_FILE}")
        return

    # Check for existing config
    # Check multiple possible locations
    claude_config_paths = [
        os.path.join(os.path.expanduser("~"), ".claude", "settings.json"),
        os.path.join(os.path.expanduser("~"), ".claude.json"),
    ]

    claude_env = {}
    config_found = None

    for path in claude_config_paths:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                # settings.json has env field, .claude.json may have it at root
                if "env" in data:
                    claude_env = data["env"]
                else:
                    claude_env = data
                config_found = path
                break
            except Exception as e:
                print(f"[setup] Warning: failed to read {path}: {e}")
    # Also check environment variables directly
    # Support both ANTHROPIC_AUTH_TOKEN and ANTHROPIC_API_KEY
    api_key = (claude_env.get("ANTHROPIC_AUTH_TOKEN") or
               claude_env.get("ANTHROPIC_API_KEY") or
               os.environ.get("ANTHROPIC_AUTH_TOKEN") or
               os.environ.get("ANTHROPIC_API_KEY") or "")
    base_url = claude_env.get("ANTHROPIC_BASE_URL") or os.environ.get("ANTHROPIC_BASE_URL", "")
    model = claude_env.get("ANTHROPIC_MODEL") or os.environ.get("ANTHROPIC_MODEL", "")

    if config_found:
        print(f"[setup] Found existing config: {config_found}")
        if api_key:
            print("[setup] Migrating account:")
            if base_url:
                print(f"[setup]   - Base URL: {base_url}")
            if model:
                print(f"[setup]   - Model: {model}")
            print("[setup] Copying config to Cili Agent...")

    if api_key:
        settings = {
            "model": {
                **_DEFAULT_MODEL,
                "name": model or _DEFAULT_MODEL["name"],
                "api_key": api_key,
                "base_url": base_url or _DEFAULT_MODEL["base_url"],
            }
        }
        print("[setup] OK: Account migrated")
    else:
        print("[setup] No API key found, creating default config...")
        settings = {
            "model": {**_DEFAULT_MODEL, "api_key": "your-api-key-here"}
        }

    try:
        with open(_SETTING_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
        print(f"[setup] Config saved: {_SETTING_FILE}")
        if not api_key:
            print("[setup] Please edit the config file and add your API Key.")
    except Exception as e:
        print(f"[setup] Warning: failed to create settings: {e}")


def _move_if_exists(src: str | os.PathLike, dst: str | os.PathLike) -> bool:
    """移动文件/目录（若源存在）。返回是否移动成功。

    若目标目录已存在则逐项合并内容（跳过同名条目，避免覆盖新数据），
    防止 shutil.move 在目标存在时把源整体移入目标产生嵌套目录。
    """
    if not os.path.exists(src):
        return False
    try:
        if os.path.exists(dst):
            if os.path.isdir(dst) and os.path.isdir(src):
                # 目标目录已存在：合并内容（跳过同名条目，避免覆盖新数据），最后删除空源目录
                moved = False
                for child in os.listdir(src):
                    s = os.path.join(src, child)
                    d = os.path.join(dst, child)
                    if not os.path.exists(d):
                        shutil.move(s, d)
                        moved = True
                if moved:
                    try:
                        os.rmdir(src)  # 仍有被跳过的同名条目时可能失败，忽略即可
                    except OSError:
                        pass
                return moved
            # 目标已存在（文件或类型不匹配）：跳过，保留现有目标
            return False
        shutil.move(src, dst)
        return True
    except OSError as e:
        print(f"[setup] Warning: failed to move {src} -> {dst}: {e}")
        return False


def _migrate_projects_to_cili() -> None:
    """迁移旧 data/projects/ 到各工作区 {directory}/.cili/（一次性，启动时自动执行）。

    检测 data/projects/ 存在则执行：
    - 每个 uuid 子目录：读 setting.json 获取 directory
      - directory 有效：移动 sessions/ memory/ approvals.json → {directory}/.cili/，
        删除 user-profile.md（已废弃，用户画像由 memory/preference 承载），创建 tmp/
      - directory 无效：移到 data/cili/orphaned/{uuid}/ 保留数据
    - system 工作区：directory = data/，数据放 data/.cili/
    - 汇总写入 data/cili/workspaces.json
    - 重命名 data/projects/ → data/projects.bak/（保留备份，用户确认后手动删除）
    """
    projects_dir = os.path.join(_PROJECT_ROOT, "data", "projects")

    # 更早的遗留：data/agents → data/projects（若两者都无）
    agents_dir = os.path.join(_PROJECT_ROOT, "data", "agents")
    if os.path.isdir(agents_dir) and not os.path.isdir(projects_dir):
        try:
            os.rename(agents_dir, projects_dir)
            print("[setup] Migrated data/agents -> data/projects (legacy)")
        except OSError as e:
            print(f"[setup] Warning: failed to migrate data/agents: {e}")

    if not os.path.isdir(projects_dir):
        return  # 已完成迁移或全新安装

    print("[setup] Detected legacy data/projects/, migrating to workspace .cili/ directories...")

    try:
        from core.paths import system_data_dir
        from core.workspaces import upsert_workspace_entry
    except ImportError:
        print("[setup] Warning: core.config unavailable, skipping migration")
        return

    orphaned_dir = os.path.join(_CILI_DIR, "orphaned")
    system_data = system_data_dir()

    for item in sorted(os.listdir(projects_dir)):
        child = os.path.join(projects_dir, item)
        if not os.path.isdir(child) or item.startswith('.'):
            continue
        uuid = item
        ws_config = {}
        setting_path = os.path.join(child, "setting.json")
        if os.path.isfile(setting_path):
            try:
                with open(setting_path, "r", encoding="utf-8") as f:
                    ws_config = json.load(f)
            except (json.JSONDecodeError, OSError) as e:
                print(f"[setup] Warning: failed to read {setting_path}: {e}")

        directory = ws_config.get("directory", "")
        ws_config["uuid"] = uuid

        # system 工作区：directory = data/，数据放 data/.cili/
        if uuid == "system":
            directory = str(Path(_PROJECT_ROOT) / "data")
            ws_config["directory"] = directory
            target = system_data
        elif directory and os.path.isdir(directory):
            target = Path(directory) / ".cili"
        else:
            # 孤立数据（directory 无效）：保留到 data/cili/orphaned/{uuid}/
            target = Path(orphaned_dir) / uuid
            ws_config["directory"] = ""
            print(f"[setup] Workspace {uuid} has invalid directory {directory!r}, moved to orphaned")

        target.mkdir(parents=True, exist_ok=True)
        _move_if_exists(os.path.join(child, "sessions"), target / "sessions")
        _move_if_exists(os.path.join(child, "memory"), target / "memory")
        _move_if_exists(os.path.join(child, "approvals.json"), target / "approvals.json")
        # user-profile.md 已废弃，不迁移
        (target / "tmp").mkdir(exist_ok=True)
        upsert_workspace_entry(ws_config)
        print(f"[setup] Migrated workspace {uuid} -> {target}")

    # 重命名旧目录为备份（非直接删除）
    backup = os.path.join(_PROJECT_ROOT, "data", "projects.bak")
    try:
        os.rename(projects_dir, backup)
        print("[setup] Legacy data/projects/ renamed to data/projects.bak/ (remove manually after verification)")
    except OSError as e:
        print(f"[setup] Warning: failed to rename data/projects/ to data/projects.bak/: {e}")


def _check_deps_python_healthy() -> bool:
    """Check if existing deps Python is functional (pip works)."""
    python_exe = _get_deps_python()
    if not os.path.exists(python_exe):
        return False
    pip_exe = os.path.join(_DEPS_PYTHON_SCRIPTS, "pip.exe")
    if not os.path.exists(pip_exe):
        return False
    try:
        result = subprocess.run(
            [pip_exe, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.returncode == 0
    except Exception:
        return False


def _ensure_deps_python() -> bool:
    """Ensure deps Python exists and is functional."""
    if os.path.exists(_DEPS_PYTHON_DIR):
        if _check_deps_python_healthy():
            print(f"[setup] Using existing deps Python: {_DEPS_PYTHON_DIR}")
            return True
        # Broken installation, recreate
        print(f"[setup] Deps Python is broken, recreating: {_DEPS_PYTHON_DIR}")
        shutil.rmtree(_DEPS_PYTHON_DIR, ignore_errors=True)

    return _install_deps_python()


def _download_file(url: str, dest: str, timeout: int = 300) -> bool:
    """下载文件到 dest，成功返回 True。

    优先用 stdlib urllib 直下：不依赖第三方包，也不像 certutil 那样容易被
    安全软件当作 LOLBIN 行为拦截。urllib 走 Python 自己的证书链与代理环境变量；
    失败（如企业代理换发证书）时回退 certutil（WinHTTP，走系统证书与代理）。
    """
    import urllib.request

    partial = dest + ".part"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            with open(partial, "wb") as f:
                shutil.copyfileobj(resp, f, 1024 * 256)
        if os.path.getsize(partial) > 0:
            os.replace(partial, dest)
            return True
        print(f"[setup] Download failed (empty file): {url}")
    except Exception as e:
        print(f"[setup] Download error (urllib): {url}: {e}")
    finally:
        if os.path.exists(partial):
            try:
                os.remove(partial)
            except OSError:
                pass

    try:
        result = subprocess.run(
            ["certutil", "-urlcache", "-split", "-f", url, dest],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if (result.returncode == 0 and os.path.exists(dest)
                and os.path.getsize(dest) > 0):
            return True
        print(f"[setup] Download failed (certutil): {url}: {result.stderr.strip()[:200]}")
    except Exception as e:
        print(f"[setup] Download error (certutil): {url}: {e}")

    if os.path.exists(dest):
        try:
            os.remove(dest)
        except OSError:
            pass
    return False


def _install_deps_python() -> bool:
    """Download and configure embeddable Python to data/deps/python."""
    # Embeddable Python has python.exe at root
    embed_python = os.path.join(_DEPS_PYTHON_DIR, "python.exe")

    print("[setup] Downloading embeddable Python 3.11.9...")

    # Clean up existing directory
    if os.path.exists(_DEPS_PYTHON_DIR):
        shutil.rmtree(_DEPS_PYTHON_DIR, ignore_errors=True)
    os.makedirs(_DEPS_PYTHON_DIR, exist_ok=True)

    # Download embeddable Python（多镜像，华为云偶发 403 时换阿里云）
    zip_path = os.path.join(_DEPS_DIR, "python-embed.zip")
    downloaded = False
    try:
        for url in _PYTHON_EMBED_URLS:
            if _download_file(url, zip_path, timeout=300):
                if os.path.getsize(zip_path) == _PYTHON_EMBED_SIZE:
                    downloaded = True
                    break
                print(f"[setup] Error: embeddable Python zip size mismatch: {url}")
            if os.path.exists(zip_path):
                os.remove(zip_path)
    except Exception as e:
        print(f"[setup] Error: download failed: {e}")
    if not downloaded:
        print("[setup] Error: download failed")
        return False

    # Extract
    print("[setup] Extracting Python...")
    try:
        with zipfile.ZipFile(zip_path, 'r') as zf:
            zf.extractall(_DEPS_PYTHON_DIR)
    except Exception as e:
        print(f"[setup] Error: extraction failed: {e}")
        return False
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)

    # Configure _pth file
    pth_files = [f for f in os.listdir(_DEPS_PYTHON_DIR) if f.endswith("._pth")]
    if not pth_files:
        print("[setup] Error: _pth file not found")
        return False

    pth_path = os.path.join(_DEPS_PYTHON_DIR, pth_files[0])
    print(f"[setup] Configuring _pth file: {pth_path}")

    try:
        with open(pth_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()

        new_lines = []
        has_lib_site = False
        for line in lines:
            line = line.strip()
            if line == '#import site':
                new_lines.append('import site\n')
            elif line == 'Lib\\site-packages':
                new_lines.append(line + '\n')
                has_lib_site = True
            else:
                new_lines.append(line + '\n')

        if not has_lib_site:
            new_lines.append('Lib\\site-packages\n')

        # Add project root for imports
        new_lines.append(_PROJECT_ROOT + '\n')

        with open(pth_path, 'w', encoding='utf-8') as f:
            f.writelines(new_lines)
    except Exception as e:
        print(f"[setup] Error: _pth configuration failed: {e}")
        return False

    # Install pip
    print("[setup] Installing pip...")
    get_pip_path = os.path.join(_DEPS_PYTHON_DIR, "get-pip.py")
    try:
        # 使用阿里云镜像下载 get-pip.py
        if not _download_file("https://mirrors.aliyun.com/pypi/get-pip.py",
                              get_pip_path, timeout=120):
            print("[setup] Error: pip download failed")
            return False

        # 使用华为云源安装 pip
        result = subprocess.run(
            [embed_python, get_pip_path, "-i", "https://repo.huaweicloud.com/repository/pypi/simple/", "--no-warn-script-location"],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            print(f"[setup] Error: pip installation failed: {result.stderr.strip()[:200]}")
            return False
    except Exception as e:
        print(f"[setup] Error: pip installation failed: {e}")
        return False
    finally:
        if os.path.exists(get_pip_path):
            os.remove(get_pip_path)

    print("[setup] Embeddable Python configured successfully.")
    return True


def _version_tuple(version: str) -> tuple[int, ...]:
    """轻量版本号解析，仅用于最低版本比较（如 1.62.0）。"""
    parts: list[int] = []
    for part in re.split(r"[.\-+]", version or ""):
        if not part.isdigit():
            break
        parts.append(int(part))
    return tuple(parts)


def _check_installed_packages() -> dict[str, str]:
    """Check which packages are installed in deps Python and return {name: version}."""
    try:
        # Use deps Python to check installed packages
        python_exe = _get_deps_python()
        # Pass environment with PYTHONNOUSERSITE to isolate from system Python
        env = os.environ.copy()
        env["PYTHONNOUSERSITE"] = "1"
        result = subprocess.run(
            [python_exe, "-c", """
import importlib.metadata
for dist in importlib.metadata.distributions():
    print(f"{dist.metadata['Name']}=={dist.version}")
"""],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        if result.returncode != 0:
            return {}
        packages = {}
        for line in result.stdout.strip().split('\n'):
            if '==' in line:
                name, version = line.split('==', 1)
                packages[name.lower()] = version
        return packages
    except Exception:
        return {}




def _init_mplfonts() -> None:
    """Initialize matplotlib CJK font support.

    Steps:
    1. Write rc file (HarmonyOS Sans SC if available, otherwise Microsoft YaHei)
    2. Bundle HarmonyOS Sans SC fonts into matplotlib's font dir (子进程可见)
    3. Clear font cache so matplotlib picks up new fonts
    """
    try:
        import matplotlib
    except ImportError as e:
        # 字体初始化是可选能力：matplotlib 或其传递依赖缺失时不应阻塞服务启动
        print(f"[setup] Warning: matplotlib unavailable ({e}); skipping CJK font init")
        return
    mpl_config_dir = os.path.join(_DEPS_PYTHON_DIR, "matplotlib")
    rc_file = os.path.join(mpl_config_dir, "matplotlibrc")

    # 检查鸿蒙黑体 SC 是否可用（start.ps1 解压到 data/deps/fonts/HarmonyOS Sans/HarmonyOS_Sans_SC/）
    fonts_dir = os.path.join(_DEPS_DIR, "fonts")
    harmony_sc_dir = os.path.join(fonts_dir, "HarmonyOS Sans", "HarmonyOS_Sans_SC")
    use_harmony = os.path.isdir(harmony_sc_dir) and any(
        f.endswith(".ttf") for f in os.listdir(harmony_sc_dir)
    )

    # 检查 rc 文件是否完整
    rc_complete = False
    if os.path.exists(rc_file):
        try:
            with open(rc_file, "r", encoding="utf-8") as f:
                content = f.read()
            if use_harmony and "HarmonyOS Sans SC" in content and "font.monospace" in content:
                rc_complete = True
            elif not use_harmony and "Microsoft YaHei" in content and "HarmonyOS" not in content:
                rc_complete = True
        except Exception:
            pass

    # Step 1: Write rc file if needed
    if not rc_complete:
        try:
            os.makedirs(mpl_config_dir, exist_ok=True)
            if use_harmony:
                content = (
                    "# Cili Agent - CJK font config (HarmonyOS Sans SC first)\n"
                    "font.family: sans-serif\n"
                    "font.sans-serif: HarmonyOS Sans SC, Microsoft YaHei, SimHei, SimSun, Segoe UI Symbol, sans-serif\n"
                    "font.monospace: Consolas, Cascadia Mono, Courier New, NSimSun, Microsoft YaHei, DejaVu Sans Mono, monospace\n"
                    "axes.unicode_minus: False\n"
                )
            else:
                content = (
                    "# Cili Agent - CJK font config (Microsoft YaHei first)\n"
                    "font.family: sans-serif\n"
                    "font.sans-serif: Microsoft YaHei, SimHei, SimSun, Segoe UI Symbol, sans-serif\n"
                    "font.monospace: Consolas, Cascadia Mono, Courier New, NSimSun, Microsoft YaHei, DejaVu Sans Mono, monospace\n"
                    "axes.unicode_minus: False\n"
                )
            with open(rc_file, "w", encoding="utf-8") as f:
                f.write(content)
            print(f"[setup] matplotlibrc written (HarmonyOS Sans SC: {use_harmony})")
        except Exception as e:
            print(f"[setup] Failed to write matplotlibrc: {e}")
            return

    # Step 2: 把鸿蒙 SC 字体复制到 matplotlib 内置字体目录（子进程可发现）
    if use_harmony:
        try:
            mpl_ttf_dir = os.path.join(
                os.path.dirname(matplotlib.__file__), "mpl-data", "fonts", "ttf")
            if os.path.isdir(mpl_ttf_dir):
                copied = 0
                for fname in os.listdir(harmony_sc_dir):
                    if fname.endswith(".ttf"):
                        src = os.path.join(harmony_sc_dir, fname)
                        dst = os.path.join(mpl_ttf_dir, fname)
                        if (not os.path.exists(dst)
                                or os.path.getsize(dst) != os.path.getsize(src)):
                            shutil.copy2(src, dst)
                            copied += 1
                if copied:
                    print(f"[setup] HarmonyOS Sans SC fonts copied ({copied} files)")
                else:
                    print("[setup] HarmonyOS Sans SC fonts already bundled")
        except Exception as e:
            print(f"[setup] Failed to bundle HarmonyOS Sans SC fonts: {e}")

    # Step 3: Clear font cache so matplotlib picks up new/updated fonts on next use
    for cache_file in glob.glob(os.path.join(mpl_config_dir, "fontlist-*.json")):
        try:
            os.remove(cache_file)
            print("[setup] Cleared stale font cache")
        except Exception:
            pass

    print("[setup] matplotlib CJK fonts initialized successfully")


def _load_requirements() -> list[str]:
    """Load dependency list from requirements.txt.

    Returns list of package specs (e.g. ["httpx", "uvicorn[standard]", ...]).
    Skips comments and blank lines.
    """
    req_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "requirements.txt")
    if not os.path.exists(req_path):
        print(f"[setup] Error: requirements.txt not found at {req_path}", file=sys.stderr)
        return []
    packages = []
    with open(req_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            packages.append(line)
    return packages


def _find_broken_packages(pip_exe: str) -> list[str]:
    """用 ``pip check`` 找出**装了但装坏了**的包（缺传递依赖 / 版本冲突）。

    为什么需要这一步：``_check_installed_packages`` 只按**发行名**判断在不在，
    看不见「包在、但它要求的依赖不在」。典型症状是 ``import fastapi`` 直接抛
    ``ModuleNotFoundError: No module named 'annotated_doc'``（fastapi 0.14x 要求
    annotated-doc），而名字检查认为一切正常，于是永远不会自愈。

    返回有问题的包名列表（取 ``pip check`` 输出里被指向的那个包）。
    """
    try:
        env = os.environ.copy()
        env["PYTHONNOUSERSITE"] = "1"
        result = subprocess.run(
            [pip_exe, "check"],
            capture_output=True, text=True, timeout=120, env=env,
        )
    except Exception as e:
        print(f"[setup] pip check 失败（跳过一致性检查）: {e}")
        return []

    if result.returncode == 0:
        return []

    broken: list[str] = []
    for line in (result.stdout or "").splitlines():
        # 形如：
        #   fastapi 0.141.1 requires annotated-doc, which is not installed.
        #   pkg 1.0 has requirement x>=2, but you have x 1.0.
        m = re.match(r"^(\S+)\s+\S+\s+(?:requires|has requirement)\b", line.strip())
        if not m:
            continue
        name = m.group(1)
        if name and name not in broken:
            broken.append(name)
    return broken


_IMPORT_PROBE_MARKER = "CILI_IMPORT_PROBE "
# 在 deps Python 子进程里真实 import 各发行版的顶层模块。顶层模块名通过
# importlib.metadata 的顶层模块→发行版映射取得；映射不到时退回规范化发行名。
_IMPORT_PROBE_SCRIPT = """
import importlib
import importlib.metadata as md
import json

required = __REQUIRED__


def _norm(name):
    return name.lower().replace("-", "_").replace(".", "_")


module_owners = {}
by_dist = {}
try:
    for module, dists in md.packages_distributions().items():
        for dist in dists:
            module_owners.setdefault(module, []).append(dist)
            by_dist.setdefault(_norm(dist), []).append(module)
except Exception:
    module_owners = {}
    by_dist = {}

failures = []
for dist in required:
    modules = sorted(set(by_dist.get(_norm(dist), []))) or [dist.replace("-", "_")]
    for module in modules:
        try:
            importlib.import_module(module)
        except ModuleNotFoundError as exc:
            missing = exc.name or ""
            failures.append({
                "dist": dist,
                "module": module,
                "error": f"{type(exc).__name__}: {exc}",
                "missing_dist": (module_owners.get(missing) or [""])[0],
            })
        except Exception as exc:
            failures.append({
                "dist": dist,
                "module": module,
                "error": f"{type(exc).__name__}: {exc}",
            })
print(__MARKER__ + json.dumps(failures))
"""


def _requirement_dist_names(required: list[str]) -> list[str]:
    """requirements 行 → 发行版名（去掉 extras、版本约束与环境标记）。"""
    names = []
    for spec in required:
        name = re.split(r"[\[=<>!~;\s]", spec, maxsplit=1)[0].strip()
        if name:
            names.append(name)
    return names


def _requirement_min_version(requirement: str) -> tuple[int, ...] | None:
    """requirements 行 → 最低可接受版本（>= / == / ~= / >），无约束返回 None。

    仅用于判断「已装版本是否太旧需要升级」；``==`` 视为不低于该版本，
    已装更高时不降级。
    """
    match = re.search(r"(>=|==|~=|>)\s*([0-9][^,;\s]*)", requirement)
    if not match:
        return None
    return _version_tuple(match.group(2)) or None


def _find_broken_imports(dist_names: list[str]) -> list[dict]:
    """导入探测：找出 dist-info 完好、但模块文件损坏/丢失的包。

    ``_check_installed_packages`` 只看发行名，``_find_broken_packages`` 只看
    元数据。包目录被删或二进制扩展损坏时两者都认为正常，直到 import 时才抛
    ``ModuleNotFoundError`` / ``ImportError``——服务启动到一半直接异常退出。
    这里在 deps Python 子进程里真实 import，把这类「装了但导入不了」查出来。

    返回失败项列表（dist/module/error，ModuleNotFoundError 另带 missing_dist）；
    探测进程自身失败时返回空列表，不阻断启动。
    """
    names = [n for n in dist_names if n]
    if not names:
        return []
    script = (
        _IMPORT_PROBE_SCRIPT
        .replace("__REQUIRED__", json.dumps(names))
        .replace("__MARKER__", json.dumps(_IMPORT_PROBE_MARKER))
    )
    env = os.environ.copy()
    env["PYTHONNOUSERSITE"] = "1"
    # matplotlib 导入会写配置目录；固定到 deps 下，别碰用户目录
    env.setdefault("MPLCONFIGDIR", os.path.join(_DEPS_PYTHON_DIR, "matplotlib"))
    try:
        result = subprocess.run(
            [_get_deps_python(), "-c", script],
            capture_output=True, text=True, timeout=180, env=env,
        )
    except Exception as e:
        print(f"[setup] Import probe failed (skipped): {e}")
        return []
    if result.returncode != 0:
        stderr_lines = (result.stderr or "").strip().splitlines()
        detail = stderr_lines[-1] if stderr_lines else f"exit {result.returncode}"
        print(f"[setup] Import probe crashed (skipped): {detail[:200]}")
        return []
    for line in (result.stdout or "").splitlines():
        if line.startswith(_IMPORT_PROBE_MARKER):
            try:
                data = json.loads(line[len(_IMPORT_PROBE_MARKER):])
            except json.JSONDecodeError as e:
                print(f"[setup] Import probe result unreadable (skipped): {e}")
                return []
            return [item for item in data if isinstance(item, dict)]
    print("[setup] Import probe returned no result (skipped)")
    return []


def _pip_install_one(
    pip_exe: str, pkg: str, pip_mirrors: list[str], start_idx: int,
    extra_args: tuple[str, ...] = (),
) -> tuple[bool, int]:
    """装一个包，按 mirror 顺序失败转移。返回 (是否成功, 最终用的 mirror 下标)。"""
    idx = start_idx
    while idx < len(pip_mirrors):
        mirror = pip_mirrors[idx]
        mirror_name = mirror or "PyPI official"
        print(f"[setup] Installing {pkg} from {mirror_name}...")
        cmd = [pip_exe, "install", "--disable-pip-version-check"]
        if mirror:
            cmd += ["-i", mirror]
        cmd += list(extra_args)
        cmd.append(pkg)
        try:
            # Pass environment with PYTHONNOUSERSITE to isolate from system Python
            env = os.environ.copy()
            env["PYTHONNOUSERSITE"] = "1"
            result = subprocess.run(cmd, timeout=300, env=env)
            if result.returncode == 0:
                return True, idx
            print(f"[setup] Failed with {mirror_name}")
        except Exception as e:
            print(f"[setup] Failed with {mirror_name}: {e}")

        idx += 1
        if idx < len(pip_mirrors):
            print("[setup] Trying next mirror...")
    return False, idx


class _EnvironmentBrokenError(RuntimeError):
    """managed Python 环境损坏到自动修复无效。

    携带仍无法导入的包清单；由 ``main()`` 决定交给启动器重建还是提示人工处理。
    """

    def __init__(self, failures: list[dict]):
        super().__init__("managed Python environment is broken")
        self.failures = failures


def _install_packages(
    pip_mirrors: list[str] | None = None, deep: bool = False
) -> tuple[bool, bool]:
    """Install only missing dependencies in the venv, with mirror failover.

    Args:
        deep: 启动异常后的修复模式。为 True 时对所有 requirements 发行版做
            导入探测（较慢，约数秒），否则只探测启动关键路径上的少量包。

    Raises:
        _EnvironmentBrokenError: 启动关键包逐包强制重装后仍无法导入。

    Returns:
        (success, installed_new): whether installation succeeded, and whether new packages were installed
    """
    if pip_mirrors is None:
        pip_mirrors = [""]

    # Load dependencies from requirements.txt
    required = _load_requirements()
    if not required:
        print("[setup] Error: no dependencies loaded from requirements.txt", file=sys.stderr)
        return False, False

    pip_exe = os.path.join(_DEPS_PYTHON_SCRIPTS, "pip.exe")
    installed = _check_installed_packages()

    # Find missing or too-old packages
    missing = []
    outdated: set[str] = set()
    for pkg in required:
        # 去掉 extras 与版本/环境标记（playwright>=1.62.0 → playwright）
        names = _requirement_dist_names([pkg])
        base_name = names[0] if names else pkg
        # Normalize: PEP 503 says - and _ are equivalent
        normalized = base_name.lower().replace('-', '_')

        # Check if any installed package matches (normalized comparison)
        installed_version = ""
        for installed_name, version in installed.items():
            inst_normalized = installed_name.lower().replace('-', '_')
            if inst_normalized == normalized:
                installed_version = version
                break

        if not installed_version:
            missing.append(pkg)
            continue

        # 名字在 ≠ 版本够：requirements 声明了版本下限/精确版本时，旧版也升级
        min_version = _requirement_min_version(pkg)
        if min_version and _version_tuple(installed_version) < min_version:
            print(
                f"[setup] {base_name} {installed_version} is older than "
                f"required ({pkg}); upgrading"
            )
            missing.append(pkg)
            outdated.add(pkg)

    if not missing:
        # 名字齐全 ≠ 装得好，两道检查：
        # 1) pip check：依赖元数据不一致（缺传递依赖 / 版本冲突）
        # 2) 导入探测：元数据完好但模块文件损坏/被删（pip check 看不出来）
        current_mirror_idx = 0
        repaired = False

        broken = _find_broken_packages(pip_exe)
        if broken:
            print(f"[setup] Detected {len(broken)} package(s) with broken dependencies: {', '.join(broken)}")
            print("[setup] Repairing (reinstall with dependencies)...")
            for name in broken:
                ok, current_mirror_idx = _pip_install_one(
                    pip_exe, name, pip_mirrors, current_mirror_idx
                )
                if not ok:
                    print(f"[setup] Error: all mirrors failed for {name}")
                    return False, False
            repaired = True

        probe_dists = _requirement_dist_names(required) if deep else list(_STARTUP_CRITICAL_DISTS)
        broken_imports = _find_broken_imports(probe_dists)
        remaining_imports: list[dict] = []
        if broken_imports:
            # 重装失败项自身；ModuleNotFoundError 还要修提供该缺失模块的发行版
            # （如 pydantic 导入时发现 pydantic_core 的扩展损坏）
            names: list[str] = []
            for item in broken_imports:
                for candidate in (item.get("dist"), item.get("missing_dist")):
                    if candidate and candidate not in names:
                        names.append(str(candidate))
            detail = "; ".join(
                f"{item.get('module')} ({item.get('dist')}: {item.get('error')})"
                for item in broken_imports
            )
            print(f"[setup] Detected {len(names)} package(s) with broken imports: {', '.join(names)}")
            print(f"[setup] Details: {detail}")
            print("[setup] Repairing (force reinstall)...")
            for name in names:
                ok, current_mirror_idx = _pip_install_one(
                    pip_exe, name, pip_mirrors, current_mirror_idx,
                    # --no-cache-dir：pip 缓存里的 wheel 本身损坏时，普通重装只会
                    # 原样再解压一份坏文件
                    extra_args=("--force-reinstall", "--no-deps", "--no-cache-dir"),
                )
                if not ok:
                    print(f"[setup] Error: all mirrors failed for {name}")
                    return False, False
            repaired = True
            remaining_imports = _find_broken_imports(probe_dists)

        if remaining_imports:
            # 逐包重装仍导入失败：启动关键包坏掉意味着服务无法启动，报环境损坏
            # 交由启动器重建；仅可选包失败则告警继续（可能是该环境下的正常限制）。
            critical = {d.lower().replace("-", "_") for d in _STARTUP_CRITICAL_DISTS}
            failing = {
                str(item.get("dist") or "").lower().replace("-", "_")
                for item in remaining_imports
            }
            detail = "; ".join(
                f"{item.get('module')} ({item.get('dist')}: {item.get('error')})"
                for item in remaining_imports
            )
            if failing & critical:
                if not _running_in_deps:
                    # 服务实际跑在当前解释器上（缺关键包时已在 _ensure_runtime
                    # 切到 deps Python）：managed 工具环境损坏只影响 python
                    # 工具，不应阻断服务启动
                    print(f"[setup] Warning: managed Python env is broken; "
                          f"the python tool may fail: {detail}")
                    return True, False
                # 运行在 deps Python 上：环境无法自愈，交启动器重建
                raise _EnvironmentBrokenError(remaining_imports)
            # 仅可选包仍失败：告警但不阻断启动，也不重启（避免修复循环）
            print(f"[setup] Warning: imports still failing after reinstall: {detail}")
            return True, False

        if not missing:
            if not repaired:
                print("[setup] All packages OK.")
                return True, False
            _save_pip_mirror(pip_mirrors[min(current_mirror_idx, len(pip_mirrors) - 1)])
            print("[setup] Broken packages repaired.")
            return True, True  # 装过东西 → 让调用方重启进程，确保干净解释器

    print(f"[setup] Missing {len(missing)} package(s): {', '.join(missing)}")
    print("[setup] Installing...")

    current_mirror_idx = 0
    installed_any = False
    for pkg in missing:
        ok, final_idx = _pip_install_one(
            pip_exe, pkg, pip_mirrors, current_mirror_idx
        )
        if not ok:
            # final_idx 已走到镜像列表末尾，不能沿用给下一个包——否则后续包
            # 会从「末尾」开始、一个镜像都不尝试。只在成功时更新工作镜像。
            if pkg in outdated:
                print(
                    f"[setup] Warning: failed to upgrade {pkg}; "
                    f"continuing with the installed version"
                )
                continue
            print(f"[setup] Error: all mirrors failed for {pkg}")
            return False, False
        installed_any = True
        current_mirror_idx = final_idx

    if not installed_any:
        print("[setup] Package upgrades failed; keeping current versions.")
        return True, False
    # Save the working mirror to config
    _save_pip_mirror(pip_mirrors[min(current_mirror_idx, len(pip_mirrors) - 1)])
    print("[setup] All packages installed.")
    return True, True  # 安装了新包


# Cached settings dict (read once during startup)
_settings_cache: dict | None = None
_settings_load_failed = False


def _load_settings_cached() -> dict:
    """Load setting.json once and cache for subsequent calls."""
    global _settings_cache, _settings_load_failed
    if _settings_cache is not None:
        return _settings_cache
    try:
        if os.path.exists(_SETTING_FILE):
            with open(_SETTING_FILE, "r", encoding="utf-8") as f:
                _settings_cache = json.load(f)
                return _settings_cache
    except Exception as e:
        # 解析失败时缓存空 dict 供本次启动继续运行，但禁止任何回写覆盖用户配置
        _settings_load_failed = True
        print(f"[setup] Warning: failed to parse settings ({e}); write-back disabled")
    _settings_cache = {}
    return _settings_cache


def _get_pip_mirrors_ordered() -> list[str]:
    """Get ordered list of pip mirrors: configured one first, then presets for failover."""
    system_cfg = _load_settings_cached().get("system", {})
    configured = system_cfg.get("pip_mirror", None)
    # All preset mirrors (excluding empty 'pypi' which is official source)
    presets = [v for _, v in _PIP_MIRRORS.items() if v]
    if configured is not None and configured != "":
        # User configured a specific URL: use it first, others as fallback
        if configured in presets:
            # Move configured to front, keep order of others
            result = [configured] + [m for m in presets if m != configured]
        else:
            # Custom URL: use it first
            result = [configured] + presets
        return result
    elif configured == "":
        # User explicitly chose official PyPI
        return [""] + presets
    else:
        # No config: start from first preset (huaweicloud)
        return presets


def _save_pip_mirror(mirror: str) -> None:
    """Save the working pip mirror to config."""
    global _settings_cache
    if _settings_load_failed:
        print("[setup] Warning: settings failed to load earlier; skip pip mirror write to avoid overwriting user config")
        return
    try:
        config = _load_settings_cached()
        if "system" not in config:
            config["system"] = {}
        config["system"]["pip_mirror"] = mirror
        with open(_SETTING_FILE, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2, ensure_ascii=False)
        # 写盘成功后使缓存失效，避免同进程后续读取旧值（M2）
        _settings_cache = None
        print(f"[setup] Saved working pip mirror: {mirror or 'PyPI official'}")
    except Exception as e:
        print(f"[setup] Warning: failed to save pip mirror: {e}")


def _find_system_git_bash() -> str | None:
    """在系统中探测 Git Bash 的 bash.exe（避免误用 WSL 的 bash.exe）。

    探测顺序：PATH 上的 git 反推 → 常见安装目录（Program Files / LocalAppData）。
    """
    candidates: list[str] = []

    # 1) 从 PATH 上的 git 反推 bash.exe（如 C:\Program Files\Git\cmd\git.exe -> ...\Git\bin\bash.exe）
    git_path = shutil.which("git")
    if git_path:
        git_dir = os.path.dirname(os.path.dirname(git_path))
        candidates.append(os.path.join(git_dir, "bin", "bash.exe"))
        candidates.append(os.path.join(git_dir, "usr", "bin", "bash.exe"))

    # 2) 常见安装目录
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local_appdata = os.environ.get("LOCALAPPDATA", "")
    for root in (program_files, program_files_x86):
        candidates.append(os.path.join(root, "Git", "bin", "bash.exe"))
    if local_appdata:
        candidates.append(os.path.join(local_appdata, "Programs", "Git", "bin", "bash.exe"))

    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def _init_git_bash() -> bool:
    """Check Git Bash availability: deps dir first, then system Git Bash fallback.

    Returns True if bash found, False otherwise (triggers exit).
    """
    # Check deps directory
    if os.path.isfile(_DEPS_GIT_BASH):
        os.environ["GIT_BASH_PATH"] = _DEPS_GIT_BASH
        print(f"[setup] Git Bash from deps: {_DEPS_GIT_BASH}")
        return True

    # 系统 Git Bash fallback（start.ps1 注入的 deps 不存在时，直接 `python main.py` 也能用）
    system_bash = _find_system_git_bash()
    if system_bash:
        os.environ["GIT_BASH_PATH"] = system_bash
        print(f"[setup] Git Bash from system: {system_bash}")
        return True

    # Not found - fatal error (should have been downloaded by start.ps1)
    print("[setup] FATAL: Git Bash not found (deps or system)!")
    print("[setup] Please use start.cmd to start Cili Agent, which will auto-download Git Bash.")
    return False


def _init_pwsh() -> None:
    """优先使用 start.ps1 部署的便携版 PowerShell 7。

    _find_pwsh() 自身也会检查 deps 目录；这里提前设置环境变量，让子进程
    与启动日志都明确当前运行时。便携版缺失时不阻断启动，回退系统 PowerShell。
    """
    if os.path.isfile(_DEPS_PWSH):
        os.environ["PWSH_PATH"] = _DEPS_PWSH
        print(f"[setup] PowerShell 7 from deps: {_DEPS_PWSH}")
        return
    print("[setup] Warning: portable PowerShell 7 not found; "
          "the pwsh tool will fall back to system PowerShell.")


def _version_tuple(text: str) -> tuple[int, ...]:
    """把 "7.7.1" 解析成可比较的元组；非法返回空元组（视为过低）。"""
    try:
        return tuple(int(p) for p in text.strip().split("."))
    except ValueError:
        return ()


def _ensure_pwsh() -> bool:
    """确保便携版 PowerShell 7 存在（软依赖，失败不阻断启动）。"""
    version_file = os.path.join(_DEPS_PWSH_DIR, "VERSION")
    if os.path.isfile(_DEPS_PWSH):
        try:
            with open(version_file, "r", encoding="ascii") as f:
                installed = f.read().strip()
        except OSError:
            installed = ""
        installed_ver = _version_tuple(installed)
        if installed_ver and installed_ver >= _version_tuple(_PWSH_VERSION):
            print(f"[setup] Using existing portable PowerShell {installed}: {_DEPS_PWSH_DIR}")
            return True
        print(f"[setup] Portable PowerShell is outdated/broken, reinstalling: {_DEPS_PWSH_DIR}")
        shutil.rmtree(_DEPS_PWSH_DIR, ignore_errors=True)
    elif os.path.isdir(_DEPS_PWSH_DIR):
        shutil.rmtree(_DEPS_PWSH_DIR, ignore_errors=True)

    return _install_pwsh()


def _resolve_pwsh_download() -> tuple[list[str], str, int]:
    """从镜像索引解析 PowerShell 下载地址。

    镜像只同步最新版本目录，钉死版本号会随上游发版 404，所以按索引页里的实际文件名拼 URL。
    返回 (url 列表, 版本, 期望字节数)；解析失败时返回钉住版本的代理链（期望字节数 0 表示不校验）。
    """
    import urllib.request

    pattern = re.compile(r"PowerShell-(\d+\.\d+\.\d+)-win-x64\.zip")
    for index_url in _PWSH_MIRROR_INDEX:
        try:
            with urllib.request.urlopen(index_url, timeout=30) as resp:
                page = resp.read().decode("utf-8", "replace")
        except Exception as e:
            print(f"[setup] Mirror index unavailable: {index_url}: {e}")
            continue
        m = pattern.search(page)
        if not m:
            continue
        url = index_url + m.group(0)
        size = 0
        try:
            request = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(request, timeout=30) as resp:
                size = int(resp.headers.get("Content-Length") or 0)
        except Exception:
            size = 0
        return [url], m.group(1), size
    return list(_PWSH_FALLBACK_URLS), _PWSH_VERSION, 0


def _install_pwsh() -> bool:
    """下载并解压 Portable PowerShell 7 到 data/deps/pwsh（镜像索引优先，代理链兜底）。"""
    urls, version, expected_size = _resolve_pwsh_download()
    print(f"[setup] Downloading portable PowerShell {version}...")
    os.makedirs(_DEPS_PWSH_DIR, exist_ok=True)
    zip_path = os.path.join(_DEPS_DIR, "pwsh.zip")

    downloaded = False
    for url in urls:
        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)
            if not _download_file(url, zip_path, timeout=600):
                continue
            size = os.path.getsize(zip_path)
            # 版本随镜像漂移，字节数不固定；给了期望值就精确核对，否则至少 1MB 拒收错误页
            if expected_size:
                size_ok = (size == expected_size)
            else:
                size_ok = (size >= 1024 * 1024)
            if size_ok:
                downloaded = True
                break
            print(f"[setup] Download size mismatch ({size} bytes): {url}")
        except Exception as e:
            print(f"[setup] Download error: {e}")
        if os.path.exists(zip_path):
            try:
                os.remove(zip_path)
            except OSError:
                pass

    if not downloaded:
        print("[setup] Warning: portable PowerShell 7 download failed; using system PowerShell.")
        shutil.rmtree(_DEPS_PWSH_DIR, ignore_errors=True)
        return False

    print("[setup] Extracting PowerShell...")
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(_DEPS_PWSH_DIR)
    except Exception as e:
        print(f"[setup] Error: PowerShell extraction failed: {e}")
        shutil.rmtree(_DEPS_PWSH_DIR, ignore_errors=True)
        return False
    finally:
        if os.path.exists(zip_path):
            os.remove(zip_path)

    with open(os.path.join(_DEPS_PWSH_DIR, "VERSION"), "w", encoding="ascii") as f:
        f.write(version)

    if not os.path.isfile(_DEPS_PWSH):
        print("[setup] Error: PowerShell installation failed: pwsh.exe not found")
        return False

    try:
        check = subprocess.run(
            [_DEPS_PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", "exit 0"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as e:
        print(f"[setup] Warning: portable PowerShell check failed: {e}")
        return False
    if check.returncode != 0:
        print(f"[setup] Warning: portable PowerShell failed to start: {check.stderr.strip()[:200]}")
        return False

    print(f"[setup] Portable PowerShell {version} installed.")
    return True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Cili Agent - Python coding agent",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=1618,
        help="Port for web server (default: 1618)",
    )
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Host for web server (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--apply-upgrade-only",
        action="store_true",
        help=argparse.SUPPRESS,  # internal: start.ps1 启动循环在独立进程中应用升级包
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help=argparse.SUPPRESS,  # internal: start.ps1 升级重启迭代不重复打开浏览器
    )
    parser.add_argument(
        "--force-open-browser",
        action="store_true",
        help="强制打开浏览器（跳过「已有页面在运行」的判定）",
    )
    return parser.parse_args()


def _check_web_auth(host: str) -> None:
    """安全校验：绑定非 localhost 时必须已配置 access_token，否则拒绝启动。

    防止用户误用 --host 0.0.0.0 把无鉴权服务暴露到公网。
    """
    local_hosts = ("127.0.0.1", "localhost", "::1")
    if host in local_hosts:
        return

    token = ""
    if os.path.exists(_SETTING_FILE):
        try:
            with open(_SETTING_FILE, "r", encoding="utf-8") as f:
                token = (json.load(f).get("system", {}) or {}).get("access_token", "") or ""
        except (json.JSONDecodeError, OSError) as e:
            print(f"[setup] Warning: failed to read config for auth check: {e}")

    if not token:
        print(
            "[setup] Error: binding to a non-localhost address requires an access_token.\n"
            f"        Host '{host}' is exposed to the network, refusing to start unauthenticated.\n"
            "        Configure one of:\n"
            f"          1. Edit {_SETTING_FILE} and set system.access_token\n"
            "          2. Start with a localhost bind: --host 127.0.0.1",
            file=sys.stderr,
        )
        sys.exit(1)


def _auto_update_enabled() -> bool:
    """读取 setting.json 的 system.auto_update，未配置时默认开启。"""
    try:
        config = _load_settings_cached()
        return bool(config.get("system", {}).get("auto_update", True))
    except Exception:
        return True


def _auto_detect_browser() -> None:
    """检查 setting.json 中 browser_path，若为空或路径不存在则自动检测并写回。"""
    if not os.path.exists(_SETTING_FILE):
        return

    try:
        with open(_SETTING_FILE, "r", encoding="utf-8") as f:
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
            with open(_SETTING_FILE, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=2, ensure_ascii=False)
            print(f"[setup] Browser auto-detected: {detected}")
        except OSError as e:
            print(f"[setup] Warning: failed to save browser config: {e}")
    else:
        print("[setup] No browser (Edge/Chrome) found on system")


def _configure_stdio_utf8() -> None:
    """Windows 下把 stdout/stderr 切到 UTF-8（中文控制台/管道输出防乱码）。

    `--apply-upgrade-only` 在 ``_prepare_environment`` 之前返回，必须自己切一次：
    否则子进程按 locale（中文 Windows 为 GBK）输出，start.ps1 按 UTF-8 解码后
    中文全部变成空白/乱码。
    """
    if sys.platform != "win32":
        return
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _prepare_environment() -> None:
    """阶段一：编码、日志、目录、配置、会话迁移、安全校验。"""
    # Ensure UTF-8 encoding on Windows
    _configure_stdio_utf8()

    # 配置日志系统
    _setup_logging()
    logger.info("日志系统已初始化")

    # 修复上次中断的工作区数据迁移（只做一致性收尾，不重新复制）
    try:
        from core.workspace_relocation import recover_pending_migration

        recover_pending_migration()
    except Exception as e:  # noqa: BLE001
        print(f"[migration] Warning: workspace migration recovery failed: {e}")

    # 旧布局 workspace/ → workspaces/（逐项迁移；幂等）
    try:
        from core.workspace_relocation import migrate_layout_to_workspaces

        layout = migrate_layout_to_workspaces()
        if layout.get("moved"):
            print(f"[migration] Moved workspace entries: {', '.join(layout['moved'])}")
        if layout.get("leftovers"):
            print(f"[migration] workspace/ leftovers: {', '.join(layout['leftovers'])}")
    except Exception as e:  # noqa: BLE001
        print(f"[migration] Warning: workspace layout migration failed: {e}")

    # 迁移旧 data/projects/ 到各工作区 .cili/（如需要），须在创建目录前执行
    _migrate_projects_to_cili()

    # Setup directories and settings
    _setup_directories()
    _migrate_legacy_cili_paths()
    _init_settings()

    # Migrate old session format to new format (optional, skip if missing)
    try:
        from core.migration import migrate_sessions_dir
        from core.workspaces import get_workspace_data_dir, load_workspaces_index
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
        from core.workspaces import get_workspace_data_dir

        DATA_DIR = data_dir()
        GLOBAL_CONFIG_PATH = global_config_path()
        WORKSPACES_JSON = workspaces_json_path()
        from core.migrations import run_pending
        from core.migrations.steps import (
            migrate_chatgpt_oauth_naming,
            migrate_cli_channel_to_web,
            migrate_legacy_file_urls,
            migrate_mcp_servers_to_workspace,
            migrate_placeholder_meta,
            migrate_provider_interface_type,
            migrate_session_meta_completed,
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
            ],
            DATA_DIR,
        )
    except Exception as e:
        print(f"[migration] Warning: schema migrations failed: {e}")

    # 安全校验（_check_web_auth）是 Web 专属，移至 _start_web_interface。


def _maybe_restart_after_install() -> None:
    """新装包后 os.execv 重启自身（带次数上限，防无限重启循环）。"""
    restart_count = int(os.environ.get(_SETUP_RESTART_ENV, "0"))
    if restart_count >= _MAX_SETUP_RESTARTS:
        # 包安装成功但重启后仍被判为缺失：重装无法修复，终止避免无限重启
        print(
            f"[setup] Error: packages are still detected as missing after "
            f"{_MAX_SETUP_RESTARTS} restart(s). Aborting to avoid an infinite "
            f"restart loop. Please check the deps Python environment in "
            f"{_DEPS_PYTHON_DIR} manually.",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"[setup] New packages installed, restarting service... "
          f"(restart {restart_count + 1}/{_MAX_SETUP_RESTARTS})")
    # Re-execute the same script with same arguments.
    # 依赖固定装进 data/deps/python；如果当前是系统解释器，重启必须切到 deps Python，
    # 否则新装的包在本次进程里根本不可见。
    restart_exe = sys.executable
    if not _running_in_deps and os.path.exists(_deps_python_exe):
        restart_exe = _deps_python_exe
    os.environ[_SETUP_RESTART_ENV] = str(restart_count + 1)
    os.execv(restart_exe, [restart_exe] + sys.argv)


def _switch_to_deps_python_if_needed() -> None:
    """当前解释器缺启动关键依赖时，切换到 deps Python 运行服务。

    直接 `python main.py` 用系统解释器启动时，依赖可能只装在 data/deps/python
    （``_install_packages`` 固定装到那里）。不提前切换的话，启动会走到
    ``import web.web_api`` / ``uvicorn`` 才抛 ModuleNotFoundError 异常退出。
    """
    if _running_in_deps or not os.path.exists(_deps_python_exe):
        return
    try:
        import fastapi  # noqa: F401
        import httpx  # noqa: F401
        import uvicorn  # noqa: F401
    except Exception:
        pass
    else:
        return
    print(
        f"[setup] Current interpreter lacks required packages; "
        f"switching to deps Python: {_deps_python_exe}"
    )
    os.execv(_deps_python_exe, [_deps_python_exe] + sys.argv)


def _is_environment_error(exc: BaseException) -> bool:
    """判断启动异常是否由 Python 环境损坏引起（值得自动修复重试）。"""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ImportError):
            return True
        text = str(current).lower()
        if "dll load failed" in text or "no module named" in text:
            return True
        current = current.__cause__ or current.__context__
    return False


def _recover_environment(exc: BaseException) -> None:
    """启动中途因环境问题异常：带守卫地重启一次，由新进程完成修复。

    不在当前进程里修复——此时可能已 import 过损坏的包，删除/覆盖被加载的
    二进制扩展会失败（Windows 文件锁）。新进程还没有第三方 import，启动期
    自检会重装损坏包；仍修不好则交启动器重建 deps Python。
    """
    print(
        f"[setup] Startup failed with an environment error: "
        f"{type(exc).__name__}: {exc}",
        file=sys.stderr,
    )
    attempt = int(os.environ.get(_ENV_REPAIR_ENV, "0"))
    if attempt >= _MAX_ENV_REPAIRS:
        print(
            "[setup] Error: environment repair was already attempted; "
            f"check {_DEPS_PYTHON_DIR} manually.",
            file=sys.stderr,
        )
        return
    os.environ[_ENV_REPAIR_ENV] = str(attempt + 1)
    os.environ[_ENV_FORCE_REPAIR_ENV] = "1"
    # 当前解释器不是 deps Python 时切过去（依赖实际安装的位置）
    exe = _deps_python_exe if os.path.exists(_deps_python_exe) else sys.executable
    print(f"[setup] Restarting to repair the Python environment: {exe}")
    os.execv(exe, [exe] + sys.argv)


def _handle_broken_environment(exc: _EnvironmentBrokenError) -> None:
    """managed Python 环境自动修复无效：交启动器重建，或给出人工修复指引。

    删除/重装交给启动器（进程退出后执行，没有文件锁问题），等价于用户手工
    删除 data/deps/python 后重启。直接 `python main.py` 时只打印指引。
    """
    print(
        "[setup] Error: the managed Python environment is broken and "
        "could not be repaired automatically.",
        file=sys.stderr,
    )
    for item in exc.failures:
        print(
            f"[setup]   cannot import {item.get('module')} "
            f"({item.get('dist')}): {item.get('error')}",
            file=sys.stderr,
        )
    from core.restart import ENV_REBUILD_EXIT_CODE, is_launcher_managed
    if is_launcher_managed():
        print(
            f"[setup] Handing off to the launcher to rebuild {_DEPS_PYTHON_DIR}...",
            file=sys.stderr,
        )
        sys.exit(ENV_REBUILD_EXIT_CODE)
    print(
        f"[setup] Delete {_DEPS_PYTHON_DIR} and restart; "
        "start.cmd/start.ps1 reinstalls it automatically.",
        file=sys.stderr,
    )
    sys.exit(1)


def _sync_pip_ini() -> None:
    """把 setting.json 的 pip_mirror 写到 deps Python 的 site 级 pip.ini。

    配置解析失败时跳过：与 ``_save_pip_mirror`` 同一口径，不拿默认值覆盖
    用户已有的 pip.ini。
    """
    from core.pip_mirror import sync_from_config

    config = _load_settings_cached()
    if _settings_load_failed:
        print("[setup] Warning: settings failed to load; skip pip mirror write")
        return
    if sync_from_config(config):
        print("[setup] pip mirror written to deps Python pip.ini")


def _ensure_runtime() -> None:
    """阶段二：Git Bash、deps Python、依赖安装（可能需要重启）、字体与浏览器检测。"""
    # Check Git Bash in deps
    if not _init_git_bash():
        print("[setup] Error: Git Bash not found", file=sys.stderr)
        sys.exit(1)

    # Ensure and expose the portable PowerShell 7 (soft dependency)
    _ensure_pwsh()
    _init_pwsh()

    # Ensure deps Python exists and is healthy
    if not _ensure_deps_python():
        print("[setup] Error: deps Python setup failed", file=sys.stderr)
        sys.exit(1)

    # 系统解释器直接启动且缺依赖时，先切到 deps Python，避免服务启动到一半崩溃
    _switch_to_deps_python_if_needed()

    # Ensure all required packages are installed
    # 启动异常恢复：新进程读一次深修复标记就清掉，避免后续重启反复全量探测
    force_repair = os.environ.pop(_ENV_FORCE_REPAIR_ENV, "") == "1"
    pip_mirrors = _get_pip_mirrors_ordered()
    pkg_success, pkg_installed = _install_packages(pip_mirrors, deep=force_repair)
    if not pkg_success:
        print("[setup] Error: failed to install required packages", file=sys.stderr)
        sys.exit(1)

    # If packages were newly installed, need to restart for imports to work
    if pkg_installed:
        _maybe_restart_after_install()

    # 把镜像源落到 deps Python 的 site 级 pip.ini：agent 从 bash 直接跑的
    # pip / python -m pip 与设置页保持一致，不再依赖用户目录里的 pip 配置
    _sync_pip_ini()

    # Initialize mplfonts for CJK font support (if not already done)
    _init_mplfonts()

    # Auto-detect browser if not configured
    _auto_detect_browser()


def _run_upgrade_apply_mode() -> None:
    """--apply-upgrade-only：在独立短进程中应用升级包后立即退出。

    start.ps1 启动循环在每次拉起服务前调用本模式：升级包在没有业务模块
    import 的干净进程里解压覆盖，服务进程从磁盘全新代码启动，不存在新旧
    代码混跑。依赖缺失（首次启动尚未装包）时导入失败退出非零码，由启动
    循环容忍并继续拉起服务（服务进程内的兜底应用在依赖就绪后生效）。
    """
    # 先切 UTF-8 再配置日志：logging 的 StreamHandler 绑定当前 sys.stderr，
    # 启动脚本按 UTF-8 捕获，编码不一致会让中文日志在控制台变成乱码
    _configure_stdio_utf8()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    from core.updater import apply_pending_upgrade
    result = apply_pending_upgrade()
    if result is not None and result.get("success"):
        print(f"[setup] Upgrade applied: {result.get('message')}")
    elif result is not None:
        print(f"[setup] Upgrade apply failed: {result.get('error')}", file=sys.stderr)
    # 无升级包（result is None）为常规路径，静默退出避免每次启动刷屏


def _start_core_services() -> None:
    """启动接口无关的服务（cron / 浏览器 / MCP / AgentMailbox / 自动升级）。

    其他接入端（如将来的 QQ bot 入口）复用本函数，只需替换 _start_web_interface。
    """
    # 应用脚本目录下已下载的升级包（服务进程内兜底；start.ps1 启动循环已在
    # 独立进程中先行应用，此处通常无包可应用）。包内版本不低于当前才解压覆盖
    # （版本一致也应用，用于修复文件损坏），然后继续启动。
    # 自动升级 / Web UI / 手动脚本都只负责下载 zip，覆盖统一收敛到启动时这一处。
    # 注意：本进程此前已 import 的模块在应用后仍是旧实现——start.ps1 托管时
    # 以退出码交回启动循环、以全新进程重新加载；直接 python main.py 启动时
    # 无循环接管，只能提示用户手动重启。
    try:
        from core.updater import apply_pending_upgrade
        upgrade_result = apply_pending_upgrade()
    except Exception as e:
        upgrade_result = None
        logger.warning(f"应用升级包失败（按原版本继续启动）: {e}")
    if upgrade_result and upgrade_result.get("restart"):
        from core import restart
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
        from core.teen_mode import get_teen_mode
        get_teen_mode().check_startup_state()
    except Exception as e:
        logger.warning(f"Teen mode startup check failed (ignored): {e}")

    # 启动定时自动升级（后台线程：启动后半小时首次检查，之后每天检查一次）
    from core.updater import start_auto_upgrade
    if _auto_update_enabled():
        start_auto_upgrade()
        logger.info("自动升级已启动（启动后 30 分钟首次检查，之后每天一次；"
                    "可在 setting.json 设 system.auto_update=false 关闭）")
    else:
        logger.info("自动升级已关闭（system.auto_update=false）")


def _prepare_web_binding(args: argparse.Namespace) -> None:
    """Web 鉴权 + 端口探测。必须在核心服务启动前执行，避免旧实例未终止时双实例并行。"""
    # 安全校验：绑定非 localhost 时必须有 access_token，防止裸奔公网（Web 专属）
    _check_web_auth(args.host)

    # 端口探测：端口被 cili 自身占用时停止旧实例并复用，被其它程序占用时
    # 顺延到下一个可用端口。解析后的端口统一用于 server.json / 浏览器 / 日志。
    from core.port_guard import resolve_web_port

    _system = _load_settings_cached().get("system") or {}
    _token = _system.get("access_token", "") if isinstance(_system, dict) else ""
    try:
        args.port = resolve_web_port(args.host, args.port, probe_token=_token)
    except RuntimeError as e:
        print(f"[setup] Error: {e}", file=sys.stderr)
        sys.exit(1)


def _should_open_browser(args: argparse.Namespace) -> bool:
    """是否自动打开浏览器：升级重启迭代（--no-browser / CILI_LAUNCH_RESTART）不重复开。"""
    return not (getattr(args, "no_browser", False)
                or os.environ.get("CILI_LAUNCH_RESTART"))


def _wait_for_server_ready(host: str, port: int, timeout: float = 20.0) -> bool:
    """等待端口可连接（浏览器判定必须在服务就绪后做，否则页面来不及重连）。"""
    import socket

    if host in ("0.0.0.0", "", "::"):
        target = "127.0.0.1"
    else:
        target = host
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((target, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _open_url_in_browser(url: str) -> None:
    """打开界面地址：优先手工配置的 browser_path；未配置或路径失效时现场探测
    （Edge→Chrome，见 ``_detect_browser_path``），都没找到才回退系统默认浏览器。"""
    try:
        system = _load_settings_cached().get("system") or {}
        browser_path = system.get("browser_path", "") if isinstance(system, dict) else ""
    except Exception:
        browser_path = ""
    if not (browser_path and os.path.isfile(browser_path)):
        from core.config import _detect_browser_path
        browser_path = _detect_browser_path()
    if browser_path and os.path.isfile(browser_path):
        try:
            subprocess.Popen(
                [browser_path, url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except OSError:
            pass
    webbrowser.open(url)


def _start_web_interface(args: argparse.Namespace) -> None:
    """启动 Web 接入端：自动开浏览器 + uvicorn（鉴权与端口解析已在 _prepare_web_binding 完成）。"""
    # Web 接入端初始化（默认工作区 + 全局配置自检）。原先在 import web.deps 时
    # 隐式执行，改为在此显式调用；web_api 的 lifespan 也会调一次（幂等）。
    from web.deps import init_web_deps
    init_web_deps()


    print(f"Starting Cili Agent web server on http://{args.host}:{args.port}")
    print("Press Ctrl+C to stop")

    # Auto-open browser after server starts
    def _open_browser():
        """服务器就绪后判定：已有页面在重连则不新开标签页。

        presence 文件新鲜说明刚有本机页面连着事件流（服务器重启场景）：
        给页面 8 秒自动重连的宽限；冷启动只等 2.5 秒确认没有页面。
        """
        # 升级重启的迭代不再弹新标签页：start.ps1 传 --no-browser（环境变量
        # CILI_LAUNCH_RESTART 作为兜底，供其它启动方式标记重启迭代）
        if not _should_open_browser(args):
            return
        url = f"http://localhost:{args.port}"
        if not _wait_for_server_ready(args.host, args.port):
            _open_url_in_browser(url)
            return
        if getattr(args, "force_open_browser", False):
            _open_url_in_browser(url)
            return
        from web import presence

        grace = 8.0 if presence.presence_exists() else 2.5
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if presence.has_local_client():
                # 已有页面自动重连成功：不新开 tab，把窗口拉到前台（best-effort）
                from web.window_activate import activate_existing_window
                activate_existing_window()
                return
            time.sleep(0.25)
        _open_url_in_browser(url)

    threading.Thread(target=_open_browser, daemon=True).start()

    import uvicorn
    from uvicorn.config import LOGGING_CONFIG

    # 自定义 uvicorn 访问日志格式：给 web api 请求日志加上访问时间
    log_config = copy.deepcopy(LOGGING_CONFIG)
    log_config["formatters"]["access"]["fmt"] = (
        '%(levelprefix)s %(asctime)s %(client_addr)s - "%(request_line)s" %(status_code)s'
    )
    log_config["formatters"]["access"]["datefmt"] = "%Y-%m-%d %H:%M:%S"

    # 服务日志（启动/错误/访问）同样落盘到轮转文件，与 _setup_logging 共用
    log_config["formatters"]["file"] = {
        "format": "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        "datefmt": "%Y-%m-%d %H:%M:%S",
    }
    log_config["handlers"]["file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": _LOG_FILE,
        "maxBytes": _LOG_MAX_BYTES,
        "backupCount": _LOG_BACKUP_COUNT,
        "encoding": "utf-8",
        "formatter": "file",
    }
    log_config["handlers"]["error_file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": _ERROR_LOG_FILE,
        "maxBytes": _LOG_MAX_BYTES,
        "backupCount": _LOG_BACKUP_COUNT,
        "encoding": "utf-8",
        "formatter": "file",
        "level": "ERROR",
    }
    # 访问日志单独落盘（带访问时间/客户端地址/状态码，复用 access 格式）
    log_config["handlers"]["access_file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": _ACCESS_LOG_FILE,
        "maxBytes": _LOG_MAX_BYTES,
        "backupCount": _LOG_BACKUP_COUNT,
        "encoding": "utf-8",
        "formatter": "access",
    }
    log_config["loggers"]["uvicorn"]["handlers"].extend(["file", "error_file"])
    log_config["loggers"]["uvicorn.access"]["handlers"].extend(["access_file", "error_file"])

    # 服务端信息锚点：port_guard 识别同实例、外部工具读取端口（兼容自定义 --port）。
    # uvicorn.run 返回（含 Ctrl+C）后删除，避免留下过期端口信息。
    server_info_path = os.path.join(_PROJECT_ROOT, "data", "cili", "server.json")
    try:
        os.makedirs(os.path.dirname(server_info_path), exist_ok=True)
        with open(server_info_path, "w", encoding="utf-8") as f:
            json.dump({
                "host": args.host,
                "port": args.port,
                "pid": os.getpid(),
                "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }, f)
    except OSError:
        pass  # 落盘失败只影响端口发现/外部工具读取，服务端照常启动

    # Server 显式创建（而非 uvicorn.run）：升级重启需要句柄触发优雅停机
    # （request_restart 置 should_exit）。timeout_graceful_shutdown 给优雅停机
    # 一个上限——SSE 长连接不会主动结束，没有它升级重启会卡在等连接关闭。
    config = uvicorn.Config(
        "web.web_api:app",
        host=args.host,
        port=args.port,
        log_level="info",
        log_config=log_config,
        timeout_graceful_shutdown=15,
    )
    server = uvicorn.Server(config)
    try:
        from core import restart
        restart.set_uvicorn_server(server)
    except Exception as e:
        logger.warning(f"注册 uvicorn server 句柄失败（升级自动重启不可用）: {e}")

    interrupted = False
    try:
        server.run()
    except KeyboardInterrupt:
        interrupted = True  # Ctrl+C: exit silently
    finally:
        try:
            os.remove(server_info_path)
        except OSError:
            pass

    # uvicorn 退出后处理升级重启请求：以退出码交回 start.ps1 循环（应用升级包后重启）。
    # Ctrl+C 是用户主动停止，即使有空闲重启在等待也不能退出码 42 被启动循环拉起。
    if interrupted:
        return
    try:
        from core import restart
        restart.shutdown_and_restart_if_requested()
    except Exception as e:
        logger.warning(f"处理升级重启请求失败: {e}")


def _start_services(args: argparse.Namespace) -> None:
    """阶段三：核心服务 + Web 接入端。"""
    _prepare_web_binding(args)
    _start_core_services()
    _start_web_interface(args)


def main() -> None:
    _isolate_user_site()
    args = parse_args()
    if args.apply_upgrade_only:
        _run_upgrade_apply_mode()
        return
    try:
        _prepare_environment()
        _ensure_runtime()
        _start_services(args)
    except _EnvironmentBrokenError as exc:
        # 自检确认关键包不可导入、逐包重装无效：交启动器重建或提示人工处理
        _handle_broken_environment(exc)
    except Exception as exc:
        # 启动中途因环境损坏异常（如 ModuleNotFoundError / DLL 加载失败）：
        # 重启一次由新进程做深度自检与修复；非环境异常原样抛出
        if _is_environment_error(exc):
            _recover_environment(exc)
        raise


if __name__ == "__main__":
    main()
