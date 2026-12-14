"""HostBase 生命周期回归测试。

重点是启动超时/停止竞态：宿主启动慢于等待上限时，`stop()` 会打断还在
跑的 `run_until_complete(_async_start())`，抛出的 RuntimeError 不应被当作
"启动失败"记录——那是停止请求，不是失败。
"""

from __future__ import annotations

import asyncio
import logging

import core.interfaces.common.host as host_mod
from core.interfaces.common.host import HostBase


class _Cfg:
    id = "test-host"


class _FastHost(HostBase):
    async def _async_start(self) -> None:
        self.ready = True

    async def _async_stop(self) -> None:
        pass


class _SlowHost(HostBase):
    """`_async_start` 挂起，模拟 QQ 网关 token/网关地址请求超时。"""

    def __init__(self, cfg, delay: float) -> None:
        super().__init__(cfg)
        self.delay = delay

    async def _async_start(self) -> None:
        await asyncio.sleep(self.delay)
        self.ready = True

    async def _async_stop(self) -> None:
        pass


class _FailHost(HostBase):
    async def _async_start(self) -> None:
        raise RuntimeError("boom")

    async def _async_stop(self) -> None:
        pass


class _StopWithPollerHost(HostBase):
    """stop() 主动停止时，轮询任务的 finally 不能再排一次 loop.stop。"""

    def __init__(self, cfg) -> None:
        super().__init__(cfg)
        self.task = None
        self.stopped = False

    async def _async_start(self) -> None:
        self.ready = True
        self.task = asyncio.create_task(self._poll())

    async def _poll(self) -> None:
        try:
            await asyncio.sleep(10)
        finally:
            self.ready = False
            if not self._stopping:
                self.request_loop_stop()

    async def _async_stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        await asyncio.sleep(0.05)
        self.stopped = True


class _PollerExitHost(HostBase):
    """启动成功后，轮询任务自行退出（模拟登录失效）。"""

    async def _async_start(self) -> None:
        self.ready = True
        self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._poll_exit()))

    async def _poll_exit(self) -> None:
        self.ready = False
        self.request_loop_stop()

    async def _async_stop(self) -> None:
        pass


def test_fast_start_ok(monkeypatch):
    monkeypatch.setattr(host_mod, "_START_TIMEOUT", 5.0)
    host = _FastHost(_Cfg())
    assert host.start() is True
    assert host.is_alive()
    host.stop()
    assert not host.is_alive()


def test_slow_start_times_out_then_stop_is_quiet(monkeypatch, caplog):
    """启动超过等待上限 → start() 返回 False；随后 stop() 打断启动，不应记 ERROR。"""
    monkeypatch.setattr(host_mod, "_START_TIMEOUT", 0.2)
    host = _SlowHost(_Cfg(), delay=2.0)
    with caplog.at_level(logging.ERROR, logger=host_mod.logger.name):
        assert host.start() is False
        host.stop()
    assert not host._thread.is_alive()
    assert not any("启动失败" in r.message for r in caplog.records)


def test_stop_with_running_poller_finishes_async_stop(monkeypatch):
    """主动 stop 时 _async_stop 必须完整收尾，不能被轮询 finally 的 loop.stop 打断。"""
    monkeypatch.setattr(host_mod, "_START_TIMEOUT", 2.0)
    host = _StopWithPollerHost(_Cfg())
    assert host.start() is True
    host.stop()
    assert host.stopped is True
    assert not host._thread.is_alive()


def test_poller_exit_stops_host_loop(monkeypatch):
    """轮询协程退出后宿主线程/loop 必须收尾，不能留下 run_forever 的旧宿主。"""
    monkeypatch.setattr(host_mod, "_START_TIMEOUT", 2.0)
    host = _PollerExitHost(_Cfg())
    host.start()          # 启动后轮询任务立刻退出；start() 的返回值取决于竞态
    host._thread.join(timeout=2.0)
    assert host._thread is not None and not host._thread.is_alive()
    assert not host.is_alive()


def test_real_start_failure_logs_error(monkeypatch, caplog):
    monkeypatch.setattr(host_mod, "_START_TIMEOUT", 2.0)
    host = _FailHost(_Cfg())
    with caplog.at_level(logging.ERROR, logger=host_mod.logger.name):
        assert host.start() is False
    assert any("启动失败" in r.message for r in caplog.records)
