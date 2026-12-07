"""web.window_activate：Windows 窗口激活（best-effort，失败不抛）。"""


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