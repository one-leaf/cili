"""AppContext 生命周期规格表测试。"""

from __future__ import annotations

import pytest

from core import app_context as app_mod
from core.app_context import AppContext, _LifecycleEntry
from core.session.session_registry import registry


def test_every_started_service_has_stop_or_explicit_reason():
    names = [e.name for e in app_mod._SERVICES] + [
        e.name for e in app_mod._STOP_ONLY_SERVICES
    ]
    assert len(names) == len(set(names))
    for entry in app_mod._SERVICES:
        assert entry.start is not None, entry.name
        assert entry.stop is not None or entry.no_stop, (
            f"{entry.name} 既没有 stop 也没有 no_stop 说明"
        )
    for entry in app_mod._STOP_ONLY_SERVICES:
        assert entry.stop is not None, entry.name


def test_ingress_services_have_stop():
    assert [e.name for e in app_mod._SERVICES if e.ingress]
    for entry in app_mod._SERVICES:
        if entry.ingress:
            assert entry.stop is not None, entry.name


def test_startup_and_shutdown_order(monkeypatch):
    events = []

    def make(name, **kwargs):
        return _LifecycleEntry(
            name,
            start=lambda n=name: events.append(f"start:{n}"),
            stop=lambda n=name: events.append(f"stop:{n}"),
            **kwargs,
        )

    services = (
        make("backend"),
        make("long-running"),
        make("interface", ingress=True),
    )
    stop_only = (
        _LifecycleEntry("lazy", stop=lambda: events.append("stop:lazy")),
    )
    monkeypatch.setattr(app_mod, "_SERVICES", services)
    monkeypatch.setattr(app_mod, "_STOP_ONLY_SERVICES", stop_only)
    monkeypatch.setattr(registry, "shutdown_all", lambda: events.append("shutdown_all"))

    ctx = AppContext()
    ctx.startup()
    ctx.startup()
    ctx.shutdown()
    ctx.shutdown()
    assert events == [
        "start:backend",
        "start:long-running",
        "start:interface",
        "stop:interface",
        "shutdown_all",
        "stop:long-running",
        "stop:backend",
        "stop:lazy",
    ]


def test_non_fatal_start_failure_continues(monkeypatch):
    events = []

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(
        app_mod,
        "_SERVICES",
        (
            _LifecycleEntry("bad", start=boom, no_stop="测试"),
            _LifecycleEntry("ok", start=lambda: events.append("ok"), no_stop="测试"),
        ),
    )
    monkeypatch.setattr(app_mod, "_STOP_ONLY_SERVICES", ())
    ctx = AppContext()
    ctx.startup()
    assert events == ["ok"]


def test_fatal_start_failure_raises(monkeypatch):
    def boom():
        raise RuntimeError("bad layout")

    monkeypatch.setattr(
        app_mod,
        "_SERVICES",
        (_LifecycleEntry("layout", start=boom, fatal=True, no_stop="测试"),),
    )
    monkeypatch.setattr(app_mod, "_STOP_ONLY_SERVICES", ())
    ctx = AppContext()
    with pytest.raises(RuntimeError, match="bad layout"):
        ctx.startup()
