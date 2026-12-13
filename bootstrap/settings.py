"""启动期设置读取与 pip 镜像源选择 / 回写。"""

from __future__ import annotations

import json
import os

from bootstrap import paths

# Preset pip mirror sources: {name: url}
PIP_MIRRORS = {
    "pypi": "",  # Official PyPI (default, no -i flag)
    "huaweicloud": "https://repo.huaweicloud.com/repository/pypi/simple/",
    "aliyun": "https://mirrors.aliyun.com/pypi/simple/",
    "tsinghua": "https://pypi.tuna.tsinghua.edu.cn/simple/",
    "douban": "https://pypi.doubanio.com/simple/",
}


# Cached settings dict (read once during startup)
settings_cache: dict | None = None
settings_load_failed = False


def load_settings_cached() -> dict:
    """Load setting.json once and cache for subsequent calls."""
    global settings_cache, settings_load_failed
    if settings_cache is not None:
        return settings_cache
    try:
        if os.path.exists(paths.SETTING_FILE):
            with open(paths.SETTING_FILE, "r", encoding="utf-8") as f:
                settings_cache = json.load(f)
                return settings_cache
    except Exception as e:
        # 解析失败时缓存空 dict 供本次启动继续运行，但禁止任何回写覆盖用户配置
        settings_load_failed = True
        print(f"[setup] Warning: failed to parse settings ({e}); write-back disabled")
    settings_cache = {}
    return settings_cache


def get_pip_mirrors_ordered() -> list[str]:
    """Get ordered list of pip mirrors: configured one first, then presets for failover."""
    system_cfg = load_settings_cached().get("system", {})
    configured = system_cfg.get("pip_mirror", None)
    # All preset mirrors (excluding empty 'pypi' which is official source)
    presets = [v for _, v in PIP_MIRRORS.items() if v]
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


def save_pip_mirror(mirror: str) -> None:
    """Save the working pip mirror to config."""
    global settings_cache
    if settings_load_failed:
        print("[setup] Warning: settings failed to load earlier; skip pip mirror write to avoid overwriting user config")
        return
    try:
        # 走 core.config 的配置锁：这个进程里 Web 端可能同时写 setting.json，
        # 直接「读旧快照 → 整份写回」会覆盖掉别处的更新。
        from core.config import update_global_config

        def _set(raw: dict) -> None:
            raw.setdefault("system", {})["pip_mirror"] = mirror

        if not update_global_config(_set):
            print("[setup] Warning: failed to save pip mirror: config write failed")
            return
        # 写盘成功后使缓存失效，避免同进程后续读取旧值（M2）
        settings_cache = None
        print(f"[setup] Saved working pip mirror: {mirror or 'PyPI official'}")
    except Exception as e:
        print(f"[setup] Warning: failed to save pip mirror: {e}")
