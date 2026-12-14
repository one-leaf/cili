"""接入端回合骨架（core.interfaces.common.turn_runner）。

QQ / 微信 / 邮件共用同一套执行顺序；这里用最小替身验证顺序、
不支持类型短路、以及异常路径下的门控复位与认领释放。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.interfaces.common import turn_runner


class _Runner:
    def __init__(self):
        self.interface_calls: list[str | None] = []
        self.default_sink = object()

    def set_turn_interface(self, name):
        self.interface_calls.append(name)


@pytest.fixture
def patched(monkeypatch):
    """把骨架依赖的 core 原语替换成可观测的替身。"""
    seen: dict = {"prepare": 0, "attachments": None, "executed": None, "released": []}

    def fake_prepare(runner, *, content, user_input):
        seen["prepare"] += 1
        seen["content"] = content
        seen["user_input"] = user_input
        return SimpleNamespace(split_idx=0, extra_messages=[], content="")

    def fake_build_attachments(items):
        seen["attachments"] = list(items)
        return [{"role": "user", "content": "attach"}]

    def fake_execute(prepared, cb, *, on_error=None):
        seen["executed"] = (prepared, cb)
        if on_error is not None:
            on_error("boom")

    monkeypatch.setattr(turn_runner, "resolve_answer", lambda runner, text: f"resolved:{text}")
    monkeypatch.setattr(turn_runner, "build_user_input", lambda c, m, r: c)
    monkeypatch.setattr(turn_runner, "prepare_turn", fake_prepare)
    monkeypatch.setattr(turn_runner, "build_attachment_messages", fake_build_attachments)
    monkeypatch.setattr(turn_runner, "execute_turn", fake_execute)
    monkeypatch.setattr(turn_runner.registry, "release", lambda key: seen["released"].append(key))
    return seen


def _callbacks(notify_log, **over):
    cb = dict(
        interface="test",
        build_sink=lambda runner: f"sink:{runner.interface_calls[-1]}",
        unsupported_text="不支持",
        notify=lambda t: _append(notify_log, t),
    )
    cb.update(over)
    return turn_runner.TurnCallbacks(**cb)


async def _append(log, text):
    log.append(text)


def test_runs_turn_in_order_and_releases_claim(patched):
    runner = _Runner()
    notes: list[str] = []
    asyncio.run(turn_runner.run_inbound_turn(
        runner=runner, key="k", text="hi", media_items=["img"],
        callbacks=_callbacks(notes),
    ))
    assert patched["prepare"] == 1
    assert patched["attachments"] == ["img"]
    assert patched["executed"] is not None
    # 门控先设为本接口，结束后复位 None
    assert runner.interface_calls == ["test", None]
    assert patched["released"] == ["k"]


def test_sink_built_after_interface_is_set(patched):
    runner = _Runner()
    captured = {}

    def build_sink(r):
        captured["sink"] = f"sink:{r.interface_calls[-1]}"
        return captured["sink"]

    async def _noop(text):
        pass

    asyncio.run(turn_runner.run_inbound_turn(
        runner=runner, key="k", text="hi", media_items=[],
        callbacks=_callbacks([], build_sink=build_sink, notify=_noop),
    ))
    # 接口专属 sink 在门控生效后构造
    assert captured["sink"] == "sink:test"


def test_unsupported_type_short_circuits(patched, monkeypatch):
    monkeypatch.setattr(turn_runner, "build_user_input", lambda c, m, r: None)
    runner = _Runner()
    notes: list[str] = []
    asyncio.run(turn_runner.run_inbound_turn(
        runner=runner, key="k", text="hi", media_items=[],
        callbacks=_callbacks(notes),
    ))
    assert notes == ["不支持"]
    assert patched["executed"] is None
    # return 也在 finally 覆盖范围内：门控复位为 None、认领照样释放，
    # 不会因为「不支持的类型」把会话认领泄漏掉。
    assert runner.interface_calls == [None]
    assert patched["released"] == ["k"]


def test_exception_still_resets_and_releases(patched, monkeypatch):
    def boom(prepared, cb, *, on_error=None):
        raise RuntimeError("execute failed")

    monkeypatch.setattr(turn_runner, "execute_turn", boom)
    runner = _Runner()
    with pytest.raises(RuntimeError):
        asyncio.run(turn_runner.run_inbound_turn(
            runner=runner, key="k", text="hi", media_items=[],
            callbacks=_callbacks([]),
        ))
    assert runner.interface_calls == ["test", None]
    assert patched["released"] == ["k"]


def test_after_hook_receives_errors(patched):
    runner = _Runner()
    captured = {}

    async def after(r, errors):
        captured["errors"] = list(errors)

    asyncio.run(turn_runner.run_inbound_turn(
        runner=runner, key="k", text="hi", media_items=[],
        callbacks=_callbacks([], after=after),
    ))
    assert captured["errors"] == ["boom"]


def test_async_build_sink_is_awaited(patched):
    """QQ/微信声明 async builder：骨架必须先 await，再把 sink 交给执行器。"""
    runner = _Runner()

    async def build_sink(r):
        await asyncio.sleep(0)
        return f"sink:{r.interface_calls[-1]}"

    asyncio.run(turn_runner.run_inbound_turn(
        runner=runner, key="k", text="hi", media_items=[],
        callbacks=_callbacks([], build_sink=build_sink),
    ))
    _, cb = patched["executed"]
    assert cb == "sink:test"


def test_async_before_hook_is_awaited(patched):
    """微信要先 await typing.start，再进同步执行器。"""
    runner = _Runner()
    order: list[str] = []

    async def before(errors):
        await asyncio.sleep(0)
        order.append("before")

    def execute(prepared, cb, *, on_error=None):
        order.append("execute")

    import core.interfaces.common.turn_runner as tr
    orig = tr.execute_turn
    tr.execute_turn = execute
    try:
        asyncio.run(tr.run_inbound_turn(
            runner=runner, key="k", text="hi", media_items=[],
            callbacks=_callbacks([], before=before),
        ))
    finally:
        tr.execute_turn = orig
    assert order == ["before", "execute"]
