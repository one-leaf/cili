"""工作区与配置的初始化：目录、setting.json、旧路径清理、data/projects 迁移。"""

from __future__ import annotations

import json
import os
import shutil
from datetime import datetime
from pathlib import Path

from bootstrap import paths

# Default model config values (shared across example, migration, and initial creation)
DEFAULT_MODEL = {
    "name": "claude-sonnet-4-6",
    "protocol": "anthropic",
    "base_url": "https://api.anthropic.com",
    "max_output_tokens": 32768,
    "max_context_tokens": 200000,
    "multimodal": True,
    "temperature": 0.2,
}


def create_example_config() -> None:
    """Create an example config file for reference with explanations."""
    example_file = os.path.join(os.path.dirname(paths.SETTING_FILE), "setting.example.json")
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


def ensure_system_workspace() -> None:
    """确保 workspaces.json 中存在 system 工作区条目，并创建 data/.cili/。

    system 工作区：directory = data/（与其他工作区一致，数据放 {directory}/.cili/）。
    """
    try:
        from core.paths import system_data_dir
        from core.workspace.workspaces import (
            find_workspace_entry,
            upsert_workspace_entry,
        )

        if find_workspace_entry("system"):
            return
        system_data = system_data_dir()
        (system_data / "sessions").mkdir(parents=True, exist_ok=True)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        upsert_workspace_entry({
            "uuid": "system",
            "workspace_name": "System",
            "directory": str(Path(paths.PROJECT_ROOT) / "data"),
            "created_at": now,
            "updated_at": now,
            "system": True,  # Mark as system workspace
        })
        print(f"[setup] System workspace created: {system_data}")
    except Exception as e:
        print(f"[setup] Warning: failed to create system workspace: {e}")


def migrate_legacy_cili_paths() -> None:
    """修复旧双 cili 路径：data/cili/cili/approval_rules.json → data/cili/approval_rules.json。"""
    legacy_dir = os.path.join(paths.PROJECT_ROOT, "data", "cili", "cili")
    legacy_file = os.path.join(legacy_dir, "approval_rules.json")
    target = os.path.join(paths.PROJECT_ROOT, "data", "cili", "approval_rules.json")
    if not os.path.exists(legacy_file) or os.path.exists(target):
        return
    os.makedirs(os.path.dirname(target), exist_ok=True)
    os.replace(legacy_file, target)
    try:
        os.rmdir(legacy_dir)
    except OSError:
        pass
    print("[migration] Moved legacy approval_rules.json out of data/cili/cili/")


def setup_directories() -> None:
    """Create basic directories and ensure workspace index exists."""
    print("[setup] Creating directories...")
    os.makedirs(paths.CILI_DIR, exist_ok=True)

    # 工作区索引 + 默认工作区（含旧布局 workspace/ → workspace/default/ 迁移）
    ensure_system_workspace()
    try:
        from core.workspace.workspace_migration import ensure_default_workspace
        ensure_default_workspace()
    except Exception as e:
        print(f"[setup] Warning: failed to ensure default workspace: {e}")

    create_example_config()


def init_settings() -> None:
    """Initialize settings file."""
    if os.path.exists(paths.SETTING_FILE):
        print(f"[setup] Config exists: {paths.SETTING_FILE}")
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
                **DEFAULT_MODEL,
                "name": model or DEFAULT_MODEL["name"],
                "api_key": api_key,
                "base_url": base_url or DEFAULT_MODEL["base_url"],
            }
        }
        print("[setup] OK: Account migrated")
    else:
        print("[setup] No API key found, creating default config...")
        settings = {
            "model": {**DEFAULT_MODEL, "api_key": "your-api-key-here"}
        }

    try:
        with open(paths.SETTING_FILE, "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=2, ensure_ascii=False)
        print(f"[setup] Config saved: {paths.SETTING_FILE}")
        if not api_key:
            print("[setup] Please edit the config file and add your API Key.")
    except Exception as e:
        print(f"[setup] Warning: failed to create settings: {e}")


def move_if_exists(src: str | os.PathLike, dst: str | os.PathLike) -> bool:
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


def migrate_projects_to_cili() -> None:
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
    projects_dir = os.path.join(paths.PROJECT_ROOT, "data", "projects")

    # 更早的遗留：data/agents → data/projects（若两者都无）
    agents_dir = os.path.join(paths.PROJECT_ROOT, "data", "agents")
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
        from core.workspace.workspaces import upsert_workspace_entry
    except ImportError:
        print("[setup] Warning: core.config unavailable, skipping migration")
        return

    orphaned_dir = os.path.join(paths.CILI_DIR, "orphaned")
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
            directory = str(Path(paths.PROJECT_ROOT) / "data")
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
        move_if_exists(os.path.join(child, "sessions"), target / "sessions")
        move_if_exists(os.path.join(child, "memory"), target / "memory")
        move_if_exists(os.path.join(child, "approvals.json"), target / "approvals.json")
        # user-profile.md 已废弃，不迁移
        (target / "tmp").mkdir(exist_ok=True)
        upsert_workspace_entry(ws_config)
        print(f"[setup] Migrated workspace {uuid} -> {target}")

    # 重命名旧目录为备份（非直接删除）
    backup = os.path.join(paths.PROJECT_ROOT, "data", "projects.bak")
    try:
        os.rename(projects_dir, backup)
        print("[setup] Legacy data/projects/ renamed to data/projects.bak/ (remove manually after verification)")
    except OSError as e:
        print(f"[setup] Warning: failed to rename data/projects/ to data/projects.bak/: {e}")
