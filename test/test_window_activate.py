"""web.window_activate：Windows 窗口激活（best-effort，失败不抛）。"""

import pytest

from web import window_activate


def test_non_windows_is_noop(monkeypatch):
    monkeypatch.setattr(window_activate.sys, "platform", "linux")
    monkeypatch.setattr(
        window_activate, "_win_activate",
        lambda hints: (_ for _ in ()).throw(AssertionError("不应调用 Windows 实现")),
    )
    assert window_activate.activate_existing_window() is False


def test_windows_activation_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(window_activate.sys, "platform", "win32")
    monkeypatch.setattr(
        window_activate, "_win_activate",
        lambda hints: (_ for _ in ()).throw(OSError("no win32")),
    )
    assert window_activate.activate_existing_window() is False


def test_windows_activation_delegates(monkeypatch):
    monkeypatch.setattr(window_activate.sys, "platform", "win32")
    seen = []

    def fake(hints):
        seen.append(hints)
        return True

    monkeypatch.setattr(window_activate, "_win_activate", fake)
    assert window_activate.activate_existing_window() is True
    assert seen and "草履虫" in seen[0]


def test_title_hints_present():
    assert "草履虫" in window_activate.WINDOW_TITLE_HINTS


# ── 资源管理器窗口 ─────────────────────────────────────────────

class TestRevealInExplorer:
    def test_non_windows_is_noop(self, monkeypatch):
        monkeypatch.setattr(window_activate.sys, "platform", "linux")
        assert window_activate.reveal_in_explorer(r"C:\a") is False

    def test_title_matches_folder(self):
        match = window_activate._title_matches_folder
        assert match(r"E:\AI\cili - 文件资源管理器", r"E:\AI\cili")
        assert match(r"E:\AI\cili - 文件资源管理器", "e:/AI/cili/")
        assert not match(r"E:\AI\cili2 - 文件资源管理器", r"E:\AI\cili")
        assert not match("文件资源管理器", r"E:\AI\cili")
        assert not match(r"E:\AI\cili - 文件资源管理器", "")

    def test_existing_window_foregrounded_without_relaunch(self, tmp_path, monkeypatch):
        """同一目录已打开：只置前，不再起 explorer.exe（避免叠出新窗口）。"""
        folder = tmp_path / "sub"
        folder.mkdir()
        monkeypatch.setattr(window_activate.sys, "platform", "win32")
        monkeypatch.setattr(
            window_activate, "_explorer_windows",
            lambda *a, **k: [(111, f"{folder} - 文件资源管理器")],
        )
        monkeypatch.setattr(
            window_activate, "_foreground_explorer_window",
            lambda *a, **k: True,
        )
        popens = []
        monkeypatch.setattr(
            window_activate.subprocess, "Popen",
            lambda args, **kw: popens.append(args),
        )
        assert window_activate.reveal_in_explorer(str(folder)) is True
        assert popens == []

    def test_new_window_polled_and_foregrounded(self, tmp_path, monkeypatch):
        """未打开：起 explorer.exe，轮询到新窗口后置前。"""
        folder = tmp_path / "sub"
        folder.mkdir()
        monkeypatch.setattr(window_activate.sys, "platform", "win32")
        state = {"calls": 0, "foregrounded": [], "launched": False}

        def fake_windows(*a, **k):
            state["calls"] += 1
            wins = [(1, r"C:\other - 文件资源管理器")]
            if state["launched"] and state["calls"] > 2:
                wins.append((2, f"{folder} - 文件资源管理器"))
            return wins

        def fake_popen(args, **kw):
            state["launched"] = True

        monkeypatch.setattr(window_activate, "_explorer_windows", fake_windows)
        monkeypatch.setattr(
            window_activate, "_foreground_explorer_window",
            lambda *a, **k: state["foregrounded"].append(a[-1]) or True,
        )
        monkeypatch.setattr(window_activate, "_EXPLORER_WAIT_SECONDS", 1.0)
        popens = []
        monkeypatch.setattr(
            window_activate.subprocess, "Popen",
            lambda args, **kw: (popens.append(args), fake_popen(args, **kw)),
        )
        assert window_activate.reveal_in_explorer(str(folder)) is True
        assert popens == [["explorer.exe", str(folder)]]
        assert state["foregrounded"] == [2]

    def test_exception_swallowed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(window_activate.sys, "platform", "win32")
        monkeypatch.setattr(
            window_activate, "_explorer_windows",
            lambda *a, **k: (_ for _ in ()).throw(OSError("boom")),
        )
        assert window_activate.reveal_in_explorer(str(tmp_path)) is False

    def test_popen_failure_propagates(self, tmp_path, monkeypatch):
        """explorer.exe 起不来（OSError）要抛给调用方报 500，不被吞掉。"""
        monkeypatch.setattr(window_activate.sys, "platform", "win32")
        monkeypatch.setattr(window_activate, "_explorer_windows", lambda *a, **k: [])
        monkeypatch.setattr(
            window_activate.subprocess, "Popen",
            lambda args, **kw: (_ for _ in ()).throw(OSError("no explorer")),
        )
        with pytest.raises(OSError):
            window_activate.reveal_in_explorer(str(tmp_path))