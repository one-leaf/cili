"""终端标题设置：TTY 下写 OSC 序列，非 TTY 不写（避免污染日志）。"""

from __future__ import annotations

import bootstrap.web_launcher as wl


class _FakeStdout:
    def __init__(self, tty: bool) -> None:
        self._tty = tty
        self.chunks: list[str] = []

    def isatty(self) -> bool:
        return self._tty

    def write(self, s: str) -> None:
        self.chunks.append(s)

    def flush(self) -> None:
        pass


def test_set_terminal_title_writes_osc_when_tty(monkeypatch) -> None:
    fake = _FakeStdout(tty=True)
    monkeypatch.setattr(wl.sys, "platform", "linux")
    monkeypatch.setattr(wl.sys, "stdout", fake)
    wl.set_terminal_title()
    assert "".join(fake.chunks) == "\x1b]0;Cili Agent\x07"


def test_set_terminal_title_skips_osc_when_not_tty(monkeypatch) -> None:
    fake = _FakeStdout(tty=False)
    monkeypatch.setattr(wl.sys, "platform", "linux")
    monkeypatch.setattr(wl.sys, "stdout", fake)
    wl.set_terminal_title()
    assert fake.chunks == []
