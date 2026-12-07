"""浏览器窗口激活（Windows best-effort）。

服务器重启且已打开的页面会自动重连时，不新开标签页，而是把已有窗口
拉到前台。按标题关键字枚举顶层窗口（浏览器标签标题里含页面标题），
找不到就静默返回 False——presence 说明页面存在，只是窗口可能被最小化或
浏览器已退出；此时不新开、不报错。
"""

from __future__ import annotations

import logging
import sys

logger = logging.getLogger(__name__)

# 页面标题关键字（index.html 的 <title> / 项目名）
WINDOW_TITLE_HINTS = ("草履虫", "Cili")


def _win_activate(title_hints: tuple[str, ...]) -> bool:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    SW_RESTORE = 9
    SW_SHOW = 5

    matches: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value or ""
        if any(hint in title for hint in title_hints):
            matches.append(hwnd)
        return True

    user32.EnumWindows(_enum, 0)
    for hwnd in matches:
        try:
            # 最小化 → 还原；已显示/最大化只置前
            user32.ShowWindow(hwnd, SW_RESTORE if user32.IsIconic(hwnd) else SW_SHOW)
            if user32.SetForegroundWindow(hwnd):
                return True
            # 前台锁可能让 SetForegroundWindow 失败：退化为置顶 + 任务栏闪烁
            user32.BringWindowToTop(hwnd)
            user32.FlashWindow(hwnd, True)
            return True
        except OSError:  # noqa: BLE001 —— 单个窗口失败继续试下一个
            logger.debug("[presence] 激活窗口失败 hwnd=%s", hwnd, exc_info=True)
    return False


def activate_existing_window() -> bool:
    """把已打开的 cili 浏览器窗口拉到前台；返回是否找到并尝试激活。"""
    if sys.platform != "win32":
        return False
    try:
        activated = _win_activate(WINDOW_TITLE_HINTS)
    except Exception:  # noqa: BLE001 —— 激活失败不影响服务器启动
        logger.debug("[presence] 窗口激活异常", exc_info=True)
        return False
    if not activated:
        logger.info("[presence] 未找到可激活的浏览器窗口（不新开标签页）")
    return activated