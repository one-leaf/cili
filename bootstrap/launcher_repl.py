"""启动器自替换：stdio 编码、装包后重启、切 deps Python、环境修复与损坏交接。"""

from __future__ import annotations

import os
import sys

from bootstrap import packages, paths

# 依赖安装后自动重启上限：防止包持续被判为缺失时无限 execv 重启循环（W16）。
# 重启计数通过环境变量跨 os.execv 传递（execv 保留进程环境）。
MAX_SETUP_RESTARTS = 3
SETUP_RESTART_ENV = "CILI_SETUP_RESTART_COUNT"

# 启动异常后的环境修复次数上限：修复后仍因同类异常退出时不再重试，
# 保留原始 traceback 供排查。计数同样通过环境变量跨 os.execv 传递。
MAX_ENV_REPAIRS = 1
ENV_REPAIR_ENV = "CILI_ENV_REPAIR_COUNT"
# 由 recover_environment 传给重启后的新进程：本次启动做深度自检（全量导入
# 探测）并强制重装损坏包。读取后即清除，避免后续重启反复全量探测。
ENV_FORCE_REPAIR_ENV = "CILI_ENV_FORCE_REPAIR"


def configure_stdio_utf8() -> None:
    """Windows 下把 stdout/stderr 切到 UTF-8（中文控制台/管道输出防乱码）。

    `--apply-upgrade-only` 在 ``prepare_environment`` 之前返回，必须自己切一次：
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


def maybe_restart_after_install() -> None:
    """新装包后 os.execv 重启自身（带次数上限，防无限重启循环）。"""
    restart_count = int(os.environ.get(SETUP_RESTART_ENV, "0"))
    if restart_count >= MAX_SETUP_RESTARTS:
        # 包安装成功但重启后仍被判为缺失：重装无法修复，终止避免无限重启
        print(
            f"[setup] Error: packages are still detected as missing after "
            f"{MAX_SETUP_RESTARTS} restart(s). Aborting to avoid an infinite "
            f"restart loop. Please check the deps Python environment in "
            f"{paths.DEPS_PYTHON_DIR} manually.",
            file=sys.stderr,
        )
        sys.exit(1)
    print(f"[setup] New packages installed, restarting service... "
          f"(restart {restart_count + 1}/{MAX_SETUP_RESTARTS})")
    # Re-execute the same script with same arguments.
    # 依赖固定装进 data/deps/python；如果当前是系统解释器，重启必须切到 deps Python，
    # 否则新装的包在本次进程里根本不可见。
    restart_exe = sys.executable
    if not paths.running_in_deps and os.path.exists(paths.deps_python_exe):
        restart_exe = paths.deps_python_exe
    os.environ[SETUP_RESTART_ENV] = str(restart_count + 1)
    os.execv(restart_exe, [restart_exe] + sys.argv)


def switch_to_deps_python_if_needed() -> None:
    """当前解释器缺启动关键依赖时，切换到 deps Python 运行服务。

    直接 `python main.py` 用系统解释器启动时，依赖可能只装在 data/deps/python
    （``packages.install_packages`` 固定装到那里）。不提前切换的话，启动会走到
    ``import web.web_api`` / ``uvicorn`` 才抛 ModuleNotFoundError 异常退出。
    """
    if paths.running_in_deps or not os.path.exists(paths.deps_python_exe):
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
        f"switching to deps Python: {paths.deps_python_exe}"
    )
    os.execv(paths.deps_python_exe, [paths.deps_python_exe] + sys.argv)


def is_environment_error(exc: BaseException) -> bool:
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


def recover_environment(exc: BaseException) -> None:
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
    attempt = int(os.environ.get(ENV_REPAIR_ENV, "0"))
    if attempt >= MAX_ENV_REPAIRS:
        print(
            "[setup] Error: environment repair was already attempted; "
            f"check {paths.DEPS_PYTHON_DIR} manually.",
            file=sys.stderr,
        )
        return
    os.environ[ENV_REPAIR_ENV] = str(attempt + 1)
    os.environ[ENV_FORCE_REPAIR_ENV] = "1"
    # 当前解释器不是 deps Python 时切过去（依赖实际安装的位置）
    exe = paths.deps_python_exe if os.path.exists(paths.deps_python_exe) else sys.executable
    print(f"[setup] Restarting to repair the Python environment: {exe}")
    os.execv(exe, [exe] + sys.argv)


def handle_broken_environment(exc: packages.EnvironmentBrokenError) -> None:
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
    from core.platform.restart import ENV_REBUILD_EXIT_CODE, is_launcher_managed
    if is_launcher_managed():
        print(
            f"[setup] Handing off to the launcher to rebuild {paths.DEPS_PYTHON_DIR}...",
            file=sys.stderr,
        )
        sys.exit(ENV_REBUILD_EXIT_CODE)
    print(
        f"[setup] Delete {paths.DEPS_PYTHON_DIR} and restart; "
        "start.cmd/start.ps1 reinstalls it automatically.",
        file=sys.stderr,
    )
    sys.exit(1)
