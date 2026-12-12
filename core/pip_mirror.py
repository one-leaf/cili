"""把设置页选定的 pip 镜像源落到 deps Python 的 site 级 pip.ini。

pip 的配置优先级是 site > user > global。cili 的托管环境下，``data/deps/python``
就是 deps Python 的 ``sys.prefix``，写在那里能让 agent 通过 bash 直接调用的
``pip`` / ``python -m pip`` 也与设置页保持一致，而不是走用户自己目录里的
pip 配置或官方源。

镜像为空表示选用官方 PyPI：必须显式写 ``index-url``，否则 pip 会回落到
user 级配置里可能存在的第三方源。
"""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlsplit

from core import paths
from core.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# 「官方源」的显式写法：空镜像需要一条明确的 index-url 才能压住 user 级配置
OFFICIAL_INDEX_URL = "https://pypi.org/simple/"


def pip_ini_path() -> Path:
    """deps Python 的 site 级 pip 配置文件路径。"""
    return paths.data_root() / "deps" / "python" / "pip.ini"


def _normalize_mirror(mirror) -> str:
    """镜像值归一为单行 http(s) URL；不可用（非字符串/换行/非 http）返回空串。

    pip.ini 是 ini 文本，镜像串会原样落进去：带换行的值能把整份配置写成
    语法错误，进而让托管环境里所有 pip 调用失败。
    """
    if not isinstance(mirror, str):
        return ""
    value = mirror.strip()
    if not value or "\n" in value or "\r" in value:
        return ""
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    return value


def sync_pip_ini(mirror) -> bool:
    """按当前镜像源重写 pip.ini；deps Python 未安装时跳过，返回是否写入。"""
    path = pip_ini_path()
    if not path.parent.is_dir():
        return False
    index_url = _normalize_mirror(mirror) or OFFICIAL_INDEX_URL
    content = f"[global]\nindex-url = {index_url}\n"
    try:
        atomic_write_text(path, content)
        return True
    except OSError as e:
        logger.warning(f"写入 {path} 失败：{e}")
        return False


def sync_from_config(global_config: dict) -> bool:
    """从 setting.json 的 system 段取镜像源并同步（缺省值由 SystemConfig 兜底）。"""
    from core.config import SystemConfig

    system = global_config.get("system") or {}
    return sync_pip_ini(SystemConfig.from_dict(system).pip_mirror)
