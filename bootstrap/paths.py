"""进程启动层的路径常量：项目根、数据目录、日志文件、托管 Python 位置。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_ROOT = str(Path(__file__).resolve().parents[1])
CILI_DIR = os.path.join(PROJECT_ROOT, "data", "cili")
DEPS_DIR = os.path.join(PROJECT_ROOT, "data", "deps")

SETTING_FILE = os.path.join(CILI_DIR, "setting.json")
LOG_DIR = os.path.join(CILI_DIR, "logs")
LOG_FILE = os.path.join(LOG_DIR, "cili.log")
ERROR_LOG_FILE = os.path.join(LOG_DIR, "error.log")
ACCESS_LOG_FILE = os.path.join(LOG_DIR, "access.log")
LOG_MAX_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5

# Runtime Python directory (always use data/deps/python, embeddable mode)
DEPS_PYTHON_DIR = os.path.join(DEPS_DIR, "python")
DEPS_PYTHON_SCRIPTS = os.path.join(DEPS_PYTHON_DIR, "Scripts")
deps_python_exe = os.path.join(DEPS_PYTHON_DIR, "python.exe")

# 当前解释器就是 deps Python 时才算运行在托管环境里：site-packages 里的
# 二进制扩展按 ABI 匹配，其它解释器下插入它的 site-packages 会污染 sys.path。
deps_python_dir = DEPS_PYTHON_DIR
deps_site_packages = os.path.join(DEPS_PYTHON_DIR, "Lib", "site-packages")
running_in_deps = (
    os.path.exists(deps_python_exe)
    and os.path.normcase(os.path.realpath(sys.executable))
    == os.path.normcase(os.path.realpath(deps_python_exe))
)


def get_deps_python() -> str:
    """Get the deps Python executable path."""
    return deps_python_exe
