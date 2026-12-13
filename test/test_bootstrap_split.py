"""main.py 拆分后的兼容面：入口符号仍可从 main 访问，实现全部落在 bootstrap/。"""

import importlib
import pkgutil
from pathlib import Path

import bootstrap

BOOTSTRAP_DIR = Path(bootstrap.__file__).parent


def _import_all() -> list[str]:
    mods = []
    for info in pkgutil.iter_modules([str(BOOTSTRAP_DIR)]):
        importlib.import_module(f"bootstrap.{info.name}")
        mods.append(info.name)
    return mods


def test_all_bootstrap_modules_import():
    mods = _import_all()
    assert {"app", "packages", "web_launcher", "shell_runtime", "paths"} <= set(mods)


def test_bootstrap_imports_no_core_at_module_level():
    """启动层在装包前就要能跑：模块导入期不得拉起任何 core 模块。"""
    import subprocess
    import sys

    code = (
        "import sys\n"
        "import bootstrap.app, bootstrap.packages, bootstrap.web_launcher\n"
        "loaded = [m for m in sys.modules if m == 'core' or m.startswith('core.')]\n"
        "print(loaded)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BOOTSTRAP_DIR.parent), capture_output=True, text=True, timeout=180,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]", out.stdout


def test_main_reexports_bootstrap_symbols():
    """``import main`` 的既有符号面保持不变（测试与启动脚本依赖）。"""
    import main
    from bootstrap import (
        launcher_repl,
        packages,
        paths,
        settings,
        shell_runtime,
        web_launcher,
    )

    assert main._PROJECT_ROOT == paths.PROJECT_ROOT
    assert main._LOG_FILE == paths.LOG_FILE
    assert main._PWSH_VERSION == shell_runtime.PWSH_VERSION
    assert main._PIP_MIRRORS is settings.PIP_MIRRORS
    assert main._install_packages is packages.install_packages
    assert main._EnvironmentBrokenError is packages.EnvironmentBrokenError
    assert main._recover_environment is launcher_repl.recover_environment
    assert main.parse_args is web_launcher.parse_args
    assert callable(main.main)


def test_create_tools_via_registry_module_includes_agent():
    """直接 ``from core.tools.registry import create_tools`` 也要拿到 agent 工具。

    回归 D3：AgentTool 由包入口登记，不走包入口的调用方曾静默缺 agent。
    """
    import subprocess
    import sys

    code = (
        "from core.tools.registry import create_tools\n"
        "names = {t.name for t in create_tools(role='master')}\n"
        "print('agent' in names)\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BOOTSTRAP_DIR.parent), capture_output=True, text=True, timeout=180,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "True", out.stdout + out.stderr
