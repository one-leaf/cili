"""Shared browser plumbing for the anatomy skill.

The skill runs the upstream kit in a real browser; no Node.js is involved.
This module finds the system Chrome/Edge, resolves the cili Web origin and
opens a headless Playwright page.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = Path(__file__).resolve().parents[4]
SETTING_PATH = PROJECT_ROOT / "data" / "cili" / "setting.json"
SERVER_INFO_PATH = PROJECT_ROOT / "data" / "cili" / "server.json"

BLANK_URL = "/api/assets/skills/anatomy/blank.html"


class BrowserUnavailable(RuntimeError):
    """Chrome, Playwright or the cili Web server is missing."""


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _setting_browser_path() -> str:
    system = _read_json(SETTING_PATH).get("system") or {}
    return str(system.get("browser_path") or "")


def _access_token() -> str:
    system = _read_json(SETTING_PATH).get("system") or {}
    return str(system.get("access_token") or "")


def _candidates() -> list[str]:
    paths = [
        os.environ.get("CHROME_PATH", ""),
        _setting_browser_path(),
    ]
    if sys.platform == "win32":
        for base in (
            os.environ.get("PROGRAMFILES", ""),
            os.environ.get("PROGRAMFILES(X86)", ""),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if not base:
                continue
            paths.extend([
                str(Path(base) / "Google/Chrome/Application/chrome.exe"),
                str(Path(base) / "Microsoft/Edge/Application/msedge.exe"),
            ])
    elif sys.platform == "darwin":
        paths.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ])
    else:
        paths.extend(["/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser"])
    return [p for p in paths if p]


def find_browser(explicit: str | None = None) -> str:
    """Locate a Chromium-based browser; raise ``BrowserUnavailable`` if none."""
    for candidate in ([explicit] if explicit else []) + _candidates():
        if candidate and Path(candidate).is_file():
            return candidate
    # Optional cili fallback: keep the skill runnable when copied into cili.
    try:
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        from core.browser.browser_paths import detect_browser_path

        detected = detect_browser_path()
        if detected and Path(detected).is_file():
            return detected
    except Exception:
        pass
    raise BrowserUnavailable(
        "找不到 Chrome/Edge。请安装 Chrome，或在 setting.json 的 "
        "system.browser_path 指定浏览器路径，或设置 CHROME_PATH。"
    )


def resolve_base(explicit: str | None = None) -> str:
    """Resolve the cili origin, e.g. ``http://127.0.0.1:8088``."""
    if explicit:
        return explicit.rstrip("/")
    info = _read_json(SERVER_INFO_PATH)
    port = info.get("port")
    if not port:
        raise BrowserUnavailable(
            "cili Web 服务未运行：缺少 data/cili/server.json 或没有端口记录。"
        )
    base = f"http://127.0.0.1:{int(port)}"
    request = urllib.request.Request(base + BLANK_URL, method="HEAD")
    try:
        urllib.request.urlopen(request, timeout=3).close()
    except urllib.error.HTTPError:
        pass  # 服务在跑，只是这个路径暂时不可用；后续请求会给出具体错误
    except OSError as exc:
        raise BrowserUnavailable(
            f"cili Web 服务未运行或端口不可达（{base}）：{exc}"
        ) from exc
    return base


WEBGL_STUB = """
(() => {
  const original = HTMLCanvasElement.prototype.getContext;
  HTMLCanvasElement.prototype.getContext = function (type, ...rest) {
    if (String(type).startsWith("webgl")) return null;
    return original.call(this, type, ...rest);
  };
})();
"""


def target_url(target: str) -> str:
    """Accept a local file path, a file:// URL or an http(s) URL."""
    if target.startswith(("http://", "https://", "file://", "data:")):
        return target
    return Path(target).resolve().as_uri()


def check_line_ends(page, select: str | None = None, tolerance: float = 1,
                    show: bool = False):
    """Run the upstream line-end checker inside the page."""
    source = (SKILL_DIR / "scripts/js/line-ends.mjs").read_text(encoding="utf-8")
    function_source = source.split("export const LINE_ENDS", 1)[0]
    options = json.dumps({"select": select, "tolerance": tolerance, "show": show})
    return page.evaluate(f"({function_source})({options})")


@contextmanager
def open_page(base: str | None = None, browser_path: str | None = None,
              headless: bool = True, width: int = 1440, height: int = 1000,
              scale: float = 1, reduced: bool = False, theme: str | None = None,
              no_webgl: bool = False, init_scripts: list[str] | None = None):
    """Yield a Playwright page. ``base`` is only needed for cili assets/cookies."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise BrowserUnavailable(
            "未安装 playwright。运行 cili 的依赖安装，或 pip install playwright。"
        ) from exc

    executable = find_browser(browser_path)
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(
                executable_path=executable,
                headless=headless,
                args=[
                    "--enable-unsafe-swiftshader",
                    "--use-angle=swiftshader",
                    "--disable-dev-shm-usage",
                ],
            )
            context = browser.new_context(
                viewport={"width": width, "height": height},
                device_scale_factor=scale,
                reduced_motion="reduce" if reduced else "no-preference",
                color_scheme=theme or "no-preference",
            )
            if base:
                token = _access_token()
                if token:
                    context.add_cookies([{
                        "name": "cili_access_token",
                        "value": token,
                        "url": base,
                        "httpOnly": True,
                        "sameSite": "Lax",
                    }])
            page = context.new_page()
            if no_webgl:
                page.add_init_script(WEBGL_STUB)
            for script in init_scripts or []:
                page.add_init_script(script)
        except Exception as exc:
            raise BrowserUnavailable(f"浏览器启动失败：{exc}") from exc
        try:
            yield page
        finally:
            browser.close()
