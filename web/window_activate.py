"""浏览器窗口激活 + 资源管理器窗口置前（Windows best-effort）。

服务器重启且已打开的页面会自动重连时，不新开标签页，而是把已有窗口
拉到前台。按标题关键字枚举顶层窗口（浏览器标签标题里含页面标题），
找不到就静默返回 False——presence 说明页面存在，只是窗口可能被最小化或
浏览器已退出；此时不新开、不报错。

文件树「在文件资源管理器中显示」走 ``reveal_in_explorer``：已打开同一
目录时复用窗口并置前，否则启动 explorer.exe 后轮询新窗口并置前。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time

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


# ── 文件资源管理器窗口 ───────────────────────────────────────────

_EXPLORER_CLASS = "CabinetWClass"
# 轮询等待 explorer 新窗口出现：explorer.exe 启动是异步的，通常 0.3–1s 内出窗口
_EXPLORER_WAIT_SECONDS = 4.0


def _explorer_windows(user32, wintypes, ctypes) -> list[tuple[int, str]]:
    """枚举当前所有文件资源管理器窗口：[(hwnd, 标题)]。"""
    found: list[tuple[int, str]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _lparam):
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if cls.value == _EXPLORER_CLASS:
            length = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            found.append((hwnd, buf.value or ""))
        return True

    user32.EnumWindows(_enum, 0)
    return found


def _title_matches_folder(title: str, folder: str) -> bool:
    """窗口标题形如「C:\\a\\b - 文件资源管理器」；按路径本体比较（忽略大小写）。"""
    norm_title = os.path.normcase(title.replace("/", "\\"))
    norm_folder = folder.replace("/", "\\")
    if len(norm_folder) > 3:
        norm_folder = norm_folder.rstrip("\\")
    norm_folder = os.path.normcase(norm_folder)
    return bool(norm_folder) and (
        norm_title == norm_folder or norm_title.startswith(norm_folder + " - ")
    )


def _foreground_explorer_window(user32, wintypes, ctypes, hwnd: int) -> bool:
    """把资源管理器窗口置前（后台进程受前台锁限制，需兜底）。"""
    SW_RESTORE = 9
    SW_SHOW = 5
    user32.ShowWindow(hwnd, SW_RESTORE if user32.IsIconic(hwnd) else SW_SHOW)
    if user32.SetForegroundWindow(hwnd):
        return True
    # 前台锁可能拒绝 SetForegroundWindow：模拟一次 ALT 按键（空按/抬起）
    # 可临时解锁，再试一次；仍不行用 SwitchToThisWindow 兜底。
    VK_MENU, KEYEVENTF_KEYUP = 0x12, 0x2
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    if user32.SetForegroundWindow(hwnd):
        return True
    user32.SwitchToThisWindow(hwnd, True)
    return bool(user32.GetForegroundWindow() == hwnd)


def reveal_in_explorer(target: str) -> bool:
    """在资源管理器中显示 target（目录或文件），并把它置前。

    已打开同一目录时复用该窗口并置前（不再叠一个新窗口）；未打开时由
    explorer.exe 打开（文件用 /select 定位），轮询到新窗口后置前。
    返回是否找到并尝试置前；置前失败吞掉（best-effort），explorer.exe
    起不来（OSError）原样抛出，由调用方报错。
    """
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    is_dir = os.path.isdir(target)
    folder = target if is_dir else os.path.dirname(target)

    # 1. 已打开同一目录 → 直接置前（复用窗口，避免叠出新窗口）
    try:
        before_windows = _explorer_windows(user32, wintypes, ctypes)
        for hwnd, title in before_windows:
            if _title_matches_folder(title, folder):
                return _foreground_explorer_window(user32, wintypes, ctypes, hwnd)
        before = {hwnd for hwnd, _ in before_windows}
    except Exception:  # noqa: BLE001 —— 枚举/置前失败不影响打开本身
        logger.debug("[explorer] 枚举或置前资源管理器窗口异常", exc_info=True)
        return False

    # 2. 未打开 → 交给 explorer.exe 打开（OSError 向上抛），轮询新窗口并置前
    if is_dir:
        subprocess.Popen(["explorer.exe", target])
    else:
        # 文件名/路径可含空格。/select 语法要求引号只包路径本体：
        #   explorer.exe /select,"C:\a b\f.txt"
        # 列表传参会被 list2cmdline 把「/select,」一起包进引号，explorer 解析失败。
        subprocess.Popen(f'explorer.exe /select,"{target}"')

    try:
        deadline = time.monotonic() + _EXPLORER_WAIT_SECONDS
        unmatched_since = None
        while time.monotonic() < deadline:
            new_windows = [
                (hwnd, title)
                for hwnd, title in _explorer_windows(user32, wintypes, ctypes)
                if hwnd not in before
            ]
            for hwnd, title in new_windows:
                if _title_matches_folder(title, folder):
                    return _foreground_explorer_window(user32, wintypes, ctypes, hwnd)
            # 新窗口已出现但标题一直匹配不上（如资源管理器关闭了「显示完整路径」）：
            # 给 0.6s 等标题填上，仍不匹配就退而置前新窗口。
            if new_windows:
                if unmatched_since is None:
                    unmatched_since = time.monotonic()
                elif time.monotonic() - unmatched_since >= 0.6:
                    return _foreground_explorer_window(
                        user32, wintypes, ctypes, new_windows[0][0],
                    )
            time.sleep(0.1)
        return False
    except Exception:  # noqa: BLE001 —— 置前失败不影响打开本身
        logger.debug("[explorer] 置前资源管理器窗口异常", exc_info=True)
        return False
