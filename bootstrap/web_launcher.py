"""Web 接入端启动：CLI 参数、鉴权、端口解析、uvicorn、浏览器打开。"""

from __future__ import annotations

import argparse
import copy
import json
import logging
import os
import subprocess
import sys
import threading
import time
import webbrowser

from bootstrap import paths, settings

logger = logging.getLogger(__name__)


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


def check_web_auth(host: str) -> None:
    """安全校验：绑定非 localhost 时必须已配置 access_token，否则拒绝启动。

    防止用户误用 --host 0.0.0.0 把无鉴权服务暴露到公网。
    """
    local_hosts = ("127.0.0.1", "localhost", "::1")
    if host in local_hosts:
        return

    token = ""
    if os.path.exists(paths.SETTING_FILE):
        try:
            with open(paths.SETTING_FILE, "r", encoding="utf-8") as f:
                token = (json.load(f).get("system", {}) or {}).get("access_token", "") or ""
        except (json.JSONDecodeError, OSError) as e:
            print(f"[setup] Warning: failed to read config for auth check: {e}")

    if not token:
        print(
            "[setup] Error: binding to a non-localhost address requires an access_token.\n"
            f"        Host '{host}' is exposed to the network, refusing to start unauthenticated.\n"
            "        Configure one of:\n"
            f"          1. Edit {paths.SETTING_FILE} and set system.access_token\n"
            "          2. Start with a localhost bind: --host 127.0.0.1",
            file=sys.stderr,
        )
        sys.exit(1)


def prepare_web_binding(args: argparse.Namespace) -> None:
    """Web 鉴权 + 端口探测。必须在核心服务启动前执行，避免旧实例未终止时双实例并行。"""
    # 安全校验：绑定非 localhost 时必须有 access_token，防止裸奔公网（Web 专属）
    check_web_auth(args.host)

    # 端口探测：端口被 cili 自身占用时停止旧实例并复用，被其它程序占用时
    # 顺延到下一个可用端口。解析后的端口统一用于 server.json / 浏览器 / 日志。
    from core.platform.port_guard import resolve_web_port

    _system = settings.load_settings_cached().get("system") or {}
    _token = _system.get("access_token", "") if isinstance(_system, dict) else ""
    try:
        args.port = resolve_web_port(args.host, args.port, probe_token=_token)
    except RuntimeError as e:
        print(f"[setup] Error: {e}", file=sys.stderr)
        sys.exit(1)


def should_open_browser(args: argparse.Namespace) -> bool:
    """是否自动打开浏览器：升级重启迭代（--no-browser / CILI_LAUNCH_RESTART）不重复开。"""
    return not (getattr(args, "no_browser", False)
                or os.environ.get("CILI_LAUNCH_RESTART"))


def wait_for_server_ready(host: str, port: int, timeout: float = 20.0) -> bool:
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


def open_url_in_browser(url: str) -> None:
    """打开界面地址：优先手工配置的 browser_path；未配置或路径失效时现场探测
    （Edge→Chrome，见 ``_detect_browser_path``），都没找到才回退系统默认浏览器。"""
    try:
        system = settings.load_settings_cached().get("system") or {}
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


def set_terminal_title(title: str = "Cili Agent") -> None:
    """设置终端/标签页标题：Windows 控制台 API + OSC 序列。

    stdout 非 TTY 时不写 OSC，避免转义序列进日志。
    """
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW(title)
        except Exception:
            pass
    try:
        if sys.stdout is not None and sys.stdout.isatty():
            sys.stdout.write(f"\x1b]0;{title}\x07")
            sys.stdout.flush()
    except Exception:
        pass


def start_web_interface(args: argparse.Namespace) -> None:
    """启动 Web 接入端：自动开浏览器 + uvicorn（鉴权与端口解析已在 prepare_web_binding 完成）。"""
    set_terminal_title()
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
        if not should_open_browser(args):
            return
        url = f"http://localhost:{args.port}"
        if not wait_for_server_ready(args.host, args.port):
            open_url_in_browser(url)
            return
        if getattr(args, "force_open_browser", False):
            open_url_in_browser(url)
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
        open_url_in_browser(url)

    threading.Thread(target=_open_browser, daemon=True).start()

    import uvicorn
    from uvicorn.config import LOGGING_CONFIG

    # 自定义 uvicorn 访问日志格式：给 web api 请求日志加上访问时间
    log_config = copy.deepcopy(LOGGING_CONFIG)
    log_config["formatters"]["access"]["fmt"] = (
        '%(levelprefix)s %(asctime)s %(client_addr)s - "%(request_line)s" %(status_code)s'
    )
    log_config["formatters"]["access"]["datefmt"] = "%Y-%m-%d %H:%M:%S"
    # 关闭 ANSI 颜色：uvicorn 默认按 stdout 是否 TTY 自动启用，配色 formatter 同时被
    # 文件 handler（access_file）复用，会把 \x1b[32m 之类的转义序列原样写进
    # access.log；不支持 VT 的 Windows 控制台也会把这些序列显示成 ←[32m。
    # 与 logging_setup 的纯文本格式保持一致。
    log_config["formatters"]["default"]["use_colors"] = False
    log_config["formatters"]["access"]["use_colors"] = False

    # 服务日志（启动/错误/访问）同样落盘到轮转文件，与 logging_setup.setup_logging 共用
    log_config["formatters"]["file"] = {
        "format": "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        "datefmt": "%Y-%m-%d %H:%M:%S",
    }
    log_config["handlers"]["file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": paths.LOG_FILE,
        "maxBytes": paths.LOG_MAX_BYTES,
        "backupCount": paths.LOG_BACKUP_COUNT,
        "encoding": "utf-8",
        "formatter": "file",
    }
    log_config["handlers"]["error_file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": paths.ERROR_LOG_FILE,
        "maxBytes": paths.LOG_MAX_BYTES,
        "backupCount": paths.LOG_BACKUP_COUNT,
        "encoding": "utf-8",
        "formatter": "file",
        "level": "ERROR",
    }
    # 访问日志单独落盘（带访问时间/客户端地址/状态码，复用 access 格式）
    log_config["handlers"]["access_file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": paths.ACCESS_LOG_FILE,
        "maxBytes": paths.LOG_MAX_BYTES,
        "backupCount": paths.LOG_BACKUP_COUNT,
        "encoding": "utf-8",
        "formatter": "access",
    }
    log_config["loggers"]["uvicorn"]["handlers"].extend(["file", "error_file"])
    log_config["loggers"]["uvicorn.access"]["handlers"].extend(["access_file", "error_file"])

    # 服务端信息锚点：port_guard 识别同实例、外部工具读取端口（兼容自定义 --port）。
    # uvicorn.run 返回（含 Ctrl+C）后删除，避免留下过期端口信息。
    server_info_path = os.path.join(paths.PROJECT_ROOT, "data", "cili", "server.json")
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
        from core.platform import restart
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
        from core.platform import restart
        restart.shutdown_and_restart_if_requested()
    except Exception as e:
        logger.warning(f"处理升级重启请求失败: {e}")
